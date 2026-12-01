"""`dead` 判定的隔月回看：把「再抓一次还是失败」换成「过一段时间它活了没有」。

## 为什么要单独做这件事

`dead` 是五类里唯一会让人**删链接、删资源**的判定，误杀的代价最高。而它的真值
最难拿：一个站点今天 404，可能明天恢复；也可能域名到期被释放，三个月后被人
重新注册成一个完全无关的站。这两种情况在"现在访问得到"这个观测上完全一样，
但性质相反——前者是我们判错，后者是我们判对。

所以回看要两个证据一起看：

    现在 oracle 说 alive + 注册时间早于判定时间  → 当初误杀
    现在 oracle 说 alive + 注册时间晚于判定时间  → 域名换了主人，判死是对的
    现在还是 dead                                → 判死是对的

## 用法

    # 第一步：从评估结果里冻结一份 dead 清单（判定当时的快照）
    python eval/dead_watch.py --snapshot eval/sample-2026-12-01.oracle.csv \
                              --out eval/dead-snapshot-2026-12-01.json

    # 隔 30 天再跑（或交给定时任务）
    python eval/dead_watch.py --recheck eval/dead-snapshot-2026-12-01.json \
                              --out eval/dead-recheck-2027-01-01.csv

`--snapshot` 会把 `checked_at` 写成当天。`--recheck` 不看缓存，强制重新观测——
回看的意义就是"现在和当初不一样"。
"""

import argparse
import csv
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "eval"))
sys.path.insert(0, str(ROOT / "src"))

import sqlite3  # noqa: E402

import oracle  # noqa: E402

DEFAULT_DB = (ROOT / "worker" / ".wrangler" / "state" / "v3" / "d1"
              / "miniflare-D1DatabaseObject"
              / "9ba2b04bf514d9facfd57ed57d849e77241a7adc99d1c1545d06688b43d84248.sqlite")


def write_snapshot(picked, out_path, source):
    payload = {
        "created_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": str(source),
        "count": len(picked),
        "dead": picked,
    }
    Path(out_path).write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                              encoding="utf-8")
    print(f"冻结 {len(picked)} 条 dead 判定 → {out_path}")
    print(f"快照时间 {payload['created_at']}。隔 30 天跑 --recheck 才有意义。")


def snapshot(input_csv, out_path):
    rows = list(csv.DictReader(Path(input_csv).open(encoding="utf-8-sig")))
    picked = [
        {
            "hostname": row.get("hostname") or "",
            "site_verdict": row.get("site_verdict") or "",
            "oracle_state": row.get("oracle_state") or "",
            "rdap_state": row.get("rdap_state") or "",
            "dns_status": row.get("dns_status") or "",
        }
        for row in rows
        if (row.get("site_verdict") or "") == "dead"
    ]
    write_snapshot(picked, out_path, input_csv)


def snapshot_from_db(db_path, out_path):
    """直接从库里冻结全部 dead 判定，不受评估样本限制。

    评估样本里 `dead` 只有 150 条（分层抽的），但库里 391 条每一条都可能误杀。
    回看这件事成本低（每条一次观测），没理由只回看样本。
    """
    if not Path(db_path).exists():
        raise SystemExit(f"找不到本地 D1 文件：{db_path}")
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    picked = [
        {
            "hostname": hostname,
            "site_verdict": verdict,
            "oracle_state": "",
            "rdap_state": "",
            "dns_status": "",
            "site_reason": reason or "",
            "site_checked_at": checked or "",
        }
        for hostname, verdict, reason, checked in con.execute(
            "SELECT hostname, site_verdict, site_reason, site_checked_at "
            "FROM resources "
            "WHERE merged_into IS NULL AND site_verdict = 'dead' "
            "  AND hostname IS NOT NULL AND hostname <> '' "
            "ORDER BY hostname"
        )
    ]
    con.close()
    write_snapshot(picked, out_path, db_path)


