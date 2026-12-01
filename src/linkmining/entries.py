"""站点性质判定与提交入口发现。

分类不能靠"哪个查询发现的"来定：`a1caresolutions.com` 从 "guest post sites list" 里
被找到，但它是个医疗企业站，首页只有 /about/、/medical-billing/、/contact-us/，根本
没有投稿入口。真正决定入口在哪的是**站点本身是什么**。

判定顺序是"先判性质（作为提示），再按能力找入口，再用命中的能力反推性质"。只按路径找
入口会把文章标题、营销页、通用注册页当成入口；先判性质再找入口，又会在边界站点（企业站
带博客、平台带社区）上判错。

## 两类机会，判定逻辑不同

**投稿类**（在别人的站上留下内容）看路径，因为入口路径很有特征：
    article    发表文章      /write-for-us、/contribute
    directory  提交目录条目  /submit、/add-listing、/get-listed
    product    发布产品      /submit-product、/launch
    forum      论坛发帖      ucp.php?mode=register、/signup

**自建类**（在平台上创建自己的内容）必须看锚文本，因为 `/signup` 是所有站都有的：
    blog       新建博客      "start your blog"、"create a blog"
    page       新建网页      "create a page"、"build a website"
    promo      新建宣传材料  "create a design"、"make a poster"
    profile    建个人资料    "create your profile"、"member directory"

**自建类还要求这站真是平台**（`PLATFORM_CAPABILITIES`）：测评页和联盟页到处写着
"Create a free website"，那是广告文案，不是这个站提供的能力。

**comment**（发表评论）无法从首页判定：评论区在具体文章页上。首页只能确认"这站有博客
系统"，所以标记能力但不算找到入口。
"""

import hashlib
import json
import re
from collections import Counter
from html import unescape
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from .parsers import normalize_url

# ------------------------------------------------------------------ 论坛指纹

# 论坛引擎的路径指纹。绝不在整页 HTML 里搜引擎名：`"mybb"` 会命中 Google 页面里的
# base64 乱码（`oa3mybb+rs4`）和 BBB 的字段名（`ismybbbredesignenabled`）。
FORUM_FINGERPRINTS = (
    {"ucp.php", "viewtopic.php"},          # phpBB
    {"memberlist.php", "viewforum.php"},   # phpBB
    {"showthread.php", "member.php"},      # vBulletin
    {"threads", "members"},                # XenForo
)

# Discourse 用单字母路径：/u/<user>、/t/<topic>、/c/<category>。
DISCOURSE_SEGMENTS = {"u", "t", "c"}

# ------------------------------------------------------------------ 入口规则

# 路径片段必须在这里收尾，不能继续接字母。`/wiki/Joint-stock_company` 曾经命中 `/join`，
# 于是维基百科的词条被判成"可以建资料"。连字符和下划线算收尾：`/register-institute`
# 是一个真的资料注册页。
TOKEN_END = r"(?=[/?#._-]|$)"

# 内容区路径（`/blog/...`）默认是文章，不是入口。除非路径里点名了投稿动作。
ARTICLE_PATH_DENY = re.compile(
    r"^/(blog|news|articles?|insights|resources|guides|learn|stories|help|docs|support|compare)/",
    re.I,
)
ARTICLE_STRONG = re.compile(
    r"(write-for-us|write_for_us|guest-post|guestpost|contribute|submission-form|"
    r"become-a-(guest-)?(author|contributor))",
    re.I,
)

# phpBB / vBulletin 的 `ucp.php`、`member.php` 不带 mode=register 时是控制面板或登录页。
REGISTER_QUERY = re.compile(r"(mode|action)=(register|signup)", re.I)
FORUM_SCRIPT = re.compile(r"/(ucp|member)\.php$", re.I)

