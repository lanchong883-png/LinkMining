"""把入口分析洗掉的 `submission_url` 从源表恢复回来。

2026-12-01 跑 `analyze-entries` 补 1253 个新导入站的入口时，写回语句是
`submission_url=?`，找不到入口就写 NULL。结果导入表里人工填的入口地址被洗掉
868 条——Reddit 的 `r/SaaS`、Quora 的话题页，全变成空。

写回语句已改成 `COALESCE(?, submission_url)`（见 `worker/src/index.ts`），这个脚本
负责把已经丢掉的那批补回来。数据来源是导入时那张 CSV，不重新抓取。

只补 NULL 的，不覆盖已有的：分析真找到了入口时，那个地址比表里的更可信。

    python scripts/repair_imported_submission_urls.py --csv tmp/gsheet.csv --dry-run
    python scripts/repair_imported_submission_urls.py --csv tmp/gsheet.csv --apply
"""

import argparse
import importlib.util
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = (ROOT / "worker" / ".wrangler" / "state" / "v3" / "d1"
              / "miniflare-D1DatabaseObject"
              / "9ba2b04bf514d9facfd57ed57d849e77241a7adc99d1c1545d06688b43d84248.sqlite")


def load_importer():
    spec = importlib.util.spec_from_file_location(
        "import_backlink_sheet", ROOT / "scripts" / "import_backlink_sheet.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main():
    parser = argparse.ArgumentParser(description="恢复被入口分析洗掉的 submission_url")
    parser.add_argument("--csv", type=Path, required=True, help="导入时用的源表")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--apply", action="store_true", help="写回（默认只报数）")
    args = parser.parse_args()

    importer = load_importer()
    groups, _skipped = importer.parse(args.csv)

    con = sqlite3.connect(args.db)
    con.row_factory = sqlite3.Row
    rows = con.execute(
        "SELECT id, hostname, submission_url FROM resources "
        "WHERE source_page_url LIKE '%docs.google.com%' "
        "AND (submission_url IS NULL OR submission_url='')").fetchall()

    fixes, no_candidate = [], []
    for row in rows:
        item = groups.get(row["hostname"])
        if not item:
            no_candidate.append(row["hostname"])
            continue
        url = importer.pick_submission(item["urls"], row["hostname"])
        if not url:
            # 表里只给了根路径，没有具体入口。补根路径没有意义——那和 website_url 一样。
            no_candidate.append(row["hostname"])
            continue
        fixes.append((url, row["id"], row["hostname"]))

    print(f"submission_url 为空的导入资源: {len(rows)}")
    print(f"  能从源表补回: {len(fixes)}")
    print(f"  源表也只有根路径: {len(no_candidate)}")
    for url, _id, host in fixes[:10]:
        print(f"    {host:<28} {url}")
    if len(fixes) > 10:
        print(f"    ……另 {len(fixes) - 10} 条")

    if args.apply and fixes:
        con.executemany("UPDATE resources SET submission_url=? WHERE id=?",
                        [(url, rid) for url, rid, _host in fixes])
        con.commit()
        print(f"已写回 {len(fixes)} 条")
    elif fixes:
        print("（未写回，加 --apply 生效）")
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
