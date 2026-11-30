# 站点存活与性质检测

| 项目 | 内容 |
| --- | --- |
| 实现日期 | 2026-11-30 |
| 代码 | `src/linkmining/health.py`、`check-sites` 命令、迁移 `0006_site_health.sql` + `0010_site_failures.sql` |
| 数据表 | `site_checks`（按天留历史）+ `resources.site_verdict`（最近一次结论）+ `resources.site_failures`（连续失败计数） |
| 实测 | 全量 13915 条：alive 11764、blocked 961、dead 593、transient 579、parked 18（深路径 404 修完后重判） |

## 1. 为什么入口分析替代不了它

入口分析回答的是"这站有没有投稿入口"，不回答"这站还活着吗"。

库里 834 条 `entry_status='dead'` 是抓入口时顺带发现的——DNS 解析不了、首页 404，这些在抓取阶段就暴露了。但一个站今天返回 200、下个月变成停放页，从 `entry_status` 上完全看不出来：它仍然是 `found`，`submission_url` 也还在，只是投过去没人收。

`site_verdict` 和 `entry_status` 是**两个正交的维度**：

| | 站点活着 | 站点挂了 |
| --- | --- | --- |
| **有入口** | 可以直接用 | 入口还在但站没了，要降级 |
| **没入口** | 结构上没有机会 | 双重否定，彻底排除 |

入口分析的七态只覆盖了横轴，纵轴是空的。

## 2. 五类判定

对应 Phase 2 验收门槛「可区分正常、访问受限、临时失败、停放及持续失效」：

| verdict | 含义 | 典型依据 | 该怎么做 |
| --- | --- | --- | --- |
| `alive` | 正常可访问 | 200 + 正常内容 | 30 天后复检 |
| `parked` | 域名停放 / 待售 / 未部署 | 200 但内容是停放页、`Index of /`、账号停用 | 90 天后复检，入口标记失效 |
| `blocked` | 访问受限 | 401/403/429、Cloudflare 挑战页、robots 拒绝 | 14 天后复检，需要住宅 IP |
| `transient` | 临时失败 | 超时、5xx、连接重置、重定向打转 | **3 天后复检**，不能当死站 |
| `dead` | 持续失效 | DNS 无解析、404/410、域名过期 | 90 天后复检，入口直接废弃 |

**`transient` 和 `dead` 必须分开**，这是整个模块最容易出错的地方。5xx 和超时多半是维护或网络抖动，判死会误杀还能用的站——和入口分析阶段"`blocked` 不能当 `no_entry`"是同一个坑。复检间隔也给 `transient` 最短的 3 天，因为它最可能变回来。

## 3. 判定顺序

```
DNS 解析失败 ────────────────────────→ dead
  ↓ 解析成功（IP 留作证据）
HTTP 401/403/429 ───────────────────→ blocked
HTTP 404/410 ───────────────────────→ dead
HTTP 5xx ───────────────────────────→ transient
超时 / 连接重置 / 重定向打转 ────────→ transient
  ↓ 200
内容是挑战页 / WAF 拒绝页 ─────────→ blocked
内容是停放页 / 待售页 ──────────────→ parked
内容是账号停用页 ───────────────────→ parked
内容是服务器默认页 ─────────────────→ parked
  ↓
                                     alive
```

`robots_disallowed` 归 `blocked` 而不是 `dead`：robots 拒绝是站点主动设的门槛，不代表站没了。

## 4. 阈值与误判防线

停放页判定是这里最容易误伤的地方——正常电商页也写 "for sale"。三层防线：

**第一层：短语要整句。** `PARKED_PHRASES` 全是 `this domain is for sale` 这种完整句式，不是 `for sale`。单独一个 "for sale" 会命中所有二手交易站。

**第二层：标题可以放宽，正文必须短。** 停放商常把模板文字塞满正文，靠"正文很短"兜不住，所以标题单独走 `PARKED_TITLE` 正则，认 `域名 + for sale` 这种句式，而且 `for sale` 必须**紧跟**域名（中间只允许 `is` / `is now` / `may be`）：

```python
r"(\.com|\.net|\.org|\.io|\.co)\b\s*(is\s+|is now\s+|may be\s+)?for sale"
r"|\bfor sale\b\s*[|\-–—]\s*[\w-]+\.(com|net|org|io|co|ai)\b"
```

原来允许隔 20 个字符，结果 `Homefinder.com® | Homes for Sale, Apartments & Houses for Rent`（**卖房子**的站）被判成停放。收紧后 `gingeroil.com for sale`、`Acrion.com is For Sale`、`Orbic.ai for sale` 都还能命中。

正文短语则要求 `len(text) <= 2500`。实测 `Cars for sale` 这种正常标题不会被命中。