ENTRY_RULES = {
    "article": {
        "path": re.compile(
            r"/(write-for-us|write_for_us|writeforus|write-for-me|guest-post|guest-posts|guestpost|"
            r"guest-blog-post|guest-blogging-form|contribute|submissions?|submit-(a-)?guest-post|"
            r"become-a-(guest-)?(author|contributor|blogger))",
            re.I,
        ),
        "anchor": re.compile(
            r"(write for us|write for me|guest post|guest article|contribute|"
            r"submit (a |your )?guest post|become a (guest )?(author|contributor|blogger))",
            re.I,
        ),
        "self_serve": False,
    },
    "directory": {
        "path": re.compile(
            r"/(submit(?=[/?#.]|$)|add-listing|add-site|add-a-site|submit-site|submit-a-site|"
            r"submit-your-site|"
            # `suggest` 要卡边界：`/forums/suggestions-feedback`、`/api/suggested-posts`、
            # `/suggestions-for-datasets` 都是论坛帖或文档页，不是提交入口。
            r"suggest(?=[/?#._-]|$)|add-your-(business|site|listing|company|startup|product|tool)|"
            r"new-listing|list-your|list-your-business|get-listed|get-listing|"
            r"add-(business|company|startup|product))",
            re.I,
        ),
        "anchor": re.compile(
            r"(submit|add|list)\s+(a\s+|your\s+)?(site|website|listing|business|company|"
            r"startup|product|tool|url|resource|app|service)"
            r"|get (listed|a listing)"
            r"|(post|place)\s+(an?\s+)?ad"
            r"|add\s+a\s+listing",
            re.I,
        ),
        "self_serve": False,
    },
    "product": {
        # `launch`、`submit` 必须卡边界：`/launch-day` 是模板页，
        # `/submitting-your-files/` 是帮助文档，都不是发布入口。
        "path": re.compile(
            r"/(submit-(a-)?(product|startup|app|tool)|launch(?=[/?#.]|$)|launchpad(?=[/?#.]|$)|"
            r"submit(?=[/?#.]|$)|add-product)",
            re.I,
        ),
        "anchor": re.compile(
            r"(submit|launch|list)\s+(a\s+|your\s+)?(product|startup|app|tool|project|service)"
            r"|launch your",
            re.I,
        ),
        "self_serve": False,
    },
    "forum": {
        "path": re.compile(
            r"/(register|signup|sign-up|join|ucp\.php|member\.php|account/register|"
            r"user/register|members/register|create-account)" + TOKEN_END,
            re.I,
        ),
        "anchor": re.compile(r"(register|sign ?up|join|create (an )?account)", re.I),
        "self_serve": False,
    },
    "profile": {
        "path": re.compile(
            r"/(register|signup|sign-up|join|create-account|create-an-account|"
            r"members/register|user/register|users/sign_up)" + TOKEN_END,
            re.I,
        ),
        # 资料类入口必须靠锚文本：`/register`、`/signup` 每个 SaaS 都有。
        # huggingface.co/join、jsonbin.io/create-account、sproutsocial.com/signup 全是
        # 产品开户，不是外链机会。只有锚文本点名"资料/会员目录"才算数。
        #
        # 2026-12-01 收紧了三个口子，都是抽样量出来的（见 docs/entry-evaluation.md）：
        #   1. 原来 `(member|business|vendor|company)\s+directory` 不带动词，
        #      导航里任何一条 "Business Directory" 都命中，81 条 profile 里 7 条是这种。
        #   2. 原来 `join (our|the) (community|directory|network)` 把社区页当成建资料，
        #      又占 10 条——"Join our community" 是订阅，不是挂资料。
        #   3. 目录站上 `listing_site` 会把 self_serve 关掉、只凭 `/signup` 路径判 profile，
        #      再占 25 条。那批 URL 的注册页 `directory` 能力已经收了，profile 重复抢一遍
        #      只会让 profile 精度归零。现在不管什么站，profile 都只认锚文本。
        # 另外 "Get Listed" 不收：它是提交条目，归 directory。两边都收就是同一个 URL
        # 记两次，问「这个站有几个入口」时会算重。
        "anchor": re.compile(
            r"(create|make|set\s+up|build|add|list|submit)\s+"
            r"(your\s+|a\s+|an\s+)?(free\s+)?"
            r"(member\s+|business\s+|vendor\s+|company\s+|supplier\s+)?"
            r"(profile|listing|company|business)\b"
            r"|(create|add|list)\s+yourself\b",
            re.I,
        ),
        "self_serve": True,
    },
    "blog": {
        "path": re.compile(r"/(signup|sign-up|register|new|create|start|get-started)", re.I),
        "anchor": re.compile(
            r"(start (your |a )?(own )?blog|create (a |your )?blog|start writing|"
            r"start (your )?site|begin (your )?blog)",
            re.I,
        ),
        "self_serve": True,
    },
    "page": {
        "path": re.compile(r"/(signup|sign-up|register|new|create|start|get-started|build)", re.I),
        "anchor": re.compile(
            r"create\s+(a\s+|your\s+|a\s+free\s+|your\s+free\s+)?(page|site|website|landing page)"
            r"|build\s+(a\s+)?(website|site)|make\s+(a\s+)?(website|site)"
            r"|start building|create your free",
            re.I,
        ),
        "self_serve": True,
    },
    "promo": {
        "path": re.compile(r"/(signup|sign-up|register|create|design|templates?|start)", re.I),
        "anchor": re.compile(
            r"create\s+(a\s+|your\s+|a\s+free\s+)?(design|poster|banner|flyer|presentation|graphic|video|logo)"
            r"|start designing|make\s+(a\s+)?(poster|design)|design your",
            re.I,
        ),
        "self_serve": True,
    },
}

# 已知平台的能力，直接判定。这些站的"入口"是产品自身的创建流程，通用规则抓不准。
PLATFORM_CAPABILITIES = {
    "medium.com": ["blog", "article"],
    "wordpress.com": ["blog"],
    "blogger.com": ["blog"],
    "tumblr.com": ["blog"],
    "substack.com": ["blog", "article"],
    "ghost.org": ["blog"],
    "wix.com": ["blog", "page"],
    "weebly.com": ["blog", "page"],
    "squarespace.com": ["blog", "page"],
    "linktr.ee": ["page"],
    "about.me": ["page", "profile"],
    "notion.so": ["page"],
    "notion.site": ["page"],
    "sites.google.com": ["page"],
    "carrd.co": ["page"],
    "bio.link": ["page"],
    "canva.com": ["promo"],
    "slideshare.net": ["promo"],
    "issuu.com": ["promo"],
    "prezi.com": ["promo"],
    "producthunt.com": ["product"],
    "betalist.com": ["product", "directory"],
    "alternativeto.net": ["product", "directory"],
    "saashub.com": ["product", "directory"],
    "crunchbase.com": ["product", "profile"],
    "g2.com": ["profile"],
    "stackoverflow.com": ["forum", "profile"],
    "reddit.com": ["forum", "comment"],
    "quora.com": ["forum", "comment"],
    "dev.to": ["article", "comment", "profile"],
    "hashnode.com": ["article", "blog"],
}

