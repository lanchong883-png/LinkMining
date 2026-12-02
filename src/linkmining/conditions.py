"""入口条件识别（Phase 4）：这个入口要不要钱、要不要注册、要不要互链。

Phase 3 只回答"入口在哪"。知道 URL 不等于能提交——一个 `/submit` 可能是免费目录，
也可能是 $99 的付费收录，还可能是必须先注册登录才有表单。这三类在库里长得一模一样。

判定原则是**宁可 unknown，不要猜错**。这些结论要拿去执行，猜错等于白跑一趟；
标 unknown 至少让人工去看一眼。所以只有明确的短语才下结论，模棱两可的一律 unknown。
"""

import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

# 价格信号。**必须和提交语义相邻**，不能只认 "$" 加数字。
# 实测 40 条入口时，`\$\s?\d` 这种宽匹配把页面里的 `$1`、`$0`、`$2` 全判成了付费——
# 那些是脚本变量、统计数字、价格表里的零头，和提交费毫无关系。
PAID_SIGNALS = re.compile(
    # $49 per submission / $49 for a listing
    r"[$£€]\s?\d[\d,]*(?:\.\d{2})?\s*(?:per|/|for (?:a |one |each )?)\s*"
    r"(?:submission|listing|post|placement|review|entry|link)\b"
    # submission fee is $49 / listing price: $99
    r"|(?:submission|listing|post|placement|review|entry)\s+(?:fee|price|cost|charge)"
    r"[^.]{0,30}?[$£€]\s?\d[\d,]*"
    # fee of $49 / costs $49
    r"|\b(?:fee|price|cost|charge)\b[^.]{0,30}?[$£€]\s?\d[\d,]*"
    # paid submission / premium listing
    r"|\b(?:paid|premium)\s+(?:submission|listing|post|placement|review)\b"
    # 49 USD per submission
    r"|\b\d[\d,]*\s*(?:usd|eur|gbp)\s*(?:per|/)\s*(?:submission|listing|post)",
    re.I,
)

# 免费提交。必须是"提交这件事免费"的明确表述，不能只是页面里有 free。
# 实测 150 条 unknown 入口：49% 的页面含 free 字样，但绝大多数是 "Free Account"、
# "Free Plan"、"Free Fonts"、"Free Trial" 这类与提交费无关的内容，一律不算。
FREE_SIGNALS = re.compile(
    r"\bfree (submission|listing|post|entry|placement)s?\b"
    # "Listing is free" / "Submitting is completely free"
    r"|\b(submitting|submission|listing|entry|posting)\b[^.]{0,20}?"
    r"\b(is|are|remains)\s+(completely\s+|totally\s+|100%\s+|absolutely\s+)?free\b"
    # "Submitting costs nothing"
    r"|\b(submitting|submission|listing|entry)\b[^.]{0,20}?\bcosts? (you )?(nothing|zero)\b"
    # "submit your site for free" / "list your tool for free"
    r"|\b(submit|list|add|post)\b[^.]{0,30}?\bfor free\b"
    # "Submit yours, it's free" —— 必须有提交动词在前，否则 "it's free" 会命中下载页
    r"|\b(submit|list|add|post|contribute)\b[^.]{0,60}?\bit'?s free\b",
    re.I,
)

# 泛化的免费说法：单独出现不能算。"no charge"、"100% free"、"completely free"
# 在真实页面上命中的是宣传语——"It's completely free to start a blog"（wix）、
# "content is open-access at no charge"（marinespecies）、表单里的 License 选项
# "100% Free"（freedesignresources）。实测 10 条这类命中只有 4 条是提交费。
# 只有和提交语义相邻时才采信，见 _near_submission。
WEAK_FREE = re.compile(
    r"\bno (charge|fee|cost)\b"
    r"|\b100% free\b|\bcompletely free\b|\btotally free\b|\bfree of charge\b",
    re.I,
)

# 提交语义词。弱信号只在它附近才算数。
SUBMIT_WORDS = re.compile(
    r"\b(submit|submitting|submission|publish|publishing|listing|list your|add your|"
    r"post your|posting|suggest|suggesting)\b",
    re.I,
)

