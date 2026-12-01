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
| `alive` | 正常可访问 | 200 + 正常内容；202/204 无正文；内容超限或编码不认识（200 已应答） | 30 天后复检 |
| `parked` | 域名停放 / 待售 / 未部署 | 200 但内容是停放页、`Index of /`、账号停用 | 90 天后复检，入口标记失效 |
| `blocked` | 站点活着但我们拿不到内容 | 401/403/429、Cloudflare/Akamai 挑战页、robots 拒绝、**402 支付墙、451 法律原因、重定向打转** | 14 天后复检，需要住宅 IP 或付费 |
| `transient` | 没拿到应答 | 超时、连接重置、DNS 失败、5xx | **3 天后复检**，不能当死站 |
| `dead` | 持续失效 | DNS 无解析、404/410、域名过期 | 90 天后复检，入口直接废弃 |

**`transient` 和 `dead` 必须分开**，这是整个模块最容易出错的地方。5xx 和超时多半是维护或网络抖动，判死会误杀还能用的站——和入口分析阶段"`blocked` 不能当 `no_entry`"是同一个坑。复检间隔也给 `transient` 最短的 3 天，因为它最可能变回来。

**`blocked` 和 `transient` 的分界线是"服务器有没有应答"，不是"我们顺不顺利"。** 这条线 2026-11-30 才划对：402 支付墙、451、400、421/423/405/406/444 原来都落进 `transient`，等于把一个稳定状态当成"可能在恢复"。库里 102 条这么错着，其中 100 条是活站。

## 3. 判定顺序

```
DNS 解析失败 ────────────────────────→ dead
  ↓ 解析成功（IP 留作证据）
robots 拒绝 ────────────────────────→ blocked
HTTP 404/410（深路径先回探根路径）──→ dead / alive / parked / blocked
  ↓ 其余失败一律查 FAILURE_CODES
  2xx（202/203/204 无正文）─────────→ alive
  4xx（402/400/401/403/429/451…）───→ blocked
  408 / 5xx ────────────────────────→ transient
  1xx / 3xx 收尾异常 ───────────────→ transient（看不清）
  超时 / 连接重置 / DNS 失败 ────────→ transient
  重定向打转 / 缺 Location ─────────→ blocked
  内容超限 / 编码不认识 ────────────→ alive（200 已经应答）
  我们自己的问题（代理、策略、URL）→ transient，但不计失败
  ↓ 200
内容是挑战页 / WAF 拒绝页 ─────────→ blocked
内容是停放页 / 待售页 ──────────────→ parked
内容是账号停用页 ───────────────────→ parked
内容是服务器默认页 ─────────────────→ parked
  ↓
                                     alive
```

`robots_disallowed` 归 `blocked` 而不是 `dead`：robots 拒绝是站点主动设的门槛，不代表站没了。

这张表是代码里的 `FAILURE_CODES` 常量加 `_http_rule()`，**结论和"算不算失败证据"写在同一个元组里**。分开写会重演 2026-11-30 那次：结论改了、计数没改，100 条活站继续按"连续失败"累加，一周后被判死而日志上看不出异常。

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

def recheck_days(verdict):
    return RECHECK_DAYS.get(verdict, 30)