# 营销/活动类注册，不是内容创建入口。
NOISE_ANCHOR = re.compile(
    r"(webinar|newsletter|subscribe|event|conference|podcast|demo|free trial|"
    r"download|whitepaper|ebook|course|log ?in|sign ?in|"
    # 政府站 CMS 模板的固定文案："Create a Website Account" 是开后台账号
    r"create (a |an |your )?(website |free )?account|"
    # 文章标题常伪装成提交入口："How to Submit Your Website to ChatGPT"
    r"how to|guide to|tutorial|tips|ways to|steps to|what is)",
    re.I,
)
NOISE_PATH = re.compile(
    r"/(newsletter|webinars?|events?|podcast|subscribe|log-?in|sign-?in|checkout|cart)",
    re.I,
)
# 论坛/门户的登录地址常常和注册地址同一个文件，只差查询参数：
# `/forum/member.php?action=login` 不能算注册入口。
LOGIN_QUERY = re.compile(r"(?:^|&)(?:action|do|mode|view)=(?:login|signin|sign_in)(?:&|$)", re.I)

# 入口页应该短：文章页靠长 slug 或数字 ID 区分。
LONG_ID = re.compile(r"^\d{4,}$")

# 非机会站的性质特征。
DOCS_SEGMENT = re.compile(r"^/(docs?|apis?|reference|documentation|developers?|guides?|sdk)$", re.I)
EDITORIAL_SEGMENT = re.compile(
    r"^/(category|categories|author|authors|tag|tags|topics?|blog|articles?|posts?|news)$", re.I
)
CORPORATE_SEGMENT = re.compile(
    r"^/(about|contact|services?|solutions?|products?|pricing|team|careers?|case-stud)", re.I
)
# 分类广告/目录站的信号：有"发布广告/登记条目"这类动作，注册才有意义。
# 注意 `list your` 必须带宾语——裸的 "list your" 出现在任何营销文案里，
# agencyspotter.com 与 alltrails.com 都因此被当成列表站。
LISTING_SIGNAL = re.compile(
    r"(post (an? )?ad|place (an? )?ad|add (a )?listing|create (a )?listing|"
    r"submit (a )?(site|listing|business)|"
    r"list your (business|agency|site|company|listing|property|service|product|tool))",
    re.I,
)
# 博客/评论系统特征：只能说明"可能有评论区"，入口在具体文章页。
COMMENT_SIGNAL = re.compile(
    r"(wp-comments|comment-form|comment_form|disqus|isso|utterances|giscus|"
    r'id="respond"|leave a comment|post a comment)',
    re.I,
)

# 结构上不提供外链入口的站点性质。只有这些才允许放弃资源。
NO_OPPORTUNITY_KINDS = {"corporate", "docs", "platform"}

# 主能力优先级：能发长文 > 能发产品 > 能提交目录 > 论坛 > 资料 > 自建。
CAPABILITY_ORDER = ("article", "product", "directory", "forum", "profile", "blog", "page", "promo", "comment")

# 内容投放类能力：文档站/企业站即使有注册入口，也只可能通过这些方式产生外链。
CONTENT_CAPABILITIES = {"article", "directory", "product"}

# 自建类能力：只有平台站才真的提供。营销页、测评页、联盟页到处写着
# "Create a free website"，那是广告文案，不是这个站的能力。
SELF_SERVE_CAPABILITIES = {"blog", "page", "promo"}


def _entry_shaped(path):
    """入口路径的形态校验：段数不超过 3，且不含文章 ID。"""
    parts = [p for p in path.split("/") if p]
    if len(parts) > 3:
        return False
    return not any(LONG_ID.match(part) for part in parts)


# 账号步骤：注册、登录、建账号。这些 URL 不是投稿页，是投稿之前的门槛。
# 库里 54 条入口落在这类地址上——论坛的 `ucp.php?mode=register` 注册完才能发帖，
# `weebly.com/signup` 干脆就是建站注册，和留外链没关系。混在一起会让人白跑。
ACCOUNT_STEP = re.compile(
    r"^/(signup|sign-?up|register|registration|join|login|log-?in|signin|sign-?in"
    r"|create-account|create_account|account/create|user/register|users/sign_up)(/|$)"
    r"|/(ucp|member|profile)\.php$"
    r"|/wp-login\.php$",
    re.I,
)


def is_account_step(url):
    """这个 URL 是不是注册/登录这类账号步骤，而不是投稿页。

    只看路径，不看查询串里的 `mode=register`——查询串会被归一化丢掉一部分，
    而且 `member.php?action=register` 的路径本身已经说明问题。
    """
    if not url:
        return False
    path = urlsplit(url).path or "/"
    return bool(ACCOUNT_STEP.search(path))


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
    """论坛判定。只用 meta generator、明确的 DOM 标记和路径指纹。"""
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

    segs = _segments(paths)
    if all(segs.get(s, 0) >= 3 for s in DISCOURSE_SEGMENTS):
        return True
    return False


