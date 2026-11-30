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
内容是 Cloudflare 挑战页 ───────────→ blocked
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

**第二层：标题可以放宽，正文必须短。** 停放商常把模板文字塞满正文，靠"正文很短"兜不住，所以标题单独走 `PARKED_TITLE` 正则，认 `域名 + for sale` 这种句式：

```python
r"(\.com|\.net|\.org|\.io|\.co)\b.{0,20}\bfor sale"
r"|\bfor sale\b.{0,20}\b(\.com|\.net|\.org|\.io|\.co)\b"
```

正文短语则要求 `len(text) <= 2500`。实测 `Cars for sale` 这种正常标题不会被命中。

**第三层：停放商链接。** 正文短语可能被改写，链接到 `sedo.com` / `dan.com` / `afternic.com` / `hugedomains.com` 等 11 家停放商是更硬的证据，但同样要求页面短。

挑战页优先于停放页：Cloudflare 挑战页的标题常是 `Just a moment...`，正文只有几十字，不加优先级会被停放规则先吃掉。

## 5. 复检规则

```python
RECHECK_DAYS = {"dead": 90, "parked": 90, "blocked": 14, "transient": 3, "alive": 30}
```

`check-sites` 默认只处理"到期或从没检测过"的站，队列按 `site_checked_at` 升序（从没检测过的排最前），避免每轮重复测同一批。`--force` 忽略间隔全部重测。

同一站同一天只留一条记录（`id = resource_id:日期`），复检覆盖当天结论，历史按天累积——这样能看出"连续 N 次失败"，而单次失败不足以判死。

### 连续失败升级（`site_failures`）

"能看出连续 N 次失败"这句话之前只是**能看**，没有任何东西真的去看——库里 579 条卡在 `transient`，既不敢当死站丢掉，也不会自己好转。现在接上了：

```python
FAILURE_THRESHOLD = 3

def escalate(verdict, failures=0, threshold=FAILURE_THRESHOLD, counted=True):
    if verdict == "transient":
        count = failures + 1
        return ("dead" if count >= threshold else "transient"), count
    return verdict, 0
```

计数存在 `resources.site_failures`（迁移 `0010_site_failures.sql`），由 `check-sites` 维护，Worker 只负责存。规则放 Python 里，调阈值不用改一行 TS。

三个设计点：

- **只有 `transient` 累加，其余一律清零。** `blocked` 是我们被反爬挡在门外（库里 961 条），既没看到站点状态也不能算成功——它打断连续计数，但不下结论。把 `blocked` 算成失败会把 Cloudflare 站点全判死；算成成功又会掩盖真死站。
- **同一天内的重复检测不累加。** 两次相隔五分钟的抓取不是两份独立证据。没有这道防呆，`check-sites --force` 连跑三轮就能把站判死——这是我自己会踩的操作。判断依据是 `site_checked_at` 的日期是否等于今天。
- **升级后 `reason` 带上原因**：`http_503（连续 3 次失败）`，`evidence` 里存 `escalated_from` 和 `consecutive_failures`。事后回看能分清"一次就判死"和"连续三次才判死"。

阈值 3 对应约一周（复检间隔 3 天）。这个数是拍的：没有真实的"站点恢复时间"分布支撑，样本要等升级真的发生几十次之后才有。

## 6. 实测

**全量 13915 条**（`check-sites --limit 14000`，14 并发，0.4s 间隔，约 2 小时）：

| verdict | 条数 | 占比 |
| --- | --- | --- |
| alive | 11764 | 84.5% |
| blocked | 961 | 6.9% |
| dead | 593 | 4.3% |
| transient | 579 | 4.2% |
| parked | 18 | 0.1% |

**`dead` 从 832 降到 593**：修了深路径 404 之后重判 832 条，**227 条其实是活的**（`url_404_site_alive` 216 + `url_410_site_alive` 11），另有 2 条正常抓通、8 条改判 `blocked`、1 条 `parked`、1 条 `transient`。剩下的 `dead` 里 `dns_failure` 476、`http_404` 109、`http_410` 5——这些是根路径也打不开的，真死。

