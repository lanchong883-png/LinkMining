"""给入口能力（capability）评估抽两份样本：一份量精度，一份量漏掉了多少。

## 为什么需要两份

Phase 3 的验收门槛是「按类型报告 Precision、Recall 和未知率」。这两件事需要的样本
完全不同：

- **Precision** 问的是「我们说是 `article` 的这 287 条，真是投稿入口的有几条」。
  样本从 `resource_entries` 里按能力抽，一条入口一行。
- **Recall** 问的是「真有投稿入口的站里，我们找到了几成」。这个问题没法只在
  「找到的入口」里问——漏掉的永远不在样本里。所以要从**判定为没入口的站**里抽，
  看它们实际上有没有。一条站一行，允许多标签（一个站可以同时有目录页和投稿页）。

只抽第一份，报告出来的叫「精度」；把第二份的漏检率乘回去，才有召回。

## 抽样口径

`found` 模式：从 `resource_entries` 按 `capability` 分层，每类固定配额。
`missed` 模式：从 `resources` 里 `entry_status in (not_found, no_entry)` 且未被归并的
站里抽——这两类是「我们主动判定没有入口」的，`blocked` / `disallowed` / `dead` 不算
（那些是没看到，不是判定没有，混进来会把漏检率算高）。

固定种子，同样的库和参数重复跑得到同一份样本。

## 用法

    python eval/entries_sample.py --mode found  --output eval/entries-found-2026-12-01.csv
    python eval/entries_sample.py --mode missed --output eval/entries-missed-2026-12-01.csv

标注方式见 [entries-report.py](entries_report.py) 开头的说明。
"""

import argparse
import csv
import json
import random
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

DEFAULT_DB = (ROOT / "worker" / ".wrangler" / "state" / "v3" / "d1"
              / "miniflare-D1DatabaseObject"
              / "9ba2b04bf514d9facfd57ed57d849e77241a7adc99d1c1545d06688b43d84248.sqlite")

# 需求 R3-01 点名的八类。库里实际有的只有前五类有意义样本——
# `comment`（评论）和 `community`（社区）当前 0 条，`page`（资源页）1 条。
CAPABILITIES = ("directory", "product", "article", "profile", "forum")

FOUND_FIELDS = [
    "entry_id", "resource_id", "hostname", "capability", "entry_url",
    "anchor_text", "matched_path", "method", "http_status",
    "label", "note", "stratum",
]

MISSED_FIELDS = [
    "resource_id", "hostname", "website_url", "entry_status",
    "capabilities_found", "note", "stratum",
]


def connect(path):
    """只读打开。抽样是纯读操作。"""
    if not Path(path).exists():
        raise SystemExit(f"找不到本地 D1 文件：{path}\n"
                         "先跑一次 `wrangler dev` 让本地库落地，或用 --db 指定。")
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def load_found(con, capability):
    """某一能力的入口行。只取未归并资源上的入口。"""
    return list(con.execute(
        """
        SELECT e.id, e.resource_id, r.hostname, e.capability, e.entry_url,
               e.evidence, e.method, e.http_status
          FROM resource_entries e JOIN resources r ON r.id = e.resource_id
         WHERE r.merged_into IS NULL AND e.capability = ?
         ORDER BY e.id
        """,
        (capability,),
    ))


def load_missed(con):
    """我们判定「没有入口」的站。`blocked` / `disallowed` / `dead` 不在内。"""
    return list(con.execute(
        """
        SELECT id, hostname, website_url, entry_status
          FROM resources
         WHERE merged_into IS NULL
           AND entry_status IN ('not_found', 'no_entry')
           AND hostname IS NOT NULL AND hostname <> ''
         ORDER BY hostname
        """
    ))


def sample_found(con, per_class, seed):
    rng = random.Random(seed)
    picked, summary = [], []
    for capability in CAPABILITIES:
        pool = load_found(con, capability)
        if not pool:
            summary.append((capability, 0, 0, "库里没有"))
            continue
        # 小类全取：forum 只有 32 条，抽 40 也抽不满，配额按实际来。
        quota = min(per_class, len(pool))
        chosen = pool if quota >= len(pool) else rng.sample(pool, quota)
        for entry_id, resource_id, hostname, cap, url, evidence, method, status in chosen:
            ev = json.loads(evidence or "{}")
            picked.append({
                "entry_id": entry_id,
                "resource_id": resource_id,
                "hostname": hostname,
                "capability": cap,
                "entry_url": url or "",
                "anchor_text": (ev.get("anchor_text") or "")[:120],
                "matched_path": ev.get("matched_path") or "",
                "method": method or "",
                "http_status": status if status is not None else "",
                "label": "",
                "note": "",
                "stratum": cap,
            })
        summary.append((capability, len(pool), quota, ""))
    rng.shuffle(picked)
    return picked, summary


def sample_missed(con, size, seed):
    rng = random.Random(seed)
    pool = load_missed(con)
    chosen = pool if size >= len(pool) else rng.sample(pool, size)
    picked = [{
        "resource_id": row_id,
        "hostname": hostname,
        "website_url": url or "",
        "entry_status": status or "",
        "capabilities_found": "",
        "note": "",
        "stratum": status or "",
    } for row_id, hostname, url, status in chosen]
    rng.shuffle(picked)
    return picked, [("missed", len(pool), len(picked), "not_found + no_entry")]


def main():
    parser = argparse.ArgumentParser(description="入口能力评估抽样")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="本地 D1 sqlite 路径")
    parser.add_argument("--mode", choices=["found", "missed"], required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--per-class", type=int, default=40,
                        help="found 模式下每类抽多少条（小类全取）")
    parser.add_argument("--size", type=int, default=200,
                        help="missed 模式下抽多少个站")
    parser.add_argument("--seed", type=int, default=20261201, help="固定种子，样本可复现")
    args = parser.parse_args()

    con = connect(args.db)
    if args.mode == "found":
        picked, summary = sample_found(con, args.per_class, args.seed)
        fields = FOUND_FIELDS
    else:
        picked, summary = sample_missed(con, args.size, args.seed)
        fields = MISSED_FIELDS
    con.close()

    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(picked)

    print(f"[{args.mode}] 抽样 {len(picked)} 条 → {out}")
    print(f"{'层':<12}{'库内':>8}{'抽取':>8}  说明")
    for name, total, quota, note in summary:
        print(f"{name:<12}{total:>8}{quota:>8}  {note}")
    print()
    print(f"抽样时间 {datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')}，种子 {args.seed}")


if __name__ == "__main__":
    sys.exit(main())