# 浏览/检索页不是入口。`/members/index.asp?sort=A` 是会员名录第一页，
# `/directory-search-results` 是搜索结果，`/u/hasan` 是别人的资料页——
# 它们的锚文本常常写着 "member directory"，于是被当成"能挂资料"的证据。
BROWSE_PATH = re.compile(
    r"(/(members?|people|users?|u|profiles?)(/|$)|/directory-search|search-results|/browse)",
    re.I,
)
# 这些词说明路径本身是注册/提交动作，即使落在 /members 下面也是入口。
ENTRY_ACTION = re.compile(r"(register|sign-?up|join|create|submit|add|new)", re.I)

# 文件不是入口。`embedsocial.com/blog/submit-guest-post.md` 是仓库里的 Markdown 文档。
FILE_PATH = re.compile(r"\.(md|markdown|txt|json|csv|tsv|xml|ya?ml|pdf|zip)$", re.I)


def _score(anchor_text, path, rule, query=""):
    if path in ("", "/"):
        # 首页不是入口。把首页记成 submission_url，等于没有入口。
        return 0
    if NOISE_PATH.search(path) or NOISE_ANCHOR.search(anchor_text) or LOGIN_QUERY.search(query):
        return 0
    if not _entry_shaped(path) or FILE_PATH.search(path):
        return 0
    if BROWSE_PATH.search(path) and not ENTRY_ACTION.search(path):
        return 0
    # 内容区下的页面默认是文章，对所有能力都成立：`/blog/online-wedding-vendor-directory`
    # 是一篇讲供应商名录的文章，它的锚文本写着 "vendor directory"，会命中 profile。
    if ARTICLE_PATH_DENY.search(path) and not ARTICLE_STRONG.search(path):
        return 0
    if FORUM_SCRIPT.search(path) and not REGISTER_QUERY.search(query):
        return 0
    path_hit = bool(rule["path"].search(path))
    anchor_hit = bool(rule["anchor"].search(anchor_text))
    if rule.get("self_serve"):
        # 自建类必须靠锚文本：`/signup` 是每个 SaaS 都有的，凭它不能断定能建博客。
        if path_hit and anchor_hit:
            return 3
        return 2 if anchor_hit else 0
    if path_hit and anchor_hit:
        return 3
    if path_hit:
        return 2
    if anchor_hit:
        return 1
    return 0


def _same_site(target_host, page_host):
    """入口必须在本站。

    `ahrefs.com` 首页有个链接指向 `signin.letaido.com/sign-up`（广告/联盟跳转），锚文本
    "Sign Up"，路径 `/sign-up`——两条规则都命中，会被当成 ahrefs 的注册入口。但它根本不在
    这个站上，投过去也没有意义。
    """
    if not target_host or not page_host:
        return False
    return (
        target_host == page_host
        or target_host.endswith("." + page_host)
        or page_host.endswith("." + target_host)
    )


def find_entry(html, base_url, capability, soup=None, rule=None):
    """在页面链接里找指定能力的入口。

    返回 (url, score, anchor_text, matched_path)。后两项是证据：判定这条链接是入口的依据，
    存进 resource_entries.evidence 之后，结论可以回溯到具体锚文本和路径规则，
    而不是只留一句"首页发现入口"。
    """
    rule = rule or ENTRY_RULES.get(capability)
    if not rule:
        return None, 0, "", ""
    soup = soup or BeautifulSoup(html, "html.parser")
    page_host = (urlsplit(base_url).hostname or "").removeprefix("www.")
    best, best_score, best_text, best_path = None, 0, "", ""
    for anchor in soup.find_all("a", href=True):
        text = anchor.get_text(" ", strip=True)[:120]
        target = normalize_url(urljoin(base_url, anchor["href"].strip()))
        if not target:
            continue
        target_host = (urlsplit(target).hostname or "").removeprefix("www.")
        if not _same_site(target_host, page_host):
            continue
        parsed = urlsplit(target)
        score = _score(text, parsed.path or "/", rule, parsed.query)
        if score > best_score:
            best, best_score = target, score
            best_text, best_path = text, parsed.path or "/"
    return best, best_score, best_text, best_path


def _classify_without_entry(paths, lowered_html, soup, category, hostname=""):
    """没找到入口时，判断这站是什么性质。"""
    total = len(paths) or 1
    segs = _segments(paths)

    # 域名自述为文档站，优先于论坛判定：docs.appgoat.ai 上有 "Create a free account"
    # 指向 dash.appgoat.ai，那是产品注册，不是这个站的外链机会。
    if re.search(r"(^|\.)(developers?|docs?|api)\.", hostname or ""):
        return "docs"

    if _is_forum(paths, soup):
        return "forum"

    # 平台站先判：99designs 有 /categories 和 /blog，但主体是 /designers 和 /profiles。
    if segs.get("profiles", 0) >= 5 or segs.get("designers", 0) >= 5 or segs.get("experts", 0) >= 5:
        return "platform"

    title_zone = lowered_html[:8000]
    if re.search(r"(api reference|documentation|developer (portal|docs|center))", title_zone):
        return "docs"
    docs = sum(n for seg, n in segs.items() if DOCS_SEGMENT.match(f"/{seg}"))
    if docs >= 3 and docs / total >= 0.25:
        return "docs"

    editorial = sum(n for seg, n in segs.items() if EDITORIAL_SEGMENT.match(f"/{seg}"))
    # 文章页必须落在内容栏目下：企业站的 /medical-billing/ 也是长 slug。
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


