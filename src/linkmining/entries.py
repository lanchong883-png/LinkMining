"""站点性质判定与提交入口发现。

分类不能靠"哪个查询发现的"来定：`a1caresolutions.com` 从 "guest post sites list" 里
被找到，但它是个医疗企业站，首页只有 /about/、/medical-billing/、/contact-us/，根本
没有投稿入口。真正决定入口在哪的是**站点本身是什么**。

判定顺序是"先找入口，再定性质"，而不是反过来：性质的用途就是定位入口，先判性质再找
入口会在边界站点上两头落空。

两类概念不要混：
- 站点性质（site_kind）：forum / directory / editorial / corporate / docs / platform / unknown
- 机会类型（opportunity）：guest_post / directory_listing / forum_post / profile_link / none
"""

import re
from collections import Counter
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from .parsers import normalize_url

# ------------------------------------------------------------------ 论坛指纹

# 论坛引擎的路径指纹。比 "community" 字样可靠：`developers.google.com/community` 是
# 开发者社区入口，不是论坛；而 phpBB 的 ucp.php + viewtopic.php 组合几乎不会误判。
FORUM_FINGERPRINTS = (
    {"ucp.php", "viewtopic.php"},          # phpBB
    {"memberlist.php", "viewforum.php"},   # phpBB
    {"showthread.php", "member.php"},      # vBulletin
    {"threads", "members"},                # XenForo
)

# Discourse 用单字母路径：/u/<user>、/t/<topic>、/c/<category>。
DISCOURSE_SEGMENTS = {"u", "t", "c"}

# ------------------------------------------------------------------ 入口规则

ENTRY_RULES = {
    "guest_post": {
        "path": re.compile(
            r"/(write-for-us|write_for_us|writeforus|write-for-me|guest-post|guest-posts|guestpost|"
            r"guest-blog|contribute|submissions?|submit-(a-)?guest-post|"
            r"become-a-(guest-)?(author|contributor|blogger))",
            re.I,
        ),
        "anchor": re.compile(
            r"(write for us|write for me|guest post|guest article|contribute|"
            r"submit (a |your )?guest post|become a (guest )?(author|contributor|blogger))",
            re.I,
        ),
    },
    "directory_listing": {
        "path": re.compile(
            r"/(submit|add-listing|add-site|add-a-site|submit-site|submit-a-site|submit-your-site|"
            r"suggest|add-your-(business|site|listing|company|startup|product|tool)|"
            r"new-listing|list-your|list-your-business|get-listed|get-listing|"
            r"add-(business|company|startup|product))",
            re.I,
        ),
        "anchor": re.compile(
            r"(submit|add|list)\s+(a\s+|your\s+)?(site|website|listing|business|company|"
            r"startup|product|tool|url|resource|app|service)"
            r"|get (listed|a listing)",
            re.I,
        ),
    },
    "forum_post": {
        "path": re.compile(
            r"/(register|signup|sign-up|join|ucp\.php|member\.php|account/register|"
            r"user/register|members/register|create-account)",
            re.I,
        ),
        "anchor": re.compile(r"(register|sign ?up|join|create (an )?account)", re.I),
    },
    "profile_link": {
        "path": re.compile(
            r"/(register|signup|sign-up|join|create-account|create-an-account|"
            r"members/register|user/register|users/sign_up)",
            re.I,
        ),
        # "Get Started" 太泛：99designs 的 /web/get-started 是"开始下单"，不是注册。
        "anchor": re.compile(r"(register|sign ?up|create (an )?account|join)", re.I),
    },
}

# 营销/活动类注册，不是资源提交入口。
NOISE_ANCHOR = re.compile(
    r"(webinar|newsletter|subscribe|event|conference|podcast|demo|free trial|"
    r"download|whitepaper|ebook|course|log ?in|sign ?in|"
    # 文章标题常伪装成提交入口："How to Submit Your Website to ChatGPT"
    r"how to|guide to|tutorial|tips|ways to|steps to|what is)",
    re.I,
)
NOISE_PATH = re.compile(
    r"/(newsletter|webinars?|events?|podcast|subscribe|log-?in|sign-?in|checkout|cart)",
    re.I,
)

