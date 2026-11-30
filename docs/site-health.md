# 站点存活与性质检测

| 项目 | 内容 |
| --- | --- |
| 实现日期 | 2026-11-30 |
| 代码 | `src/linkmining/health.py`、`check-sites` 命令、迁移 `0006_site_health.sql` |
| 数据表 | `site_checks`（按天留历史）+ `resources.site_verdict`（最近一次结论） |
| 实测 | 847 条站点：alive 788、blocked 23、dead 20、transient 15、parked 1 |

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

## 6. 实测

**随机 300 条**（`check-sites --limit 300`，12 并发，0.5s 间隔）：

| verdict | 条数 | 占比 |
| --- | --- | --- |
| alive | 256 | 85.3% |
| blocked | 18 | 6.0% |
| dead | 16 | 5.3% |
| transient | 9 | 3.0% |
| parked | 1 | 0.3% |

**467 个有入口的站**（`--entry-status found --force`）：

| verdict | 条数 | 占比 |
| --- | --- | --- |
| alive | 466 | 99.8% |
| transient | 1 | 0.2% |

**467 条入口全部指向活着的站点，没有一条是死站。** 这反过来说明入口分析的判定是可靠的：能判 `found` 的站，基本都是真在运营的站。

两批合起来去重后是 847 个资源（有 20 个站两批都测过）：alive 788、blocked 23、dead 20、transient 15、parked 1。

`dead` 的构成（抽查 20 条）：DNS 解析失败 10 条（`affiliate.itunes.apple.com`、`forums.adobe.com`、`cs.usfca.edu` 这类子域确实没了）、HTTP 404 9 条（`nodejs.dev` 已迁到 `nodejs.org`）、HTTP 410 1 条（`topcoder.com`）。

`transient` 的构成：`download_transport_failure` 7 条、HTTP 500/504 3 条、`redirect_loop` 1 条、HTTP 421/423 各 1 条。

`parked` 只命中 1 条（`zmok.io`，`Index of /` 目录列表页）。**停放页在库里本来就少**——这些资源是从搜索结果采来的，搜索引擎不会把停放页排到前面。

## 7. 已知局限

- **`http_status` 和 `final_url` 只在 200 时可靠**：`downloads.Download` 不带状态码，非 200 的状态码是从 `download_http_403` 这类错误码里正则解析出来的。要精确记录每一次跳转得改抓取层。
- **停放页召回偏低**：只认英文和少量中文句式。日文、德文的停放页会漏判成 `alive`。
- **不判垃圾页**：关键词堆砌、隐藏链接、大量无关外链都没做。Phase 2 验收门槛只要求区分五类，垃圾页识别属于后续。
- **`transient` 单次不足以判死**：连续 3 次 `transient` 才应该降级为 `dead`，这个"连续失败计数"逻辑还没接——目前靠复检间隔（3 天）自然累积历史，需要查询 `site_checks` 才能判断。
- **JS 渲染的空壳页判 alive**：`rn.mobile.ant.design` 返回 200、1619 字节、正文 0 字符，判 `alive`。保守处理，不误杀。