def _has_listing_signals(paths, lowered_html=""):
    """注册入口是否意味着"能挂公开条目"，而不是普通的 SaaS 开户。"""
    if lowered_html and LISTING_SIGNAL.search(lowered_html[:200_000]):
        return True
    segs = _segments(paths)
    return any(segs.get(name, 0) >= 3 for name in ("ads", "classifieds", "listings", "directory"))


def _kind_for(capability, paths, soup):
    if capability == "article":
        return "editorial"
    if capability in {"product", "directory"}:
        return "directory"
    if capability == "forum":
        return "forum"
    if capability in {"blog", "page", "promo"}:
        return "platform"
    if capability == "comment":
        return "editorial"
    if _is_forum(paths, soup):
        return "forum"
    return "profile_site"


# 深挖：首页没有入口时，这些路径的页面最可能藏着投稿/提交入口。
# 只用来挑选二次抓取的目标，最终仍要靠入口页自己的表单或语义确认。
CRAWL_PATH = re.compile(
    r"/(contact|contact-us|about|about-us|write-for-us|write_for_us|contribute|"
    r"submit|submission|submissions|advertise|advertising|guest-post|guest-posts|"
    r"partner|partners|resources?|links?|directory|community|press|media-kit|"
    r"add-listing|get-listed|list-your)",
    re.I,
)


def crawl_targets(html, base_url, limit=4):
    """首页找不到入口时，挑几个最值得二次抓取的子页。

    投稿入口几乎都挂在页脚，所以 footer 里的链接优先；不够再从全页导航补。
    正文里的 "write for us" 多半是文章标题，靠 `_entry_shaped` 和内容区禁区过滤。
    """
    soup = BeautifulSoup(html, "html.parser")
    page_host = (urlsplit(base_url).hostname or "").removeprefix("www.")

    def collect(zones):
        picked = []
        for zone in zones:
            for anchor in zone.find_all("a", href=True):
                target = normalize_url(urljoin(base_url, anchor["href"].strip()))
                if not target:
                    continue
                parsed = urlsplit(target)
                host = (parsed.hostname or "").removeprefix("www.")
                if not _same_site(host, page_host):
                    continue
                path = parsed.path or "/"
                if path == "/" or FILE_PATH.search(path):
                    continue
                if not CRAWL_PATH.search(path) or not _entry_shaped(path):
                    continue
                if ARTICLE_PATH_DENY.search(path) and not ARTICLE_STRONG.search(path):
                    continue
                picked.append(target)
        return picked

    footer = soup.find_all("footer") + soup.find_all(attrs={"role": "contentinfo"})
    targets = []
    for target in collect(footer) + collect([soup]):
        if target not in targets:
            targets.append(target)
        if len(targets) >= limit:
            break
    return targets


SITEMAP_LOC = re.compile(r"<loc>\s*([^<\s]+)\s*</loc>", re.I)

# sitemap 只给 URL 不给锚文本，所以只认路径首段。`/write-for-us/` 是投稿页，
# `/buzz/the-advertising-paradox/` 是文章——关键词出现在中间一律不算。
SITEMAP_ENTRY_PATH = re.compile(
    r"^/(write-for-us|write_for_us|writeforus|contribute|guest-post|guest-posts|guest-posting|"
    r"advertise|advertising|submit|submission|submissions|submit-guest-post|add-listing|"
    r"get-listed|list-your|partner-with-us)(/|$)",
    re.I,
)


def capability_for_path(path):
    """按路径判断能力。sitemap 这类没有锚文本的场景只能靠路径。"""
    for name, rule in ENTRY_RULES.items():
        if rule["path"].search(path):
            return name
    return "article"


def sitemap_is_index(xml_text):
    return "<sitemapindex" in xml_text[:2000].lower()


def sitemap_children(xml_text, limit=3):
    """sitemapindex 的子 sitemap，页面类优先——文章类 sitemap 里几乎不会有投稿页。"""
    locs = [normalize_url(unescape(raw)) for raw in SITEMAP_LOC.findall(xml_text)]
    locs = [url for url in locs if url]
    locs.sort(key=lambda url: 0 if "page" in url.lower() else 1)
    return locs[:limit]


def sitemap_candidates(xml_text, base_url, limit=4):
    """从 sitemap 里挑投稿类页面。"""
    page_host = (urlsplit(base_url).hostname or "").removeprefix("www.")
    picked = []
    for raw in SITEMAP_LOC.findall(xml_text):
        target = normalize_url(unescape(raw))
        if not target:
            continue
        parsed = urlsplit(target)
        host = (parsed.hostname or "").removeprefix("www.")
        if not _same_site(host, page_host):
            continue
        if not SITEMAP_ENTRY_PATH.search(parsed.path or "/"):
            continue
        if target not in picked:
            picked.append(target)
        if len(picked) >= limit:
            break
    return picked


