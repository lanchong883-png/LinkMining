"""把外部整理好的外链站清单导入库里。

来源是一张 Google Sheets（1500+ 行），列是：序号 / 站点 / 地址及提交入口 /
是否免费 / 费用判断依据 / 平台类别 / 备注 / 历史指标 / 来源。

## 三个判断

**1. 按 hostname 去重，不按行。** 表里 Reddit 有 25 行，全是不同 subreddit
（r/SaaS、r/startup…）。项目的资源模型是"一个域名一个机会"——同一个域名、
同一套账号体系，归并逻辑本来也会把它们合成一条。所以合并成一条，
subreddit 列表留在 `capabilities` 里，不丢信息。

**2. 不套用 `is_non_opportunity_host`。** 那条规则拦的是搜索结果里的噪音
（reddit 帖子链接、npm 包页）。这张表是人工整理的投稿清单，
`producthunt.com/posts/new`、`crunchbase.com/add-new` 是真的提交入口。
但要把"根路径不是入口"的平台型域名标出来，后续分析时区别对待。

**3. 表里的 URL 只当"候选入口"，不当结论。** 资源身份用项目现有规则
`stable(hostname, submission or site, source_page, target)`，和库内一致；
真正的入口由后续 `analyze-entries` / `check-conditions` 验证。

## 用法

    python scripts/import_backlink_sheet.py --csv tmp/gsheet.csv --dry-run
    python scripts/import_backlink_sheet.py --csv tmp/gsheet.csv --apply
"""

import argparse
import csv
import json
import re
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from linkmining.parsers import is_placeholder_host, stable  # noqa: E402

DEFAULT_DB = (ROOT / "worker" / ".wrangler" / "state" / "v3" / "d1"
              / "miniflare-D1DatabaseObject"
              / "9ba2b04bf514d9facfd57ed57d849e77241a7adc99d1c1545d06688b43d84248.sqlite")

# 中文 / 英文混写的类别 → 项目现有分类。只作"发现时的候选分类"，
# 不是结论——真正是什么类型的站由入口分析决定。
CATEGORY_HINTS = (
    ("guest_post", ("guest post", "guestpost", "publication", "投稿", "文章")),
    ("directory", ("directory", "导航", "listing", "catalog", "目录")),
    ("forum", ("forum", "论坛", "discussion", "community")),
    ("product_launch", ("product", "launch", "发布", "showcase")),
    ("profile", ("profile", "social", "档案", "社区")),
    ("comment", ("comment", "评论")),
)

# 这些平台的根路径不是提交入口，具体入口在子路径上。
# 不拦，但标出来——后续分析时不能拿根路径当"没找到入口"。
PLATFORM_HOSTS = {
    "producthunt.com", "crunchbase.com", "dev.to", "quora.com", "reddit.com",
    "hashnode.com", "medium.com", "pinterest.com", "rapidapi.com",
    "github.com", "youtube.com", "linkedin.com", "twitter.com", "x.com",
}

# 这些不是"外链站"，是**提交渠道**——表单工具、短链服务。表里把它们记在
# "地址及提交入口"列，是因为投稿要填表，但域名本身不提供外链。
SKIP_HOSTS = {
    "forms.gle", "docs.google.com", "drive.google.com", "tally.so",
    "typeform.com", "airtable.com", "notion.so", "jotform.com",
    "surveymonkey.com", "google.com", "bit.ly", "t.co",
}

URL_RE = re.compile(r"https?://[^\s,;、]+", re.I)


def normalize_host(url):
    text = (url or "").strip()
    if not text:
        return "", ""
    if "://" not in text:
        text = "https://" + text
    try:
        parts = urlsplit(text)
    except ValueError:
        return "", ""
    host = (parts.hostname or "").lower().removeprefix("www.")
    if not host or "." not in host:
        return "", ""
    path = parts.path or "/"
    clean = urlunsplit(("https", host, path, "", ""))
    return host, clean


