import argparse
import csv
import hashlib
import json
import os
import sys
import time
import tomllib
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from . import conditions, downloads, evaluation, health, merge, plan, verify
from . import entries as entry_rules
from .collectors import SearchProviders
from .downloads import CollectionError, fetch, format_for, set_request_delay, sheet_export
from .parsers import (
    ALIASES,
    VERSION,
    infer_category,
    map_record,
    normalize_url,
    pack,
    parse,
    stable,
)
from .parsers import (
    text as decode_text,
)


class WorkerError(Exception):
    pass


# 一批检测里"我们自己这一侧"的失败占到一半，就认定本机网络坏了，整批不写回。
# 2026-11-30 那次没有这道防线：14 并发跑 579 个站，从第 62 条起解析器切到 fake-IP
# 模式（全部返回 `198.18.2.x` 测试段地址），507 个活站被写成 `dead`，事后只能靠
# `check-sites --reason non_public_address --force` 手工捞回来。
ENV_FAILURE_RATIO = 0.5


class Worker:
    def __init__(self, client, url, token):
        self.client = client
        parsed = urlsplit(url)
        if (parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"})) or parsed.username or parsed.query or parsed.fragment:
            raise ValueError("Worker 地址须为 HTTPS 或本地 HTTP 地址")
        if not token:
            raise ValueError("请设置 LINKMINING_TOKEN")
        self.url = url.rstrip("/") + "/v1"
        self.headers = {"Authorization": f"Bearer {token}"}

    def request(self, method, path, *, raw=False, **kwargs):
        for attempt in range(3):
            try:
                result = self.client.request(method, self.url + path, headers=self.headers, **kwargs)
            except httpx.RequestError:
                if attempt == 2:
                    raise WorkerError("worker_transport_failure") from None
            else:
                if result.is_success:
                    return result.content if raw else result.json()
                if result.status_code not in {429, 502, 503, 504} or attempt == 2:
                    try:
                        code = result.json().get("error", "unknown")
                    except (ValueError, AttributeError):
                        code = "unknown"
                    raise WorkerError(f"worker_http_{result.status_code}: {code}")
            time.sleep(2 ** attempt)
        raise AssertionError("unreachable")


def job(kind, payload, *identity):
    return {"id": stable(kind, *(identity or (payload,))), "kind": kind, "payload": payload}


def batch(worker, run, current, *, writes=(), jobs=(), advance=0, state="done", retry_at=0, error=None, payload=None):
    body = {
        "job_id": current["id"], "cursor": current["cursor"], "attempts": current["attempts"],
        "next_cursor": current["cursor"] + advance, "state": state,
        "retry_at": retry_at, "error": error, "writes": list(writes), "jobs": list(jobs),
        "next_payload": payload,
    }
    body["batch_id"] = stable(body)
    # 返回体里有 `created` / `linked`：这一批真正插进去几条资源、几条来源关联。
    # 重跑同一个查询时它们都是 0——"采到 40 条"和"新增 3 条"是两件事。
    return worker.request("POST", f"/runs/{run}/batches", json=body)


def source_result(run, channel, query, position, entry):
    if channel == "github" and entry.get("link"):
        url = normalize_url(entry.get("source_url"))
        asset_url = normalize_url(entry["link"])
        if not url or urlsplit(url).hostname != "github.com" or not asset_url:
            return None
        sid = stable(channel, url)
        title, snippet = entry.get("title"), entry.get("snippet")
        metadata = {"method": "public_search_import"}
        next_job = job("asset", {"source": sid, "url": asset_url, "identity": asset_url, "depth": 0, "query": query}, sid, asset_url)
    elif channel == "github":
        url = normalize_url(entry.get("html_url"))
        if not url or not entry.get("id") or not entry.get("full_name"):
            return None
        sid = stable(channel, entry["id"])
        metadata = {key: entry.get(key) for key in ("full_name", "fork", "default_branch", "stargazers_count", "updated_at")}
        title, snippet = entry.get("full_name"), entry.get("description")
        next_job = job("repo", {"source": sid, "url": url, "repo": metadata, "query": query}, sid)
    else:
        url = normalize_url(entry.get("link"))
        if not url:
            return None
        sid = stable(channel, url)
        title, snippet = entry.get("title"), entry.get("snippet")
        metadata = {}
        asset_url, hint = sheet_export(url)
        next_job = job("asset", {"source": sid, "url": asset_url, "identity": url, "hint": hint, "depth": 0, "query": query}, sid, asset_url)
    return [
        ["source", sid, channel, url, pack(metadata)],
        ["discovery", run, sid, query, position, title, snippet],
    ], next_job


def search(worker, providers, run, current, config):
    data = current["payload"]
    channel = data["channel"]
    page = current["cursor"]
    if current["kind"] == "import":
        entries, has_next = data["results"], False
    else:
        entries, has_next = getattr(providers, channel)(data["query"], page, config)
    writes, jobs = [], []
    invalid = 0
    for index, entry in enumerate(entries, 1):
        position = entry.get("position", page * config["results_per_page"] + index)
        if type(position) is not int:
            position = page * config["results_per_page"] + index
        found = source_result(run, channel, data["query"], position, entry)
        if found:
            rows, child = found
            writes.extend(rows)
            jobs.append(child)
        else:
            invalid += 1
    state = "pending" if has_next and page + 1 < config["pages"] else "done"
    batch(worker, run, current, writes=writes, jobs=jobs, advance=1, state=state,
          error=f"invalid_search_results:{invalid}" if invalid else None)


def repository(worker, providers, run, current, config):
    payload = current["payload"]
    metadata, files = providers.repository(payload["repo"], config["files_per_repo"], config)
    sid = payload["source"]
    jobs = [job("asset", {"source": sid, "depth": 0, "query": payload.get("query", ""), **item}, sid, item["url"])
            for item in files]
    batch(worker, run, current, writes=[["source", sid, "github", payload["url"], pack(metadata)]], jobs=jobs)


def page_relevant(kind, prepared, config):
    """A fetched document counts as a list only when its links spread across many hosts.

    Article pages, social posts, repository pages and short READMEs link to a
    handful of domains over and over, so their link count stays high while host
    diversity stays low. Structured data files (csv/json/xlsx) are exempt.
    """
    if kind not in {"html", "markdown"}:
        return True
    hosts = {item[3][1] for item in prepared if item[3]}
    if not hosts:
        return True
    links = sum(1 for item in prepared if item[3])
    minimum = config.get("min_page_hosts", 8)
    ratio = config.get("min_page_host_ratio", 0.25)
    return len(hosts) >= minimum and len(hosts) / links >= ratio


def asset(worker, run, current, config, stats=None):
    payload = current["payload"]
    snapshot = payload.get("snapshot")
    if snapshot is None:
        cached = worker.request("GET", "/asset-validators", params={
            "source": payload["source"], "identity": payload["identity"],
        })["asset"]
        downloaded = fetch(payload["url"], cached)
        if downloaded.unchanged:
            if not cached or cached["final_url"] != downloaded.url:
                raise CollectionError("unexpected_not_modified")
            digest, aid, kind = cached["blob_hash"], cached["asset_id"], cached["format"]
            raw = worker.request("GET", f"/assets/{digest}", raw=True)
            if hashlib.sha256(raw).hexdigest() != digest:
                raise CollectionError("snapshot_hash_mismatch")
            writes = []
        else:
            raw = downloaded.body
            digest = hashlib.sha256(raw).hexdigest()
            kind = format_for(payload["url"], downloaded, payload.get("hint", ""))
            aid = stable(payload["source"], payload["identity"], digest)
            worker.request("PUT", f"/assets/{digest}", content=raw)
            writes = [
                ["blob", digest, len(raw)],
                ["asset", aid, payload["source"], digest, payload["identity"], payload["url"], downloaded.url,
                 kind, payload.get("license")],
                ["validators", payload["source"], payload["identity"], aid, downloaded.etag, downloaded.last_modified],
            ]
        snapshot = {"hash": digest, "id": aid, "format": kind, "url": downloaded.url}
        writes.append(["observation", run, aid, payload.get("sha")])
        batch(worker, run, current, writes=writes, advance=1, state="pending", payload={**payload, "snapshot": snapshot})
        current = {**current, "cursor": 1, "payload": {**payload, "snapshot": snapshot}}
    else:
        raw = worker.request("GET", f"/assets/{snapshot['hash']}", raw=True)
        if hashlib.sha256(raw).hexdigest() != snapshot["hash"]:
            raise CollectionError("snapshot_hash_mismatch")
    json_path = config.get("json_record_path")
    field_paths = config.get("field_paths")
    version = f"{VERSION}:{stable(json_path, field_paths)[:12]}" if json_path or field_paths else VERSION
    records, related = parse(raw, snapshot["format"], snapshot["url"], json_path)
    category = infer_category(payload.get("query", ""), snapshot["url"])
    prepared = []
    for locator, original in records:
        rid = stable(snapshot["id"], version, locator)
        row, issue = map_record(original, snapshot["url"], category=category, field_paths=field_paths)
        serialized = pack(original)
        if len(serialized.encode()) > 40_000:
            issue, row = "record_too_large_see_original_asset", None
            serialized = pack({"locator": locator, "asset": snapshot["id"]})
        prepared.append([rid, locator, serialized, row, issue])
    relevant = page_relevant(snapshot["format"], prepared, config)
    if not relevant:
        for item in prepared:
            if item[3] is not None:
                item[3], item[4] = None, "low_host_diversity_page"
    offset = current["cursor"] - 1
    while offset < len(prepared):
        end = min(len(prepared), offset + 10)
        writes = []
        for rid, locator, serialized, row, issue in prepared[offset:end]:
            writes.append(["record", rid, snapshot["id"], version, locator, serialized, issue])
            if row:
                identifier, host, candidate_category, website, submission, source_page, target, claims = row
                writes.extend([
                    ["domain", host, website],
                    ["resource", identifier, host, candidate_category, website, submission, source_page, target],
                    ["relation", identifier, rid, pack(claims)],
                ])
        applied = batch(worker, run, current, writes=writes, advance=end - offset, state="pending")
        if stats is not None:
            stats["created"] += applied.get("created", 0)
            stats["linked"] += applied.get("linked", 0)
        current = {**current, "cursor": end + 1}
        offset = end
    children = []
    if payload["depth"] < config["asset_depth"]:
        for derived in related[:config["linked_assets"]]:
            url, hint = sheet_export(derived)
            children.append(job("asset", {"source": payload["source"], "url": url, "identity": derived,
                                          "hint": hint, "depth": payload["depth"] + 1,
                                          "query": payload.get("query", "")}, payload["source"], url))
    if not records and not children:
        error = "no_records_extracted"
    elif not relevant and not children:
        error = "low_host_diversity_page"
    else:
        error = None
    batch(worker, run, current, jobs=children, error=error)


def work(worker, providers, run):
    report = worker.request("GET", f"/runs/{run}")
    config = report["config"]
    # 增量发现：这次跑下来真正新增了多少。重跑同一个查询时 `created` 会是 0，
    # 因为资源的身份（`stable(hostname, submission or site, source_page, target)`）
    # 没变，`INSERT OR IGNORE` 直接忽略。新资源的 `entry_status` 默认就是 `pending`，
    # 所以"只有没见过的才进分析队列"不需要额外判断——已经分析过的资源保留原结论。
    stats = {"created": 0, "linked": 0}
    set_request_delay(config.get("request_delay", 1.0))
    while current := worker.request("GET", f"/runs/{run}/jobs")["job"]:
        try:
            match current["kind"]:
                case "search" | "import":
                    search(worker, providers, run, current, config)
                case "repo":
                    repository(worker, providers, run, current, config)
                case "asset":
                    try:
                        asset(worker, run, current, config, stats)
                    except CollectionError:
                        current = worker.request("GET", f"/runs/{run}/jobs/{current['id']}")
                        raise
        except CollectionError as error:
            retry = error.retry and current["attempts"] < 3
            wait = max(error.delay, 2 ** current["attempts"] * 10)
            batch(worker, run, current, state="retry" if retry else "failed", error=error.code,
                  retry_at=int(time.time()) + wait if retry else 0)
    report = worker.request("GET", f"/runs/{run}")
    report["ingest"] = dict(stats)
    return report


def configuration(path):
    with path.open("rb") as stream:
        settings = tomllib.load(stream)
    defaults = {"pages": (1, 10), "results_per_page": (10, 10), "files_per_repo": (12, 24),
                "asset_depth": (1, 3), "linked_assets": (4, 12), "min_page_hosts": (8, 200)}
    # 值有 int / float / str / bool / dict 五种，不标出来 mypy 会按第一次赋值定成 int。
    options: dict[str, object] = {}
    # 三个循环各用各的变量名：复用同一个 `value` 时，第一个循环把它定成 int，
    # 后两个往里塞 float / str 就成了类型冲突——那不是配置写错了，是名字借用了。
    for key, (fallback, maximum) in defaults.items():
        count = settings.get(key, fallback)
        if type(count) is not int or not 1 <= count <= maximum:
            raise ValueError(f"配置 {key} 应在 1 到 {maximum} 之间")
        options[key] = count
    for key, default_ratio, ceiling in (("min_page_host_ratio", 0.25, 1.0), ("request_delay", 1.0, 60.0)):
        ratio = settings.get(key, default_ratio)
        if isinstance(ratio, bool) or not isinstance(ratio, (int, float)) or not 0 <= ratio <= ceiling:
            raise ValueError(f"配置 {key} 应在 0 到 {ceiling} 之间")
        options[key] = float(ratio)
    for key, default_label in (("country", "us"), ("language", "en")):
        label = settings.get(key, default_label)
        if not isinstance(label, str) or not label:
            raise ValueError(f"配置 {key} 无效")
        options[key] = label
    json_path = settings.get("json_record_path")
    field_paths = settings.get("field_paths", {})
    api = settings.get("github_api", False)
    if not isinstance(api, bool):
        raise ValueError("配置 github_api 须为布尔值")
    options["github_api"] = api
    if json_path is not None and (not isinstance(json_path, str) or not json_path.strip()):
        raise ValueError("json_record_path 须为非空字符串")
    if not isinstance(field_paths, dict) or any(
        key not in ALIASES or not isinstance(value, str) or not value.strip()
        for key, value in field_paths.items()
    ):
        raise ValueError("field_paths 须将标准字段映射到非空点号路径")
    if json_path:
        options["json_record_path"] = json_path
    if field_paths:
        options["field_paths"] = field_paths
    return settings, options


def start(worker, source, config, jobs):
    run = str(uuid.uuid4())
    worker.request("POST", "/runs", json={"id": run, "source": source, "config": config, "jobs": jobs})
    print(f"运行 ID {run}", file=sys.stderr, flush=True)
    return run


def imported(path, channel="google"):
    if path.suffix.lower() == ".csv":
        with path.open(encoding="utf-8-sig", newline="") as stream:
            rows: object = list(csv.DictReader(stream))
    else:
        document = json.loads(path.read_text(encoding="utf-8-sig"))
        # 导出文件可能是裸数组，也可能是带 `organic_results` 的整个响应。
        rows = document.get("organic_results") if isinstance(document, dict) else document
    if not isinstance(rows, list) or not rows or len(rows) > 800:
        raise ValueError("搜索导入需要 1–800 条 CSV 或 JSON 结果")
    grouped: dict[str, list[dict]] = {}
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            row = {}
        query = str(row.get("query") or "imported search")
        position = str(row.get("position", ""))
        grouped.setdefault(query, []).append({
            "link": row.get("link") or row.get("url"), "source_url": row.get("source_url"), "title": row.get("title"), "snippet": row.get("snippet"),
            "position": int(position) if position.isdecimal() else index,
        })
    jobs = []
    for query, entries in grouped.items():
        for offset in range(0, len(entries), 10):
            jobs.append(job("import", {"channel": channel, "query": query, "results": entries[offset:offset + 10]},
                            query, offset))
    if len(jobs) > 80:
        raise ValueError("导入分组超过 80 批，请拆分文件")
    return jobs


def rows(worker, filters):
    after = None
    while True:
        result = worker.request("GET", "/resources", params={**filters, **({"after": after} if after else {})})
        yield from result["items"]
        after = result["after"]
        if not after:
            break


def entry_rows(worker, filters):
    """分页取入口行。`/entries` 每页 50 条、按 id 排序，游标是上一页最后一条的 id。"""
    after = None
    while True:
        params = {**filters, **({"after": after} if after else {})}
        result = worker.request("GET", "/entries", params=params)
        yield from result["items"]
        after = result["after"]
        if not after:
            break


def safe_cell(value):
    if not isinstance(value, str):
        return value
    if value.lstrip().startswith(("=", "+", "-", "@")) or value.startswith(("\t", "\r", "\n")):
        return "'" + value
    return value


def compact_sources(source_text, limit=32_767, keep=5):
    """Keep an XLSX cell inside Excel's limit without emitting broken JSON.

    A popular site can be listed by a hundred source files; the full evidence chain only fits in
    CSV, so the sheet keeps the count plus the first few entries.
    """
    if len(source_text) <= limit:
        return source_text
    try:
        entries = json.loads(source_text)
    except ValueError:
        return source_text[: limit - 60] + " …(truncated, export CSV)"
    if not isinstance(entries, list):
        return source_text[: limit - 60] + " …(truncated, export CSV)"
    kept, budget = [], limit - 400
    for entry in entries[:keep]:
        packed = pack(entry)
        if len(packed) > budget:
            break
        kept.append(entry)
        budget -= len(packed)
    return pack(
        {
            "total": len(entries),
            "shown": len(kept),
            "entries": kept,
            "note": "truncated for Excel; export CSV for the full evidence chain",
        }
    )


def export(worker, filters, output, kind):
    columns = ("id", "hostname", "category", "website_url", "submission_url", "source_page_url", "target_url", "status", "sources")
    records = (
        [safe_cell(pack(row[column]) if column == "sources" else row[column]) for column in columns]
        for row in rows(worker, filters)
    )
    if kind == "csv":
        with output.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(columns)
            writer.writerows(records)
    else:
        workbook = Workbook(write_only=True)
        sheet = workbook.create_sheet("resources")
        sheet.append(columns)
        for record in records:
            record[-1] = compact_sources(record[-1])
            sheet.append(record)
        workbook.save(output)


# 清单类别 → 能力。外部清单只给了"这是哪一类站"，没给"这是哪种入口"，
# 验证候选地址时要给入口行填一个能力（能力也是入口 id 的一部分）。
CAPABILITY_BY_CATEGORY = {
    "directory": "directory",
    "guest_post": "article",
    "product_launch": "product",
    "profile": "profile",
    "forum": "forum",
    "comment": "comment",
}

# 类别是 unknown 时退回看路径。顺序即优先级。
PATH_CAPABILITY = (
    ("article", ("write-for-us", "write_for_us", "guest-post", "guestpost", "contribute")),
    ("product", ("product", "launch", "showcase", "startup")),
    ("profile", ("profile", "signup", "register", "join")),
    ("directory", ("submit", "addurl", "add-url", "add", "listing", "directory")),
)


def candidate_capability(row):
    """给外部清单的候选入口猜一个能力，返回 (能力, 依据)。

    猜错的影响有限——能力只用来显示和拼入口 id，不参与分层判定；但依据要写进证据，
    否则以后没人知道这个 `article` 是从哪儿来的。
    """
    mapped = CAPABILITY_BY_CATEGORY.get(row.get("category") or "")
    if mapped:
        return mapped, "清单类别"
    path = (urlsplit(row.get("submission_url") or "").path or "").lower()
    for name, needles in PATH_CAPABILITY:
        if any(needle in path for needle in needles):
            return name, "路径关键词"
    return "directory", "默认（看不出类型，按目录站算）"


def analyze_entries(worker, limit, category=None, retry_blocked=False, retry_not_found=False,
                    dry_run=False, delay=1.0, timeout=8, workers=4, deep=False, sitemap=False,
                    retry_found=False, only_ids=None, from_submission=False,
                    allow_downgrade=False):
    """抓首页判定提交入口，结果批量写回。

    只有 `no_entry`（站点性质决定没有入口）才会把资源置为 dropped。抓取失败记 `blocked`、
    首页没找到记 `not_found`，两者都保留待重试/深挖——把这两种当放弃会误杀站点。

    `deep=True` 时，首页判 `not_found` 的资源会再从页脚/导航里挑几个子页重找一遍。
    全量实测首页只能覆盖 3.7%，入口大多挂在 /contact、/write-for-us 这类子页上。

    并发只提高不同站点之间的吞吐；同一站点的请求间隔仍由 `set_request_delay` 保证。

    `only_ids` 按 id 精确选取（`--input` 从 CSV 取）。`--retry-not-found` 会把全库
    8153 条 `not_found` 一起排进队列，只想补跑新导入的一批时，靠 `--limit` 取前 N 条
    是在赌排序，不是选择——2026-12-01 导入 1253 个站那次就需要只跑这一批。

    `allow_downgrade=True` 解除 `--retry-found` 的保护：重抓后判成 `not_found` / `blocked`
    的也写回，把原来的 `found` 覆盖掉。保护本身是对的（临时抽风不该改结论），但规则收紧
    之后必须能真的把旧结论撤掉——2026-12-01 修 profile 的误命中时，25 个站因为这条保护
    一直留着旧入口行。**只允许配 `--input` 用**，避免手滑对全库降级。

    `from_submission=True` 换一条完全不同的路：不抓首页找入口，而是拿资源上已经有的
    `submission_url`（外部清单人工填的）直接当候选，只验证它是不是真的入口页。
    这类地址没验证过就不能进清单，但也不能因为"没验证过"就丢掉——验证一次只要一个请求。
    """
    # 降级是破坏性的：必须点名一批 id，不能对全库一把梭。
    if allow_downgrade and only_ids is None:
        raise ValueError("--allow-downgrade 必须配 --input 指定资源 id")
    # 同一个站可能有多条资源（marketingtoolslist.com 有 44 条），必须限速。
    set_request_delay(delay)
    filters = {"category": category} if category else {}
    wanted = set(only_ids) if only_ids is not None else None

    def keep(row):
        return wanted is None or row["id"] in wanted

    statuses = ["pending"]
    if retry_blocked:
        statuses.append("blocked")
    # 已有的 not_found 也要能重跑，否则新加的深挖逻辑对存量数据无效。
    if retry_not_found:
        statuses.append("not_found")
    # 回填多入口：已 found 的资源重抓一次，把同一站上的其它入口补齐。
    # 这类重跑不允许改结论，见下面写回处的过滤。
    if retry_found:
        statuses.append("found")
    queue = []
    if from_submission:
        # 不看 entry_status：候选地址恰恰出现在 blocked / disallowed / not_found 这些
        # "抓不到入口"的资源上，按状态挑会正好漏掉要验的那批。
        for row in rows(worker, {**filters, "has_submission": "true"}):
            if not keep(row):
                continue
            queue.append(row)
            if len(queue) >= limit:
                break
    else:
        for status in statuses:
            if status == "pending":
                for row in rows(worker, {**filters, "entry_status": status}):
                    if not keep(row):
                        continue
                    queue.append(row)
                    if len(queue) >= limit:
                        break
                continue
            # 重试必须轮转。接口按 id 排序返回，直接取前 N 条会让每轮重试同一批站点
            # （实测 retry 2、retry 3 命中数与 retry 1 几乎完全相同，found 为 1 和 0）。
            # 按上次检查时间升序，刚重试过的自然排到后面。
            retry_rows = [row for row in rows(worker, {**filters, "entry_status": status})
                          if keep(row)]
            retry_rows.sort(key=lambda row: row.get("entry_checked_at") or "")
            queue.extend(retry_rows[: max(0, limit - len(queue))])

    def dig(html, base_url, category):
        """首页没有入口时，下探页脚/导航里挑出的子页。"""
        for target in entry_rules.crawl_targets(html, base_url):
            # 解码也要包进来：`decode_text` 会抛 `unsupported_text_encoding`，
            # 放在 try 外面会让整个并发池崩掉（实测跑到第 60 条时中断）。
            try:
                sub = fetch(target, robots=True, timeout=timeout)
                sub_html = decode_text(sub.body)
            except (CollectionError, OSError, UnicodeError):
                continue
            verdict = entry_rules.analyze(sub_html, sub.url or target, category)
            if verdict["entry_status"] != "found":
                continue
            entry = verdict["submission_url"]
            try:
                candidate = fetch(entry, robots=True, timeout=timeout)
                candidate_html = decode_text(candidate.body)
            except (CollectionError, OSError, UnicodeError):
                continue
            ok, why = entry_rules.confirm_entry(candidate_html, entry)
            if not ok:
                continue
            verdict["entry_reason"] = f"深挖 {target} 发现入口；入口页{why}"
            # 证据里的来源页要改成真正找到入口的那一页，否则回溯时会指错页面。
            for item in verdict.get("entries", []):
                item["evidence"]["method"] = "deep"
                item["evidence"]["source_page"] = target
            return _attach_page(verdict, candidate, entry)
        return None

    def dig_sitemap(base_url, category):
        """在 sitemap 里找投稿页。

        只认路径首段：`/write-for-us/` 是投稿页，`/buzz/the-advertising-paradox/` 是文章。
        sitemap 的好处是不依赖导航结构——导航里没链接的页面也可能列在里面。
        """
        root = urlsplit(base_url)
        origin = f"{root.scheme}://{root.netloc}"
        for name in ("/sitemap.xml", "/sitemap_index.xml"):
            try:
                page = fetch(urljoin(origin, name), robots=True, timeout=timeout)
                xml = page.body.decode("utf-8", "replace")
            except (CollectionError, OSError, UnicodeError):
                continue
            docs = [xml]
            if entry_rules.sitemap_is_index(xml):
                docs = []
                for child in entry_rules.sitemap_children(xml):
                    try:
                        sub = fetch(child, robots=True, timeout=timeout)
                        docs.append(sub.body.decode("utf-8", "replace"))
                    except (CollectionError, OSError, UnicodeError):
                        continue
            for doc in docs:
                for target in entry_rules.sitemap_candidates(doc, origin):
                    try:
                        candidate = fetch(target, robots=True, timeout=timeout)
                        candidate_html = decode_text(candidate.body)
                    except (CollectionError, OSError, UnicodeError):
                        continue
                    ok, why = entry_rules.confirm_entry(candidate_html, target)
                    if not ok:
                        continue
                    verdict = entry_rules.analyze(candidate_html, target, category)
                    capability = entry_rules.capability_for_path(urlsplit(target).path or "/")
                    built = {
                        "site_kind": verdict.get("site_kind") or "unknown",
                        "opportunity": capability,
                        "capabilities": verdict.get("capabilities")
                        or json.dumps([capability], ensure_ascii=False),
                        "entry_status": "found",
                        "entry_reason": f"sitemap 命中 {target}；入口页{why}",
                        "submission_url": target,
                        "entries": [
                            {
                                "capability": capability,
                                "url": target,
                                "score": 0,
                                "evidence": {
                                    "anchor_text": "",
                                    "matched_path": urlsplit(target).path or "/",
                                    "source_page": f"{origin}/sitemap.xml",
                                    "method": "sitemap",
                                },
                            }
                        ],
                        "status": "active",
                    }
                    return _attach_page(built, candidate, target)
            return None
        return None

    def reject(verdict, why):
        """候选没通过验证：降级 not_found，并且**不能带着入口行**。

        `entry_rules.unconfirmed` 只把 URL 置空、保留了 `entries`，而 Worker 写库时
        不看 `entry_status`，照样会为 `entries` 里每一条建入口行。结果就是验证失败的
        地址照样进了库——2026-12-01 第一次跑时 97 条被拒的地址全成了入口行。
        这里显式清空：没验证过的地址不能变成入口。
        """
        return {**entry_rules.unconfirmed(verdict, why), "entries": []}

    def probe_candidate(row):
        """只验证资源上已有的候选地址，不去首页找入口。

        失败分两种，含义完全不同：
          - 地址本身没了（404/410）→ `unconfirmed`：站点可能还在，是这个地址过时了
          - 抓不到（robots/403/超时）→ `blocked`：我们没看到，不能下结论
        把两者混成 `not_found`，以后就分不清"清单错了"和"我们没看到"。
        """
        url = row["submission_url"]
        capability, basis = candidate_capability(row)
        verdict = {
            "site_kind": None,
            "opportunity": capability,
            "capabilities": json.dumps([capability], ensure_ascii=False),
            "entry_status": "found",
            "entry_reason": "",
            "submission_url": url,
            "entries": [
                {
                    "capability": capability,
                    "url": url,
                    "score": 0,
                    # method 要写在顶层：Worker 写库时读的是 `entry.method`，
                    # 只放在 evidence 里会落成默认值 `homepage`，看起来像首页发现的。
                    "method": "candidate",
                    "evidence": {
                        "anchor_text": "",
                        "matched_path": urlsplit(url).path or "/",
                        "source_page": url,
                        "method": "candidate",
                        "capability_basis": basis,
                    },
                }
            ],
            "status": "active",
        }
        try:
            page = fetch(url, robots=True, timeout=timeout)
        except CollectionError as error:
            reason = str(error)
            if reason.startswith(("download_http_404", "download_http_410")):
                return row, reject(verdict, "候选地址已失效")
            return row, entry_rules.blocked(reason)
        except (OSError, UnicodeError) as error:
            return row, entry_rules.blocked(type(error).__name__)
        ok, why = entry_rules.confirm_entry(decode_text(page.body), url)
        if not ok:
            return row, reject(verdict, why)
        verdict["entry_reason"] = f"外部清单给的候选入口，入口页{why}（能力按{basis}推断）"
        return row, _attach_page(verdict, page, url)

    def probe(row):
        if from_submission:
            return probe_candidate(row)
        url = row["website_url"]
        try:
            page = fetch(url, robots=True, timeout=timeout)
            html = decode_text(page.body)
            base = page.url or url
            verdict = entry_rules.analyze(html, base, row["category"])
        except CollectionError as error:
            return row, entry_rules.blocked(str(error))
        except (OSError, UnicodeError) as error:
            return row, entry_rules.blocked(type(error).__name__)

        # 首页只给出候选。候选必须由入口页自己证明——否则文章页、论坛帖子、
        # 搜索结果页都会被当成入口。
        if verdict["entry_status"] != "found":
            if verdict["entry_status"] == "not_found":
                if deep:
                    deeper = dig(html, base, row["category"])
                    if deeper:
                        return row, deeper
                if sitemap:
                    deeper = dig_sitemap(base, row["category"])
                    if deeper:
                        return row, deeper
            return row, verdict
        entry = verdict["submission_url"]
        try:
            candidate = fetch(entry, robots=True, timeout=timeout)
        except CollectionError as error:
            if str(error).startswith(("download_http_404", "download_http_410")):
                return row, entry_rules.unconfirmed(verdict, "候选入口已失效")
            return row, entry_rules.blocked(f"entry_{error}")
        except (OSError, UnicodeError) as error:
            return row, entry_rules.blocked(f"entry_{type(error).__name__}")
        ok, why = entry_rules.confirm_entry(decode_text(candidate.body), entry)
        if not ok:
            return row, entry_rules.unconfirmed(verdict, why)
        verdict["entry_reason"] += f"；入口页{why}"
        return row, _attach_page(verdict, candidate, entry)

    summary = {"queued": len(queue), "checked": 0, "found": 0, "no_entry": 0, "not_found": 0,
               "blocked": 0, "dead": 0, "disallowed": 0}
    batch = []
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for row, verdict in pool.map(probe, queue):
            # 回填模式下这次只关心入口本身。站点临时抽风/改版会让重抓判成
            # not_found 或 blocked，那不是新结论，不该把原来的 found 覆盖掉。
            if retry_found and not allow_downgrade and verdict["entry_status"] != "found":
                summary["checked"] += 1
                summary["kept"] = summary.get("kept", 0) + 1
                continue
            verdict["id"] = row["id"]
            summary["checked"] += 1
            summary[verdict["entry_status"]] = summary.get(verdict["entry_status"], 0) + 1
            batch.append(verdict)
            print(
                f"[{summary['checked']}/{len(queue)}] {row['hostname']:<38} "
                f"{verdict['entry_status']:<10} {verdict.get('capabilities') or '-'}",
                file=sys.stderr,
            )
            if len(batch) >= 20:
                if not dry_run:
                    worker.request("POST", "/resources/analysis", json={"items": batch})
                batch = []
    if batch and not dry_run:
        worker.request("POST", "/resources/analysis", json={"items": batch})
    summary["written"] = 0 if dry_run else summary["checked"]
    return summary


def read_ids(path):
    """从 CSV 里读 `id` 列，返回集合。用于按固定清单复检（评估集）。"""
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if "id" not in (reader.fieldnames or []):
            raise ValueError(f"{path} 缺少 id 列（可选列：{reader.fieldnames}）")
        return {row["id"] for row in reader if row.get("id")}


def check_sites(worker, limit=100, workers=8, timeout=10, verdict=None, dry_run=False,
                force=False, delay=1.0, entry_status=None, domain=None, reason=None,
                only_ids=None):
    """检测站点是否还活着，写回五类结论。

    `force=False` 时只检测到期或从没检测过的站，间隔按结论分级：死站/停放 90 天、
    访问受限 14 天、临时失败 3 天、正常 30 天。临时失败给最短间隔，因为它最可能是
    临时波动，早一天回看就能把它挪回 alive。

    `transient` 不能当死站处理——5xx 和超时多半是维护或网络抖动，判死会误杀。

    `domain` / `reason` 用于定向复判：判定规则改了之后，要把受影响的站重判一遍。
    `--verdict parked` 这种批量筛选会把无关的站也带上，`--domain` 又只能一条条来；
    2026-11-30 修"解析失败判死"那次，就是靠 `--reason non_public_address` 把 507 条
    被误判的站捞回来重判的。

    `only_ids` 按 id 精确复检（`--input` 从评估集 CSV 取）。评估集要的是"同一批站在
    当前规则下的结论"：库里那几行是采样那一刻用旧规则写的，只刷库不改判定等于没测。
    """
    set_request_delay(delay)
    # 用 UTC 日期：`site_checked_at` 是 UTC 写的，用本地日期比会在 UTC 之后的时区
    # 差一天，同一天的重复检测被当成新证据。见 `health.utc_today`。
    today = health.utc_today()
    pending = []
    for row in rows(worker, {}):
        if only_ids is not None and row["id"] not in only_ids:
            continue
        if domain and row.get("hostname") != domain:
            continue
        if reason and row.get("site_reason") != reason:
            continue
        if entry_status and row.get("entry_status") != entry_status:
            continue
        current = row.get("site_verdict")
        if verdict and current != verdict:
            continue
        if not force and current:
            checked = (row.get("site_checked_at") or "")[:10]
            if health.next_check_at(current, checked) > today:
                continue
        pending.append(row)
    # 从没检测过的排前面，然后是到期最久的——否则每轮都会重复测同一批。
    pending.sort(key=lambda row: (row.get("site_checked_at") or "", row["id"]))
    queue = pending[:limit]

    # 同一个 hostname 在一次运行里只判一次，结论扇出给它的全部资源。
    #
    # 原来按资源逐条判，库里因此出现 57 个 hostname 带着互相矛盾的结论——
    # `chiark.greenend.org.uk` 既是 `alive` 又是 `dead`，`comp.nus.edu.sg` 28 条
    # 在 `alive` / `blocked` 之间分裂。同一次运行里同一个站得出两个答案，说明
    # 我们问的不是"这个站怎么样"，而是"这一次请求顺不顺"。
    # 顺带省掉 2355 次重复抓取（13915 条资源只对应 11560 个域名）。
    #
    # 代表 URL 选根路径：`check_site` 遇到深路径 404 本来就会回探根路径，
    # 直接从根开始少一次请求；没有根路径的取路径最短的那条。
    #
    # 反过来也要补：**根路径 404 不等于站点死了**。整站挂在子路径下的站点（GitHub
    # Pages 的 `<user>.github.io/<repo>/`、`hsdm.harvard.edu/oralhealth/` 这类）根
    # 路径本来就没有东西。25 个深路径域名实测有 3 个根路径与深路径结论不同，其中
    # `dmitrybaranovskiy.github.io` 就是"深路径 200、根路径 404"——只探根会把它判成
    # `dead`，而 `dead` 的复检间隔是 90 天。所以根路径判死时，用该站自己的深路径再问
    # 一次，只有也死了才认。
    groups: dict[str, list] = {}
    for row in queue:
        # 没有 hostname 的（数据异常）各自成组，别被空 key 撮成一堆当成同一个站。
        key = row.get("hostname") or f"id:{row.get('id')}"
        groups.setdefault(key, []).append(row)

    def path_of(row):
        return urlsplit(row.get("website_url") or "").path or "/"

    def pick(rows_for_host):
        return min(rows_for_host, key=lambda row: (path_of(row) != "/", len(path_of(row))))

    def probe(group):
        chosen = pick(group)
        target = chosen.get("website_url") or ""
        if not target:
            return group, health.SiteCheck("dead", "no_url")
        # 检测是批量的，任何一条出意外都不能打断整批——并发池里抛异常会把
        # 前面已经跑完的结果一起丢掉（入口分析阶段踩过这个坑）。
        try:
            result = health.check_site(target, timeout=timeout)
        except Exception as error:  # noqa: BLE001 - 单站异常降级成临时失败
            return group, health.SiteCheck("transient", type(error).__name__)
        if result.reason in ("http_404", "http_410") and path_of(chosen) == "/":
            deeper = [row.get("website_url") for row in group
                      if row.get("website_url") and path_of(row) != "/"]
            if deeper:
                retry = min(deeper, key=lambda url: len(urlsplit(url).path))
                try:
                    second = health.check_site(retry, timeout=timeout)
                except Exception:  # noqa: BLE001 - 回探失败就用根路径的结论
                    return group, result
                if second.verdict != "dead":
                    # 结论照给，但要留痕：这批站的结论来自深路径而不是根路径。
                    second.evidence = {**dict(second.evidence or {}), "root_fallback": True,
                                       "root_status": result.http_status,
                                       "root_reason": result.reason, "probed_url": retry}
                    return group, second
        return group, result

    summary = {"queued": len(queue), "alive": 0, "parked": 0, "blocked": 0, "transient": 0,
               "dead": 0, "escalated": 0, "url_gone": 0, "not_counted": 0, "env_skipped": 0,
               "tls_unverified": 0, "deduped": len(queue) - len(groups), "dns_unchecked": 0,
               "root_fallback": 0}
    checked_at = datetime.now(UTC).isoformat(timespec="seconds")
    batch = []
    environment_broken = 0
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        pairs = ((row, result) for group, result in pool.map(probe, groups.values())
                 for row in group)
        for index, (row, result) in enumerate(pairs, start=1):
            # 连续失败计数在这里累加，判定规则在 health.escalate() 里。
            # Worker 只负责存，阈值想改不用动 TS。
            # 同一天内重复检测不算新证据：两次相隔五分钟的抓取不是两次失败。
            counted = (row.get("site_checked_at") or "")[:10] != today
            effective, failures = health.escalate(
                result.verdict, row.get("site_failures"), counted=counted, reason=result.reason)
            summary[effective] = summary.get(effective, 0) + 1
            # `transient` 里仍有不算失败证据的：出口代理挂了、策略拦了、URL 不合法。
            # 单独计数——不然"为什么这个站连续失败三次还没被判死"看不出来。
            if result.verdict == "transient" and not health.counts_as_failure(result.reason):
                summary["not_counted"] = summary.get("not_counted", 0) + 1
            # 深路径 404 回探根路径后判活的，单独计数——否则"救回多少"看不出来。
            if result.reason.startswith("url_"):
                summary["url_gone"] += 1
            escalated = effective != result.verdict
            if escalated:
                summary["escalated"] += 1
            evidence = dict(result.evidence or {})
            evidence["consecutive_failures"] = failures
            if escalated:
                evidence["escalated_from"] = result.verdict
            # 证书没过校验、降级抓到的内容：结论照给，但要能数出来有多少条。
            if evidence.get("tls_unverified"):
                summary["tls_unverified"] += 1
            # 根路径 404、改用该站深路径才判活的：数量说明"整站挂在子路径下"有多常见。
            if evidence.get("root_fallback"):
                summary["root_fallback"] += 1
            # 走了代理虚拟地址、却没能用 DoH 确认域名存在性的：这类站**查不出 NXDOMAIN**，
            # 死域名只能退化成 `transient`。DoH 端点被限流时这个数会突然变大——
            # 看到它就该知道"dead 变少了"不是站点变好了，是我们少了一份事实。
            if (result.address and downloads.is_virtual_address(result.address)
                    and result.verdict == "transient"
                    and downloads.dns_status(row.get("hostname") or "") is None):
                summary["dns_unchecked"] += 1
            batch.append({
                "id": row["id"],
                "verdict": effective,
                "reason": f"{result.reason}（连续 {failures} 次失败）" if escalated else result.reason,
                "dns_ok": result.dns_ok,
                "address": result.address,
                "http_status": result.http_status,
                "final_url": result.final_url,
                "elapsed_ms": result.elapsed_ms,
                "content_kind": result.content_kind,
                "evidence": evidence,
                "checked_at": checked_at,
                "site_failures": failures,
            })
            if health.is_environment_failure(result.reason):
                environment_broken += 1
            print(
                f"[{index}/{len(queue)}] {(row.get('hostname') or ''):<38} {effective:<10} {result.reason}"
                + (f" → dead（连续 {failures} 次）" if escalated else ""),
                file=sys.stderr,
            )
            if len(batch) >= 20:
                if not dry_run:
                    if environment_broken >= ENV_FAILURE_RATIO * len(batch):
                        # 一批里过半是"我们自己这一侧"的失败——本机网络/解析器出毛病了。
                        # 整批不写回，保留旧结论等下一轮。2026-11-30 那次没有这道防线，
                        # 507 个活站被写成 dead，还得手工捞回来。
                        summary["env_skipped"] += len(batch)
                    else:
                        worker.request("POST", "/sites/checks", json={"items": batch})
                batch = []
                environment_broken = 0
    if batch and not dry_run:
        if environment_broken >= ENV_FAILURE_RATIO * len(batch):
            summary["env_skipped"] += len(batch)
        else:
            worker.request("POST", "/sites/checks", json={"items": batch})
    summary["written"] = 0 if dry_run else len(queue) - summary["env_skipped"]
    # DoH 熔断后这一轮不再查域名存在性，`dead` 会系统性偏少。把状态放在汇总里，
    # 而不是只靠 `dns_unchecked` 推断——那个数只在"虚拟地址 + transient"时才涨。
    doh = downloads.doh_stats()
    summary["doh_gave_up"] = doh["gave_up"]
    summary["doh_endpoint"] = doh["active"]
    return summary


def merge_sites(worker, dry_run=False, undo=False):
    """把同一 hostname 下的详情页资源归并到一个代表行（`merged_into`）。

    13915 条资源只对应 11560 个域名：`addons.mozilla.org` 的 26 个插件页、`reddit.com`
    的 71 个帖子页各自成了独立资源，对外链机会来说它们都是一个站。归并之后默认查询
    只看代表行，检测和分析也就不会再对同一个站重复跑。

    **不删数据**：被归并的行留在库里，只是 `merged_into` 指向代表行；`--undo` 清空即可撤销。
    """
    rows_ = list(rows(worker, {"include_merged": "true"}))
    changes = merge.unmerge(rows_) if undo else merge.plan_merge(rows_)
    summary = merge.summarize(rows_, changes)
    if not dry_run:
        for offset in range(0, len(changes), 500):
            worker.request("POST", "/resources/merge",
                           json={"items": changes[offset:offset + 500]})
    summary["written"] = 0 if dry_run else len(changes)
    return summary


def check_conditions(worker, limit=100, workers=8, timeout=10, dry_run=False, delay=1.0,
                     capability=None, retry_cost=None, due_days=None, only_ids=None):
    """读入口页，判定要不要钱、要不要注册、要不要互链。

    跳过已判定为死站/停放的入口——站点都没了，判断提交条件没有意义。
    `unknown` 是正常结果：只有明确短语才下结论，猜错会让人白跑一次提交。
    `retry_cost` 重跑指定结论的入口（unknown/free/paid），用于规则改动后重判存量。
    `due_days` 重判"上次判定早于 N 天前"的入口——条件会变（免费转收费、
    免费档暂停），但没变过的重判是白花请求，所以按到期挑而不是全量。
    `only_ids` 按 id 精确选取（`--input`）：只想重判清单里的某一层时，按结论挑
    （`--retry-cost unknown`）会把库里其它层的入口一起带上。
    """
    if retry_cost and due_days is not None:
        raise ValueError("--retry-cost 和 --due-days 只能选一个：前者按结论挑，后者按时间挑")
    # 用 is not None 而不是真值判断：--due-days 0 是"今天到期的全算"，
    # 按真值判会被当成没传，静默退化成"挑未判定的入口"。
    if due_days is not None and due_days < 0:
        raise ValueError("--due-days 不能是负数")
    set_request_delay(delay)
    # 同样用 UTC 日期：`conditioned_at` 也是 UTC 写的（`datetime('now')`）。
    cutoff = ""
    if due_days is not None:
        cutoff = (date.fromisoformat(health.utc_today()) - timedelta(days=due_days)).isoformat()
    wanted = set(only_ids) if only_ids is not None else None
    queue: list[dict] = []
    after = None
    while len(queue) < limit:
        if retry_cost == "all":
            params = {}
        elif retry_cost:
            params = {"cost": retry_cost}
        elif cutoff:
            params = {"conditioned_before": cutoff}
        else:
            params = {"conditioned": "false"}
        if capability:
            params["capability"] = capability
        if after:
            params["after"] = after
        result = worker.request("GET", "/entries", params=params)
        for item in result["items"]:
            if item.get("site_verdict") in ("dead", "parked"):
                continue
            if wanted is not None and item.get("id") not in wanted:
                continue
            queue.append(item)
            if len(queue) >= limit:
                break
        after = result["after"]
        if not after:
            break

    def probe(item):
        target = item.get("entry_url") or ""
        if not target:
            return item, None, None
        try:
            page = fetch(target, robots=True, timeout=timeout)
            html = decode_text(page.body)
        except (CollectionError, OSError, UnicodeError, ValueError):
            return item, None, None
        # 顺手取一次内容指纹：条件复检本来就要抓这一页，多算一次 SHA-256 不额外发请求。
        # 这是 `page_hash` 的日常来源——入口发现只跑过一轮，靠它才补得满库。
        try:
            fingerprint = entry_rules.page_fingerprint(html)
        except (UnicodeError, ValueError):
            fingerprint = None
        try:
            return item, conditions.read_conditions(html, target), fingerprint
        except Exception:  # noqa: BLE001 - 单页解析异常不该中断整批
            # 解析失败时把指纹一起丢掉，不要"只写指纹"：写回会顺带把
            # `conditioned_at` 刷成现在，等于替一条没读成功的入口记了一次复检，
            # 到期复检就再也挑不到它了。
            return item, None, fingerprint

    summary = {"queued": len(queue), "free": 0, "paid": 0, "unknown": 0, "skipped": 0,
               "hashed": 0}
    batch = []
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for index, (item, result, fingerprint) in enumerate(pool.map(probe, queue), start=1):
            if result is None:
                summary["skipped"] += 1
                print(f"[{index}/{len(queue)}] {(item.get('hostname') or ''):<34} skip", file=sys.stderr)
                continue
            summary[result.cost] = summary.get(result.cost, 0) + 1
            if fingerprint:
                summary["hashed"] += 1
            batch.append({
                "id": item["id"],
                "cost": result.cost,
                "price_hint": result.price_hint,
                "registration": result.registration,
                "reciprocal": result.reciprocal,
                "fields": result.fields,
                "evidence": result.evidence,
                "page_hash": fingerprint[0] if fingerprint else None,
                "page_hash_len": fingerprint[1] if fingerprint else None,
            })
            print(
                f"[{index}/{len(queue)}] {(item.get('hostname') or ''):<34} "
                f"cost={result.cost:<8} reg={result.registration:<9} recip={result.reciprocal}",
                file=sys.stderr,
            )
            if len(batch) >= 20:
                if not dry_run:
                    worker.request("POST", "/entries/conditions", json={"items": batch})
                batch = []
    if batch and not dry_run:
        worker.request("POST", "/entries/conditions", json={"items": batch})
    # 计数留在 `summary` 里（全是 int，`+= 1` 才查得住），要带出去的字符串在出口处
    # 另开一个 dict——混在同一个 dict 里，`summary["skipped"] += 1` 就变成"object + 1"。
    report: dict[str, object] = dict(summary)
    report["written"] = 0 if dry_run else len(queue) - summary["skipped"]
    if due_days is not None:
        report["cutoff"] = cutoff
        report["due_days"] = due_days
    return report


def read_link_pairs(path):
    """从 CSV 读 (来源页, 目标地址) 对。认表头，也认没有表头的两列。"""
    with Path(path).open(encoding="utf-8-sig", newline="") as handle:
        rows = [row for row in csv.reader(handle) if any(cell.strip() for cell in row)]
    if not rows:
        return []
    pairs = []
    start = 0
    head = [cell.strip().lower() for cell in rows[0]]
    if "source" in head and "target" in head:
        source_at, target_at = head.index("source"), head.index("target")
        start = 1
    else:
        source_at, target_at = 0, 1
    for row in rows[start:]:
        if len(row) <= max(source_at, target_at):
            continue
        source, target = row[source_at].strip(), row[target_at].strip()
        if source and target:
            pairs.append((source, target))
    return pairs


def verify_links(worker, pairs, workers=4, timeout=10, dry_run=False, delay=0.5):
    """验证一批已发布链接：还在不在、是不是 dofollow、落到哪里。

    一条失败不该中断整批，所以单条异常都在 verify_link 内部变成 error 结论。
    """
    set_request_delay(delay)

    def probe(pair):
        return pair, verify.verify_link(pair[0], pair[1], timeout=timeout)

    summary = {"checked": 0, "dofollow": 0, "nofollow": 0, "missing": 0, "unreachable": 0}
    batch = []
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for index, (pair, check) in enumerate(pool.map(probe, pairs), start=1):
            summary["checked"] += 1
            summary[check.verdict] = summary.get(check.verdict, 0) + 1
            best = check.best
            print(
                f"[{index}/{len(pairs)}] {urlsplit(pair[0]).hostname or '':<30} "
                f"{check.verdict:<11} rel={','.join(best.rel) if best else '-':<18} "
                f"dest={check.destination or '-'}",
                file=sys.stderr,
            )
            batch.append({
                "source_url": check.source_url,
                "target_url": check.target_url,
                "verdict": check.verdict,
                "found": check.found,
                "link_count": len(check.matches),
                "dofollow_count": check.dofollow_count,
                "rel_values": sorted({value for match in check.matches for value in match.rel}),
                "destination": check.destination,
                "target_final_url": check.target_final_url,
                "redirect_hops": len(check.target_redirects),
                "evidence": check.evidence(),
            })
            if len(batch) >= 20:
                if not dry_run:
                    worker.request("POST", "/link-checks", json={"items": batch})
                batch = []
    if batch and not dry_run:
        worker.request("POST", "/link-checks", json={"items": batch})
    summary["written"] = 0 if dry_run else summary["checked"]
    return summary


SUBMIT_STATUSES = ("submitted", "approved", "rejected", "no_reply", "removed")


def read_submission_rows(path):
    """从 CSV 读待记录的提交。认表头（entry_id,status,published_url,note），也认无表头。"""
    with Path(path).open(encoding="utf-8-sig", newline="") as handle:
        rows = [row for row in csv.reader(handle) if any(cell.strip() for cell in row)]
    if not rows:
        return []
    head = [cell.strip().lower() for cell in rows[0]]
    if "entry_id" in head and "status" in head:
        columns = {name: head.index(name) for name in ("entry_id", "status", "published_url", "note")
                   if name in head}
        start = 1
    else:
        columns = {"entry_id": 0, "status": 1, "published_url": 2, "note": 3}
        start = 0
    records = []
    for row in rows[start:]:
        record = {name: (row[index].strip() if len(row) > index else "") for name, index in columns.items()}
        if record.get("entry_id"):
            records.append(record)
    return records


def entry_index(worker):
    """入口 id -> 入口行。记录提交时用它补 resource_id / entry_url 并校验 id 真实存在。

    宁可多走 13 次本地请求，也不接受一个拼错的 entry_id 落库——记录一旦指向
    不存在的入口，后续按记录取链接、算复检间隔全都是错的，而且错得很安静。
    """
    index = {}
    after = None
    while True:
        result = worker.request("GET", "/entries", params={"after": after} if after else {})
        for item in result["items"]:
            index[item["id"]] = item
        after = result["after"]
        if not after:
            break
    return index


def submit_record(worker, records, dry_run=False):
    """记录提交结果。records 里每条给 entry_id + status，可选 published_url / note。"""
    if not records:
        raise ValueError("没有要记录的提交")
    index = entry_index(worker)
    payload, unknown = [], []
    for record in records:
        entry = index.get(record["entry_id"])
        if entry is None:
            unknown.append(record["entry_id"])
            continue
        status = record.get("status") or "submitted"
        if status not in SUBMIT_STATUSES:
            raise ValueError(f"未知提交状态 {status}，可选：{'/'.join(SUBMIT_STATUSES)}")
        payload.append({
            "entry_id": record["entry_id"],
            "resource_id": entry["resource_id"],
            "entry_url": entry["entry_url"],
            "status": status,
            "published_url": record.get("published_url") or None,
            "note": record.get("note") or None,
            "submitted_at": record.get("submitted_at") or None,
        })
    if unknown:
        raise ValueError(f"以下入口不存在（拼错或已被重建）：{', '.join(unknown[:5])}")
    if not dry_run:
        for offset in range(0, len(payload), 50):
            worker.request("POST", "/submissions", json={"items": payload[offset:offset + 50]})
    counts: dict[str, int] = {}
    for item in payload:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    return {"recorded": 0 if dry_run else len(payload), "by_status": counts,
            "hosts": len({item["resource_id"] for item in payload})}


def list_submissions(worker, filters):
    params = {name: value for name, value in filters.items() if value}
    params["limit"] = 2000
    return worker.request("GET", "/submissions", params=params)


def is_stale(checked_at, due_days, now=None):
    """上次验证是不是已经过了复检间隔。没有记录算过期（从没验过）。

    `checked_at` 是 SQLite 的 `datetime('now')`，UTC、不带时区。
    """
    if not checked_at:
        return True
    try:
        stamp = datetime.strptime(str(checked_at)[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return True
    return (now or datetime.now(UTC).replace(tzinfo=None)) - stamp >= timedelta(days=due_days)


def submitted_pairs(worker, target):
    """从已收录的记录里取出待复检的 (收录页, 我们的站) 对。

    只有 `approved` 且有 `published_url` 的记录才有链接可验——`submitted` 还没收录，
    `rejected`/`removed` 没有链接。这不是"漏了"，是这三种状态本来就没有可验的对象。
    """
    records = list_submissions(worker, {"status": "approved"}).get("items", [])
    pairs, no_url = [], []
    for record in records:
        published = record.get("published_url")
        if not published:
            no_url.append(record.get("entry_id") or "")
            continue
        pairs.append((published, target))
    return pairs, no_url, len(records)


def verify_submitted(worker, target, due_days=14, workers=4, timeout=12, dry_run=False, delay=0.5):
    """按提交记录复检：只验「已收录」且到了复检日子的那些。

    之前 `verify-link` 只能手工喂地址——记录表建好之后这一步才有依据：
    收录页从 `published_url` 取，间隔从 `submitted_at` / 上次验证时间算。
    没到期的跳过，避免每天重抓同一批页面。
    """
    pairs, no_url, approved = submitted_pairs(worker, target)
    latest = worker.request("GET", "/link-checks/latest").get("items", [])
    seen = {(item["source_url"], item["target_url"]): item.get("checked_at") for item in latest}
    due = [pair for pair in pairs if is_stale(seen.get(pair), due_days)]
    if due:
        summary = verify_links(worker, due, workers, timeout, dry_run, delay)
    else:
        summary = {"checked": 0, "dofollow": 0, "nofollow": 0, "missing": 0,
                   "unreachable": 0, "written": 0}
    summary.update({
        "approved": approved,               # 已收录的记录数
        "pairs": len(pairs),                # 其中有收录页地址的
        "due": len(due),                    # 到期需要复检的
        "skipped_fresh": len(pairs) - len(due),
        "missing_published_url": len(no_url),
        "due_days": due_days,
    })
    return summary


def reconcile_sites(worker, dry_run=False, limit=None):
    """把库里存着的结论按**现行规则**重算，找出规则切换留下的不自洽记录。

    判定规则改过之后，旧结论不会自己变成新规则的形状。2026-11-30 那次：
    "解析失败直接判死"改成"解析失败判 transient、连续三次才认死"，但库里 476 条
    `dead` + `dns_failure` + 连续失败 0 次的记录还在——这个组合在现行规则下
    不可能出现，而 `dead` 的复检间隔是 90 天，等于让这 476 个站静默消失三个月。

    这条命令**不联网**：它只做账目对平（结论与计数的组合是否自洽），不做重判。
    重判要等网络恢复后走 `check-sites --reason ...`，那是另一件事。
    """
    plan = []
    counts: dict[tuple, int] = {}
    for row in rows(worker, {}):
        verdict = row.get("site_verdict")
        if not verdict:
            continue
        reason = row.get("site_reason") or ""
        failures = row.get("site_failures") or 0
        new_verdict, new_failures, changed = health.reconcile(verdict, reason, failures)
        if not changed:
            continue
        key = (verdict, reason, failures, new_verdict, new_failures)
        counts[key] = counts.get(key, 0) + 1
        plan.append({
            "id": row["id"],
            "verdict": new_verdict,
            "reason": reason,
            "site_failures": new_failures,
            # 只更新投影，不写 site_checks：没有新检测，就不能覆盖那天留下的取证。
            "reconciled": True,
        })
    if limit:
        plan = plan[:limit]
    if plan and not dry_run:
        for start in range(0, len(plan), 100):
            worker.request("POST", "/sites/checks", json={"items": plan[start:start + 100]})
    return {"changed": len(plan), "groups": counts, "written": 0 if dry_run else len(plan)}


def sample_sites(worker, per_verdict=10, seed="lm", output=None, entry_status=None):
    """按结论分层抽样，导出一份待标注的 CSV。

    要扫全库（`/resources` 逐页），因为抽样必须看到完整总体——只从"最近改过的"
    里抽，样本就不代表库里的分布了。
    """
    filters = {"entry_status": entry_status} if entry_status else {}
    population = list(rows(worker, filters))
    picked = evaluation.stratified_sample(population, per_verdict, seed)
    counts: dict[str, int] = {}
    for row in picked:
        verdict = row.get("site_verdict") or evaluation.UNLABELED
        counts[verdict] = counts.get(verdict, 0) + 1
    with output.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        # site_verdict 是系统判定，label 留给人工填。两列并存，文件自足——
        # 库里的结论以后可能变，评估集要能复算当时那一版。
        writer.writerow(["id", "hostname", "website_url", "site_verdict", "label", "note"])
        for row in picked:
            writer.writerow([
                row["id"], row.get("hostname") or "", row.get("website_url") or "",
                row.get("site_verdict") or "", "", "",
            ])
    return {"sampled": len(picked), "population": len(population),
            "by_verdict": counts, "seed": seed, "file": str(output)}


def read_site_labels(path):
    """读人工标注的 CSV。返回 (预测, 标注, 宿主, id) 四元组列表。"""
    with Path(path).open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames or "label" not in reader.fieldnames:
            raise ValueError("评估集缺少 label 列")
        return [
            ((row.get("site_verdict") or "").strip(), (row.get("label") or "").strip(),
             (row.get("hostname") or "").strip(), (row.get("id") or "").strip())
            for row in reader
        ]


def evaluate_sites(path):
    """从标注结果算混淆矩阵与每类指标。"""
    pairs = read_site_labels(path)
    if not pairs:
        raise ValueError("评估集是空的")
    report = evaluation.metrics(pairs)
    if report["total"] == 0:
        raise ValueError("没有一条填了 label（可选值：alive/parked/blocked/transient/dead）")
    report["misjudged"] = evaluation.misjudged(pairs)
    return report


TIER_FILL = {
    "free": "E2EFDA",       # 浅绿
    "unpriced": "DDEBF7",   # 浅蓝
    "account": "FFF2CC",    # 浅黄
    "nurture": "FFE0CC",    # 浅杏：比"先注册"更花时间，颜色也重一档
    "unclear": "FDF2E9",    # 浅棕：我们看不出性质，要人眼过一遍
    "noform": "FCE4D6",     # 浅橙
    "costly": "F2F2F2",     # 浅灰
    "unreachable": "EDEDED",
    "excluded": "EDEDED",   # 只在 --include-dropped 时出现
}

# 清单里给证据字段配中文名。导出的是给人看的表，`form_kind=submission` 这种
# 值直接摆上去没人认，反而要回头查文档。
FORM_KIND_LABELS = {
    "submission": "投稿表单",
    "subscribe": "邮箱订阅框",
    "search": "搜索框",
    "login": "登录表单",
    "none": "无表单",
    "unknown": "性质不明",
}
SITE_KIND_LABELS = {
    "directory": "目录站",
    "editorial": "内容站",
    "forum": "论坛",
    "profile_site": "个人站",
    "platform": "平台",
    "docs": "文档站",
    "corporate": "公司站",
    "unknown": "未知",
}


def _label(mapping, value):
    if not value:
        return "未判"
    return mapping.get(value, value)


def _login_label(entry):
    """"有/无/未判"三态。查过才能说"无"，没查过写"未判"。"""
    if not entry.login_checked:
        return "未判"
    return "有" if entry.login_entry else "无"


def _paint(sheet, tier_column=0):
    """表头加粗 + 按层上色 + 全部自动换行。"""
    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1F4E79")
    sheet.freeze_panes = "A2"
    for row in sheet.iter_rows(min_row=2):
        tier = next((key for key in (*plan.TIERS, *plan.OTHER_TIER_NAMES)
                     if plan.tier_name(key) == row[tier_column].value), None)
        fill = PatternFill("solid", fgColor=TIER_FILL[tier]) if tier else None
        for cell in row:
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            if fill:
                cell.fill = fill


def _widths(sheet, widths):
    for index, width in enumerate(widths, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = width


def export_plan(worker, output, one_per_site=False, include_dropped=False):
    """把全部入口按可执行性分层，导出 xlsx。

    数据全部来自库里的既有证据，不重新抓取——分层是对已有结论的重新组织，
    不是新一轮判定。已有提交记录的入口会被排除：清单是待办，不是全量。

    `one_per_site` 按站点收敛：同一个站的同一个入口只留一条（见 `plan.one_per_site`）。
    `include_dropped` 把「没有投稿表单又没有登录入口」「站点性质不收」这两类也写进
    第一张表，默认不写——它们在清单里没有下一步动作，只会让人一行行翻。不管写不写，
    它们都会在「已排除」那张表里列出来，理由和证据齐全。

    三张表：可执行清单（待办）、已排除（为什么不待办）、汇总（各层条数）。
    结论全在库里，xlsx 只是把同一份结论换个形状——两张表加起来就是全部 1017 条，
    不会有一行既不在待办里也不在排除里。
    """
    entries = [plan.from_row(item) for item in entry_rows(worker, {})]
    records = list_submissions(worker, {}).get("items", [])
    done = {item["entry_id"] for item in records}
    # 提交结果回灌：同层内，收过的站往前、拒过的站往后。层不变——层说的是
    # "下一步做什么"，记录说的是"这个站以前怎么回应"，两件事不能混成一个分。
    #
    # 光看提交状态不够：`approved` 之后站方可能悄悄把链接删了，记录还停在 approved。
    # 链接复检才看得见这件事，所以把复检结论按收录页地址挂回记录上。
    verdicts = {item.get("source_url"): item.get("verdict")
                for item in worker.request("GET", "/link-checks/latest").get("items", [])
                if item.get("source_url")}
    for record in records:
        published = record.get("published_url")
        if published and published in verdicts:
            record["link_verdict"] = verdicts[published]
    outcomes = plan.site_outcomes(records)
    items = plan.build(entries, done, outcomes)
    # 记录里可能有已失效的入口（站点改版后入口被重建），它们不会出现在 entries 里，
    # 所以按实际排除的行数报，而不是记录总数。
    excluded = sum(1 for entry in entries if entry.entry_id in done)
    kept, dropped = plan.executable(items)
    dropped_items = [item for item in items if item[1] in plan.DROPPED_TIERS]
    collapsed = 0
    shown = items if include_dropped else kept
    if one_per_site:
        before = len(shown)
        shown = plan.one_per_site(shown)
        collapsed = before - len(shown)
        # 「已排除」也跟着收敛，否则两张表一个按站一个按行，加起来对不上。
        dropped_items = plan.one_per_site(dropped_items)

    book = Workbook()
    sheet = book.active
    if sheet is None:
        # 新建的 Workbook 一定有活动表；这里只是挡掉 openpyxl 类型上的"可能为空"。
        raise RuntimeError("工作簿没有活动表")
    sheet.title = "可执行清单"
    sheet.append(["下一步", "站点", "站点性质", "能力", "入口 URL", "费用", "价格", "注册",
                  "互链", "表单性质", "登录入口", "内嵌表单", "表单字段", "要网址",
                  "主入口", "理由", "站点记录", "入口 ID"])

    for entry, tier, reason in shown:
        sheet.append([
            plan.tier_name(tier),
            entry.hostname,
            _label(SITE_KIND_LABELS, entry.site_kind),
            entry.capability,
            entry.entry_url,
            entry.cost or "unknown",
            entry.price_hint or "",
            entry.registration or "unknown",
            entry.reciprocal or "unknown",
            _label(FORM_KIND_LABELS, entry.form_kind),
            _login_label(entry),
            entry.evidence.get("embedded_form") or "",
            ", ".join(entry.fields),
            "是" if entry.asks_for_url else "",
            "是" if entry.is_primary else "",
            reason,
            plan.outcome_note(entry, outcomes),
            # 入口 ID 放在最后一列：填完表要拿它跑 submit-record，否则得回库里查。
            entry.entry_id,
        ])
    _widths(sheet, [16, 30, 10, 12, 58, 10, 10, 10, 10, 12, 10, 24, 24, 8, 8, 40, 22, 50])
    _paint(sheet)

    rejected = book.create_sheet("已排除")
    rejected.append(["排除原因", "站点", "站点性质", "能力", "入口 URL", "表单性质",
                     "登录入口", "注册", "费用", "理由", "入口 ID"])
    for entry, tier, reason in dropped_items:
        rejected.append([
            plan.tier_name(tier),
            entry.hostname,
            _label(SITE_KIND_LABELS, entry.site_kind),
            entry.capability,
            entry.entry_url,
            _label(FORM_KIND_LABELS, entry.form_kind),
            _login_label(entry),
            entry.registration or "unknown",
            entry.cost or "unknown",
            reason,
            entry.entry_id,
        ])
    _widths(rejected, [22, 30, 10, 12, 58, 12, 10, 10, 10, 40, 50])
    _paint(rejected)

    summary = book.create_sheet("汇总")
    summary.append(["项目", "条数"])
    summary.append(["库内入口总数", len(entries)])
    summary.append(["已提交，不列入清单", excluded])
    for tier, count in plan.summarize(kept).items():
        summary.append([plan.TIERS[tier][0], count])
    summary.append(["进清单合计", len(kept)])
    for tier, count in dropped.items():
        summary.append([f"已排除：{plan.tier_name(tier)}", count])
    summary.append(["已排除合计", sum(dropped.values())])
    # 回灌的覆盖情况：0 说明这条机制还没开始工作，不是"没有站收过"。
    # 档位判断和排序共用 `plan.outcome_kind`，不在这里重写一遍。
    kinds = [plan.outcome_kind(record) for record in outcomes.values()]
    proven, refused = kinds.count("proven"), kinds.count("refused")
    summary.append(["有提交记录的站", len(outcomes)])
    summary.append(["其中收录过（同站入口排前）", proven])
    summary.append(["其中拒过或删过（同站入口排后）", refused])
    if one_per_site:
        name = "清单表（含已排除，按站点收敛后）" if include_dropped else "可执行清单（按站点收敛后）"
        summary.append([name, len(shown)])
        summary.append(["已排除（按站点收敛后）", len(dropped_items)])
        summary.append(["收敛掉的行数", collapsed])
    _widths(summary, [40, 12])
    for cell in summary[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1F4E79")

    book.save(output)
    return {"entries": len(shown), "already_submitted": excluded,
            "collapsed": collapsed, "dropped": dropped,
            "sites_with_records": len(outcomes), "proven_sites": proven,
            "refused_sites": refused,
            "tiers": plan.summarize(shown), "file": str(output)}


def _attach_page(verdict, page, entry_url):
    """把入口页的状态码、最终地址和内容指纹挂到对应的入口行上。

    这三样是 Phase 5 复检的前提：下次复检要知道"上次抓到的是 200 还是 301 到别处"，
    否则看到 404 分不清是入口没了还是站点整体挂了。
    状态码取的是**入口页**的，不是首页的——首页 200 而入口页 404 是真实存在的情况。

    `page_hash` 是内容指纹，用来回答状态码回答不了的问题：投稿页从"接收投稿"改成
    "已停止接收"，状态码一直是 200。指纹变了就重新确认一次，见
    `entries.page_fingerprint`。
    """
    for item in verdict.get("entries", []):
        if item.get("url") == entry_url:
            item["http_status"] = page.status
            item["final_url"] = page.url
            try:
                html = decode_text(page.body) if page.body else ""
            except (UnicodeError, ValueError):
                # 编码认不出来就没指纹，Worker 侧 COALESCE 会保留旧值——
                # 抓取失败不是"页面变了"。
                html = ""
            if html:
                item["page_hash"], item["page_hash_len"] = entry_rules.page_fingerprint(html)
    return verdict


def parser():
    root = argparse.ArgumentParser(prog="linkmining")
    root.add_argument("--worker-url", default=os.environ.get("LINKMINING_WORKER_URL", "http://127.0.0.1:8787"))
    sub = root.add_subparsers(dest="command", required=True)
    sub.add_parser("init")
    collect = sub.add_parser("collect")
    collect.add_argument("--source", choices=["google", "github", "all"], required=True)
    collect.add_argument("--config", type=Path, default=Path("config/queries.toml"))
    collect.add_argument("--query-limit", type=int, help="每渠道最多运行的查询数")
    importer = sub.add_parser("import-search-results")
    importer.add_argument("--source", choices=["google", "github"], default="google")
    importer.add_argument("--file", type=Path, required=True)
    importer.add_argument("--config", type=Path, default=Path("config/queries.toml"))
    for name in ("resume", "status", "report"):
        sub.add_parser(name).add_argument("--run-id", required=True)
    sub.add_parser("query")
    checking = sub.add_parser("check-sites")
    checking.add_argument("--limit", type=int, default=100, help="本次最多检测的资源数")
    checking.add_argument("--workers", type=int, default=8, help="并发检测的站点数")
    checking.add_argument("--timeout", type=float, default=10.0, help="单站抓取超时（秒）")
    checking.add_argument("--delay", type=float, default=1.0, help="同一站点两次请求的最小间隔（秒）")
    checking.add_argument("--verdict", help="只处理当前结论为指定值的资源（alive/parked/blocked/transient/dead）")
    checking.add_argument("--entry-status", help="只处理入口状态为指定值的资源（found/not_found 等）")
    checking.add_argument("--domain", help="只处理指定宿主名的资源（判定规则改动后复判单站）")
    checking.add_argument("--reason", help="只处理上次判定原因为指定值的资源（规则改动后定向复判）")
    checking.add_argument("--input", type=Path,
                          help="只复检 CSV 里 id 列列出的资源（评估集复测：同一批站、当前规则）")
    checking.add_argument("--force", action="store_true", help="忽略复检间隔，全部重测")
    checking.add_argument("--dry-run", action="store_true", help="只检测不写回")
    conditioning = sub.add_parser("check-conditions")
    conditioning.add_argument("--limit", type=int, default=100, help="本次最多判定的入口数")
    conditioning.add_argument("--workers", type=int, default=8, help="并发抓取的入口数")
    conditioning.add_argument("--timeout", type=float, default=10.0, help="单页抓取超时（秒）")
    conditioning.add_argument("--delay", type=float, default=1.0, help="同一站点两次请求的最小间隔（秒）")
    conditioning.add_argument("--capability", help="只判定指定能力的入口（article/product/directory 等）")
    conditioning.add_argument("--dry-run", action="store_true", help="只判定不写回")
    conditioning.add_argument("--retry-cost", choices=["unknown", "free", "paid", "all"],
                              help="重跑指定结论的入口（规则改动后重判存量；all 表示全部）")
    conditioning.add_argument("--due-days", type=int,
                              help="重判上次判定早于 N 天前的入口（条件会变：免费转收费、免费档暂停）")
    conditioning.add_argument("--input", type=Path,
                              help="只重判 CSV 里 id 列列出的入口（配合 --retry-cost 复判某一层）")
    verifying = sub.add_parser("verify-link")
    verifying.add_argument("--source", help="来源页地址（哪篇文章/哪个目录页挂着这条链接）")
    verifying.add_argument("--target", help="被链接的地址（我们的站）")
    verifying.add_argument("--input", type=Path, help="CSV：source,target 两列")
    verifying.add_argument("--from-submissions", action="store_true",
                           help="从「已收录」的提交记录里取来源页，需配合 --target")
    verifying.add_argument("--due-days", type=int, default=14,
                           help="复检间隔（天），未到期的跳过；仅 --from-submissions 使用")
    verifying.add_argument("--limit", type=int, default=500, help="本次最多验证多少条")
    verifying.add_argument("--workers", type=int, default=4, help="并发数")
    verifying.add_argument("--timeout", type=float, default=12.0, help="单页抓取超时（秒）")
    verifying.add_argument("--delay", type=float, default=0.5, help="同一站点两次请求的最小间隔（秒）")
    verifying.add_argument("--dry-run", action="store_true", help="只验证不写回")
    planning = sub.add_parser("plan")
    planning.add_argument("--output", type=Path, default=Path("submission-plan.xlsx"),
                          help="xlsx 输出路径")
    planning.add_argument("--one-per-site", action="store_true",
                          help="同一个站只留一条（按站点收敛，默认保留全部入口）")
    planning.add_argument("--include-dropped", action="store_true",
                          help="连「没有投稿表单也没有登录入口」「站点性质不收」一起导出（默认不导出）")
    recording = sub.add_parser("submit-record")
    recording.add_argument("--entry-id", help="入口 id（<resource_id>:<capability>）")
    recording.add_argument("--status", choices=SUBMIT_STATUSES, default="submitted",
                           help="提交状态，默认 submitted")
    recording.add_argument("--published-url", help="审核通过后的收录页地址")
    recording.add_argument("--note", help="备注")
    recording.add_argument("--input", type=Path, help="CSV：entry_id,status,published_url,note")
    recording.add_argument("--dry-run", action="store_true", help="只校验不写回")
    listing = sub.add_parser("submissions")
    listing.add_argument("--status", choices=SUBMIT_STATUSES, help="只看指定状态")
    listing.add_argument("--resource-id", help="只看指定资源")
    listing.add_argument("--entry-id", help="只看指定入口")
    entry_listing = sub.add_parser("entries")
    entry_listing.add_argument("--changed", action="store_true",
                               help="只看入口页改版过的（page_hash 与上一次不同）")
    entry_listing.add_argument("--capability", help="只看指定能力的入口")
    entry_listing.add_argument("--limit", type=int, default=200, help="最多输出多少条")
    merging = sub.add_parser("merge-sites")
    merging.add_argument("--dry-run", action="store_true", help="只算要改哪些，不写回")
    merging.add_argument("--undo", action="store_true", help="撤销全部归并（清空 merged_into）")
    sampling = sub.add_parser("sample-sites")
    sampling.add_argument("--per-verdict", type=int, default=10, help="每个结论抽多少条")
    sampling.add_argument("--seed", default="lm", help="抽样种子（同一 seed 抽到同一批）")
    sampling.add_argument("--entry-status", help="只从指定入口状态的资源里抽（如 found）")
    sampling.add_argument("--output", type=Path, default=Path("site-sample.csv"))
    evaluating = sub.add_parser("evaluate-sites")
    evaluating.add_argument("--input", type=Path, required=True, help="填好 label 列的 CSV")
    reconciling = sub.add_parser("reconcile-sites")
    reconciling.add_argument("--dry-run", action="store_true", help="只报不自洽的记录，不写回")
    reconciling.add_argument("--limit", type=int, help="本次最多修多少条")
    analyzing = sub.add_parser("analyze-entries")
    analyzing.add_argument("--limit", type=int, default=100, help="本次最多分析的资源数")
    analyzing.add_argument("--category", help="只分析指定分类")
    analyzing.add_argument("--retry-blocked", action="store_true", help="重试之前抓取失败的资源")
    analyzing.add_argument("--retry-not-found", action="store_true",
                           help="重跑首页没找到入口的资源（配合 --deep 下探子页）")
    analyzing.add_argument("--retry-found", action="store_true",
                           help="重跑已找到入口的资源，补齐同一站上的其它入口（不改已有结论）")
    analyzing.add_argument("--dry-run", action="store_true", help="只分析不写回")
    analyzing.add_argument("--delay", type=float, default=1.0, help="同一站点两次请求的最小间隔（秒）")
    analyzing.add_argument("--timeout", type=float, default=8.0, help="单站抓取超时（秒）")
    analyzing.add_argument("--workers", type=int, default=4, help="并发抓取的站点数")
    analyzing.add_argument("--deep", action="store_true",
                           help="首页没入口时下探页脚/导航子页（每站最多 4 个额外请求）")
    analyzing.add_argument("--sitemap", action="store_true",
                           help="首页没入口时在 sitemap 里找投稿路径（每站最多 7 个额外请求）")
    analyzing.add_argument("--input", type=Path,
                           help="只分析 CSV 里 id 列列出的资源（补跑某一批，不碰存量）")
    analyzing.add_argument("--allow-downgrade", action="store_true",
                           help="配 --retry-found 用：重抓后判成没入口也写回，撤销旧结论（必须配 --input）")
    analyzing.add_argument("--from-submission", action="store_true",
                           help="不抓首页找入口，只验证资源上已有的候选地址（外部清单导入的）")
    exporting = sub.add_parser("export")
    exporting.add_argument("--format", choices=["csv", "xlsx"], required=True)
    exporting.add_argument("--output", type=Path, required=True)
    for name in ("query", "export"):
        for field in ("source", "category", "domain", "status"):
            sub.choices[name].add_argument(f"--{field}")
    return root


def main():
    args = parser().parse_args()
    # Upstream search/download traffic honours HTTP_PROXY, but the Worker is our own endpoint
    # (usually 127.0.0.1) and must never be routed through a proxy.
    worker_client = httpx.Client(timeout=30, trust_env=False)
    try:
        with httpx.Client(timeout=30) as client:
            worker = Worker(worker_client, args.worker_url, os.environ.get("LINKMINING_TOKEN"))
            providers = SearchProviders(client)
            if args.command == "init":
                response = worker.request("GET", "/health")
            elif args.command in {"collect", "import-search-results"}:
                settings, config = configuration(args.config)
                if args.command == "collect":
                    channels = ("google", "github") if args.source == "all" else (args.source,)
                    if "google" in channels and not os.environ.get("SERPAPI_KEY"):
                        if args.source == "all":
                            print("LinkMining: 未设置 SERPAPI_KEY，本次仅采集 github", file=sys.stderr)
                            channels = ("github",)
                        else:
                            raise ValueError(
                                "Google 自动采集需要 SERPAPI_KEY；无凭证时请用浏览器采集搜索结果，"
                                "再用 linkmining import-search-results --file results.csv 导入"
                            )
                    if args.query_limit is not None and args.query_limit < 1:
                        raise ValueError("query-limit 必须为正整数")
                    jobs = [
                        job("search", {"channel": channel, "query": query})
                        for channel in channels for query in settings[channel][:args.query_limit]
                    ]
                    if not jobs or len(jobs) > 80 or any(not isinstance(j["payload"]["query"], str) or not j["payload"]["query"].strip() for j in jobs):
                        raise ValueError("采集批次需要 1–80 个有效查询")
                    run = start(worker, args.source, config, jobs)
                else:
                    run = start(worker, "import", config, imported(args.file, args.source))
                response = work(worker, providers, run)
            elif args.command == "resume":
                response = work(worker, providers, args.run_id)
            elif args.command == "analyze-entries":
                response = analyze_entries(
                    worker, args.limit, args.category, args.retry_blocked,
                    args.retry_not_found, args.dry_run,
                    args.delay, args.timeout, args.workers, args.deep, args.sitemap,
                    args.retry_found, read_ids(args.input) if args.input else None,
                    args.from_submission, args.allow_downgrade,
                )
            elif args.command == "check-sites":
                only_ids = read_ids(args.input) if args.input else None
                response = check_sites(
                    worker, args.limit, args.workers, args.timeout, args.verdict,
                    args.dry_run, args.force, args.delay, args.entry_status, args.domain,
                    args.reason, only_ids,
                )
            elif args.command == "verify-link":
                if args.from_submissions:
                    if not args.target:
                        raise SystemExit("--from-submissions 需要 --target 指定我们的站")
                    response = verify_submitted(
                        worker, args.target, args.due_days, args.workers, args.timeout,
                        args.dry_run, args.delay,
                    )
                else:
                    if args.input:
                        pairs = read_link_pairs(args.input)
                    elif args.source and args.target:
                        pairs = [(args.source, args.target)]
                    else:
                        raise SystemExit(
                            "verify-link 需要 --input、--from-submissions，或同时给 --source 和 --target")
                    response = verify_links(
                        worker, pairs[:args.limit], args.workers, args.timeout,
                        args.dry_run, args.delay,
                    )
            elif args.command == "plan":
                response = export_plan(worker, args.output, args.one_per_site,
                                       args.include_dropped)
            elif args.command == "submit-record":
                if args.input:
                    records = read_submission_rows(args.input)
                elif args.entry_id:
                    records = [{"entry_id": args.entry_id, "status": args.status,
                                "published_url": args.published_url, "note": args.note}]
                else:
                    raise SystemExit("submit-record 需要 --entry-id，或 --input 给一份 CSV")
                response = submit_record(worker, records, args.dry_run)
            elif args.command == "sample-sites":
                response = sample_sites(worker, args.per_verdict, args.seed,
                                        args.output, args.entry_status)
            elif args.command == "evaluate-sites":
                response = evaluate_sites(args.input)
            elif args.command == "reconcile-sites":
                result = reconcile_sites(worker, args.dry_run, args.limit)
                for (old, reason, failures, new, new_failures), count in sorted(
                        result["groups"].items(), key=lambda item: -item[1]):
                    print(f"{count:5} 条  {old}/{failures} 次失败 → {new}/{new_failures} 次失败  ({reason})")
                print(json.dumps({"changed": result["changed"], "written": result["written"]},
                                 ensure_ascii=False))
                return 0
            elif args.command == "submissions":
                result = list_submissions(worker, {
                    "status": args.status, "resource_id": args.resource_id, "entry_id": args.entry_id,
                })
                for item in result["items"]:
                    print(pack(item))
                print(json.dumps({"count": result["count"]}, ensure_ascii=False))
                return 0
            elif args.command == "merge-sites":
                print(json.dumps(merge_sites(worker, args.dry_run, args.undo),
                                 ensure_ascii=False))
                return 0
            elif args.command == "entries":
                filters = {}
                if args.changed:
                    filters["changed"] = "true"
                if args.capability:
                    filters["capability"] = args.capability
                count = 0
                for item in entry_rows(worker, filters):
                    print(pack(item))
                    count += 1
                    if args.limit and count >= args.limit:
                        break
                print(json.dumps({"count": count, "changed": args.changed},
                                 ensure_ascii=False))
                return 0
            elif args.command == "check-conditions":
                response = check_conditions(
                    worker, args.limit, args.workers, args.timeout,
                    args.dry_run, args.delay, args.capability, args.retry_cost,
                    args.due_days,
                    read_ids(args.input) if args.input else None,
                )
            elif args.command in {"status", "report"}:
                response = worker.request("GET", f"/runs/{args.run_id}")
            else:
                filters = {name: getattr(args, name) for name in ("source", "category", "domain", "status") if getattr(args, name)}
                if args.command == "export":
                    export(worker, filters, args.output, args.format)
                    response = {"file": str(args.output)}
                else:
                    for row in rows(worker, filters):
                        print(pack(row))
                    return 0
            print(json.dumps(response, ensure_ascii=False, indent=2))
            if args.command in {"collect", "resume", "import-search-results"}:
                return 2 if any(item["state"] != "done" for item in response["jobs"]) else 0
            return 0
    except (WorkerError, ValueError, OSError, KeyError) as error:
        print(f"LinkMining: {error}", file=sys.stderr)
        return 1
    finally:
        worker_client.close()


if __name__ == "__main__":
    sys.exit(main())
