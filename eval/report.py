"""把 `oracle.py` 的输出算成可引用的数字：分类型准确率 + 置信区间 + 争议率。

## 三件人工标注做不到、这里必须做对的事

**1. 分母要写清楚。** oracle 有 90 天窗口，窗口内没人观测到的域名它不下结论
（`unobserved`）。这些人不进准确率的分母——但也不能悄悄丢掉，否则"准确率 100%"
可能只是"只算了 3 条"。报告里覆盖率单列。

**2. 分层抽样不能直接平均。** 库里 `alive` 占 85%，抽样时每类只取 150 条，
把五个比例简单平均会严重低估 `alive` 的权重。整体准确率要按
`w_c = N_c / n_c` 加权还原。

**3. "判对"要按类定义，不能一个口径套五类。** `blocked` 判对的证据是
"站活着但我们读不到"（`blocked_but_alive`），如果只认 `ok` 会把 `blocked`
全部算错——这正是原评估里最容易被误读的地方。

## 用法

    python eval/report.py --input eval/sample-2026-12-01.oracle.csv

## 置信区间

95% Wilson 区间。不用正态近似：`dead` 这类样本量小、比例靠近 1 或 0 时，
正态近似会给出超过 [0,1] 的区间。Wilson 不会。
"""

import argparse
import csv
import math
from collections import Counter, defaultdict
from pathlib import Path

# 每类"判对"的证据集合。键是系统判定，值是算判对的 relation。
CORRECT = {
    "alive": {"ok"},
    # 站活着但我们读不到，判 blocked 就是对的。这是 blocked 唯一的正面证据。
    "blocked": {"ok", "blocked_but_alive"},
    # transient 是"待观察"，不是终态。站活着说明这次没读到，记作"待观察"，
    # 不算判对也不算错判——单独统计，因为它连着 escalate 到 dead 的风险。
    "transient": {"ok"},
    "dead": {"ok"},
    # `parked` 现在能评估了：oracle 用 DNS 的 NS 记录判停放（NS 指向停放商）。
    # 但只有 `ok` 算验证通过——系统的 parked 定义包含"停用/挂起/默认页"
    # （`account_suspended`、`server_placeholder`），这类域名活着、NS 也不指向停放商，
    # oracle 会判 alive，落在 `parked_but_alive`。那是**口径差异不是错判**，
    # 报告里单列，不要混进准确率。
    "parked": {"ok"},
}

# oracle 没给结论的状态：不进分母。
NO_VERDICT = {"unobserved", "unknown"}

# 硬错判：真正会让下游做错事的两种。其余关系都是口径差异或待观察。
HARD_ERRORS = ("false_dead", "system_alive_domain_gone")


def is_correct(verdict, relation):
    """这一条算不算判对。

    单独抽出来是因为口径容易被改错：`blocked` 判对的证据是
    `blocked_but_alive`（站活着但我们读不到），如果只认 `ok`，`blocked`
    会全部算错——而那恰恰是原评估里最容易被误读的地方。
    """
    return relation in CORRECT.get(verdict, set())


def wilson(k, n, z=1.96):
    """95% Wilson 区间，返回 (低, 高)。"""
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, center - half), min(1.0, center + half))


def load(path):
    return list(csv.DictReader(Path(path).open(encoding="utf-8-sig")))


