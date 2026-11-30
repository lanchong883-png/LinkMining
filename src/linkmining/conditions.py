"""入口条件识别（Phase 4）：这个入口要不要钱、要不要注册、要不要互链。

Phase 3 只回答"入口在哪"。知道 URL 不等于能提交——一个 `/submit` 可能是免费目录，
也可能是 $99 的付费收录，还可能是必须先注册登录才有表单。这三类在库里长得一模一样。

判定原则是**宁可 unknown，不要猜错**。这些结论要拿去执行，猜错等于白跑一趟；
标 unknown 至少让人工去看一眼。所以只有明确的短语才下结论，模棱两可的一律 unknown。
"""

import re
from dataclasses import dataclass, field

from bs4 import BeautifulSoup

# 价格信号。要带货币符号或明确的 fee/paid 短语，"pricing" 这种导航词不算。
PAID_SIGNALS = re.compile(
    r"\$\s?\d"                                  # $49 / $ 49
    r"|£\s?\d|€\s?\d"
    r"|\b(paid|premium) (submission|listing|post|placement|review)\b"
    r"|\bsubmission fee\b|\blisting fee\b|\breview fee\b"
    r"|\bfrom \$|\bstarting at \$",
    re.I,
)

# 免费信号。"free" 单独出现不算——"free trial"、"free account" 和免费提交是两回事。
FREE_SIGNALS = re.compile(
    r"\bfree (submission|listing|post|entry|placement)\b"
    r"|\bsubmit (it )?for free\b"
    r"|\bno (charge|fee|cost)\b"
    r"|\b100% free\b"
    r"|\bcompletely free\b"
    r"|\bfree of charge\b",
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


def _price_hint(text):
    match = re.search(r"[$£€]\s?\d[\d,]*(?:\.\d{2})?", text)
    return match.group(0) if match else None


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
    has_form = bool(soup.select("form textarea, form input:not([type=hidden]):not([type=password])"))
    submission_context = bool(
        fields or has_form or re.search(r"\b(submit|submission|add your|list your)\b", text, re.I)
    )

    conditions = Conditions(fields=fields, has_form=has_form)
    evidence = {"text_chars": len(text), "form_fields": fields}

    # 费用：先看否定，再看免费，最后看付费。顺序错了 "not free" 会被判成 free。
    if NOT_FREE.search(haystack):
        conditions.cost = "paid"
        evidence["cost_match"] = NOT_FREE.search(haystack).group(0)[:60]
    elif FREE_SIGNALS.search(haystack):
        conditions.cost = "free"
        evidence["cost_match"] = FREE_SIGNALS.search(haystack).group(0)[:60]
    elif PAID_SIGNALS.search(haystack) and submission_context:
        # 有价格 + 有提交上下文才判付费。否则页脚的 "$99/mo" 会把免费目录判成付费。
        conditions.cost = "paid"
        conditions.price_hint = _price_hint(haystack)
        evidence["cost_match"] = PAID_SIGNALS.search(haystack).group(0)[:60]
        evidence["price_hint"] = conditions.price_hint

    if REGISTRATION_NONE.search(haystack):
        conditions.registration = "none"
        evidence["registration_match"] = REGISTRATION_NONE.search(haystack).group(0)[:60]
    elif REGISTRATION_REQUIRED.search(haystack):
        conditions.registration = "required"
        evidence["registration_match"] = REGISTRATION_REQUIRED.search(haystack).group(0)[:60]

    if RECIPROCAL_NONE.search(haystack):
        conditions.reciprocal = "none"
        evidence["reciprocal_match"] = RECIPROCAL_NONE.search(haystack).group(0)[:60]
    elif RECIPROCAL_REQUIRED.search(haystack):
        conditions.reciprocal = "required"
        evidence["reciprocal_match"] = RECIPROCAL_REQUIRED.search(haystack).group(0)[:60]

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