# 免费档和付费档同时存在——目录站最常见的形态。
# "free and paid submissions"、"Free listings ... Paid plans publish right after payment"。
# 判 free 会让人以为全免费，判 paid 会让人直接放弃，两种都是错的。
# 这类记 cost=free 并在证据里标 paid_option，因为免费档确实可用。
# 注意不能只认 `freemium` 这个词：提交表单里的产品定价下拉框就有
# "Free / Freemium / Free trial / Paid" 四个选项，那是被提交产品的属性。
PAID_OPTION = re.compile(
    r"\bfree (and|or) paid (submission|listing|post|entry|option|plan|tier)s?\b"
    r"|\b(paid|premium) (and|or) free (submission|listing|plan|tier)s?\b"
    r"|\bfree (submission|listing|tier|option)s?\b[^.]{0,80}?\b(paid|premium) (plan|listing|submission|tier)s?\b"
    r"|\bfree with\b[^.]{0,50}?\b(or|but)\b[^.]{0,20}?\bpay\b",
    re.I,
)

# "免费但当前关着"：suspended free listings、no longer accepting submissions。
# 判 free 会让人白跑一趟，标 unknown 才诚实。
SUSPENDED = re.compile(
    r"\b(suspend|suspended|paused|halted|not accepting|no longer accepting|temporarily closed)\b"
    r"[^.]{0,40}?\b(submission|submissions|listing|listings|entries|applications)\b"
    r"|\b(submission|submissions|listing|listings|entries)\b[^.]{0,40}?"
    r"\b(suspended|paused|temporarily closed)\b",
    re.I,
)

# 明确否定的免费说法，优先于 FREE_SIGNALS。
NOT_FREE = re.compile(r"\bnot (free|free of charge)\b|\bno free\b|\bisn't free\b", re.I)

# 注册信号。要求"为了提交而注册"的表述，而不是页面上随便一个 "Sign up"。
REGISTRATION_REQUIRED = re.compile(
    r"\b(sign up|register|create an? (free )?account|log ?in)\b[^.]{0,40}"
    r"\b(to submit|to post|to add|to list|to continue|before submitting|required)\b"
    r"|\byou (must|need to) (be (logged in|registered)|sign up|register|log ?in)\b"
    r"|\bregistration (is )?required\b"
    r"|\baccount (is )?required\b"
    r"|\blogin required\b",
    re.I,
)

REGISTRATION_NONE = re.compile(
    r"\bno (registration|account|sign ?up) (is )?(required|needed)\b"
    r"|\bwithout (registration|an account|signing up)\b"
    r"|\bno need to (register|sign up)\b",
    re.I,
)

# 互链要求。这是外链建设里最容易踩的坑：对方要求你先挂他的链接。
RECIPROCAL_REQUIRED = re.compile(
    r"\breciprocal link\b|\blink ?back\b|\blink exchange\b"
    r"|\bwe (require|need) a link\b|\bin exchange for a link\b"
    r"|\bplace (our|a) link\b|\badd our link\b"
    r"|\bbacklink (is )?required\b",
    re.I,
)

RECIPROCAL_NONE = re.compile(
    r"\bno (reciprocal|link ?back)\b|\breciprocal link (is )?not required\b"
    r"|\bno link back required\b",
    re.I,
)

# 表单字段名 → 标准字段。只做归一，不做推断。
FIELD_ALIASES = {
    "title": ("title", "name", "site_name", "sitename", "listing_title", "post_title", "subject"),
    "url": ("url", "website", "site_url", "link", "homepage", "web_address"),
    "description": ("description", "desc", "summary", "about", "details", "content", "message", "body"),
    "email": ("email", "e-mail", "mail", "contact_email"),
    "category": ("category", "cat", "topic", "niche", "section"),
    "tags": ("tags", "keywords", "keyword"),
}


@dataclass
class Conditions:
    """一个入口的提交条件。unknown 是常态，不是失败。"""

    cost: str = "unknown"           # free / paid / unknown
    price_hint: str | None = None
    registration: str = "unknown"   # none / required / unknown
    reciprocal: str = "unknown"     # none / required / unknown
    fields: list[str] = field(default_factory=list)
    has_form: bool = False
    evidence: dict = field(default_factory=dict)


def _text(soup, limit=30_000):
    return soup.get_text(" ", strip=True)[:limit]


def _text_without_forms(soup, limit=30_000):
    """去掉表单控件的正文。

    表单里的文字描述的是"被提交的东西"——License 选项写 "100% Free"、
    定价下拉框写 "Free / Freemium / Paid"，都不是提交费用。
    """
    clone = BeautifulSoup(str(soup), "html.parser")
    for form in clone.find_all("form"):
        form.decompose()
    return clone.get_text(" ", strip=True)[:limit]


def _near_submission(text, match, window=60):
    """弱免费信号是否和提交语义相邻。左右各看 window 个字符。"""
    left = text[max(0, match.start() - window):match.start()]
    right = text[match.end():match.end() + window]
    return bool(SUBMIT_WORDS.search(left) or SUBMIT_WORDS.search(right))