def pick_submission(urls, host):
    """从一组 URL 里挑最像"提交入口"的那个。

    规则：优先非根路径（`/submit`、`/posts/new` 这类），同长度取先出现的；
    全是根路径就返回 None，让资源身份退回用站点本身。
    """
    candidates = []
    for url in urls:
        _, clean = normalize_host(url)
        if not clean:
            continue
        path = urlsplit(clean).path or "/"
        if path in ("/", ""):
            continue
        candidates.append(clean)
    if not candidates:
        return None
    # 短的更可能是入口页（`/submit` 比 `/products/new?ref=xxx` 更像）
    return min(candidates, key=lambda url: (len(url), url))


def category_of(text):
    low = (text or "").lower()
    for name, words in CATEGORY_HINTS:
        if any(word in low for word in words):
            return name
    return "unknown"


def parse(csv_path):
    """按 hostname 聚合。一个域名出现多行时合并，不丢信息。"""
    rows = list(csv.DictReader(Path(csv_path).open(encoding="utf-8-sig")))
    groups = defaultdict(lambda: {
        "names": [], "urls": [], "categories": [], "pricing": [],
        "evidence": [], "notes": [], "sources": [],
    })
    skipped = []
    for row in rows:
        cell = row.get("地址及提交入口") or ""
        found = URL_RE.findall(cell) or [line.strip() for line in cell.split("\n") if line.strip()]
        hosts = set()
        for raw in found:
            host, _ = normalize_host(raw)
            if not host:
                continue
            hosts.add(host)
            groups[host]["urls"].append(raw.strip())
        if not hosts:
            skipped.append((row.get("站点") or "", "no_url"))
            continue
        for host in hosts:
            item = groups[host]
            name = (row.get("站点") or "").strip()
            if name and name not in item["names"]:
                item["names"].append(name)
            for key, column in (("categories", "平台类别"), ("pricing", "是否免费（据来源）"),
                                ("evidence", "费用判断依据"), ("notes", "备注"),
                                ("sources", "来源")):
                value = (row.get(column) or "").strip()
                if value and value not in item[key]:
                    item[key].append(value)
    return groups, skipped