def main():
    parser = argparse.ArgumentParser(description="分类型准确率与置信区间")
    parser.add_argument("--input", required=True, help="oracle.py 的输出 CSV")
    parser.add_argument("--population", default="",
                        help="可选：库内各类总数，形如 alive=9816,dead=391，用于加权整体准确率")
    parser.add_argument("--target", type=float, default=0.02,
                        help="目标区间半宽（默认 0.02 = ±2pp），用于测算还差多少样本")
    args = parser.parse_args()

    rows = load(args.input)
    total = len(rows)

    by_class = defaultdict(list)
    for row in rows:
        by_class[row.get("stratum") or row.get("site_verdict") or ""].append(row)

    print(f"样本 {total} 条，来自 {args.input}")
    print()
    header = f"{'系统判定':<10}{'样本':>5}{'有结论':>7}{'判对':>6}{'准确率':>9}{'95% 区间':>18}{'覆盖率':>8}"
    print(header)
    print("-" * len(header))

    has_parking_channel = any(row.get("parking_state") for row in rows)
    stats = {}
    notes = []
    for verdict in ("alive", "blocked", "transient", "dead", "parked"):
        group = by_class.get(verdict) or []
        if not group:
            continue
        decided = [r for r in group if r.get("oracle_state") not in NO_VERDICT]
        hits = [r for r in decided if is_correct(verdict, r.get("relation"))]
        k, n = len(hits), len(decided)
        rate = k / n if n else 0.0
        low, high = wilson(k, n)
        stats[verdict] = {"total": len(group), "decided": n, "hits": k, "rate": rate}

        # `transient` 是中间态，不是终态判定，算"准确率"没有意义：
        # oracle 说站活着 = 别人读到了、我们没读到，这正是 transient 该有的样子，
        # 但也谈不上"判对了"。所以这一行不报准确率，只报"有多少站其实活着"——
        # 那是**风险指标**：再连续失败两次，`escalate` 会把它们判成 dead。
        if verdict == "transient":
            alive = sum(1 for r in decided if r.get("oracle_state") == "alive")
            rate_text = "待观察"
            ci_text = f"{alive}/{n} 站其实活着" if n else "—"
            cover = f"{n / len(group):.0%}" if group else "—"
            print(f"{verdict:<10}{len(group):>5}{n:>7}{'—':>6}{rate_text:>9}{ci_text:>18}{cover:>8}")
            continue

        # 旧口径的数据没有 NS 列，oracle 判不了停放。这时候报 0% 是冤枉系统。
        if verdict == "parked" and not has_parking_channel:
            rate_text = "—"
            ci_text = "旧数据无 NS 列"
            cover = f"{n / len(group):.0%}" if group else "—"
            print(f"{verdict:<10}{len(group):>5}{n:>7}{'—':>6}{rate_text:>9}{ci_text:>18}{cover:>8}")
            notes.append("parked 无法评估：这份数据是加 NS 通道之前的，oracle 判不了停放。")
            continue

        rate_text = f"{rate:.1%}" if n else "—"
        ci_text = f"{low:.1%} – {high:.1%}" if n else "—"
        cover = f"{n / len(group):.0%}" if group else "—"
        print(f"{verdict:<10}{len(group):>5}{n:>7}{k:>6}{rate_text:>9}{ci_text:>18}{cover:>8}")

    print()
    print("判对的口径：alive/dead 要求 oracle 结论一致；blocked 认「站活着但我们读不到」；")
    print("            parked 只认 NS 指向停放商（ok），「挂起/默认页」那类是口径差异。")
    print("            transient 不报准确率——它是中间态，只报「有多少站其实活着」这个风险指标。")
    for note in notes:
        print(f"注意：{note}")
    print()

    # 硬错判要按"系统为什么这么判"分开看。同样是 false_dead：
    #   - 系统原因是 `dns_nxdomain` → 域名没了却判死，oracle 说域名在 → 真误杀
    #   - 系统原因是 `http_404`     → 首页没了、域名还在、服务器也应答 → 口径差异
    # 不分开的话，"误杀率"会把两类完全不同的问题加在一起，看不出该改哪儿。
    hard = [row for row in rows if row.get("relation") in HARD_ERRORS]
    print(f"硬错判 {len(hard)} 条（{len(hard) / total:.1%}）")
    for row in hard:
        print(f"  {row.get('relation'):<26}{row.get('hostname'):<30}"
              f"系统={row.get('site_verdict')}({row.get('site_reason') or '—'})  "
              f"oracle={row.get('oracle_state')}")
    if hard:
        reasons = Counter()
        for row in hard:
            reasons[row.get("site_reason") or "—"] += 1
        summary = "，".join(f"{key} {value}" for key, value in reasons.most_common())
        print(f"  按系统判定原因：{summary}")
        if reasons.get("http_404"):
            print(f"  其中 http_404 有 {reasons['http_404']} 条：域名还在、服务器也应答，"
                  "只是那个地址没了。")
            print("  这类是口径差异（系统答「这个入口用不了」，oracle 答「站点还活着」），"
                  "不是把活站判死。")
    print()

    # 争议率：两个证人说法不一致的比例。人工盲标算的是"人和人是否一致"，
    # 这里算的是"通道和通道是否一致"，同一个问题的自动化版本。
    #
    # **按证据类分组，不能把五个通道当五个独立证人**：
    #   - 注册层（RDAP / NS）：官方数据库 + 实时 DNS，彼此独立于抓取
    #   - 爬虫层（Wayback / Common Crawl / urlscan）：都是爬虫，抓不到的东西
    #     都抓不到。三者同时"没记录"只能算一条证据，不是三条。
    # 所以冲突只在**跨类**之间才有信息量：同一类内部说法一致是必然的，不是验证。
    conflicts = []
    for row in rows:
        notes = []
        rdap = row.get("rdap_state") or ""
        dns = row.get("dns_status") or ""
        state = row.get("oracle_state") or ""
        parking = row.get("parking_state") or ""
        wayback_ok = (row.get("wayback_status") or "").startswith(("2", "3"))
        crawl_ok = (row.get("crawl_status") or "").startswith(("2", "3"))

        # 注册层内部：RDAP 和 DNS 打架，说明注册局数据有缺口或解析被劫持。
        if rdap == "not_found" and dns == "0":
            notes.append("RDAP 说没注册、DNS 却能解析")
        if rdap == "registered" and dns == "3":
            notes.append("RDAP 说注册着、DNS 是 NXDOMAIN")
        # 跨类：判死但爬虫层看到过内容。
        if state == "dead" and (wayback_ok or crawl_ok):
            notes.append("oracle 判死、爬虫层有 2xx/3xx")
        # 跨类：NS 说停放，但爬虫层抓到过正常内容。
        # （停放页本身也是 200，所以这条只提示"可能不是停放"，不定性。）
        if parking == "parking" and (wayback_ok or crawl_ok):
            notes.append("NS 指向停放商、爬虫层却抓到了内容")
        if notes:
            conflicts.append((row.get("hostname"), "；".join(notes)))
    print(f"跨类冲突 {len(conflicts)} 条（{len(conflicts) / total:.1%}）——"
          "这是人工盲标「评分者间不一致」的自动化对应物")
    print("  只在注册层 / 爬虫层 / 我们之间算冲突。同一类内部说法一致不算验证——")
    print("  Wayback 和 Common Crawl 都是爬虫，抓不到的东西都抓不到。")
    for host, note in conflicts[:10]:
        print(f"  {host:<34} {note}")
    if len(conflicts) > 10:
        print(f"  ……另 {len(conflicts) - 10} 条见 CSV")
    print()

    # 加权整体准确率（只有给了 population 才算，否则分层比例是假的）
    if args.population:
        pop = {}
        for pair in args.population.split(","):
            if "=" in pair:
                key, value = pair.split("=", 1)
                pop[key.strip()] = int(value)
        weighted_hits = weighted_n = 0.0
        for verdict, st in stats.items():
            # transient 是中间态，不进整体准确率：它没有"判对"的定义，
            # 硬塞进去等于把"待观察"当成"判错"。
            if verdict == "transient" or not st["decided"] or verdict not in pop:
                continue
            weight = pop[verdict] / st["decided"]
            weighted_hits += weight * st["hits"]
            weighted_n += weight * st["decided"]
        if weighted_n:
            overall = weighted_hits / weighted_n
            low, high = wilson(int(round(weighted_hits)), int(round(weighted_n)))
            print(f"加权整体准确率 {overall:.1%}（95% 区间 {low:.1%} – {high:.1%}，"
                  f"等价样本量 {weighted_n:.0f}）")
            print("  权重 = 库内该类总数 / 抽样数；transient 是中间态未计入；"
                  "parked 只认 NS 指向停放商，口径偏严。")
            print()

    # 还差多少样本：给一个能直接回答「要不要继续扩」的数。
    print(f"要把某一类的区间收到 ±{args.target:.0%}，该类的「有结论」样本需要：")
    for verdict, st in stats.items():
        if verdict == "transient" or not st["decided"]:
            continue
        p = st["rate"]
        need = math.ceil(1.96 ** 2 * p * (1 - p) / (args.target ** 2))
        gap = max(0, need - st["decided"])
        print(f"  {verdict:<10} 现在 {st['decided']:>4} 条，需要 {need:>4} 条，"
              f"{'已够' if gap == 0 else f'还差 {gap} 条'}")
    print()
    print("注：这是「有结论」的样本数。oracle 覆盖率约 70–80%，要凑够 N 条有结论的，")
    print("    实际抽样量要按覆盖率放大——扩样前先看上面那张表的覆盖率一列。")


if __name__ == "__main__":
    main()