def _price_hint(text):
    match = re.search(r"[$£€]\s?\d[\d,]*(?:\.\d{2})?", text)
    if not match:
        return None
    digits = re.sub(r"\D", "", match.group(0))
    # `$1`、`$2`、`$0` 这种单位数金额基本是页面噪声（脚本变量、统计数字），不是价格。
    if len(digits) < 2 and "." not in match.group(0):
        return None
    return match.group(0)


# 内嵌表单的**地址形态**。收的是"这条 URL 就是一个表单"，不是"这个域名是表单服务"。
#
# 为什么不能按域名匹配：
#   1. `convertflow.com/write-for-us` 页脚有 "ConvertFlow vs Typeform"、"vs Jotform"
#      的对比链接，按域名会把这一页判成投稿页。
#   2. 实测 40 个判成 `none` 的提交页里 7 个带 `googletagmanager.com/ns.html` 的
#      noscript iframe——统计图不是表单。
# 所以只认这些路径形态：真正内嵌的表单长这样 `loxr142exnq.typeform.com/to/xxx`、
# `docs.google.com/forms/d/e/xxx`、`tally.so/r/xxx`。
EMBEDDED_FORM_URLS = (
    re.compile(r"//[a-z0-9-]+\.typeform\.com/to/", re.I),
    re.compile(r"//docs\.google\.com/forms/d/(?:e/)?", re.I),
    re.compile(r"//forms\.gle/", re.I),
    re.compile(r"//(?:form\.)?jotform\.com/(?:form/)?\d{6,}", re.I),
    re.compile(r"//airtable\.com/(?:embed|shr)", re.I),
    re.compile(r"//tally\.so/r/", re.I),
    re.compile(r"//(?:forms\.)?fillout\.com/(?:t|fill)/", re.I),
    re.compile(r"//forms\.office\.com/r/", re.I),
    re.compile(r"//[a-z0-9-]+\.wufoo\.com/forms/", re.I),
    re.compile(r"//share\.hsforms\.com/", re.I),
    re.compile(r"//forms\.zohopublic\.com/", re.I),
    re.compile(r"//paperform\.co/[a-z0-9-]+/", re.I),
)


def embedded_form(soup):
    """页面里塞的第三方表单地址；没有就返回空串。

    只看属性值（`href` / `src` / `data-*`），不看正文——正文里提到 Typeform 是在写文章，
    属性里的 typeform 链接才是让人去填的表单。
    """
    for tag in soup.find_all(True):
        for value in tag.attrs.values():
            for item in value if isinstance(value, list) else (value,):
                if not isinstance(item, str) or len(item) > 500:
                    continue
                for pattern in EMBEDDED_FORM_URLS:
                    match = pattern.search(item)
                    if match:
                        return match.group(0).lstrip("/")
    return ""


# 登录/注册入口。**没有投稿表单**的页面还值不值得留，全看这个：能登录说明表单在
# 登录之后，注册完还有戏；连登录口都没有，就是只能发邮件或者根本没入口，留着没用。
#
# 边界要卡死：`/join-our-newsletter`、`/register-domain`、`/signup-guide` 都不是入口，
# 所以只认路径段正好是这些词（后面紧跟 `/` `?` `#` `.` 或结尾）。
LOGIN_PATH = re.compile(
    r"/(wp-login|log-?in|sign-?in|sign-?up|signup|register|registration|create-?account|"
    r"create-an-account|join|account)(?=[/?#.]|$)",
    re.I,
)
LOGIN_TEXT = re.compile(
    r"^(log ?in|sign ?in|sign ?up|register|registration|create (a free |an )?account|"
    r"join( for free)?|my account|account)$",
    re.I,
)


def login_entry(soup):
    """页面上有没有登录/注册入口。

    看锚文本也看地址：很多站的页头只有一个 "Log in" 链接，地址是 `/auth/login`；
    也有反过来的，地址是 `/wp-login.php`、锚文本是 "Enter"。两边都看才不漏。
    """
    for anchor in soup.find_all("a", href=True):
        href = (anchor["href"] or "").strip()
        if href and LOGIN_PATH.search(urlsplit(href).path or ""):
            return True
        text = anchor.get_text(" ", strip=True)
        if text and LOGIN_TEXT.match(text):
            return True
    return False