```

`check-sites` 默认只处理"到期或从没检测过"的站，队列按 `site_checked_at` 升序（从没检测过的排最前），避免每轮重复测同一批。`--force` 忽略间隔全部重测。

**间隔只看结论。** 这里原来还有一档"按原因挑间隔"：`transient` 里"服务器应答过但用不了"的给 30 天。那是在结论没修对的前提下打的补丁——402 支付墙被塞在 `transient` 里，只能靠原因把它捞出来给长间隔。现在它们已经是 `blocked`，分档跟着结论走：反爬挡住（`blocked` 的 86%）和支付墙都在 14 天这一档。代价是那 100 条从 30 天变回 14 天（约 +5 次/天），换掉一条特例规则。

`resources.site_reason` 这一列留着（迁移 `0011_site_reason.sql`），但现在**只用于诊断**——`GET /v1/resources` 上能直接看到"为什么它是 blocked"，调度不再读它。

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

- **只有 `transient` 累加，其余一律清零。** `blocked` 是我们被反爬挡在门外（库里 1070 条），既没看到站点状态也不能算成功——它打断连续计数，但不下结论。把 `blocked` 算成失败会把 Cloudflare 站点全判死；算成成功又会掩盖真死站。
- **`transient` 里仍有不算失败证据的少数。** 出口代理挂了、策略拦了、URL 不合法——这是我们自己的问题，既不能给站点下结论，也不能当成它在变坏的证据，否则代理抖三下就能把一批站判死。由 `counts_as_failure()` 按 `FAILURE_CODES` 判。
- **同一天内的重复检测不累加。** 两次相隔五分钟的抓取不是两份独立证据。没有这道防呆，`check-sites --force` 连跑三轮就能把站判死——这是我自己会踩的操作。判断依据是 `site_checked_at` 的日期是否等于今天。
- **升级后 `reason` 带上原因**：`http_503（连续 3 次失败）`，`evidence` 里存 `escalated_from` 和 `consecutive_failures`。事后回看能分清"一次就判死"和"连续三次才判死"。

阈值 3 对应约一周（复检间隔 3 天）。这个数是拍的：没有真实的"站点恢复时间"分布支撑，样本要等升级真的发生几十次之后才有。

### 结论按"服务器有没有应答"划界

`transient` 原来是个大筐，什么失败都往里扔：没应答的、应答了但拒绝的、应答了但内容读不了的，全在里面，然后一视同仁地累加"连续失败"。按库里 579 条 `transient` 逐条看：

| 原因 | 条数 | 该判什么 | 为什么 |
| --- | --- | --- | --- |
| `download_transport_failure` | 374 | `transient` | 没应答。真的可能是站点在坏 |
| `http_503` / `500` / `502` / `52x` | 96 | `transient` | 服务器说自己坏了，先给它三天 |
| `dns_failure` | 7 | `transient` | 解析不出来，见下面"解析失败也不能判死" |
| `download_http_402` | 30 | **`blocked`** | 支付墙。服务器明确要求付费，站点好好的 |
| `download_http_202` | 16 | **`alive`** | 202 无正文（返回 `{"status":"queued"}`），应答了 |
| `redirect_loop` | 13 | **`blocked`** | 站点配置错，重定向成环。稳定的错，不是渐进恶化 |
| `download_http_400` | 13 | **`blocked`** | 服务器拒绝这个请求，站点在 |
| `asset_too_large` | 9 | **`alive`** | 200 拿到了，撞到我们自己的体积上限 |
| `redirect_limit` | 2 | **`blocked`** | 同 `redirect_loop`，我们放弃了 |
| `unsupported_content_encoding` | 2 | **`alive`** | 200 拿到了，编码不认识 |
| 其余 | 17 | 多数 `blocked` | 421/405/444/464/451/423/406/204/103、URL 不合法 |

判据只有一条：**服务器有没有应答**。应答了说明站点活着，只是我们用不了——这是稳定状态，再等三天结果一模一样；没应答才可能是真的在坏。

改动分两处，缺一不可：

1. **结论**（`verdict_of_failure`）：4xx 一律 `blocked`，2xx 一律 `alive`，5xx 和没应答才 `transient`。
2. **计数**（`counts_as_failure`）：只有 `transient` 才累加。

两者共用 `FAILURE_CODES` 一张表。分开写就会重演这次的错：先只改了计数（"应答过的不算失败"），结论还挂在 `transient` 下，于是 402 支付墙每 3 天被白探一次；再改结论时又得回头删掉按原因分档的补丁。**一个事实，一处定义。**

`escalate()` 的 `reason` 是必传的关键字参数，没给默认值：默认"算失败"会让自己的代理抖三下就把一批站判死，默认"不算"会让升级机制整个失效，两种都不报错。

### 解析失败也不能判死

`check_site` 原来把 `public_address()` 的任何失败都判 `dead`——包括 `non_public_address`（我们的 SSRF 防护拒绝连接）和 `invalid_url`（数据问题）。

2026-11-30 实测踩到了：`check-sites --verdict transient --force` 14 并发跑 579 个站，**从第 62 条起解析结果全变成 `198.18.2.x`**（RFC 2547 测试段），505 个站被判成 `dead` 写进库。

这类事故的代价特别高：`dead` 的复检间隔是 90 天，等于把一批活站从清单里静默移除三个月，而日志上看不出任何异常（每行都写着"dead non_public_address"，看起来像正常结论）。

三道防线：

- **解析失败判 `transient`，不判 `dead`**。真死站交给连续失败升级，跨三个复检周期都解析不出来才认。
- **`non_public_address` / `invalid_url` 不计入失败证据**（`FAILURE_CODES` 里 `counted=False`）。这是我们自己的问题，不能算站点在变坏。
- **一批里过半是"我们这一侧"的失败，整批不写回**（`ENV_FAILURE_RATIO = 0.5`，`summary["env_skipped"]` 会报出来）。这道防线是事后补的：事故发生时还没有它，那 507 条只能靠 `check-sites --reason non_public_address --force` 手工捞回来。上线当天它就拦下了一批——重跑时 60 条全是环境失败，一条都没写回。

顺带修掉一个相关的误判：`public_address` 原来要求**所有**解析结果都是公网地址，于是一条内网 AAAA（`fe80::`、`::1`）就能把整个站拒掉。我们只连一个地址，改成"有一个公网的就行"。

### 事故的根因判错了：不是解析器坏了，是我们拒绝了唯一可用的通路

上面那段原来是这么写的：**"解析器切到 fake-IP 模式"**，当成一次本机解析器故障，还据此加了 `dns_intercepted` 错误码、把 178 条改成 `transient` 等"网络恢复"。

2026-12-01 复查推翻了它。`198.18.0.0/15` 不是故障现场，是**本机 TUN 代理的正常工作模式**：

- 代理对每个域名返回一个虚拟地址，真正的路由按域名在上游做。
- 直连虚拟地址**能拿到真内容**：`example.com` 返回的是 `Cloudflare TLS Issuing ECC CA 3` 签发的真证书，SAN 也对——代理只转发 TCP，不做 MITM。
- `httpx` / `curl` 一直都通，因为它们不检查"地址是不是公网"。

所以真正的原因是一句很朴素的话：**`is_global` 对这一段返回 False，我们把它当成"URL 数据里写了内网地址"直接拒了，从来没去连过。** 505 个站不是死了，是根本没被访问。

修法：`public_address()` 在没有公网地址时，先看是不是代理的虚拟地址，是就连。SSRF 防护不受影响——`127.0.0.1`、`10/8`、`192.168/16`、`169.254.169.254` 仍然拒绝，它们不会落进这一段；而虚拟地址连到哪儿由代理决定，代理本来就是我们的默认出口。证据里记 `proxy_virtual_address: true`，事后能看出走的是代理。

**教训**：把"我们的防护拒绝了"读成"对方坏了"，方向就全错了——后面加的 `dns_intercepted`、把 178 条改成 `transient`、写进文档的"等网络恢复"，全都是在这个错误前提上叠的。判断"环境坏了"之前，先用另一个客户端（`curl`/`httpx`）验证一次；它们通、只有我们不通，问题就在我们这边。

### fake-IP 会让"域名不存在"永远查不出来

放开虚拟地址之后，评估集的 `dead` 召回从 1.0 掉到 0.36——16 条真死站变成了 `transient`。原因很直接：

```
this-domain-really-does-not-exist-xyz123.com → 198.18.3.168
```

代理对**不存在的域名也返回虚拟地址**，于是 `getaddrinfo` 永不抛异常，`dns_failure` 在这台机器上永远不会触发。死域名连上去只会得到 TLS 握手超时，被记成 `transport_failure`。

补法是拿第二份事实：`downloads.dns_status()` 走 DNS-over-HTTPS（`LINKMINING_DOH` 可改），**只认 `Status == 3`（NXDOMAIN）**——那是"域名不存在"的权威结论，和 404 一样算终局证据（`dns_nxdomain`）。其它状态一律不下结论：A 记录为空可能只是 AAAA-only，SERVFAIL 更是临时故障，拿它判死会误杀。

只在地址是虚拟地址时才查（正常网络下零开销），按 hostname 缓存（13915 条资源只对应 11560 个域名）。修完 `dead` 召回回到 0.84、精度 0.955。

**DoH 端点自己也会静默失效。** 全量跑了一千多次之后，`https://1.1.1.1/dns-query` 开始被 RST，`dns_status()` 返回 `None`，`dns_nxdomain` 永不触发——评估集上 `dead` 从 22 条掉到 8 条，**日志里一个异常都没有**（查询失败被 `except` 吞了）。现在默认三个端点轮换（`dns.google` / `cloudflare-dns.com` / `doh.pub`），成功的那个升为当前端点；连续三次全失败就熔断停止查询，并在汇总里报 `dns_unchecked` 计数。只要这个数不是 0，`dead` 的数量就得打折看。

