"""可执行清单：把入口按「下一步该做什么」分层。

为什么不给综合打分：分数需要权重，权重需要标注样本，现在一个都没有。拍出来的权重
只会让清单看起来精确，实际无法解释——有人问「为什么这条 78 分那条 72 分」时答不上来。
分层不需要权重，每一层对应一个能说清的动作：直接填表、先注册、只能发邮件、要花钱。

分层的判据全部来自已经落库的证据，不新增抓取：
  site_verdict  站点还活着吗
  cost          页面有没有写费用
  reciprocal    要不要互链
  registration  页面有没有要求注册
  has_form      入口页有没有表单
  fields        表单字段（有没有 url 字段——投稿表单必须问你网址）
  入口 URL 形态  是不是注册/登录页（账号步骤，不是投稿页）
  宿主名        是不是有账号信誉门槛的平台（见 NURTURE_HOSTS）

「要先注册」和「要先养号」必须分开。注册是一次性的动作，注册完就能提交；
养号是一段时间的投入，新账号发的内容会被删或限流，得先攒够信誉。混在同一层里，
清单会让人以为 Reddit 和某个小目录站是同一个工作量。
"""

import json
from dataclasses import dataclass
from urllib.parse import urlsplit

from .entries import is_account_step

# 层级定义：key -> (显示名, 排序权重)。数字越小越先做。
#
# 每一层的名字都必须是**能验证的事实**，不能是判断。「值得试」这种标签被去掉了：
# 它听起来像在评价站点质量，其实只说了"页面没写价格"，而且吞掉了半个清单（442/928），
# 分层本来就失去了意义。现在改成按"表单到底是不是投稿表单"分开，每一层对应一个
# 确定的动作。
TIERS = {
    "free": ("免费，可直接填", 1),
    "unpriced": ("已确认投稿表单，未标价", 2),
    "account": ("要先注册", 3),
    "nurture": ("要先养号", 4),
    "unclear": ("表单性质不明", 5),
    "noform": ("没有投稿表单", 6),
    "costly": ("要花钱或互链", 8),
    "unreachable": ("站点不可达", 9),
}

# 结论是"别做"的层。**不进清单**，但要能报出条数——不然"为什么少了"没人答得上。
#
# 为什么去掉而不是留着：清单是待办。这两类留在里面没有下一步动作，用户只能一行行
# 翻"这行我该干嘛"：
#   noform    页面没有表单，也没有登录入口——要么只能发邮件，要么根本没入口。
#             发邮件不在本工具射程内（没有邮箱字段，也没有发送通道）。
#   excluded  站点性质不接受博客或产品提交（文档站、公司站）。
DROPPED_TIERS = ("noform", "excluded")

# 能收博客（guest post）或产品信息的站点性质。`docs`（文档站）和 `corporate`
# （公司站）不收——在那上面找到的"入口"多半是联系我们表单。
SUBMISSION_SITE_KINDS = {"directory", "editorial", "forum", "profile_site", "platform"}

# 不在 `TIERS` 里的结论也要有显示名，`--include-dropped` 导出时要用。
OTHER_TIER_NAMES = {"excluded": "站点性质不收博客或产品"}


def tier_name(tier):
    if tier in TIERS:
        return TIERS[tier][0]
    return OTHER_TIER_NAMES.get(tier, tier)

# 有账号信誉门槛的平台：注册完还不能发，新号发带链接的内容会被删/折叠/限流。
#
# 这份名单是人工维护的，只收**已经确认**有门槛的平台，宁可漏也不滥：
#   reddit.com      karma 与版规门槛，新号发帖被自动审核拦下（用户实测）
#   quora.com       新号带链接的回答会被折叠，需要先有答题记录
#   pinterest.com   新号带外链的 Pin 会进垃圾内容审核
#
# 明确不收的：dev.to / hashnode / medium / linkedin / producthunt / github。
# 这些站新号当天就能发，只是没流量、链接 nofollow——那是「值不值得」的问题，
# 不是「能不能发」的问题，混进来会让这一层失去意义。
NURTURE_HOSTS = {
    "reddit.com": "新号发帖会被自动审核拦下，要先攒 karma",
    "quora.com": "新号带链接的回答会被折叠，要先有答题记录",
    "pinterest.com": "新号带外链的 Pin 会进垃圾内容审核",
}


