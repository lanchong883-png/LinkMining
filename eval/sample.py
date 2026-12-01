"""从库里按判定分层抽样，给 `oracle.py` 当真值输入。

## 为什么不直接扩大原样本

原样本 118 条是按资源抽的，`addons.mozilla.org` 一家进了 26 条——118 条的有效量
远小于 118。归并之后每个域名只剩一条资源，这个问题自然消失了。

## 为什么分层而不是简单随机

全库 11560 个域名里 `alive` 占 85%。简单随机抽 500 条，`alive` 会占 424 条，
另外四类加起来不到 80 条——**整体准确率几乎完全由 `alive` 决定**，`dead` 判错
几条都看不出来。而 `dead` 才是唯一会造成"把活站删掉"的判定。

分层抽样保证每类都有足够样本，代价是不能直接把各类准确率平均成"整体准确率"
（各类权重不同）。要整体数就用 `report.py` 的加权估计。

## 用法

    python eval/sample.py --output eval/sample-2026-12-01.csv --per-class 150

`parked` 全库只有 11 条，一律全取，不受 `--per-class` 限制。
"""

import argparse
import csv
import random
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

DEFAULT_DB = (ROOT / "worker" / ".wrangler" / "state" / "v3" / "d1"
              / "miniflare-D1DatabaseObject"
              / "9ba2b04bf514d9facfd57ed57d849e77241a7adc99d1c1545d06688b43d84248.sqlite")

VERDICTS = ("alive", "blocked", "transient", "dead", "parked")
FIELDS = ["id", "hostname", "website_url", "site_verdict", "label", "note", "stratum"]


def connect(path):
    """只读打开。评估是纯读操作，不给它写库的机会。"""
    if not Path(path).exists():
        raise SystemExit(f"找不到本地 D1 文件：{path}\n"
                         "先跑一次 `wrangler dev` 让本地库落地，或用 --db 指定。")
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def load(con, verdict):
    """取某一类的候选。只取可见资源（未被目录站归并掉的）。"""
    return list(con.execute(
        "SELECT id, hostname, website_url, site_verdict, site_reason "
        "FROM resources "
        "WHERE merged_into IS NULL AND site_verdict = ? AND hostname IS NOT NULL "
        "  AND hostname <> '' "
        "ORDER BY hostname",
        (verdict,),
    ))


def main():
    parser = argparse.ArgumentParser(description="按判定分层抽样")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="本地 D1 sqlite 路径")
    parser.add_argument("--output", required=True)
    parser.add_argument("--per-class", type=int, default=150,
                        help="每类抽多少条（parked 全取，不受此限）")
    parser.add_argument("--seed", type=int, default=20261201, help="固定种子，样本可复现")
    args = parser.parse_args()

    con = connect(args.db)
    rng = random.Random(args.seed)
    picked = []
    summary = []

    for verdict in VERDICTS:
        pool = load(con, verdict)
        if not pool:
            summary.append((verdict, 0, 0, "库里没有"))
            continue
        # parked 是稀有类，全取；其余按配额随机抽。
        quota = len(pool) if verdict == "parked" else min(args.per_class, len(pool))
        chosen = pool if quota >= len(pool) else rng.sample(pool, quota)
        for row_id, hostname, url, sv, reason in chosen:
            picked.append({
                "id": row_id,
                "hostname": hostname,
                "website_url": url or "",
                "site_verdict": sv or "",
                "label": "",          # 真值由 oracle 生成，不再人工填
                "note": reason or "",
                "stratum": verdict,
            })
        summary.append((verdict, len(pool), quota, ""))

    rng.shuffle(picked)  # 打散顺序，避免跑的时候同一类扎堆撞限流

    out = Path(args.output)
    with out.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(picked)

    print(f"抽样 {len(picked)} 条 → {out}")
    print(f"{'类':<12}{'库内':>7}{'抽取':>7}  说明")
    for verdict, total, quota, note in summary:
        print(f"{verdict:<12}{total:>7}{quota:>7}  {note}")
    print()
    print(f"抽样时间 {datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')}，种子 {args.seed}")


if __name__ == "__main__":
    sys.exit(main())
