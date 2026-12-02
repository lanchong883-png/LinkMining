"""链接验证（Phase 5）：一条已经发出去的链接，现在还在不在、算不算数。

前四个阶段回答的都是"能不能做"：入口在哪（Phase 3）、要不要钱（Phase 4）。
这个模块回答"做了有没有效"：

  - 来源页上这条链接还在吗（可能被删、被改成跳转）
  - href 指向哪里（可能被换成首页或推广页）
  - rel 里有没有 nofollow / sponsored / ugc——有的话这条外链基本没有价值
  - 链接最终落到哪个地址（重定向链）

一个页面上同一个目标可能出现多次（正文、页脚、作者卡），所以结果按"同页多链"存，
不是只取第一条：多链里完全可能一条 dofollow、一条 nofollow，只看第一条会得出相反的结论。
"""

import re
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from . import downloads
from .parsers import normalize_url
from .parsers import text as decode_text

# rel 里出现这些值就说明链接被标记过，搜索引擎不传递权重。
DISCOUNTED_REL = {"nofollow", "sponsored", "ugc"}


@dataclass
class LinkMatch:
    """来源页上的一条匹配链接。"""

    href: str
    url: str
    rel: list[str]
    anchor_text: str
    dofollow: bool
    discounted: list[str] = field(default_factory=list)


@dataclass
class LinkCheck:
    """一次链接验证的结果。"""

    source_url: str
    target_url: str
    found: bool = False
    matches: list[LinkMatch] = field(default_factory=list)
    source_status: int | None = None
    target_status: int | None = None
    target_final_url: str | None = None
    target_redirects: tuple[str, ...] = ()
    error: str | None = None          # 来源页抓取失败
    target_error: str | None = None   # 目标地址抓取失败

    @property
    def dofollow_count(self):
        return sum(1 for match in self.matches if match.dofollow)

    @property
    def best(self):
        """优先返回 dofollow 的那条，全被标记时返回第一条。"""
        for match in self.matches:
            if match.dofollow:
                return match
        return self.matches[0] if self.matches else None

    @property
    def verdict(self):
        """链接本身的结论，只看"在不在"和"算不算数"。

        目标站抓不到（403、超时）不影响这个结论——链接确实挂在来源页上，
        这是两件事，分开记在 target_error 里。
        """
        if not self.found:
            return "unreachable" if self.error else "missing"
        if self.dofollow_count:
            return "dofollow"
        return "nofollow"

    @property
    def destination(self):
        """链接落点是否可访问，和链接本身是否存在分开判断。"""
        if not self.found:
            return None
        if self.target_error:
            return self.target_error
        return "ok" if self.target_status == 200 else f"http_{self.target_status}"

    def evidence(self):
        return {
            "link_count": len(self.matches),
            "dofollow_count": self.dofollow_count,
            "rel_values": sorted({value for match in self.matches for value in match.rel}),
            "hrefs": [match.href for match in self.matches][:10],
            "anchor_texts": [match.anchor_text for match in self.matches][:10],
            "target_redirects": list(self.target_redirects),
            "destination": self.destination,
        }


def _rel_tokens(anchor):
    """rel 可能是空格分隔的字符串，也可能是 bs4 拆好的列表；两种都要认。"""
    raw = anchor.get("rel")
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = re.split(r"[\s,]+", raw)
    else:
        parts = list(raw)
    return [part.strip().lower() for part in parts if part and part.strip()]


def _identity(url):
    """匹配用的身份：host + path。查询串和锚点不参与——带 utm 的链接还是同一条链接。"""
    parsed = urlsplit(url)
    return parsed.netloc.lower(), (parsed.path or "/").rstrip("/") or "/"


def find_links(html, base_url, target_url):
    """在页面里找指向目标地址的链接，返回全部匹配（同页多链）。"""
    target = normalize_url(target_url)
    if not target:
        return []
    target_identity = _identity(target)
    soup = BeautifulSoup(html, "html.parser")
    matches = []
    for anchor in soup.find_all("a", href=True):
        # bs4 的类型里属性值可能是多值列表（`class`/`rel` 那类），`href` 实际永远是单个
        # 字符串；这里显式窄化，免得 `.strip()` 被当成"列表没有 strip"。
        raw_href = anchor["href"]
        href = (raw_href if isinstance(raw_href, str) else " ".join(raw_href)).strip()
        resolved = normalize_url(urljoin(base_url, href))
        if not resolved or _identity(resolved) != target_identity:
            continue
        rel = _rel_tokens(anchor)
        discounted = sorted(set(rel) & DISCOUNTED_REL)
        matches.append(LinkMatch(
            href=href[:500],
            url=resolved,
            rel=rel,
            anchor_text=anchor.get_text(" ", strip=True)[:200],
            dofollow=not discounted,
            discounted=discounted,
        ))
    return matches


def verify_link(source_url, target_url, timeout=10, follow_target=True):
    """验证来源页上有没有指向目标的链接，并给出 rel 与落点。

    抓取失败不抛异常：批量验证时一条失败不该中断整批，结果里带 error 就行。
    """
    check = LinkCheck(source_url=source_url, target_url=target_url)
    try:
        page = downloads.fetch(source_url, robots=True, timeout=timeout)
    except downloads.CollectionError as error:
        check.error = error.code or type(error).__name__
        return check
    check.source_status = page.status
    try:
        html = decode_text(page.body)
    except (UnicodeError, ValueError):
        check.error = "decode_failure"
        return check
    # 来源页可能自己跳转过，相对链接要按最终地址解析。
    check.matches = find_links(html, page.url or source_url, target_url)
    check.found = bool(check.matches)
    if not (follow_target and check.found):
        return check
    # 链接存在时再看它落到哪里：被重定向到首页或推广页，等于这条外链失效。
    try:
        landing = downloads.fetch(check.matches[0].url, robots=True, timeout=timeout)
    except downloads.CollectionError as error:
        check.target_error = error.code or type(error).__name__
        return check
    check.target_status = landing.status
    check.target_final_url = landing.url
    check.target_redirects = landing.redirects
    return check