# 入口页应该短：文章页靠长 slug 或数字 ID 区分。
LONG_ID = re.compile(r"^\d{4,}$")


def _entry_shaped(path):
    """入口路径的形态校验：段数不超过 3，且不含文章 ID。"""
    parts = [p for p in path.split("/") if p]
    if len(parts) > 3:
        return False
    return not any(LONG_ID.match(part) for part in parts)

# 非机会站的性质特征。
DOCS_SEGMENT = re.compile(r"^/(docs?|apis?|reference|documentation|developers?|guides?|sdk)$", re.I)
EDITORIAL_SEGMENT = re.compile(
    r"^/(category|categories|author|authors|tag|tags|topics?|blog|articles?|posts?|news)$", re.I
)
CORPORATE_SEGMENT = re.compile(
    r"^/(about|contact|services?|solutions?|products?|pricing|team|careers?|case-stud)", re.I
)
# 分类广告/目录站的信号：有"发布广告/登记条目"这类动作，注册才有意义。
LISTING_SIGNAL = re.compile(
    r"(post (an? )?ad|place (an? )?ad|classified|add (a )?listing|list your|"
    r"submit (a )?(site|listing|business)|create (a )?listing)",
    re.I,
)


def _paths(soup, base_url):
    paths = []
    for anchor in soup.find_all("a", href=True):
        target = normalize_url(urljoin(base_url, anchor["href"].strip()))
        if not target:
            continue
        path = urlsplit(target).path or "/"
        if path != "/":
            paths.append(path.lower())
    return paths


def _segments(paths):
    counts = Counter()
    for path in paths:
        parts = [p for p in path.split("/") if p]
        if parts:
            counts[parts[0]] += 1
    return counts


def _is_forum(paths, soup):
    """论坛判定。

    绝不在整页 HTML 里做子串搜索：`"mybb"` 会命中 Google 页面里的 base64 乱码
    （`oa3mybb+rs4`）和 BBB 的字段名（`ismybbbredesignenabled`），把商家页判成论坛。
    只用 meta generator、明确的 DOM 标记和路径指纹。
    """
    generator = soup.find("meta", attrs={"name": "generator"})
    generator_text = (generator.get("content") or "").lower() if generator else ""
    if any(m in generator_text for m in ("phpbb", "xenforo", "vbulletin", "discourse", "bbpress", "mybb")):
        return True
    if soup.find(id="phpbb") or soup.find(id="discourse") or soup.find(attrs={"data-xf-init": True}):
        return True

    filenames = {p.rsplit("/", 1)[-1] for p in paths}
    for fingerprint in FORUM_FINGERPRINTS:
        if fingerprint <= filenames:
            return True

    # Discourse：/u/、/t/、/c/ 三种单字母路径同时成规模出现。
    segs = _segments(paths)
    if all(segs.get(s, 0) >= 3 for s in DISCOURSE_SEGMENTS):
        return True
    return False


def _score(anchor_text, path, rule):
    if NOISE_PATH.search(path) or NOISE_ANCHOR.search(anchor_text):
        return 0
    if not _entry_shaped(path):
        return 0
    path_hit = bool(rule["path"].search(path))
    anchor_hit = bool(rule["anchor"].search(anchor_text))
    if path_hit and anchor_hit:
        return 3
    if path_hit:
        return 2
    if anchor_hit:
        return 1
    return 0


def find_entry(html, base_url, opportunity, soup=None):
    """在页面链接里找指定机会类型的入口，返回 (url, score)。"""
    rule = ENTRY_RULES.get(opportunity)
    if not rule:
        return None, 0
    soup = soup or BeautifulSoup(html, "html.parser")
    best, best_score = None, 0
    for anchor in soup.find_all("a", href=True):
        text = anchor.get_text(" ", strip=True)[:120]
        target = normalize_url(urljoin(base_url, anchor["href"].strip()))
        if not target:
            continue
        score = _score(text, urlsplit(target).path or "/", rule)
        if score > best_score:
            best, best_score = target, score
    return best, best_score


