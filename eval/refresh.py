"""把评估集里的预测列（`site_verdict`）刷新成库里当前的值，标签不动。

为什么要单独一个脚本：`evaluate-sites` 只算指标、不碰网络；样本里的 `site_verdict`
是**采样那一刻**的快照。修了判定规则之后要重新测量，得先把这一列刷成最新结论，
再拿同一份 `label` 去比——否则比的是两份不同的输入。

    python eval/refresh.py --input eval/sites-2026-11-30.csv \
                           --output eval/sites-2026-11-30-after.csv

环境变量同 CLI：`LINKMINING_URL`、`LINKMINING_TOKEN`。

放在 `eval/` 而不是 `tmp/`：第一次那 20 条标注就是因为放在 `tmp/`（被 gitignore）
丢了，换台机器复现不了。
"""

import argparse
import csv
import os
import sys
from pathlib import Path

import httpx

FIELDS = ["id", "hostname", "website_url", "site_verdict", "label", "note"]


def fetch_verdicts(base, token):
    """拉全量资源的当前结论。分页跟 CLI 一样用 `after` 游标。"""
    verdicts, after = {}, None
    with httpx.Client(timeout=30, trust_env=False) as client:
        while True:
            params = {"after": after} if after else {}
            page = client.get(f"{base}/v1/resources",
                              headers={"Authorization": f"Bearer {token}"},
                              params=params).json()
            for row in page["items"]:
                verdicts[row["id"]] = row.get("site_verdict") or ""
            after = page["after"]
            if not after:
                return verdicts


def main(argv=None):
    parser = argparse.ArgumentParser(description="刷新评估集的预测列")
    parser.add_argument("--input", required=True, help="带 label 的样本 CSV")
    parser.add_argument("--output", required=True, help="刷新后的输出 CSV")
    parser.add_argument("--url", default=os.environ.get("LINKMINING_URL"))
    parser.add_argument("--token", default=os.environ.get("LINKMINING_TOKEN"))
    args = parser.parse_args(argv)
    if not args.url or not args.token:
        parser.error("需要 LINKMINING_URL 和 LINKMINING_TOKEN")

    current = fetch_verdicts(args.url.rstrip("/"), args.token)
    rows = list(csv.DictReader(Path(args.input).open(encoding="utf-8-sig", newline="")))
    changed = 0
    for row in rows:
        latest = current.get(row["id"], row["site_verdict"])
        if latest != row["site_verdict"]:
            changed += 1
            row["note"] = f"{row['note']} ｜ 本轮系统判定改为 {latest}"
        row["site_verdict"] = latest
    with Path(args.output).open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    print(f"{args.output}：预测变化 {changed} 条 / 共 {len(rows)} 条", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