def classify(taken, state, registered_at):
    """回看一条 dead 判定，返回 (结论, 说明)。

    抽成纯函数是为了能测——这里每一个分支都对应一种会把"判对了"误记成"误杀"的
    情况，测漏了就会得出一个虚假的误杀率。

    `taken` 是快照日期，`registered_at` 是域名当前的注册日期。
    """
    if state == "alive":
        if registered_at and taken and registered_at >= taken:
            return "re_registered", f"域名 {registered_at} 重新注册，判死是对的"
        return "false_dead", (f"域名 {registered_at or '注册时间未知'}，"
                              "判定之后一直活着——当初判错")
    if state == "dead":
        return "confirmed_dead", "现在仍是死的"
    if state == "unobserved":
        return "still_unobserved", "域名在，但近期没人观测到内容"
    return "unknown", "证据不足"


def recheck(snapshot_path, out_path, timeout):
    payload = json.loads(Path(snapshot_path).read_text(encoding="utf-8"))
    taken = (payload.get("created_at") or "")[:10]
    items = payload.get("dead") or []
    print(f"快照 {taken}，{len(items)} 条 dead 待回看")

    results = []
    with httpx.Client(timeout=timeout, trust_env=False, follow_redirects=True,
                      headers={"User-Agent": oracle.USER_AGENT}) as client:
        oracle._bootstrap_map(client)  # 预热 bootstrap，顺便确认网络通
        for index, item in enumerate(items, 1):
            host = item["hostname"]
            obs = oracle.observe(host, client)
            state = oracle.judge(obs)
            registered_at = (obs.get("rdap") or {}).get("registered_at") or ""
            verdict, note = classify(taken, state, registered_at)

            results.append({
                "hostname": host,
                "verdict": verdict,
                "oracle_state": state,
                "registered_at": registered_at,
                "rdap_state": (obs.get("rdap") or {}).get("state", ""),
                "dns_status": obs.get("dns_status", ""),
                "wayback_status": (obs.get("wayback") or {}).get("status", ""),
                "wayback_age_days": (obs.get("wayback") or {}).get("age_days", ""),
                "urlscan_status": (obs.get("urlscan") or {}).get("status", ""),
                "urlscan_age_days": (obs.get("urlscan") or {}).get("age_days", ""),
                "note": note,
            })
            print(f"  [{index}/{len(items)}] {host:<34} {verdict:<16} {note}")
            time.sleep(0.2)

    fields = ["hostname", "verdict", "oracle_state", "registered_at", "rdap_state",
              "dns_status", "wayback_status", "wayback_age_days",
              "urlscan_status", "urlscan_age_days", "note"]
    with Path(out_path).open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(results)

    counts = {}
    for row in results:
        counts[row["verdict"]] = counts.get(row["verdict"], 0) + 1
    print()
    print(f"写入 {out_path}")
    for key in sorted(counts, key=lambda k: -counts[k]):
        print(f"  {key:<18} {counts[key]:>3}")
    if counts.get("false_dead"):
        rate = counts["false_dead"] / len(results)
        print()
        print(f"**误杀 {counts['false_dead']} 条（{rate:.1%}）**——"
              "这些是 dead 判定里真正错的部分，其余都是对的或证据不足。")
    else:
        print()
        print("**没有误杀**：所有回看活过来的域名都是判定之后重新注册的。")


def main():
    parser = argparse.ArgumentParser(description="dead 判定的隔月回看")
    parser.add_argument("--snapshot", help="从 oracle 输出生成 dead 快照")
    parser.add_argument("--from-db", nargs="?", const=str(DEFAULT_DB),
                        help="直接从本地 D1 冻结全部 dead 判定（推荐，覆盖全部而不是样本）")
    parser.add_argument("--out", required=True, help="输出路径")
    parser.add_argument("--recheck", help="读快照并重新观测")
    parser.add_argument("--timeout", type=float, default=25.0)
    args = parser.parse_args()

    if args.from_db:
        snapshot_from_db(args.from_db, args.out)
    elif args.snapshot:
        snapshot(args.snapshot, args.out)
    elif args.recheck:
        recheck(args.recheck, args.out, args.timeout)
    else:
        parser.error("要么 --from-db / --snapshot，要么 --recheck")


if __name__ == "__main__":
    main()