def _collect(html, base_url, category=""):
    """收集站内所有候选入口。

    返回 (kind_hint, found, ranked, paths, soup)：
      found  {capability: (url, score, anchor_text, matched_path)}，只含真的拿到 URL 的候选
      ranked 按证据强度排好序的 [(capability, 同上四元组), ...]

    一个站同时有 /write-for-us、/submit、/register 是常态。这些入口分属不同能力，
    全都留着；只取最高分会把另外两个入口直接丢掉——这正是"一站只存一个入口"的根因。
    """
    soup = BeautifulSoup(html, "html.parser")
    paths = _paths(soup, base_url)
    lowered = html[:400_000].lower()
    hostname = (urlsplit(base_url).hostname or "").removeprefix("www.")

    kind_hint = _classify_without_entry(paths, lowered, soup, category, hostname)

    found = {}
    listing_site = _has_listing_signals(paths, lowered)
    for capability in ENTRY_RULES:
        # 论坛发帖的前提是"这站是论坛"。`/signup` 是通用注册路径，不能凭它给 forum 能力，
        # 否则每个 SaaS 都会被判成论坛。
        if capability == "forum" and not _is_forum(paths, soup):
            continue
        # 自建类只在已知平台上确认：aitoolsaver.com 的测评页写着 "Create a free website"
        # 指向 Hostinger 联盟链接，那不是 aitoolsaver 提供的能力。
        if capability in SELF_SERVE_CAPABILITIES and hostname not in PLATFORM_CAPABILITIES:
            continue
        # 分类广告站曾经对 profile 放宽（注册即挂条目），2026-12-01 去掉了：
        # 那批 URL 的注册页 `directory` 能力已经收，profile 再抢一遍只会把精度拉到 0。
        # 详见 docs/entry-evaluation.md。
        candidate = find_entry(html, base_url, capability, soup=soup)
        if candidate[0] and candidate[1] >= 2:
            found[capability] = candidate

    # 分类广告/目录站：注册页就是挂条目的入口，这个召回不能丢，但**不能记成 profile**。
    # 抽样 81 条 profile 里只有 4 条真是"建资料"，其余 25 条是这种注册页——记到 profile
    # 会让该类精度归零。挂在 directory 下才对：用户到那儿要做的事是提交一个条目。
    # 路径仍按 profile 的规则匹配，因为 `/signup`、`/register` 这类形状是它识别的。
    if listing_site and "directory" not in found:
        candidate = find_entry(html, base_url, "profile", soup=soup,
                               rule={**ENTRY_RULES["profile"], "self_serve": False})
        if candidate[0] and candidate[1] >= 2:
            found["directory"] = candidate

    # 评论区在具体文章页上，首页只能确认"这站有评论系统"。
    if COMMENT_SIGNAL.search(lowered):
        found.setdefault("comment", (None, 0, "", ""))

    if not found:
        return kind_hint, {}, [], paths, soup

    # 文档站/企业站的注册是产品开户，不是外链机会。这类站只接受内容投放类能力，
    # 否则 docs.appgoat.ai 会因为一个指向 dash 子域的 "Create a free account" 被判成
    # 有 profile 入口。
    if kind_hint in NO_OPPORTUNITY_KINDS:
        found = {name: value for name, value in found.items() if name in CONTENT_CAPABILITIES}
    if not found:
        return kind_hint, {}, [], paths, soup

    # 先按证据强度排序，同分再按能力价值排序。"Start your blog" 指向 /signup 时，
    # blog 得 3 分（路径+锚文本），profile 只有 2 分（仅路径），blog 才是主能力。
    ranked = sorted(
        found.items(),
        key=lambda item: (-item[1][1], CAPABILITY_ORDER.index(item[0])),
    )
    return kind_hint, found, ranked, paths, soup


def discover(html, base_url, category=""):
    """返回 (site_kind, primary_capability, entry_url, score, capabilities)。"""
    kind_hint, _found, ranked, paths, soup = _collect(html, base_url, category)
    if ranked:
        capability, candidate = ranked[0]
        ordered = [name for name, _ in ranked]
        return _kind_for(capability, paths, soup), capability, candidate[0], candidate[1], ordered

    # 入口没找到才查平台白名单：这些站的创建流程在登录后，通用规则抓不到。
    # 反过来做会覆盖掉能抓准的站（betalist 的 /submit 本来能直接找到）。
    hostname = (urlsplit(base_url).hostname or "").removeprefix("www.")
    platform_caps = list(PLATFORM_CAPABILITIES.get(hostname, []))
    if platform_caps:
        return "platform", platform_caps[0], None, 0, platform_caps

    return kind_hint, "none", None, 0, []


def discover_entries(html, base_url, category=""):
    """返回该页面上全部可用入口：[(capability, url, score), ...]，按证据强度排序。

    和 discover 的差别只在于不丢候选。comment 这类只有信号、没有具体 URL 的能力
    不进这个列表——没有 URL 就写不进 resource_entries。
    """
    _kind, _found, ranked, _paths, _soup = _collect(html, base_url, category)
    return [
        (capability, candidate[0], candidate[1])
        for capability, candidate in ranked
        if candidate[0]
    ]