`site_verdict` 现在 13915 条全部有值，没有一条是未知状态。

**先跑的两批抽样**（随机 400 + 全部 467 个有入口的站）作为对照：

| 批次 | alive | blocked | dead | transient | parked |
| --- | --- | --- | --- | --- | --- |
| 随机 300 | 256 (85.3%) | 18 (6.0%) | 16 (5.3%) | 9 (3.0%) | 1 (0.3%) |
| 有入口的 467 | 466 (99.8%) | 0 | 0 | 1 (0.2%) | 0 |

**467 条入口全部指向活着的站点，没有一条是死站。** 这反过来说明入口分析的判定是可靠的：能判 `found` 的站，基本都是真在运营的站。

全量的 alive 比例（82.9%）比抽样（85.3%）低 2.4 个百分点，差距主要落在 `blocked`（6.0% → 6.8%）和 `transient`（3.0% → 4.2%）上——抽样的前 300 条按 `site_checked_at` 排序，恰好赶上库里较新的资源，长尾里的老站更容易失效。

`dead` 的构成（抽查 20 条）：DNS 解析失败 10 条（`affiliate.itunes.apple.com`、`forums.adobe.com`、`cs.usfca.edu` 这类子域确实没了）、HTTP 404 9 条（`nodejs.dev` 已迁到 `nodejs.org`）、HTTP 410 1 条（`topcoder.com`）。

`transient` 的构成：`download_transport_failure` 7 条、HTTP 500/504 3 条、`redirect_loop` 1 条、HTTP 421/423 各 1 条。

`parked` 只命中 17 条（占 0.1%）。**停放页在库里本来就少**——这些资源是从搜索结果采来的，搜索引擎不会把停放页排到前面。

## 7. 已知局限

- **深路径 404 会回探根路径，代价是多一次请求**：`website_url` 常常是多年前的内页，404 不代表站点没了。现在 404/410 会再抓一次根路径，按内容判（防止把停放页当活站）。真死的站多花一次请求，值。评估方法与第一次标注发现的其它问题见 [evaluation.md](evaluation.md)。
- **`blocked` 是"我们读不到"，不是"站点坏了"**：抽样的 4 条 `blocked` 里，1 条挑战页、1 条正常鉴权响应（`ghcr.io` 401）、2 条 403 无法判断。这个类别不能用来说明站点质量。
- **`transient` 混了不是"抖动"的失败**：579 条里 374 条是传输失败、69 条是 5xx（这两类是真抖动），另有 30 条支付墙 402、16 条 202、13 条 400、12 条重定向打转、9 条页面过大。202/203/204 已改成判 `alive`；其余仍是 `transient`，是已知偏差。
- **`http_status` 和 `final_url` 只在 200 时可靠**：抓取层（`downloads.Download`）现在带 `status` 和 `redirects`，200 走正常返回；非 200 的状态码在异常路径上仍是从 `download_http_403` 这类错误码里正则解析出来的。要精确记录每一次跳转，得把异常路径也改成返回完整响应对象。
- **停放页召回偏低**：只认英文和少量中文句式。日文、德文的停放页会漏判成 `alive`。
- **不判垃圾页**：关键词堆砌、隐藏链接、大量无关外链都没做。Phase 2 验收门槛只要求区分五类，垃圾页识别属于后续。
- **`transient` 的升级要等三个周期**：连续 3 次才降级为 `dead`，所以一个站真的死了，最迟约一周后才会被认出来（复检间隔 3 天）。这是有意的——判早了会误杀维护中的站。阈值没有真实分布支撑，是拍的。
- **JS 渲染的空壳页判 alive**：`rn.mobile.ant.design` 返回 200、1619 字节、正文 0 字符，判 `alive`。保守处理，不误杀。
