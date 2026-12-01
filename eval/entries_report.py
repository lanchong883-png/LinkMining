"""把入口能力样本算成 Precision / Recall / 未知率，供 Phase 3 验收门槛引用。

## 标注口径

**found 样本**（`entries_sample.py --mode found`）：一行一条入口，填 `label` 三选一。

| label | 含义 |
| --- | --- |
| `yes` | 这个 URL 确实是该能力的入口（打开就能投稿 / 提交 / 注册建资料） |
| `no` | 不是。可能是别的能力、可能只是首页、可能是导航页 |
| `unclear` | 看了也定不下来（页面打不开、内容全是图、要登录才看得到） |

`unclear` **不进精度分母**，单独报未知率——把「没看清」算成「判错」会让精度虚低，
算成「判对」会让精度虚高，两种都是自欺。

**missed 样本**（`--mode missed`）：一行一个站，填 `capabilities_found`，逗号分隔，
没有就留空。比如 `article,directory` 表示这个站既有投稿页也有目录提交页。

## 召回怎么算

召回不能在「已找到的入口」里算——漏掉的根本不在样本里。用两个量的乘积还原：

    TP = 精度 p × 我们判有该能力的站数 N_pred
    FN = 漏检率 q × 我们判没入口的站数 N_none
    Recall = TP / (TP + FN)

`N_pred` 和 `N_none` 直接从库里读，不用手工传。区间取保守组合
（p 取下界配 q 上界算下限，反过来算上限），不做点估计的假精确。

## 用法

    python eval/entries_report.py \
        --found  eval/entries-found-2026-12-01.csv \
        --missed eval/entries-missed-2026-12-01.csv

只给 `--found` 时只报精度和未知率，召回列显示 `—`。
"""

import argparse
import csv
import math
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

DEFAULT_DB = (ROOT / "worker" / ".wrangler" / "state" / "v3" / "d1"
              / "miniflare-D1DatabaseObject"
              / "9ba2b04bf514d9facfd57ed57d849e77241a7adc99d1c1545d06688b43d84248.sqlite")

CAPABILITIES = ("directory", "product", "article", "profile", "forum")
LABELS = ("yes", "no", "unclear")


def wilson(k, n, z=1.96):
    """95% Wilson 区间。样本小、比例贴近 0/1 时比正态近似可靠。"""
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, center - half), min(1.0, center + half))


def load(path):
    return list(csv.DictReader(Path(path).open(encoding="utf-8-sig")))


def population(db):
    """库里各能力的站数，以及「判定没入口」的站数。"""
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    predicted = dict(con.execute(
        """
        SELECT e.capability, COUNT(DISTINCT e.resource_id)
          FROM resource_entries e JOIN resources r ON r.id = e.resource_id
         WHERE r.merged_into IS NULL
         GROUP BY e.capability
        """
    ))
    none = con.execute(
        """
        SELECT COUNT(*) FROM resources
         WHERE merged_into IS NULL AND entry_status IN ('not_found', 'no_entry')
        """
    ).fetchone()[0]
    con.close()
    return predicted, none


def precision(rows, capability):
    """某能力的精度与未知率。只算已标注的行。"""
    picked = [r for r in rows if r.get("capability") == capability]
    labelled = [r for r in picked if (r.get("label") or "").strip() in LABELS]
    yes = sum(1 for r in labelled if r["label"].strip() == "yes")
    no = sum(1 for r in labelled if r["label"].strip() == "no")
    unclear = sum(1 for r in labelled if r["label"].strip() == "unclear")
    decided = yes + no
    if decided == 0:
        return {"sampled": len(picked), "labelled": len(labelled),
                "p": None, "low": None, "high": None,
                "unknown": unclear / len(labelled) if labelled else None}
    low, high = wilson(yes, decided)
    return {"sampled": len(picked), "labelled": len(labelled),
            "p": yes / decided, "low": low, "high": high,
            "unknown": unclear / len(labelled)}