# 入口页自身必须能证明自己是入口。首页的锚文本只是候选，不是证据。
CONFIRM_TEXT = re.compile(
    r"(submit (a |your |an )?(post|article|story|site|listing|product|tool|app|startup|event|"
    r"resource|url|business)"
    r"|write for us|write for me|guest post|guest article"
    r"|add (a |your )?(listing|business|site|company|product|tool)"
    r"|create (a |your )?(free )?(profile|listing|account)"
    r"|(post|start) (a )?(new )?(topic|thread|discussion)"
    r"|get listed|list your (business|site|company|agency|product|tool)"
    r"|become (a|an) (guest )?(author|contributor|member))",
    re.I,
)

# 页面标题写着登录/注册，就不是投稿入口。
LOGIN_TITLE = re.compile(r"(log ?in|sign ?in|登录|登入)", re.I)


def confirm_entry(html, url=""):
    """验证候选入口页是否真的是入口，返回 (是否通过, 依据)。

    只看首页锚文本的后果在 524 条实测里很明确：文章页、论坛帖子、搜索结果页、导航里的
    "Register" 都会被当成入口。`/wiki/Joint-stock_company` 之所以被判成资料注册页，
    是因为路径里 `/Joint-` 命中了 `/join`——这类误判在入口页本身没有表单时一目了然。
    """
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text(" ", strip=True)[:20_000]
    form_text = " ".join(form.get_text(" ", strip=True) for form in soup.find_all("form"))[:5_000]
    heading = soup.title.get_text(" ", strip=True) if soup.title else ""
    heading += " " + " ".join(h.get_text(" ", strip=True) for h in soup.find_all(["h1", "h2"])[:2])

    # 登录页优先判负。`icma.org` 的标题是 "Login Required"，正文却有 "Sign In or
    # Create an Account"，只看语义会被当成注册入口。
    if LOGIN_TITLE.search(heading) and not CONFIRM_TEXT.search(heading):
        return False, "登录页，不是注册/投稿入口"
    if CONFIRM_TEXT.search(text) or CONFIRM_TEXT.search(form_text):
        return True, "页面语义确认"
    if soup.select("form textarea, form input:not([type=hidden]):not([type=password])"):
        return True, "表单确认"
    return False, "无表单也无提交语义"