### 请求头太"裸"，会被 WAF 直接挂起

`www.canada.ca` 连 30 秒不吐一个字，被记成 `transport_failure`。二分下来不是网络问题：

| 请求头 | 结果 |
| --- | --- |
| `Host` + `User-Agent` + `Accept-Encoding: identity` | 挂起 |
| 只加 `Accept-Encoding: gzip, deflate` | 挂起 |
| 再加 `Accept: */*` 或 `Connection: keep-alive` | **200** |

原来的 `fetch` 恰好只发 `User-Agent` + `Accept-Encoding: identity`——最容易被 WAF 当成脚本的那一种。现在补成 `Accept: */*`、`Connection: keep-alive`、`Accept-Encoding: gzip, deflate`（不声明 `br`/`zstd`，我们解不了，声明了反而会变成 `unsupported_content_encoding`）。

声明了压缩就得能解：`_decode_body` 现在走 `_inflate()`，解压时带上限，防止几 KB 的压缩炸弹把内存吃光。

### 非 ASCII 跳转会被记成"URL 不合法"

`chrome.google.com` 301 到一个带 `–` 的地址，`http.client` 按 Latin-1 解 `Location` 得到乱码 `â`，再 `encode('ascii')` 发请求时抛 `UnicodeEncodeError`，被我们归成 `invalid_url`——**一个活得好好的站，因为我们读不懂一个破折号**。