**第三层：停放商链接——已停用（2026-11-30）。** 原设计是"正文短 + 链到 `sedo.com` / `dan.com` / `afternic.com` 等 11 家停放商"就算停放。全库实测：**命中 3 次，3 次全错**（`afternic.com` 链到自己、`keyworddiscovery.com` 链 above.com、`whitebite.github.io` 是讲域名查询的页面顺手链了 Sedo），0/3 精度。单条外链本来就不是证据——讲域名的正常站都会链停放商。`PARKING_HOSTS` 常量留着并在注释里写明"走过、有数据否掉、不要加回来"。

挑战页优先于停放页：挑战页的标题常是 `Just a moment...`，正文只有几十字，不加优先级会被停放规则先吃掉。

挑战页标记里除了 Cloudflare 那几句，还有两类返回 200 的：

- **Akamai Bot Manager**：标题 `Client Challenge`，正文"页面某部分加载不了"。`khanacademy.org`、`addons.mozilla.org`、`jstor.org`、`pypi.org` 都是。
- **WAF 拒绝页**：`ups.com` 返回 200 + 标题 `Access Denied` + `You don't have permission to access`。只收这一句整句，**不收 `access denied`**——那会命中讲访问控制的正常文章。

这两类原来都判成 `alive`，等于把"我们被挡在门外"说成"站点正常"。`alive` 会被当成可以提交的目标，所以这个方向比判错更糟。按标题扫全库，改判了 32 条 `blocked`。

## 5. 复检规则

```python
RECHECK_DAYS = {"dead": 90, "parked": 90, "blocked": 14, "transient": 3, "alive": 30}

def recheck_days(verdict, reason=None):
    # transient 分两档：真失败 3 天，服务器应答过但用不了的给 30 天
    if verdict == "transient" and reason and not counts_as_failure(reason):
        return RECHECK_DAYS["alive"]
    return RECHECK_DAYS.get(verdict, 30)
```

`check-sites` 默认只处理"到期或从没检测过"的站，队列按 `site_checked_at` 升序（从没检测过的排最前），避免每轮重复测同一批。`--force` 忽略间隔全部重测。

**间隔不只看结论，还看原因。** 同样是 `transient`，"没应答 / 5xx" 3 天后就该再看——站可能马上就回来；而"402 支付墙 / `redirect_loop` / `asset_too_large`"是稳定状态，三天后再看结果一模一样。为此把最近一次的 `reason` 投影到 `resources.site_reason`（迁移 `0011_site_reason.sql`，从 `site_checks` 按 `(checked_at, rowid)` 回填），调度时一起读。判定规则仍在 Python，Worker 只存。

实测效果：库里 13915 条资源里**正好 100 条**的复检日期从 `2026-12-03` 变成 `2026-12-30`，和 `counts_as_failure` 排除的那 100 条完全重合。省下约 33 次/天的无效请求。

`site_reason` 缺失时按真失败处理（3 天），不能因为老数据没有这一列就集体延后 30 天。不带 `reason` 上报检测结果会把它清空，否则旧的 402 会一直把间隔撑成 30 天。

同一站同一天只留一条记录（`id = resource_id:日期`），复检覆盖当天结论，历史按天累积——这样能看出"连续 N 次失败"，而单次失败不足以判死。

### 连续失败升级（`site_failures`）

"能看出连续 N 次失败"这句话之前只是**能看**，没有任何东西真的去看——库里 579 条卡在 `transient`，既不敢当死站丢掉，也不会自己好转。现在接上了：

```python
FAILURE_THRESHOLD = 3

def escalate(verdict, failures=0, threshold=FAILURE_THRESHOLD, counted=True, *, reason):
    if verdict == "transient":
        count = _counter(failures)
        if not counted:
            return "transient", count
        if not counts_as_failure(reason):
            return "transient", 0
        count += 1
        return ("dead" if count >= threshold else "transient"), count
    return verdict, 0
```

计数存在 `resources.site_failures`（迁移 `0010_site_failures.sql`），由 `check-sites` 维护，Worker 只负责存。规则放 Python 里，调阈值不用改一行 TS。

四个设计点：

- **只有 `transient` 累加，其余一律清零。** `blocked` 是我们被反爬挡在门外（库里 961 条），既没看到站点状态也不能算成功——它打断连续计数，但不下结论。把 `blocked` 算成失败会把 Cloudflare 站点全判死；算成成功又会掩盖真死站。
- **同样是 `transient`，服务器应答过的那部分不算失败。** 判据只有一条：**服务器有没有应答**。没应答（连接超时/重置、DNS 失败）和 5xx/52x 才是真的在坏；应答了 402、400、`asset_too_large`、`redirect_loop` 说明站点活着，只是我们用不了——这是稳定状态，再等三天也不会变。详见下一节。
- **同一天内的重复检测不累加。** 两次相隔五分钟的抓取不是两份独立证据。没有这道防呆，`check-sites --force` 连跑三轮就能把站判死——这是我自己会踩的操作。判断依据是 `site_checked_at` 的日期是否等于今天。
- **升级后 `reason` 带上原因**：`http_503（连续 3 次失败）`，`evidence` 里存 `escalated_from` 和 `consecutive_failures`。事后回看能分清"一次就判死"和"连续三次才判死"。