# 会按分钟变、但跟"投稿页有没有改"无关的内容。不抹掉它们，指纹就退化成
# "每次复检都报改版"的噪声——实测 `freehostforum.com/register` 的页脚写着
# "This page was generated at 21:58 PM."，一分钟换一个值，15 分钟里出现三个指纹。
#
# 只抹时间/日期，不碰数字：价格从 $99 变成 $199 是**真的**变了，必须能报出来。
_VOLATILE = (
    # 21:58 / 21:58:30 / 9:58 PM
    (re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\s*(?:[APap]\.?[Mm]\.?)?\b"), "<time>"),
    # 2026-12-01 / 2026/12/01
    (re.compile(r"\b\d{4}[-/]\d{1,2}[-/]\d{1,2}\b"), "<date>"),
    # 12/01/2026 / 01/12/26
    (re.compile(r"\b\d{1,2}[-/]\d{1,2}[-/]\d{2,4}\b"), "<date>"),
    # Nov 30, 2026 / December 1, 2026
    (re.compile(r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?"
                r"\s+\d{1,2},?\s+\d{4}\b", re.I), "<date>"),
)


def page_fingerprint(html):
    """入口页内容指纹，返回 (sha256 十六进制, 正文字符数)。

    只解决"变了没有"，不解决"变成什么"——变了就重新跑一次 `confirm_entry`，
    那才是判断入口还成不成立的地方。所以宁可敏感：误报的代价是多一次确认请求，
    漏报的代价是拿着一份已经失效的入口去提交。

    取"规范化正文 + 表单字段名"：
    - 去掉 script/style/noscript——里面常有时间戳、nonce、构建号，每次都不同；
    - 压掉空白和零宽字符——排版改动不该算改版；
    - 抹掉正文里的时间和日期——页脚的"生成于 21:58"一分钟变一次，但它跟
      "投稿页有没有改"毫无关系（见 `_VOLATILE`）；
    - 附上 form 里 input/textarea/select 的 name（排序）——投稿页从"写文章"改成
      "留邮箱等通知"时，正文可能只改一句话，表单结构却完全不同，那一项更值得看。

    返回长度是为了区分"改了几个字"和"整页换掉"，不是用来判定的。
    """
    soup = BeautifulSoup(html or "", "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    text = " ".join(soup.get_text(" ", strip=True).split())[:200_000]
    for pattern, replacement in _VOLATILE:
        text = pattern.sub(replacement, text)
    fields = sorted({
        element.get("name") or ""
        for element in soup.select("form input, form textarea, form select")
    } - {""})
    payload = text + "\n" + "|".join(fields)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest(), len(text)


def unconfirmed(verdict, reason):
    """候选入口没通过验证：降级为 not_found，不保留 URL。

    站点本身可能有入口，只是这个候选不对——所以要保留待深挖，而不是放弃。
    """
    return {
        **verdict,
        "entry_status": "not_found",
        "entry_reason": f"候选入口未通过验证（{reason}），保留待深挖",
        "submission_url": None,
        "status": "initial",
    }


# 抓取失败不是一个状态，而是三种：站点没了、站点不许抓、暂时不知道。
DEAD_REASONS = ("dns_failure", "download_http_404", "download_http_410")
DISALLOWED_REASONS = ("robots_disallowed",)


def blocked(reason):
    """抓取失败时的结论。

    - 域名解析不了、首页 404/410：站点已经不存在 → `dead`，可以放弃
    - robots.txt 拒绝：合规边界，既不重试也不算没入口 → `disallowed`，保留
    - 其余（403/传输失败/重定向循环/5xx）：暂时不知道 → `blocked`，待重试

    混成一个 `blocked` 的代价很具体：7804 条里有 728 条已经能下结论，却永远躺在重试队列。
    """
    if reason.startswith(DISALLOWED_REASONS):
        return {
            "site_kind": None,
            "opportunity": None,
            "capabilities": None,
            "entry_status": "disallowed",
            "entry_reason": f"站点 robots.txt 拒绝抓取：{reason}",
            "submission_url": None,
            "status": "initial",
        }
    if reason.startswith(DEAD_REASONS):
        return {
            "site_kind": None,
            "opportunity": None,
            "capabilities": None,
            "entry_status": "dead",
            "entry_reason": f"站点已失效：{reason}",
            "submission_url": None,
            "status": "dropped",
        }
    return {
        "site_kind": None,
        "opportunity": None,
        "capabilities": None,
        "entry_status": "blocked",
        "entry_reason": f"抓取失败：{reason}",
        "submission_url": None,
        "status": "initial",
    }


def analyze(html, base_url, category=""):
    """产出可直接落库的分析结论。

    关键区分：
    - `no_entry`：站点性质决定它没有外链入口（文档站/企业站/平台商家页）→ 可以放弃
    - `not_found`：站点可能有入口，只是首页没找到 → 保留，待深挖 footer/子页
    把后者当放弃会误杀真正有入口的站。
    """
    kind_hint, found, ranked, paths, soup = _collect(html, base_url, category)
    if ranked:
        capability, candidate = ranked[0]
        entry, score = candidate[0], candidate[1]
        kind = _kind_for(capability, paths, soup)
        capabilities = [name for name, _ in ranked]
    else:
        # 入口没找到才查平台白名单：这些站的创建流程在登录后，通用规则抓不到。
        # 反过来做会覆盖掉能抓准的站（betalist 的 /submit 本来能直接找到）。
        hostname = (urlsplit(base_url).hostname or "").removeprefix("www.")
        platform_caps = list(PLATFORM_CAPABILITIES.get(hostname, []))
        if platform_caps:
            kind, capability, entry, score, capabilities = (
                "platform", platform_caps[0], None, 0, platform_caps
            )
        else:
            kind, capability, entry, score, capabilities = kind_hint, "none", None, 0, []
    encoded = json.dumps(capabilities, ensure_ascii=False) if capabilities else None

    # 全部候选入口，按证据强度排序。写库时一个站可以有多行，
    # 第一行是 is_primary。没有 URL 的能力（comment 只有信号）不进来。
    #
    # 一个 URL 只能算一个入口。`directory` 和 `product` 的锚文本词表大面积重叠
    # （"Submit a Tool" 两边都命中），同一个 URL 会按两个能力各存一行。2026-12-01 实测
    # 1448 行里 431 行是这种重复，其中 `directory` 583 行有 393 行是 product 那行的影子
    # ——"这个站有几个入口"会算成两个，实际只有一个表单。
    # 重复也不带来新信息：完整能力列表在 `resources.capabilities` 里已经是
    # `["product", "directory"]`。`ranked` 已按 (-score, CAPABILITY_ORDER) 排好，
    # 先到先得留下的就是证据最强的那条，所以主入口不会因此改变。
    entries = []
    seen_urls = set()
    for name, candidate in ranked:
        url = candidate[0]
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        entries.append({
            "capability": name,
            "url": url,
            "score": candidate[1],
            "evidence": {
                "anchor_text": candidate[2],
                "matched_path": candidate[3],
                "source_page": base_url,
                "method": "homepage",
            },
        })

    if entry:
        return {
            "site_kind": kind,
            "opportunity": capability,
            "capabilities": encoded,
            "entry_status": "found",
            "entry_reason": f"{kind} 首页发现 {capability} 入口（路径+锚文本匹配，score={score}）",
            "submission_url": entry,
            "entries": entries,
            "status": "active",
        }
    if capabilities:
        # 有能力但入口不在首页（comment 需要具体文章页、平台的创建流程在登录后）。
        return {
            "site_kind": kind,
            "opportunity": capability,
            "capabilities": encoded,
            "entry_status": "not_found",
            "entry_reason": f"{kind} 具备 {'/'.join(capabilities)} 能力，入口不在首页，保留待深挖",
            "submission_url": None,
            "status": "initial",
        }
    if kind in NO_OPPORTUNITY_KINDS:
        return {
            "site_kind": kind,
            "opportunity": "none",
            "capabilities": None,
            "entry_status": "no_entry",
            "entry_reason": f"站点性质为 {kind}，结构上不提供外链入口",
            "submission_url": None,
            "status": "dropped",
        }
    return {
        "site_kind": kind,
        "opportunity": "none",
        "capabilities": None,
        "entry_status": "not_found",
        "entry_reason": f"站点性质为 {kind}，首页未见入口；入口可能在 footer/子页，保留待深挖",
        "submission_url": None,
        "status": "initial",
    }
