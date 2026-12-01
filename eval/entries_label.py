"""把抽样里的每条入口抓一遍，把「判断需要看的东西」抽出来，并给一个建议标签。

## 它不做什么

**它不做最终判定。** 输出的 `suggested` 只是给标注者的起点，`label` 列留空等填。
把建议直接当真值，等于用同一套逻辑给自己打分——那正是 `plan.py` 当初被骂
「值得试」的原因：看起来像结论，其实没人核过。

## 它做什么

对每一条抓页面，抽出人眼判断时真正会看的三样东西：

- **标题与 h1**：页面自己说它是什么（"Write for Us" / "Submit your tool" / "Sign In"）
- **表单结构**：有几个 form、有没有 textarea、有没有 password、有没有上传
- **命中词**：正文里出现的投稿/提交/登录词，连同它所在的那一小段

`found` 模式抓 `entry_url`；`missed` 模式抓 `website_url`，并额外看首页里有没有指向
投稿页的链接——漏检常常是"入口在子页，我们只看首页"。

## 用法

    python eval/entries_label.py --mode found \
        --input eval/entries-found-2026-12-01.csv \
        --output eval/entries-found-2026-12-01.evidence.csv

    python eval/entries_label.py --mode missed \
        --input eval/entries-missed-2026-12-01.csv \
        --output eval/entries-missed-2026-12-01.evidence.csv

抓取复用 `linkmining.downloads.fetch`：robots.txt、超时、大小限制、SSRF 防护都是现成的。
并发默认 6，同一站点之间会隔开——别为了快把对方打挂。
"""

import argparse
import csv
import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from linkmining.downloads import CollectionError, fetch  # noqa: E402

# 判断时需要看的词。分能力是为了让建议标签有依据，不是让正则替人做决定。
SIGNALS = {
    "article": re.compile(
        r"\b(write for us|write-for-us|guest post|guest author|contribute|"
        r"submit (an )?article|become a contributor)\b", re.I),
    "directory": re.compile(
        r"\b(submit (your )?(site|website|tool|listing)|add (your )?(site|listing|tool)|"
        r"submit a (site|tool|listing)|get listed)\b", re.I),
    "product": re.compile(
        r"\b(submit (your )?(product|startup|tool|app)|launch|showcase|"
        r"feature your product)\b", re.I),
    "profile": re.compile(
        r"\b(create (your )?profile|member directory|public profile|"
        r"join (our )?(community|directory))\b", re.I),
    "forum": re.compile(
        r"\b(forum|discussion|new thread|post a topic|reply|community board)\b", re.I),
}
LOGIN = re.compile(r"\b(sign in|log in|login|register|create an account)\b", re.I)

FOUND_OUT = ["entry_id", "hostname", "capability", "entry_url", "anchor_text",
             "http_status", "page_title", "h1", "forms", "signals", "login_word",
             "suggested", "label", "note"]
MISSED_OUT = ["resource_id", "hostname", "website_url", "entry_status",
              "page_title", "h1", "forms", "candidate_links", "signals",
              "suggested", "capabilities_found", "note"]


def text_of(html):
    """去掉标签、脚本、样式，留可读文本。够用就行，不追求完美清洗。"""
    html = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", html)
    html = re.sub(r"(?s)<[^>]+>", " ", html)
    html = re.sub(r"&nbsp;|&amp;|&quot;|&#39;", " ", html)
    return re.sub(r"\s+", " ", html)


def first(pattern, html):
    match = re.search(pattern, html, re.I | re.S)
    if not match:
        return ""
    return re.sub(r"\s+", " ", match.group(1)).strip()[:120]


def form_summary(html):
    """有几个 form、有没有 textarea / password / file。这三个决定它是哪种表单。"""
    forms = len(re.findall(r"<form\b", html, re.I))
    if not forms:
        return "无 form"
    bits = [f"{forms} form"]
    if re.search(r"<textarea\b", html, re.I):
        bits.append("textarea")
    if re.search(r"type=[\"']?password", html, re.I):
        bits.append("password")
    if re.search(r"type=[\"']?file", html, re.I):
        bits.append("file")
    return " / ".join(bits)


def signals_in(text, limit=3):
    """哪些能力的词命中了，各带一小段上下文。"""
    hits = []
    for capability, pattern in SIGNALS.items():
        for match in pattern.finditer(text):
            start = max(0, match.start() - 40)
            end = min(len(text), match.end() + 40)
            hits.append(f"{capability}: …{text[start:end].strip()}…")
            break
    return " | ".join(hits[:limit])