@dataclass
class Entry:
    """一条入口加上它的证据，供分层使用。"""

    hostname: str
    entry_url: str
    capability: str
    cost: str | None
    registration: str | None
    reciprocal: str | None
    site_verdict: str | None
    fields: list[str]
    evidence: dict
    is_primary: bool
    price_hint: str | None = None
    entry_id: str = ""
    site_kind: str | None = None

    @property
    def has_form(self):
        """has_form 是后补进证据的，旧行没有这个键时退回看字段名。"""
        value = self.evidence.get("has_form")
        if value is None:
            return bool(self.evidence.get("form_fields"))
        return bool(value)

    @property
    def login_entry(self):
        """页面上有没有登录/注册入口。没跑过这一版 `check-conditions` 的老数据返回 False。"""
        return bool(self.evidence.get("login_entry"))

    @property
    def login_checked(self):
        """登录入口这一项**查过没有**。

        和 `login_entry` 要分开：那一版 `check-conditions` 只重判了"没有投稿表单"的
        入口，有表单的那批没查过。把"没查"写成"没有"，等于凭空下一个结论。
        """
        return "login_entry" in self.evidence

    @property
    def form_kind(self):
        """入口页的表单是干什么的：submission / subscribe / login / none / unknown。

        没跑过新一版 `check-conditions` 的入口没有这个键，返回空串——调用方按旧口径
        处理（只看 has_form），不能让老数据凭空多出一个结论。
        """
        return self.evidence.get("form_kind") or ""

    @property
    def asks_for_url(self):
        """表单里有没有「网址」字段。

        这是比 has_form 更强的信号：投稿表单必须问你网址，否则没链接可放。
        实测 621 条里只有 97 条的表单能归一出 url 字段，其余多半是邮箱订阅框
        ——88 条表单只有 email 一个字段。
        """
        return "url" in self.fields

    @property
    def paid_option(self):
        return bool(self.evidence.get("paid_option"))

    @property
    def suspended(self):
        return bool(self.evidence.get("suspended"))


def nurture_reason(hostname):
    """这个宿主名是不是有账号信誉门槛的平台。返回理由，不是就返回空串。

    按域名后缀匹配：`old.reddit.com`、`www.reddit.com` 都是 reddit。
    不能只做 `endswith(host)`——`notreddit.com` 也会命中，所以要求前缀为空
    或者是 `.`，即完整子域边界。
    """
    host = (hostname or "").lower().removeprefix("www.")
    if not host:
        return ""
    for domain, reason in NURTURE_HOSTS.items():
        if host == domain or host.endswith("." + domain):
            return reason
    return ""