阈值 3 对应约一周（复检间隔 3 天）。这个数是拍的：没有真实的"站点恢复时间"分布支撑，样本要等升级真的发生几十次之后才有。

### 服务器应答过的不算失败

`transient` 原来是个大筐，什么失败都往里扔，然后一视同仁地累加。按库里 577 条 `transient` 逐站取最近一次结论看，**100 条其实是活站**：

| 原因 | 条数 | 为什么不算失败 |
| --- | --- | --- |
| `download_http_402` | 30 | 支付墙。服务器明确要求付费，站点好好的 |
| `download_http_202` | 16 | 202 无正文（返回了 `{"status":"queued"}`）。应答了，只是没内容 |
| `download_http_400` | 13 | 服务器拒绝这个请求。站点在，是我们的请求它不收 |
| `redirect_loop` | 13 | 站点配置错，重定向成环。稳定的错，不是渐进恶化 |
| `asset_too_large` | 9 | 撞到我们自己的体积上限 |
| 其余 | 19 | 421/405/444/204/103/451/464/423/406 各一两条，加编码不认识、URL 不合法 |

如果不区分，这 100 条会在一周内被连续三次判成 `dead`——把活站扔进 90 天才复检的桶里，而且日志上看不出任何异常。改法是加一条 `counts_as_failure(reason)`：剥掉 `download_` 前缀后，`http_5xx`、`transport_failure`、`dns_failure` 才算，其余一律不算并**把计数清零**（服务器答了话就是站还活着的证据，连续失败的链断了）。

`escalate()` 的 `reason` 是必传的关键字参数，没给默认值：默认"算失败"会让 402 支付墙一周后变 `dead`，默认"不算"会让升级机制整个失效，两种都不报错。调用点只有一个，不值得为省一个参数留这个坑。

这 100 条的**复检间隔也一起调了**：从 3 天改成 30 天，靠 `resources.site_reason` 投影实现（见第 5 节）。只改计数不改间隔的话，402 支付墙照样每 3 天白探一次。


## 6. 实测

**全量 13915 条**（`check-sites --limit 14000`，14 并发，0.4s 间隔，约 2 小时）。2026-11-30 又按评估集发现的问题改判了一批：

| verdict | 条数 | 占比 | 变化 |
| --- | --- | --- | --- |
| alive | 11733 | 84.3% | −31（挑战页/WAF 页改判 blocked） |
| blocked | 997 | 7.2% | +36 |
| dead | 593 | 4.3% | — |
| transient | 579 | 4.2% | — |
| parked | 13 | 0.1% | −5（4 条规则误判 + 1 条站点改版） |

**`dead` 从 832 降到 593**：修了深路径 404 之后重判 832 条，**227 条其实是活的**（`url_404_site_alive` 216 + `url_410_site_alive` 11），另有 2 条正常抓通、8 条改判 `blocked`、1 条 `parked`、1 条 `transient`。剩下的 `dead` 里 `dns_failure` 476、`http_404` 109、`http_410` 5——这些是根路径也打不开的，真死。

`site_verdict` 现在 13915 条全部有值，没有一条是未知状态。但其中 **2 条只有投影值、没有历史行**（`searchbliss.com`、`mgldev.scripps.edu`，`site_checked_at` 都是 `2026-11-30T02:12:51`，同一批 12254 行里的）：`site_checks` 总行数 13913 而不是 13915。原因是那次批次里这两站的写入没落成，具体机制没查清——`env.DB.batch` 在 D1 上是事务，理论上不该出现部分成功。它们会在 2026-12-03 到期复检时自愈，先记在这里。

**先跑的两批抽样**（随机 400 + 全部 467 个有入口的站）作为对照：

| 批次 | alive | blocked | dead | transient | parked |
| --- | --- | --- | --- | --- | --- |
| 随机 300 | 256 (85.3%) | 18 (6.0%) | 16 (5.3%) | 9 (3.0%) | 1 (0.3%) |
| 有入口的 464 | 463 (99.8%) | 0 | 0 | 1 (0.2%) | 0 |

**有入口的站里没有一个是死站。** 这反过来说明入口分析的判定是可靠的：能判 `found` 的站，基本都是真在运营的站。唯一非 alive 的 `canonical.com` 是 `download_transport_failure`——连不上，不是站死了。