def main():
    parser = argparse.ArgumentParser(description="导入外部外链站清单")
    parser.add_argument("--csv", required=True)
    parser.add_argument("--db", default=str(DEFAULT_DB))
    parser.add_argument("--source-url",
                        default="https://docs.google.com/spreadsheets/d/"
                                "1GdqP_1TG39r_cyMaHCX89XKvHucy1d64so5vl9EbW_E/edit")
    parser.add_argument("--apply", action="store_true", help="真正写入（默认只统计）")
    parser.add_argument("--dry-run", action="store_true", help="显式只统计，和默认行为一样")
    parser.add_argument("--skip-revive", action="store_true",
                        help="不复活库内已 dropped 的域名（默认复活）")
    args = parser.parse_args()

    groups, skipped = parse(args.csv)
    con = sqlite3.connect(args.db)

    # 库内已有的分两种：**在用的**（跳过）和**被判噪音丢掉的**（复活）。
    # 这里不能简单按 hostname 存在就跳过：`non_opportunity_host` 规则拦的是
    # 搜索结果里的噪音，但这张表是人工整理的投稿清单——`reddit.com`、
    # `producthunt.com`、`medium.com` 在这张表里是**真的机会**，
    # 在别处是噪音。同一个域名，取决于谁在用它。
    state = {}
    for host, status in con.execute(
            "SELECT hostname, status FROM resources WHERE merged_into IS NULL"):
        if host:
            state.setdefault(host.lower(), status)

    fresh, revive, duplicates, placeholders = [], [], [], []
    skipped_hosts = []
    for host, item in sorted(groups.items()):
        if host in SKIP_HOSTS:
            skipped_hosts.append(host)
            continue
        if is_placeholder_host(host):
            placeholders.append(host)
            continue
        status = state.get(host)
        if status in ("active", "initial"):
            duplicates.append(host)
            continue
        if status == "dropped" and args.skip_revive:
            duplicates.append(host)
            continue
        submission = pick_submission(item["urls"], host)
        site = f"https://{host}/"
        category = category_of(" ".join(item["categories"]))
        capabilities = {
            "imported_from": args.source_url,
            "platform_host": host in PLATFORM_HOSTS,
            "site_names": item["names"][:5],
            "categories_raw": item["categories"][:5],
            "pricing": item["pricing"][:5],
            "evidence": item["evidence"][:3],
            "notes": item["notes"][:3],
            "sources": item["sources"][:5],
            "urls": item["urls"][:10],
        }
        row = {
            "id": stable(host, submission or site, args.source_url, None),
            "hostname": host,
            "category": category,
            "website_url": site,
            "submission_url": submission,
            "source_page_url": args.source_url,
            "target_url": None,
            "status": "initial",
            "entry_status": "not_found",
            "site_failures": 0,
            "capabilities": json.dumps(capabilities, ensure_ascii=False),
        }
        if status == "dropped":
            row["revive_from"] = True
            revive.append(row)
        else:
            fresh.append(row)

    print(f"表内去重域名 {len(groups)} 个")
    print(f"  库内在用（跳过）  {len(duplicates)}")
    print(f"  占位域名（跳过）  {len(placeholders)}")
    print(f"  表单/短链（跳过） {len(skipped_hosts)}  {skipped_hosts}")
    print(f"  新增可导入        {len(fresh)}")
    print(f"  复活已丢弃的      {len(revive)}")
    if revive:
        print("    这些在库里被判过噪音，但这张表证明它们是真机会：")
        for row in revive:
            print(f"      {row['hostname']:<24} {row['category']:<12} "
                  f"{row['submission_url'] or '(根路径)'}")
    if skipped:
        print(f"  无可用 URL 的行   {len(skipped)}（如 {skipped[0][0] or '未命名'}）")
    print()
    from collections import Counter
    all_rows = fresh + revive
    print("候选分类：", dict(Counter(row["category"] for row in all_rows).most_common()))
    with_entry = sum(1 for row in all_rows if row["submission_url"])
    print(f"有具体提交入口的：{with_entry} / {len(all_rows)}")
    print()
    print("样例：")
    for row in all_rows[:5]:
        print(f"  {row['hostname']:<28} {row['category']:<14} {row['submission_url'] or '(根路径)'}")

    if not args.apply:
        print("\n（dry-run，没有写库。加 --apply 才写。）")
        return 0

    with con:
        for row in fresh:
            con.execute(
                "INSERT OR IGNORE INTO domains(hostname, website_url) VALUES(?, ?)",
                (row["hostname"], row["website_url"]),
            )
            con.execute(
                "INSERT OR IGNORE INTO resources("
                "id, hostname, category, website_url, submission_url, source_page_url,"
                " target_url, status, capabilities, entry_status, site_failures)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (row["id"], row["hostname"], row["category"], row["website_url"],
                 row["submission_url"], row["source_page_url"], row["target_url"],
                 row["status"], row["capabilities"], row["entry_status"],
                 row["site_failures"]),
            )
        for row in revive:
            # 复活：不改 id（下游的 submissions / link_checks 可能已经引用它），
            # 只把状态和证据改回来。site_verdict 保留——那是抓取结论，还成立。
            con.execute(
                "UPDATE resources SET status='initial', entry_status='not_found',"
                " entry_reason=NULL, submission_url=COALESCE(?, submission_url),"
                " capabilities=?, category=?, source_page_url=?"
                " WHERE hostname=? AND merged_into IS NULL",
                (row["submission_url"], row["capabilities"], row["category"],
                 row["source_page_url"], row["hostname"]),
            )
    total = con.execute("SELECT COUNT(*) FROM resources").fetchone()[0]
    visible = con.execute(
        "SELECT COUNT(*) FROM resources WHERE merged_into IS NULL").fetchone()[0]
    print(f"\n写入完成：resources {total} 行（可见 {visible}）")
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