def classify(entry):
    """返回 (层级 key, 理由)。理由要能直接说给用户听，而且必须是事实。

    表单性质优先于"有没有可填控件"：页脚的邮箱订阅框和投稿表单一样有 input，
    只看 `has_form` 会把前者算成后者。`form_kind` 是 `check-conditions` 抓页面结构
    判出来的，老数据没有这个键时退回旧口径。

    但页面写明"要注册才能提交"时，注册要求排在这一串判断前面：这类页常常只露出
    登录口或搜索框，投稿表单在登录后才给，按结构判会误报成"没有投稿表单"。

    最后一道：没有投稿表单的页面，看它有没有登录入口。能登录说明表单在登录之后，
    值得先去建账号；连登录口都没有的，就是只能发邮件或者根本没入口——不进清单。
    """
    if entry.site_verdict not in (None, "alive"):
        return "unreachable", f"站点当前 {entry.site_verdict}"
    # 站点性质不对就不用往下看了：文档站和公司站不收博客，也不收产品信息。
    # `site_kind` 为 None 的老数据不在这里排除——不知道不等于不行。
    if entry.site_kind and entry.site_kind not in SUBMISSION_SITE_KINDS:
        return "excluded", f"站点性质是 {entry.site_kind}，不收博客或产品提交"
    # 花钱和要求互链是硬排除，优先级高于"有表单"——能填也做不了。
    if entry.cost == "paid":
        return "costly", f"页面标价 {entry.price_hint or '未知'}"
    if entry.reciprocal == "required":
        return "costly", "要求互链，违背外链建设目的"
    # 养号排在注册前面：这类站的注册页看着和普通站一样，`registration=required`
    # 会把 Reddit 说成"投稿前要先建账号"，那句话是误导——建完账号照样发不出去。
    for host in (entry.hostname, host_of(entry.entry_url)):
        reason = nurture_reason(host)
        if reason:
            return "nurture", reason

    # 注册/登录页要排在"表单性质不明"前面：论坛的 `ucp.php?mode=register` 只有一个
    # 输入框，按结构判不出性质，但路径已经说明它是注册页。先判路径，别让它掉进 unclear。
    if is_account_step(entry.entry_url):
        return "account", "注册/登录页，投稿前要先建账号"

    kind = entry.form_kind
    if kind == "login":
        return "account", "入口是登录/注册表单，先建账号再回来"

    # 页面写明"要注册才能提交"时，注册要求盖过表单性质的结论。
    # 这类页面往往只露出一个登录口、一个搜索框，或者干脆没有表单——投稿表单在登录后
    # 才给。按表单结构判会落进「没有投稿表单」，但用户真正要知道的是"先去注册"。
    if entry.registration == "required":
        if kind in ("none", "search", "subscribe", "unknown"):
            return "account", "页面写明要先注册才能提交，当前页面没露出表单"
        return "account", "页面明确要求先注册"

    if kind in ("subscribe", "search", "none"):
        # 没有投稿表单时，唯一还能往下走的路是"先登录"。有登录入口就归到注册层，
        # 没有就说明这一页确实没戏——只能发邮件或者压根没入口，不进清单。
        what = {"subscribe": "只有邮箱订阅框", "search": "只有搜索框"}.get(kind, "没有表单")
        if entry.login_entry:
            return "account", f"页面{what}，但有登录入口，先建账号再看"
        return "noform", f"页面{what}，也没有登录入口"
    if kind == "unknown":
        # 有表单，但结构上判断不出是不是投稿表单（单个输入框、没有 textarea/select，
        # 路径也不是 /submit 这类）。这种情况不能算"有投稿表单"——那正是「值得试」
        # 被骂模糊的原因。
        return "unclear", "有表单，但看不出是不是投稿表单"

    if not entry.has_form:
        # 老数据没有 `form_kind`，只能看"有没有可填控件"。这里同样按登录入口分流。
        if entry.login_entry:
            return "account", "页面没有表单，但有登录入口，先建账号再看"
        return "noform", "页面没有表单，也没有登录入口"
    if entry.cost == "free":
        return "free", "免费 + 有投稿表单，可以直接填"
    return "unpriced", "已确认投稿表单，页面没写价格"


# ── 提交结果回灌 ──────────────────────────────────────────────
# 层是按"下一步做什么"分的，层内原来只按 hostname 排（纯粹为了稳定）。
# 有了提交记录之后，层内顺序可以带一条**事实**：这个站以前收过，还是拒过。
#
# 刻意**不做**的是给站点打分。分数需要权重，权重需要标注样本——现在一条提交记录
# 都没有，拍出来的权重只会让清单看起来精确、实际无法解释。这里只做同层内的
# "往前挪 / 往后挪"，而且只在真有记录时生效，理由写在导出的「站点记录」列里。
PROVEN_STATUSES = frozenset({"approved"})
REFUSED_STATUSES = frozenset({"rejected", "removed"})
# 收录了但复检时页面上找不到链接，等于"收过又拿掉了"——和 removed 同等对待。
# 这类只能靠链接复检发现：提交记录还是 approved，站点那边已经悄悄删了。
LOST_LINK_VERDICTS = frozenset({"missing"})
# 只用于「站点记录」列的文字，不参与排序。
OUTCOME_LABELS = (
    ("approved", "已收录"),
    ("rejected", "被拒"),
    ("removed", "收录后删除"),
    ("no_reply", "未回复"),
    ("submitted", "已提交待回"),
)