def suggest(capability, forms, hits, title="", h1="", url=""):
    """建议标签。**只是起点，必须人核**。

    第一版把「表单里有 password」直接判成 `no`，结果 `ecommerceparadise.com/write-for-us/`
    被判错——那页标题写着 Write for Us，页脚有个登录框。反过来 `namepros.com/register/`
    因为正文里有 forum 一词被判成 `yes`，可它是注册页。所以信号按强弱分层：

    1. 标题 / h1 / URL 路径直接点名该能力 → `yes`（页面自己说的，最强）
    2. 标题或路径是注册登录 → `no`（那是账号步骤，不是入口）
    3. 只有正文命中 → `unclear`（正文提一句不等于这页能投）
    """
    where = f"{title} {h1} {url}".lower()
    cap_word = {
        "article": r"write[\s-]?for[\s-]?us|guest[\s-]?post|contribute",
        "directory": r"submit|add[\s-]?(your|a)[\s-]?(site|listing|tool)|directory",
        "product": r"submit[\s-]?(your[\s-]?)?(product|tool|app|startup)|launch|showcase",
        "profile": r"profile|member[\s-]?directory",
        "forum": r"forum|discussion|board|thread",
    }[capability]
    if re.search(cap_word, where):
        return "yes"
    if re.search(r"register|sign[\s-]?up|log[\s-]?in|sign[\s-]?in|account", where):
        return "no"
    if "for sale" in where or "domain is for sale" in where:
        return "no"
    if not forms or forms == "无 form":
        return "unclear" if hits else "no"
    if "password" in forms:
        return "no"
    return "unclear"


def fetch_page(url):
    try:
        page = fetch(url, robots=True, timeout=20)
    except CollectionError as error:
        return None, str(error)
    except Exception as error:  # noqa: BLE001 - 任何抓取异常都记原因，不中断整批
        return None, f"{type(error).__name__}: {error}"
    return page.body.decode("utf-8", "replace"), ""


def label_found(row):
    html, error = fetch_page(row["entry_url"])
    if html is None:
        return {**row, "http_status": row.get("http_status", ""), "page_title": "",
                "h1": "", "forms": "", "signals": "", "login_word": "",
                "suggested": "unclear", "label": "", "note": f"抓取失败：{error}"[:160]}
    title = first(r"<title[^>]*>(.*?)</title>", html)
    h1 = first(r"<h1[^>]*>(.*?)</h1>", html)
    text = text_of(html)
    forms = form_summary(html)
    hits = signals_in(text)
    return {**row, "page_title": title, "h1": h1, "forms": forms, "signals": hits,
            "login_word": "有" if LOGIN.search(text) else "",
            "suggested": suggest(row["capability"], forms, hits, title, h1, row["entry_url"]),
            "label": "", "note": ""}


def label_missed(row):
    html, error = fetch_page(row["website_url"])
    if html is None:
        return {**row, "page_title": "", "h1": "", "forms": "",
                "candidate_links": "", "signals": "", "suggested": "",
                "capabilities_found": "", "note": f"抓取失败：{error}"[:160]}
    title = first(r"<title[^>]*>(.*?)</title>", html)
    h1 = first(r"<h1[^>]*>(.*?)</h1>", html)
    text = text_of(html)
    hits = signals_in(text)
    # 首页里的投稿链接：漏检最常见的原因是入口在子页。
    links = set()
    for match in re.finditer(r"href=[\"']([^\"']+)[\"']", html, re.I):
        href = match.group(1)
        if re.search(r"(write-for-us|submit|contribute|add-your|guest-post|"
                     r"submit-tool|submit-site|advertise)", href, re.I):
            links.add(href if href.startswith("http") else f"{row['website_url'].rstrip('/')}/{href.lstrip('/')}")
    caps = sorted({cap for cap in SIGNALS if f"{cap}:" in hits})
    return {**row, "page_title": title, "h1": h1, "forms": form_summary(html),
            "candidate_links": " | ".join(sorted(links)[:5]),
            "signals": hits, "suggested": ",".join(caps),
            "capabilities_found": "", "note": ""}


def main():
    parser = argparse.ArgumentParser(description="入口样本证据抽取与建议标签")
    parser.add_argument("--mode", choices=["found", "missed"], required=True)
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--limit", type=int, help="只处理前 N 条（试跑用）")
    args = parser.parse_args()

    rows = list(csv.DictReader(Path(args.input).open(encoding="utf-8-sig")))
    if args.limit:
        rows = rows[:args.limit]

    worker = label_found if args.mode == "found" else label_missed
    fields = FOUND_OUT if args.mode == "found" else MISSED_OUT
    out = []
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for index, result in enumerate(pool.map(worker, rows), 1):
            out.append(result)
            if index % 20 == 0:
                print(f"  已抓 {index}/{len(rows)}", file=sys.stderr)

    with Path(args.output).open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(out)

    failed = sum(1 for row in out if (row.get("note") or "").startswith("抓取失败"))
    print(f"[{args.mode}] {len(out)} 条 → {args.output}")
    print(f"  抓取失败 {failed} 条（标为 unclear，不进精度分母）")
    if args.mode == "found":
        tally = {}
        for row in out:
            tally[row["suggested"]] = tally.get(row["suggested"], 0) + 1
        print(f"  建议标签分布：{json.dumps(tally, ensure_ascii=False)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