def form_kind(soup, url=""):
    """这个页面上的表单是干什么的。

    为什么需要这一步：`has_form` 只回答"有没有可填控件"，于是页脚的邮箱订阅框和真正的
    投稿表单一样算"有表单"。2026-12-01 清单里 442 条「值得试」就是被这么混出来的——
    其中 352 条的表单连"网址"字段都没有，很可能只是订阅框，但当时分不出来。

    判据只看结构，不看字段名归一（字段名归一覆盖不全，中文站和自定义字段都会失败）：
      login       有 password 字段
      submission  有 textarea / select / file，或两个以上文本输入
      subscribe   只有一个 email 输入
      search      只有一个 search 输入
      none        没有 form
      unknown     有 form 但看不出是哪种

    只有一个输入框时，用**地址本身**补一刀：`/submit`、`/add-website`、`/write-for-us`
    这些路径加上一个表单，就是投稿页；`mydentify.com/submit` 这种"贴个链接就行"的单字段
    表单否则会一直落在 unknown 里。路径规则复用 `entries.ENTRY_RULES`，不另写一份。

    多个表单时取最强的：页脚订阅框 + 正文投稿表单 = submission。

    有些站的投稿表根本不在自己的 HTML 里，而是塞了一个第三方表单（Typeform、Google
    Forms、Jotform）。这种页面 `find_all("form")` 是空的，判 `none` 会把真机会说成
    "没有投稿表单"——所以再看一眼 iframe，见 `embedded_form`。
    """
    forms = soup.find_all("form")
    if not forms:
        embedded = embedded_form(soup)
        if embedded:
            # 内嵌表单 + 投稿路径 = 投稿页。路径不像投稿页时只能说"不知道"，
            # 不能凭"页面上有个 Typeform"就说是投稿表单——它可能是报名表。
            return "submission" if url and _is_submission_path(url) else "unknown"
        return "none"
    rank = {"submission": 4, "login": 3, "unknown": 2, "subscribe": 1, "search": 0}
    # 从 None 开始，不能从 unknown 开始：unknown 的优先级比 subscribe 高，会让
    # "只有一个邮箱输入"的订阅框永远落在 unknown 上（第一版就是这么错的）。
    best = None
    for form in forms:
        kind = _one_form_kind(form)
        if kind == "unknown" and url and _is_submission_path(url):
            kind = "submission"
        if best is None or rank[kind] > rank[best]:
            best = kind
    return best or "unknown"


def _is_submission_path(url):
    """地址路径本身是不是投稿页。只认 entries 里已有的那套规则。"""
    from .entries import ENTRY_RULES

    path = urlsplit(url).path or "/"
    return any(rule["path"].search(path) for rule in ENTRY_RULES.values())


def _one_form_kind(form):
    inputs = form.select("input")
    types = [(tag.get("type") or "text").lower() for tag in inputs]
    if "password" in types:
        return "login"
    visible = [tag for tag, kind in zip(inputs, types)
               if kind in {"text", "email", "url", "tel", "number", "search"}]
    if form.select("textarea, select") or "file" in types or len(visible) >= 2:
        return "submission"
    if len(visible) == 1:
        tag = visible[0]
        kind = (tag.get("type") or "text").lower()
        if kind == "search":
            return "search"
        name = (tag.get("name") or "").lower()
        if kind == "email" or "email" in name or "mail" in name:
            return "subscribe"
    return "unknown"


def _form_fields(soup):
    """从表单里取字段名，归一到 title/url/description/email 等。"""
    names = set()
    for field_tag in soup.select("form input[name], form textarea[name], form select[name]"):
        kind = (field_tag.get("type") or "").lower()
        if kind in {"hidden", "submit", "button", "password", "search"}:
            continue
        raw = (field_tag.get("name") or "").strip().lower()
        if raw:
            names.add(raw)
    fields = set()
    for canonical, aliases in FIELD_ALIASES.items():
        if any(name == alias or name.startswith(alias + "_") or name.endswith("_" + alias)
               for name in names for alias in aliases):
            fields.add(canonical)
    return sorted(fields)