def site_outcomes(records):
    """把提交记录按站点汇总：`{hostname: {"approved": 1, "removed": 1, "link_missing": 1}}`。

    `submitted` / `no_reply` 也照实记下来，但**不参与排序**——"投了还没回"
    既不能证明这个站收，也不能证明它不收。记下来是为了让人在清单里看得到"投过"。

    `link_missing` 由调用方从链接复检结果里填（`record["link_verdict"]`）：
    提交记录写着 `approved`、但复检时收录页上找不到那条链接，说明站方悄悄拿掉了。
    只看提交状态是看不见这件事的。
    """
    outcomes: dict[str, dict[str, int]] = {}
    for record in records:
        host = (record.get("hostname") or "").strip().lower()
        status = record.get("status")
        if not host or not status:
            continue
        bucket = outcomes.setdefault(host, {})
        bucket[status] = bucket.get(status, 0) + 1
        if record.get("link_verdict") in LOST_LINK_VERDICTS:
            bucket["link_missing"] = bucket.get("link_missing", 0) + 1
    return outcomes


# 三档，和排序一一对应。判断只写一遍：`outcome_kind` 决定档位，`outcome_rank`
# 只是把档位翻成排序数字，CLI 的汇总也调 `outcome_kind` 数条数——
# 两处各写一遍判断，迟早会在某个边界（比如"收录了但链接被删"）上对不上。
OUTCOME_KINDS = {"proven": 0, "neutral": 1, "refused": 2}


def outcome_kind(record):
    """一个站点的记录归成 proven / refused / neutral。

    "收过"要求**至少一条收录链接还活着**：`approved` 两条、复检发现两条都没了，
    那是"收过又删了"，不能算数。反过来，两条里还有一条在，就算这个站仍然收。
    """
    if not record:
        return "neutral"
    approved = sum(record.get(status, 0) for status in PROVEN_STATUSES)
    lost = record.get("link_missing", 0)
    if approved > lost:
        return "proven"
    if any(record.get(status) for status in REFUSED_STATUSES) or lost:
        return "refused"
    return "neutral"


def outcome_rank(entry, outcomes):
    """同层内的位置：收过的站排最前（0），拒过的排最后（2），其余不动（1）。"""
    record = outcomes.get((entry.hostname or "").strip().lower()) if outcomes else None
    return OUTCOME_KINDS[outcome_kind(record)]


def outcome_note(entry, outcomes):
    """「站点记录」列：只写状态和条数，不写"值不值得"。"""
    record = outcomes.get((entry.hostname or "").strip().lower()) if outcomes else None
    if not record:
        return ""
    parts = [f"{label} {record[status]} 条"
             for status, label in OUTCOME_LABELS if record.get(status)]
    if record.get("link_missing"):
        parts.append(f"链接已失效 {record['link_missing']} 条")
    return "，".join(parts)


def sort_key(item, outcomes=None):
    """同层内先排「表单要网址」的——那是能直接提交的最强证据。

    字段名归一不出来不等于没有表单：`topai.tools/submit` 的字段读不出来，
    但它确实是个投稿表单。所以 url 字段只用来排序，不用来分层。

    `outcomes` 是提交记录的按站汇总（见 `site_outcomes`）。它插在层之后、
    其它条件之前：同一个站已经收过，这个站的其它入口就该先做——不是因为
    "分高"，是因为这件事已经被证明可行。
    """
    entry, tier, _reason = item
    return (
        TIERS[tier][1],
        outcome_rank(entry, outcomes),
        0 if entry.asks_for_url else 1,
        0 if entry.is_primary else 1,
        entry.hostname,
        entry.capability,
    )


