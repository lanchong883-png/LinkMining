import json
import os
import re
import time
from pathlib import PurePosixPath
from urllib.parse import quote

import httpx

from .downloads import FORMATS, CollectionError

BLOB_LINK = re.compile(r'href="[^"]*?/blob/([^/"]+)/([^"#?]+)"')
RESULT_NAME = re.compile(r'"hl_name":"((?:[^"\\]|\\.)*)"')


class SearchProviders:
    """Keep provider credentials on their respective API endpoints."""
    def __init__(self, client):
        self.client = client

    def request(self, url, *, params=None, github=False, accept="application/json"):
        headers = {"User-Agent": "LinkMining/0.1", "Accept": accept}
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
        return result

    def get(self, url, *, params=None, github=False):
        result = self.request(url, params=params, github=github)
        try:
            return result.json(), result.links
        except ValueError:
            raise CollectionError("invalid_provider_response") from None

    def page(self, url, *, params=None):
        """Fetch a public HTML page; used when no API is available."""
        return self.request(url, params=params, accept="text/html").text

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
        if config.get("github_api"):
            return self.github_api(query, page, config)
        return self.github_web(query, page, config)

    def github_api(self, query, page, config):
        body, links = self.get("https://api.github.com/search/repositories", params={
            "q": query, "per_page": config["results_per_page"], "page": page + 1,
        }, github=True)
        return body["items"], "next" in links

    def github_web(self, query, page, config):
        """Read the public repository search page; no token or API quota required."""
        html = self.page("https://github.com/search", params={
            "q": query, "type": "repositories", "p": page + 1,
        })
        items, seen = [], set()
        for match in RESULT_NAME.finditer(html):
            try:
                name = json.loads(f'"{match[1]}"')
            except ValueError:
                continue
            name = re.sub(r"<[^>]+>", "", name).strip()
            if "/" not in name or name in seen:
                continue
            seen.add(name)
            items.append({"id": name, "full_name": name, "html_url": f"https://github.com/{name}"})
        items = items[:config["results_per_page"]]
        return items, len(items) >= config["results_per_page"]

    def repository(self, repo, limit, config=None):
        if (config or {}).get("github_api"):
            return self.repository_api(repo, limit)
        return self.repository_web(repo, limit)

    def repository_web(self, repo, limit):
        """Enumerate a repository's data files from its public page; raw files use HEAD."""
        full_name = repo.get("full_name")
        if not full_name or "/" not in full_name:
            raise CollectionError("repository_identity_missing")
        html = self.page(f"https://github.com/{quote(full_name, safe='/')}")
        files, seen = [], set()
        for _, path in BLOB_LINK.findall(html):
            hint = FORMATS.get(PurePosixPath(path).suffix.lower().lstrip("."))
            name = PurePosixPath(path).name
            if (not hint or hint == "pdf" or path in seen
                    or path.startswith((".", "node_modules/"))
                    or name in {"package.json", "package-lock.json", "yarn.lock", "pnpm-lock.yaml"}):
                continue
            seen.add(path)
            files.append({
                "url": f"https://raw.githubusercontent.com/{quote(full_name, safe='/')}/HEAD/{quote(path)}",
                "identity": path, "hint": hint,
            })
        files.sort(key=lambda value: (PurePosixPath(value["identity"]).name.lower() != "readme.md",
                                      value["identity"].lower()))
        metadata = {"full_name": full_name, "method": "public_web"}
        return metadata, files[:limit]

    def repository_api(self, repo, limit):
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