def read_conditions(html, url=""):
    """读入口页，判定费用、注册、互链要求与表单字段。

    只认明确表述。页面上出现 `$99` 不代表这个入口收费（可能是页脚的产品价格），
    所以付费判定要求同时满足：有价格信号 + 页面有提交语义（表单或 submit 字样）。
    """
    soup = BeautifulSoup(html, "html.parser")
    text = _text(soup)
    form_text = " ".join(form.get_text(" ", strip=True) for form in soup.find_all("form"))[:5_000]
    haystack = f"{text} {form_text}"

    fields = _form_fields(soup)
    embedded = embedded_form(soup)
    # 内嵌的第三方表单也算"有东西可填"：`has_form` 只查 `<form>`，Typeform 那种页面
    # 一个 `<form>` 都没有，不算进来会让它掉回「没有投稿表单」。
    has_form = bool(soup.select("form textarea, form input:not([type=hidden]):not([type=password])")) or bool(embedded)
    kind = form_kind(soup, url)
    submission_context = bool(
        fields or kind in ("submission", "unknown")
        or re.search(r"\b(submit|submission|add your|list your)\b", text, re.I)
    )

    conditions = Conditions(fields=fields, has_form=has_form)
    # has_form 要存下来：它是"这个入口能不能直接提交"最直接的证据。
    # 第一版只算了不存，导出时只能看 form_fields 是否为空，而字段名归一失败的表单
    # （中文站、自定义字段）会被当成没有表单。
    evidence = {"text_chars": len(text), "form_fields": fields, "has_form": has_form,
                "form_kind": kind, "login_entry": login_entry(soup)}
    if embedded:
        evidence["embedded_form"] = embedded

    # 强信号直接采信；弱信号（"no charge"、"100% free"）要求两点：
    # 和提交语义相邻，且来自正文而不是表单控件。
    free_match = FREE_SIGNALS.search(haystack)
    if not free_match:
        weak = WEAK_FREE.search(haystack)
        if weak and _near_submission(haystack, weak):
            page_only = _text_without_forms(soup)
            weak = WEAK_FREE.search(page_only)
            if weak and _near_submission(page_only, weak):
                free_match = weak

    # 每个模式只搜一次并留住 Match 对象。原来是"if 里搜一次、取 group 时再搜一次"，
    # 同一段文本搜两遍既浪费，也让"这里一定命中"这件事只存在于人的脑子里——
    # 第二次调用的返回值在类型上是 `Match | None`，取 `.group()` 没有任何保证。
    not_free = NOT_FREE.search(haystack)
    suspended = SUSPENDED.search(haystack)
    paid_option = PAID_OPTION.search(haystack)
    paid_signals = PAID_SIGNALS.search(haystack)

    # 费用：先看否定，再看暂停，再看免费，最后看付费。顺序错了 "not free" 会被判成 free。
    if not_free:
        conditions.cost = "paid"
        evidence["cost_match"] = not_free.group(0)[:60]
    elif suspended:
        # 免费档存在但当前关着，等于现在做不了。标 unknown 而不是 free。
        conditions.cost = "unknown"
        evidence["cost_match"] = suspended.group(0)[:60]
        evidence["suspended"] = True
    elif free_match:
        conditions.cost = "free"
        evidence["cost_match"] = free_match.group(0)[:60]
        # 免费档存在，但页面上还有付费档的说明——记下来，清单里要能看到。
        option = paid_option or paid_signals
        if option:
            evidence["paid_option"] = True
            evidence["paid_option_match"] = option.group(0)[:60]
    elif paid_option:
        # 只有"免费和付费都有"的说法，没有明确的免费提交短语。
        # 免费档确实存在（"free and paid submissions"），判 paid 会让人直接放弃。
        conditions.cost = "free"
        evidence["cost_match"] = paid_option.group(0)[:60]
        evidence["paid_option"] = True
        evidence["paid_option_match"] = paid_option.group(0)[:60]
    elif paid_signals and submission_context:
        # 有价格 + 有提交上下文才判付费。否则页脚的 "$99/mo" 会把免费目录判成付费。
        conditions.cost = "paid"
        conditions.price_hint = _price_hint(haystack)
        evidence["cost_match"] = paid_signals.group(0)[:60]
        evidence["price_hint"] = conditions.price_hint

    registration_none = REGISTRATION_NONE.search(haystack)
    registration_required = REGISTRATION_REQUIRED.search(haystack)
    if registration_none:
        conditions.registration = "none"
        evidence["registration_match"] = registration_none.group(0)[:60]
    elif registration_required:
        conditions.registration = "required"
        evidence["registration_match"] = registration_required.group(0)[:60]

    reciprocal_none = RECIPROCAL_NONE.search(haystack)
    reciprocal_required = RECIPROCAL_REQUIRED.search(haystack)
    if reciprocal_none:
        conditions.reciprocal = "none"
        evidence["reciprocal_match"] = reciprocal_none.group(0)[:60]
    elif reciprocal_required:
        conditions.reciprocal = "required"
        evidence["reciprocal_match"] = reciprocal_required.group(0)[:60]

    evidence["submission_context"] = submission_context
    conditions.evidence = evidence
    return conditions


def is_actionable(conditions):
    """能不能直接去做：免费、不需要互链、条件明确。

    付费和"要求互链"都排除——前者要花钱，后者违背外链建设的目的。
    unknown 不排除（不知道不等于不行），但排序时排在有把握的后面。
    """
    if conditions.cost == "paid":
        return False
    if conditions.reciprocal == "required":
        return False
    return True
