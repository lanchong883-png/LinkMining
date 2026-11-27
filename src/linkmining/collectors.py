import os
import time
from pathlib import PurePosixPath
from urllib.parse import quote

import httpx

from .downloads import CollectionError, FORMATS


class SearchProviders:
    """Keep provider credentials on their respective API endpoints."""
    def __init__(self, client):
        self.client = client

    def get(self, url, *, params=None, github=False):
        headers = {"User-Agent": "LinkMining/0.1", "Accept": "application/json"}
        if github:
            headers["X-GitHub-Api-Version"] = "2022-11-28"
            token = os.environ.get("GITHUB_TOKEN")
            if token:
                headers["Authorization"] = f"Bearer {token}"
        try:
            result = self.client.get(url, params=params, headers=headers, follow_redirects=False)
        except httpx.RequestError:
            raise CollectionError("provider_transport_failure", retry=True) from None
        status = result.status_code
        if status != 200:
            remaining = result.headers.get("X-RateLimit-Remaining")
            delay = result.headers.get("Retry-After", "")
            reset = result.headers.get("X-RateLimit-Reset", "")
            seconds = int(delay) if delay.isdecimal() else 0
            if remaining == "0" and reset.isdecimal():
                seconds = max(seconds, int(reset) - int(time.time()))
            retry = status >= 500 or status == 429 or (status == 403 and (remaining == "0" or seconds > 0))
            raise CollectionError(f"provider_http_{status}", retry=retry, delay=seconds)
        try:
            return result.json(), result.links
        except ValueError:
            raise CollectionError("invalid_provider_response") from None

    def google(self, query, page, config):
        key = os.environ.get("SERPAPI_KEY")
        if not key:
            raise CollectionError("serpapi_key_missing")
        body, _ = self.get("https://serpapi.com/search.json", params={
            "engine": "google", "q": query, "api_key": key, "gl": config["country"],
            "hl": config["language"], "num": config["results_per_page"],
            "start": page * config["results_per_page"],
        })
        if body.get("error"):
            raise CollectionError("serpapi_response_error")
        return body.get("organic_results", [])[:config["results_per_page"]], bool(body.get("serpapi_pagination", {}).get("next"))

    def github(self, query, page, config):
        body, links = self.get("https://api.github.com/search/repositories", params={
            "q": query, "per_page": config["results_per_page"], "page": page + 1,
        }, github=True)
        return body["items"], "next" in links

    def repository(self, repo, limit):
        full_name = repo["full_name"]
        api = f"https://api.github.com/repos/{quote(full_name, safe='/')}"
        details, _ = self.get(api, github=True)
        branch = details["default_branch"]
        commit, _ = self.get(f"{api}/commits/{quote(branch, safe='')}", github=True)
        sha = commit["sha"]
        tree_sha = commit["commit"]["tree"]["sha"]
        tree, _ = self.get(f"{api}/git/trees/{tree_sha}", params={"recursive": "1"}, github=True)
        releases, _ = self.get(f"{api}/releases", params={"per_page": 3}, github=True)
        license_code = (details.get("license") or {}).get("spdx_id")
        files = []
        for release in releases:
            for attachment in release.get("assets", []):
                name = attachment["name"]
                hint = FORMATS.get(PurePosixPath(name).suffix.lower().lstrip("."))
                if hint and hint != "pdf":
                    files.append({"url": attachment["browser_download_url"],
                                  "identity": f"release:{release['tag_name']}:{name}",
                                  "hint": hint, "license": license_code})
        for entry in sorted(tree["tree"], key=lambda value: (value["path"].lower() != "readme.md", value["path"])):
            path = entry["path"]
            hint = FORMATS.get(PurePosixPath(path).suffix.lower().lstrip("."))
            if entry["type"] != "blob" or entry.get("mode") == "120000" or hint not in {"markdown", "csv", "json", "xlsx", "html"}:
                continue
            if path.startswith((".", "node_modules/")) or PurePosixPath(path).name in {"package.json", "package-lock.json"}:
                continue
            files.append({
                "url": f"https://raw.githubusercontent.com/{quote(full_name, safe='/')}/{sha}/{quote(path)}",
                "identity": path, "hint": hint, "sha": sha, "license": license_code,
            })
        if files and files[-1]["identity"].lower() == "readme.md":
            files.insert(0, files.pop())
        else:
            files.sort(key=lambda value: value["identity"].lower() != "readme.md")
        metadata = {key: details.get(key) for key in (
            "full_name", "description", "default_branch", "fork", "stargazers_count",
            "forks_count", "created_at", "pushed_at", "updated_at")}
        metadata.update(license=license_code, parent_id=(details.get("parent") or {}).get("id"),
                        tree_truncated=bool(tree.get("truncated")))
        return metadata, files[:limit]