def build(rows, done=(), outcomes=None):
    """把入口行分成 (entry, tier, reason) 列表，已按执行顺序排好。

    `done` 是已经有提交记录的入口 id。清单是待办，动过的不再出现在里面——
    混在一起时 621 行里那几十行已提交的会一直被当成"还没做"，越往后越失真。
    要看已提交的去 `linkmining submissions`，那里带状态和时间。

    `outcomes` 是提交记录按站点的汇总（`site_outcomes` 的返回值）。它只影响
    **同层内的顺序**：这个站收过的，其它入口往前；拒过/删过的，往后。层不变——
    "能不能做"和"做过的结果"是两件事，混在一层里就又变成打分排序了。
    """
    done = set(done)
    items = []
    for entry in rows:
        if entry.entry_id and entry.entry_id in done:
            continue
        tier, reason = classify(entry)
        items.append((entry, tier, reason))
    return sorted(items, key=lambda item: sort_key(item, outcomes))


def one_per_site(items):
    """同一个站只留一条：清单问的是"去哪儿提交"，不是"库里有多少行"。

    实测 628 条入口只对应 **408 个站点**，**220 条（35%）是重复的站**。重复的原因
    是资源身份含 `target_url`——同一个目录站的不同详情页被当成不同资源，各自分析出
    同一个入口（`publicapis.lol` 14 条指向同一个地址、`news.ycombinator.com` 12 条、
    `exploit-db.com` 10 条）。同一个站同一个入口提交一次就够了，多出来的行只会让人
    以为还有活没干。

    保留排序最前的那条——`items` 进来时已经按执行顺序排过，第一条就是最该先做的。
    少数站点确实有 2–3 个不同入口（`allbusiness.com` 3 个、`lovemydress.net` 3 个），
    这个函数会把它们也收成一条；要保留多入口就别开这个开关。
    """
    seen = set()
    kept = []
    for item in items:
        key = host_of(item[0].entry_url) or item[0].hostname
        if key in seen:
            continue
        seen.add(key)
        kept.append(item)
    return kept


def summarize(items):
    counts: dict[str, int] = {}
    for _entry, tier, _reason in items:
        counts[tier] = counts.get(tier, 0) + 1
    return {tier: counts.get(tier, 0) for tier in TIERS}


def executable(items):
    """去掉"别做"的层，返回 (留下的, 被去掉的条数)。

    清单是待办。没有投稿表单又没有登录入口的、站点性质不收博客/产品的，留在里面
    没有下一步动作——用户只能一行行翻"这行我该干嘛"。去掉不等于丢数据：入口行还在
    库里，`dropped` 把每层去掉了多少条报出来，要查随时查得到。
    """
    kept = []
    dropped: dict[str, int] = {}
    for item in items:
        if item[1] in DROPPED_TIERS:
            dropped[item[1]] = dropped.get(item[1], 0) + 1
            continue
        kept.append(item)
    return kept, {tier: dropped.get(tier, 0) for tier in DROPPED_TIERS}


def from_row(row):
    """从库行构造 Entry。row 需要带 condition_evidence / fields_json。"""
    fields = json.loads(row["fields_json"]) if row["fields_json"] else []
    evidence = json.loads(row["condition_evidence"]) if row["condition_evidence"] else {}
    return Entry(
        hostname=row["hostname"],
        entry_url=row["entry_url"],
        capability=row["capability"],
        cost=row["cost"],
        registration=row["registration"],
        reciprocal=row["reciprocal"],
        site_verdict=row["site_verdict"],
        fields=fields,
        evidence=evidence,
        is_primary=bool(row["is_primary"]),
        price_hint=row["price_hint"],
        entry_id=row.get("id") or "",
        site_kind=row.get("site_kind"),
    )


def host_of(url):
    return (urlsplit(url).hostname or "").removeprefix("www.")