def miss_rate(rows, capability):
    """判定为没入口的站里，实际有该能力入口的比例。"""
    labelled = [r for r in rows if (r.get("capabilities_found") or "").strip() != "" or
                (r.get("note") or "").strip() != ""]
    # 留空表示「确实没有」——这是有效标注，不能丢。所以只排除整行没动过的：
    # 标注约定是「没有就留空」，为了区分「没标」和「标了没有」，要求 note 或
    # capabilities_found 至少有一个动过；纯粹两列都空的行视为未标注。
    if not labelled:
        return None
    hit = 0
    for row in labelled:
        caps = {c.strip() for c in (row.get("capabilities_found") or "").split(",") if c.strip()}
        if capability in caps:
            hit += 1
    low, high = wilson(hit, len(labelled))
    return {"n": len(labelled), "q": hit / len(labelled), "low": low, "high": high}


def main():
    parser = argparse.ArgumentParser(description="入口能力 P/R 报告")
    parser.add_argument("--found", required=True, help="已标注的 found 样本 CSV")
    parser.add_argument("--missed", help="已标注的 missed 样本 CSV（不给就不算召回）")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="本地 D1 sqlite 路径")
    args = parser.parse_args()

    found_rows = load(args.found)
    missed_rows = load(args.missed) if args.missed else []
    predicted, none = population(args.db)

    print(f"found 样本 {len(found_rows)} 行 / missed 样本 {len(missed_rows)} 行")
    print(f"库内判定有入口的站 {sum(predicted.values())}（按能力去重后）；"
          f"判定没入口的站 {none}")
    print()
    header = f"{'能力':<11}{'样本':>6}{'已标':>6}{'精度':>8}{'95%区间':>16}{'未知率':>8}"
    if args.missed:
        header += f"{'漏检率':>9}{'召回':>9}{'95%区间':>16}"
    print(header)
    print("-" * (66 if args.missed else 45))

    for capability in CAPABILITIES:
        p = precision(found_rows, capability)
        sampled, labelled = p["sampled"], p["labelled"]
        if p["p"] is None:
            unknown = "—" if p["unknown"] is None else f"{p['unknown']:.0%}"
            line = f"{capability:<11}{sampled:>6}{labelled:>6}{'—':>8}{'—':>16}{unknown:>8}"
            if args.missed:
                line += f"{'—':>9}{'—':>9}{'—':>16}"
            print(line)
            continue

        pct = f"{p['p']:.1%}"
        band = f"[{p['low']:.0%}, {p['high']:.0%}]"
        line = (f"{capability:<11}{sampled:>6}{labelled:>6}"
                f"{pct:>8}{band:>16}{p['unknown']:>8.0%}")

        if args.missed:
            m = miss_rate(missed_rows, capability)
            if m is None:
                line += f"{'—':>9}{'—':>9}{'—':>16}"
            else:
                n_pred = predicted.get(capability, 0)
                tp = p["p"] * n_pred
                fn = m["q"] * none
                recall = tp / (tp + fn) if (tp + fn) else 0.0
                # 保守区间：下限用 p 下界配 q 上界，上限反过来。
                lo_tp, hi_fn = p["low"] * n_pred, m["high"] * none
                hi_tp, lo_fn = p["high"] * n_pred, m["low"] * none
                r_low = lo_tp / (lo_tp + hi_fn) if (lo_tp + hi_fn) else 0.0
                r_high = hi_tp / (hi_tp + lo_fn) if (hi_tp + lo_fn) else 0.0
                rband = f"[{r_low:.0%}, {r_high:.0%}]"
                line += f"{m['q']:>9.1%}{recall:>9.1%}{rband:>16}"
        print(line)

    print()
    unlabelled = sum(1 for r in found_rows if (r.get("label") or "").strip() not in LABELS)
    if unlabelled:
        print(f"提醒：found 样本里有 {unlabelled} 行未标注，已排除在精度分母外。")
    if args.missed:
        blank = sum(1 for r in missed_rows
                    if not (r.get("capabilities_found") or "").strip()
                    and not (r.get("note") or "").strip())
        if blank:
            print(f"提醒：missed 样本里有 {blank} 行两列都空，按未标注处理（不是「确认没有」）。")
            print("      要表示「确实没有入口」，请在 note 里写一句，例如 none。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