两处修：`_header_text()` 把 Latin-1 解出来的头再按 UTF-8 试解一次；`_request_target()` 对 path/query 做百分号编码（保留 `%`，避免把 `%20` 变成 `%2520`）。中日韩站点路径里带本国文字是常态，这条不只是修一个站。

### 证书库不全，导致静默关掉证书校验

这一轮还查出另一个更隐蔽的问题，起因是本地复测时 `example.com` 握手失败：

| 证书库 | 结果 |
| --- | --- |
| 系统库（`ssl.create_default_context()`） | 失败，`unable to get local issuer certificate` |
| certifi | 通过 |
| 两者并集 | 通过 |

`example.com` 现在挂在 `Cloudflare TLS Issuing ECC CA 3` 下面，根证书只在 certifi 里有，Windows 的系统 `ROOT` 存储要等系统更新才进。而 `PublicConnection.connect()` 只用了 `ssl.create_default_context()`——**我们这一侧证书库不全**，不是站点证书有问题。

真正的危害不在握手失败，在失败之后：`fetch` 把任何 `SSLCertVerificationError` 都当成"站点证书不可信"，降级成 `verify_mode=CERT_NONE` 重试一次。于是对所有这类站点，我们都在**不校验证书**的前提下抓内容，而且**没有任何记录**。这不是判定错误，是安全漏洞。

改了三处：