有入口的资源数从当时的 467 变成 464：重跑 `analyze-entries` 时会删掉本次结果里没再发现的入口，3 个资源的入口行因此被清掉（资源本身还在）。具体是哪 3 个没留记录。

全量的 alive 比例（84.5%）比抽样（85.3%）低 0.8 个百分点，差距主要落在 `blocked`（6.0% → 6.9%）和 `transient`（3.0% → 4.2%）上——抽样的前 300 条按 `site_checked_at` 排序，恰好赶上库里较新的资源，长尾里的老站更容易失效。

`dead` 的构成（抽查 20 条）：DNS 解析失败 10 条（`affiliate.itunes.apple.com`、`forums.adobe.com`、`cs.usfca.edu` 这类子域确实没了）、HTTP 404 9 条（`nodejs.dev` 已迁到 `nodejs.org`）、HTTP 410 1 条（`topcoder.com`）。

`transient` 的构成（577 条，每站取最近一次结论）：**477 条算失败**——`download_transport_failure` 374、`http_503` 32、`http_500` 24、`http_502` 13、`dns_failure` 7、`http_526`/`http_530` 各 7、`http_520` 5；**100 条不算失败**，构成见上一节的表。

`parked` 只剩 13 条（占 0.1%）。**停放页在库里本来就少**——这些资源是从搜索结果采来的，搜索引擎不会把停放页排到前面。原来 18 条里有 5 条是误判：`homefinder.com`（卖房子）、`afternic.com`（域名交易平台本体）、`keyworddiscovery.com`（维护公告页）、`whitebite.github.io`（GitHub Pages 单页）四条是规则误伤，`beginners.re` 是站点从 `Index of /paywall` 改版成了真的书站。剩下的 13 条逐条看过，都是真停放/停用。

## 7. 已知局限

- **深路径 404 会回探根路径，代价是多一次请求**：`website_url` 常常是多年前的内页，404 不代表站点没了。现在 404/410 会再抓一次根路径，按内容判（防止把停放页当活站）。真死的站多花一次请求，值。评估方法与第一次标注发现的其它问题见 [evaluation.md](evaluation.md)。
- **`blocked` 是"我们读不到"，不是"站点坏了"**：抽样的 4 条 `blocked` 里，1 条挑战页、1 条正常鉴权响应（`ghcr.io` 401）、2 条 403 无法判断。这个类别不能用来说明站点质量。
- **`transient` 混了不是"抖动"的失败，但已经不再算成站点变坏**：577 条里 374 条传输失败、96 条 5xx（这两类是真抖动，会累加连续失败），另有 100 条是服务器应答过的（30 条支付墙 402、16 条 202、13 条 400、13 条重定向打转、9 条页面过大等），现在不再累加也不升级。**结论标签还是 `transient`**——它们确实不能当 `alive` 用，只是不该被判死。202/203/204 已改成直接判 `alive`。
- **`http_status` 和 `final_url` 只在 200 时可靠**：抓取层（`downloads.Download`）现在带 `status` 和 `redirects`，200 走正常返回；非 200 的状态码在异常路径上仍是从 `download_http_403` 这类错误码里正则解析出来的。要精确记录每一次跳转，得把异常路径也改成返回完整响应对象。
- **停放页的召回在 118 条评估集里是 12/13**，剩下那 1 条是 `renovarenergy.com`：根路径跳到 `atom.com/name/RenovarEnergy`（域名交易页）返回 403，系统判 `blocked`。**这是定义之争**——站点确实被挂了待售，但我们只看到 403。日文、德文的停放页会不会漏判成 `alive` 还没验证过，别当成已解决。
- **不做垃圾页识别**：关键词堆砌、隐藏链接、大量无关外链都没做，而且是**用数据否掉的**——118 个入口页内联隐藏内容 0 命中，重复整句唯一命中是价格说明（误判）。证据在 [evaluation.md](evaluation.md) 第 6 节，不要重做。
- **`transient` 的升级要等三个周期**：连续 3 次才降级为 `dead`，所以一个站真的死了，最迟约一周后才会被认出来（复检间隔 3 天）。这是有意的——判早了会误杀维护中的站。阈值没有真实分布支撑，是拍的。
- **`transient` 的结论标签仍然是一个筐**：402 支付墙、`redirect_loop`、`asset_too_large` 已经不算失败、复检也降到 30 天，但 `verdict` 还是 `transient`。要让 `GET /v1/resources?site_verdict=transient` 直接分出"真抖动"和"用不了"，得拆成两个结论值——那会牵动下游所有按五类筛站的地方，收益只是查询方便，没做。
- **JS 渲染的空壳页判 alive**：`rn.mobile.ant.design` 返回 200、1619 字节、正文 0 字符，判 `alive`。保守处理，不误杀。