def _has_listing_signals(paths, lowered_html):
    """注册入口是否意味着"能挂公开资料"，而不是普通的 SaaS 开户。"""
    if LISTING_SIGNAL.search(lowered_html[:200_000]):
        return True
    segs = _segments(paths)
    return any(segs.get(name, 0) >= 3 for name in ("ads", "classifieds", "listings", "directory"))


def _classify_without_entry(paths, lowered_html, soup, category, hostname=""):
    """没找到入口时，判断这站是不是根本没有外链机会。"""
    total = len(paths) or 1
    segs = _segments(paths)

    if _is_forum(paths, soup):
        return "forum"

    # 平台站先判：99designs 有 /categories 和 /blog，但真正的主体是 /designers 和
    # /profiles，先判 editorial 会把它误标成媒体站。
    if segs.get("profiles", 0) >= 5 or segs.get("designers", 0) >= 5 or segs.get("experts", 0) >= 5:
        return "platform"

    # 域名或标题自述为开发者/文档门户（如 developers.google.com）。
    title_zone = lowered_html[:8000]
    if re.search(r"(^|\.)(developers?|docs?|api)\.", hostname or ""):
        return "docs"
    if re.search(r"(api reference|documentation|developer (portal|docs|center))", title_zone):
        return "docs"
    docs = sum(n for seg, n in segs.items() if DOCS_SEGMENT.match(f"/{seg}"))
    if docs >= 3 and docs / total >= 0.25:
        return "docs"

    editorial = sum(n for seg, n in segs.items() if EDITORIAL_SEGMENT.match(f"/{seg}"))
    # 文章页必须落在内容栏目下：企业站的 /medical-billing/、/revenue-cycle-management/
    # 也是长 slug，只看 slug 长度会把医疗企业站误判成媒体站。
    article_slugs = sum(
        1
        for p in paths
        if re.match(r"^/(blog|news|articles?|posts?|insights|learn|guides?|resources)/", p)
        and len(p.rstrip("/").rsplit("/", 1)[-1]) >= 15
    )
    if (
        (editorial >= 5 and editorial / total >= 0.12)
        or segs.get("blog", 0) >= 5
        or (article_slugs >= 8 and article_slugs / total >= 0.1)
    ):
        return "editorial"

    corporate = sum(n for seg, n in segs.items() if CORPORATE_SEGMENT.match(f"/{seg}"))
    if corporate / total >= 0.3:
        return "corporate"

    return "unknown"


def discover(html, base_url, category=""):
    """返回 (site_kind, opportunity, entry_url, score)。

    先按机会类型的优先级找入口；找到就据入口反推站点性质。找不到再判断是否属于
    文档站/企业站/平台站这类本来就没有外链机会的站点。
    """
    soup = BeautifulSoup(html, "html.parser")
    paths = _paths(soup, base_url)
    lowered = html[:400_000].lower()

    # 论坛先判：论坛的"入口"是注册页，与目录/博客的提交页语义不同。
    # 非论坛站绝不能走 forum_post：`/signup` 是所有 SaaS 都有的通用注册路径，
    # 否则 buffer.com 这类工具站会被判成论坛。
    forum = _is_forum(paths, soup)
    order = ("forum_post", "profile_link") if forum else ("guest_post", "directory_listing", "profile_link")

    for opportunity in order:
        entry, score = find_entry(html, base_url, opportunity, soup=soup)
        if entry and score >= 2:
            if opportunity == "guest_post":
                kind = "editorial"
            elif opportunity == "directory_listing":
                kind = "directory"
            elif opportunity == "forum_post":
                kind = "forum"
            else:
                # 注册入口只有在站点本身是"可公开挂资料"的类型时才算机会；
                # 普通 SaaS 的 /signup 注册后没有外链价值。
                kind = "profile_site" if _has_listing_signals(paths, lowered) else "platform"
                if kind == "platform":
                    return kind, "none", None, 0
            return kind, opportunity, entry, score

    return _classify_without_entry(
        paths, lowered, soup, category, urlsplit(base_url).hostname or ""
    ), "none", None, 0