1. `_trusted_context()`：同时装系统库和 certifi，取并集（两者互不覆盖——certifi 更新快但缺企业内网根，系统库有内网根但更新慢）。每次新建上下文，不共享：上下文不是线程安全的，14 并发共用一个可能互相踩。
2. `Download.tls_unverified`：降级后必须留痕。`check-sites` 汇总里多一个 `tls_unverified` 计数，`evidence` 里也多一个标记——结论照给（内容可能是真的），但要知道有多少条是在这个前提下得出的。
3. 库内实测**没有一条** `tls_verification_failed`，说明这个降级路径从未把站判死，只影响校验强度。存量不需要修。

### 同一次运行里，一个站点只判一次

库里曾有 **57 个 hostname 带着互相矛盾的结论**：`chiark.greenend.org.uk` 既是 `alive` 又是 `dead`，`comp.nus.edu.sg` 的 28 条资源在 `alive` / `blocked` 之间分裂。原因不在判定规则，在调度——`check-sites` 是按**资源**遍历的，一个域名的 26 条资源各抓一次，每次都独立下结论，于是同一个站在同一次运行里能得出 26 个答案。

那测的其实不是"这个站怎么样"，而是"这一次请求顺不顺"。改法很直接：按 hostname 分组，每组只抓一次，结论扇出给该站的全部资源。代表 URL 取该组里**最像根路径**的那个（`check_site` 遇到深路径 404 本来就要回探根，索性一开始就探根）。13915 条资源对应 11560 个域名，省掉 2355 次重复请求——**请求少了，被 WAF 记住的概率也低**，这一点在 7.8 那次测量里变得很重要。

副作用要说清：代表 URL 从"该资源自己的深路径"变成"根路径"。**这个代价实测过，没有原来想的那么大，也没有到零。**

先划风险面：`pick()` 只有在组里**真的有**根路径资源时才会选根，所以受影响的不是全部 11560 个域名，而是同时有根路径和深路径资源的 **614 个（5.3%）**。在这 614 个里均匀取 20 个，根路径与深路径各判一次：

| 结果 | 条数 | 例子 |
| --- | --- | --- |
| 结论一致 | 19 | `clickup.com`、`haveibeenpwned.com`、`slack.com` 两边都 `alive`；`000webhost.com`、`sanparks.org` 两边都 `blocked` |
| 根路径更宽 | 1 | `uxwing.com`：根路径 200 → `alive`，深路径 403 → `blocked` |
| 根路径更严 | 0 | 没抽到 |

所以"首页有 WAF 而内页没有"这个方向**一次都没出现**，唯一的分歧是反方向的（根路径更好判）。但这不等于可以不管另一个方向：**整站挂在子路径下的站点，根路径本来就是 404**——GitHub Pages 的 `<user>.github.io/<repo>/` 就是标准形态。这类站一旦组里同时有根路径资源，只探根就会判 `dead`，而 `dead` 的复检间隔是 90 天。

补法是照 `check_site` 已有的"深路径 404 回探根"做镜像：**根路径 404/410 时，用该站自己的深路径再问一次**，只有也死了才认死。403 不回探——对方在挡，换个路径问也一样，白花一次请求。回探成功的结论带 `root_fallback` 标记，`check-sites` 汇总里单独计数。下次全量跑完，这个数就是"整站挂子路径下"的真实比例；现在是 0/20，说明它是个安全网，不是热路径。

### 规则切换后的账目对平

判定规则改过之后，旧结论不会自己变成新规则的形状。`dns_failure` 从"判 `dead`"改成"判 `transient`、三次才认死"之后，库里留下 **476 条 `dead` + `dns_failure` + 连续失败 0 次**——这个组合在现行规则下不可能出现，而 `dead` 的复检间隔是 90 天，等于让这 476 个站静默消失三个月。

`reconcile-sites` 专门做这件事，**不联网**：

```bash
linkmining reconcile-sites --dry-run   # 先看有哪些不自洽
linkmining reconcile-sites             # 写回
```

重算规则在 `health.reconcile()`，只改**可以证明**不自洽的记录：终局原因（404/410/no_url）保持 `dead`；失败码的结论和计数由 `FAILURE_CODES` 决定；成功路径的原因（`ok`、`challenge_page`、`domain_for_sale`）不动。全库跑下来只有那 476 条命中，没有误伤。

写回时带 `reconciled: true`，Worker 只更新 `resources` 上的投影，**不写 `site_checks`**——那是一次真实的检测历史，没有新检测就不能覆盖它，否则那天留下的取证会被一条"重算结论"替换掉，等于伪造记录。`site_checked_at` 也不动，所以复检间隔不会被重置。


## 6. 实测

**全量 13915 条**（`check-sites --limit 14000`，14 并发，0.4s 间隔，约 2 小时）。之后按评估集发现的问题改判了两轮（结论分界、fake-IP 根因），2026-12-01 的最终分布：

| verdict | 条数 | 占比 | 说明 |
| --- | --- | --- | --- |
| alive | 11839 | 85.1% | |
| blocked | 1082 | 7.8% | 4xx 与挑战页，服务器答了话 |
| transient | 579 | 4.2% | 490 条是 TLS 握手超时（代理连不到上游） |
| dead | 402 | 2.9% | `dns_nxdomain` 285 + `http_404` 112 + `http_410` 5 |
| parked | 13 | 0.1% | |

**`dead` 现在每一条都有硬证据**：NXDOMAIN（DoH 权威回答"域名不存在"）或者根路径也 404/410。中间那段反复——

- 原来 832 条 `dead` 里 **352 条是深路径 404**，重判后 229 条救回（`url_404_site_alive` 218 + `url_410_site_alive` 11），`unctad.org`、`join-lemmy.org` 的首页都好好的。
- 剩下 592 条里有 476 条是**旧规则**一次解析失败就判死，先由 `reconcile-sites` 改回 `transient`（现行规则要跨三个复检周期）。
- 查清 fake-IP 根因后重判这 476 条：**273 条确认 NXDOMAIN 真死**、188 条仍不可达、1 条复活。所以"改回 transient"是对的——它让这批站重新被检验了一次，而不是在 90 天的死站桶里躺三个月。

**`transient` 579 条里 490 条是 `download_transport_failure`**：TCP 能连（代理接受连接），TLS 握手超时——代理连不到上游。这类站点从我们这一侧看就是不可达，判 `transient` 是诚实的；它们会按 3 天间隔回看，三次之后升级成 `dead`。

`site_verdict` 现在 13915 条全部有值，没有一条是未知状态。此前有 **2 条只有投影值、没有历史行**（`searchbliss.com`、`mgldev.scripps.edu`），`site_checks` 只有 13913 行；2026-11-30 全量重测后这两条也写进去了，现在 13915 行、0 条孤儿投影。当时"批次里两条没落成"的机制仍未查清（`env.DB.batch` 在 D1 上是事务，理论上不该部分成功），但现象已消失。

**先跑的两批抽样**（随机 400 + 全部 467 个有入口的站）作为对照：

| 批次 | alive | blocked | dead | transient | parked |
| --- | --- | --- | --- | --- | --- |
| 随机 300 | 256 (85.3%) | 18 (6.0%) | 16 (5.3%) | 9 (3.0%) | 1 (0.3%) |
| 有入口的 464 | 463 (99.8%) | 0 | 0 | 1 (0.2%) | 0 |

**有入口的站里没有一个是死站。** 这反过来说明入口分析的判定是可靠的：能判 `found` 的站，基本都是真在运营的站。唯一非 alive 的 `canonical.com` 是 `download_transport_failure`——连不上，不是站死了。

有入口的资源数从当时的 467 变成 464：重跑 `analyze-entries` 时会删掉本次结果里没再发现的入口，3 个资源的入口行因此被清掉（资源本身还在）。具体是哪 3 个没留记录。

全量的 alive 比例（84.5%）比抽样（85.3%）低 0.8 个百分点，差距主要落在 `blocked`（6.0% → 6.9%）和 `transient`（3.0% → 4.2%）上——抽样的前 300 条按 `site_checked_at` 排序，恰好赶上库里较新的资源，长尾里的老站更容易失效。

`dead` 的构成（抽查 20 条）：DNS 解析失败 10 条（`affiliate.itunes.apple.com`、`forums.adobe.com`、`cs.usfca.edu` 这类子域确实没了）、HTTP 404 9 条（`nodejs.dev` 已迁到 `nodejs.org`）、HTTP 410 1 条（`topcoder.com`）。

`transient` 的构成（939 条）：`download_transport_failure` 223、5xx 与 52x 60、`dns_failure` 478、**`non_public_address` 178**（本机解析器故障，见第 5 节）。新跑的批次里同类失败会记成 `dns_intercepted`，与"URL 数据写错"分开。

`parked` 只剩 13 条（占 0.1%）。**停放页在库里本来就少**——这些资源是从搜索结果采来的，搜索引擎不会把停放页排到前面。原来 18 条里有 5 条是误判：`homefinder.com`（卖房子）、`afternic.com`（域名交易平台本体）、`keyworddiscovery.com`（维护公告页）、`whitebite.github.io`（GitHub Pages 单页）四条是规则误伤，`beginners.re` 是站点从 `Index of /paywall` 改版成了真的书站。剩下的 13 条逐条看过，都是真停放/停用。

## 7. 已知局限

- **深路径 404 会回探根路径，代价是多一次请求**：`website_url` 常常是多年前的内页，404 不代表站点没了。现在 404/410 会再抓一次根路径，按内容判（防止把停放页当活站）。真死的站多花一次请求，值。评估方法与第一次标注发现的其它问题见 [evaluation.md](evaluation.md)。
- **`blocked` 是"我们读不到"，不是"站点坏了"**：抽样的 4 条 `blocked` 里，1 条挑战页、1 条正常鉴权响应（`ghcr.io` 401）、2 条 403 无法判断。这个类别不能用来说明站点质量。
- **`blocked` 现在也装"站点自己的政策"**：402 支付墙、451 法律原因、重定向打转都在里面，和"反爬挡住我们"混在一个结论值下。要分清得再拆一类（比如 `restricted`），会牵动下游所有按五类筛站的地方，收益只是查询方便——`site_reason` 已经能区分，没做。
- **`transient` 里有 178 条是"我们不知道"**：本机解析器切到 fake-IP 模式时判出来的，站点本身可能完全正常。它们的 `site_reason` 是 `non_public_address`（旧码，存量没改），3 天后自动重测。看分布时别把这 178 条当成"站点在变坏"。
- **`http_status` 和 `final_url` 只在 200 时可靠**：抓取层（`downloads.Download`）现在带 `status` 和 `redirects`，200 走正常返回；非 200 的状态码在异常路径上仍是从 `download_http_403` 这类错误码里正则解析出来的。要精确记录每一次跳转，得把异常路径也改成返回完整响应对象。
- **停放页的召回在 118 条评估集里是 12/13**，剩下那 1 条是 `renovarenergy.com`：根路径跳到 `atom.com/name/RenovarEnergy`（域名交易页）返回 403，系统判 `blocked`。**这是定义之争**——站点确实被挂了待售，但我们只看到 403。日文、德文的停放页会不会漏判成 `alive` 还没验证过，别当成已解决。
- **不做垃圾页识别**：关键词堆砌、隐藏链接、大量无关外链都没做，而且是**用数据否掉的**——118 个入口页内联隐藏内容 0 命中，重复整句唯一命中是价格说明（误判）。证据在 [evaluation.md](evaluation.md) 第 6 节，不要重做。
- **`transient` 的升级要等三个周期**：连续 3 次才降级为 `dead`，所以一个站真的死了，最迟约一周后才会被认出来（复检间隔 3 天）。这是有意的——判早了会误杀维护中的站。阈值没有真实分布支撑，是拍的。
- **JS 渲染的空壳页判 alive**：`rn.mobile.ant.design` 返回 200、1619 字节、正文 0 字符，判 `alive`。保守处理，不误杀。
