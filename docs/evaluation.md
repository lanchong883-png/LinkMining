# 判定质量评估

## 1. 为什么需要

五类存活结论跑完 13915 条之后，没有任何东西能回答"这批判定准不准"。抽样看一眼说"大概八成对"不算结论——换个样本、换个人看，数字就变。

这一层要解决的是**可复算**：

```bash
linkmining sample-sites --per-verdict 10 --output site-sample.csv
# 人工在 label 列填 alive/parked/blocked/transient/dead
linkmining evaluate-sites --input site-sample.csv
```

输出每类的 precision / recall / F1、混淆矩阵、总体准确率，以及判错的那些站（带宿主名，方便回看）。

## 2. 抽样必须分层，且不能用 `random`

**分层**：库里 82.9% 是 `alive`，均匀抽 50 条大概 41 条是 `alive`，`parked`（17 条）、`transient` 这些少数类根本进不了样本——而它们恰恰最容易判错。`--per-verdict N` 每个结论抽 N 条。

**不用 `random`**：抽样由 `sha256(seed:id)` 排序决定，取前 N。同一个库、同一个 seed，谁抽都是同一批；换台机器、换个遍历顺序也还是同一批（已验证：把资源列表倒序传入，抽到的 id 集合完全相同）。评估集要能复算，第一步是样本本身稳定。

## 3. 指标口径

- **没判过某一类时 precision 是 `None`，不是 0**。报 0 会让人以为"这一类全判错了"，实际是"一条都没判成这类"。
- **标注为空的行跳过并单独计数**（`unlabeled`）。评估集填了一半就开始算，最容易把数字算得比实际好看。
- **混淆矩阵的行是人工标注，列是系统判定**，不是反过来。

## 4. 第一次标注（20 条）发现了什么

`--per-verdict 4` 抽 20 条，逐条抓页面判读。**结论比数字本身更重要**——四类里三类都有系统性问题。

### 4.1 `dead` 里 42% 是深路径 404，不是域名没了

| dead 的原因 | 条数 |
| --- | --- |
| `dns_failure` | 477 |
| `http_404` | 335 |
| `http_410` | 17 |
| `non_public_address` | 3 |

**352 条（42.3%）是 4xx**。抽到的 `unctad.org` 和 `join-lemmy.org` 都是这种情况：`website_url` 是一个多年前的内页（`/en/Pages/Publications/...`），页面没了，站点好好的。

`check_site` 原来看到 404 直接判 `dead`——把一个还能投稿的站丢掉。已修：**深路径 404 时回探根路径**，根路径 200 再按内容判一遍（防止把停放页当活站），根路径也 404 才算死。新结论的 `reason` 是 `url_404_site_alive`，`evidence` 里记 `url_status` / `root_status` / `root_kind`。

修完重跑 832 条 `dead`，**229 条（27.5%）其实是活的**。结果见第 5 节。

### 4.2 `blocked` 把"我们读不到"和"站点坏了"混在一起

抽到的 4 条 `blocked`：

| 站 | 实际情况 | 判断 |
| --- | --- | --- |
| `showmelocal.com` | 200，标题 `Security Verification`，滑块验证 | 判对 |
| `ghcr.io` | 401（容器镜像仓库要鉴权） | 站点活着，我们读不到 |
| `toolify.ai` | 403 | 读不到，无法判断 |
| `gusto.com` | 403 | 读不到，无法判断 |

`blocked` 这个类别本身是诚实的（"我们没看到"），但**它不能被当成"站点质量差"**。4 条里 1 条是挑战页、1 条是正常的鉴权响应、2 条无法判断——没有一条是"站点坏了"。

### 4.3 `transient` 里混了根本不是"站点抖动"的失败

578 条 `transient` 的原因分布：

| 原因 | 条数 | 是不是"站点抖动" |
| --- | --- | --- |
| `download_transport_failure` | 374 | 是 |
| `http_503` / `http_500` / `http_502` | 69 | 是 |
| `download_http_402` | 30 | 不是——支付墙 |
| `http_202` | 16 | 不是——服务器应答了 |
| `download_http_400` | 13 | 不是——请求有问题 |
| `redirect_loop` | 12 | 不是——配置问题 |
| `asset_too_large` | 9 | 不是——页面太大 |
| `http_530` / `http_526` | 14 | 是（Cloudflare 源站错误） |

`http_202` 已修：202/203/204 是"服务器应答了但没有正文"，站点是活的。抓取层把非 200 一律当错误是为了资产采集（202 的正文多半是 `{"status":"queued"}`，当文件解析会产出垃圾记录），健康检查不该跟着错。

其余几类（402 支付墙、400 请求问题、`asset_too_large`、`redirect_loop`）**仍然是 `transient`**，这是不准确的，但它们各有各的处理方式，混在一起改风险大。列在这里作为已知偏差。

### 4.4 `parked` 会把"目录索引页"当成停放

`ia801908.us.archive.org/27/items/youtube-...` 返回的是 nginx 的 `Index of /...` 目录列表，被判 `parked`（正文短 + 命中短语）。它既不是停放域名，也不是能投稿的站——是 archive.org 的对象存储目录。

这类页不该进资源库（`NON_OPPORTUNITY_SUFFIXES` 已经拦 `us.archive.org` 这类整域，但漏了 `ia801908.us.archive.org` 这种带编号的子域）。抽到的另一条 `shellstorm.org` 是 nginx 默认页（判对），`weightlosstriumph.com` 是 `Account Suspended`（判对）。

## 5. 修完重跑的结果

`check-sites --verdict dead --force` 重判 832 条：

| 重判结果 | 条数 |
| --- | --- |
| `alive`（`url_404_site_alive`） | 216 |
| `alive`（`url_410_site_alive`） | 11 |
| `alive`（正常抓通） | 2 |
| `blocked` | 8 |
| `parked` | 1 |
| `transient` | 1 |
| 维持 `dead` | 593 |

**229 条（27.5%）被判错了**，其中 227 条是"页面没了但站点好好的"。全库 `dead` 从 832 降到 593，`http_404` 从 335 降到 109——剩下这些是根路径也 404 的，真死。

清单没变（`unreachable` 仍是 1 条），因为 464 个有入口的站本来就全是 alive。这个修复的意义在别处：以后某个站的入口页搬到新路径，`website_url` 里那条旧链接 404，不会再把整站判死。

## 6. 试过但否掉：用结构特征判垃圾页

R2-02 还要求识别垃圾页（关键词堆砌、隐藏链接）。写了一版只保留两条精度最高的信号，在真实页面上测完**否掉了**：

| 信号 | 设计 | 实测 |
| --- | --- | --- |
| 隐藏文本/链接 | 内联 `display:none`、`visibility:hidden`、`font-size:0`、`text-indent:-9999px`、`hidden` 属性，藏起来 300 字以上或 3 条以上链接 | **118 个入口页里 0 命中** |
| 关键词堆砌 | 同一句 40 字以上的话出现 ≥3 次 | 40 页里 1 命中，**是误判**——命中的是价格说明 `Accepted submissions are a one-time $29 or $49 — approved or your money back.`，正常页面本来就会重复几遍 |

否掉的原因：

- **内联样式藏内容已经很少见了**。现代站点用 `class="hidden md:block"` 这类工具类（Tailwind），隐藏靠 CSS 规则，不解析 `<style>` 块就看不到。而解析 CSS 块又会把移动端菜单、折叠面板全算成"隐藏内容"——`display:none` 在正常站点里极常见。
- **"重复整句"分不清堆砌和 CTA**。价格说明、行动号召、免责声明本来就会重复。
- **外链密度判不了**。目录站天然是"几百条外链指向几百个不同站"，按链接密度或外链域名数判会把整个目录站群体误杀——而那正是这个项目的主要目标。实测链接密度最高的几条（`draculatheme.com` 180 链/百词、`17nas.com` 139）都是正常主题站/导航站。

也就是说：**"低价值目录站"和"有用的目录站"的差别在语义，不在结构**。用结构特征判，要么全漏要么全误杀。这和 [entry-conditions.md](entry-conditions.md) 里"多语言方向被数据否掉"是同一类结论——不做，并留下证据。

真正可行的是看正文商业性质（"from $X"、"marketplace"、"submit your tool for $29"）或者交给模型，属于另一个量级的工作。

## 7. 局限

- **循环论证**：`dead` 的标注如果靠"再抓一次还是失败"，算出来的只是复现性，不是准确率。真值要么隔一段时间回看（域名是否恢复），要么人工确认域名已注销。第一次标注里 `homefinder.com`（robots 拒绝）、`toolify.ai`/`gusto.com`（403）都没法判断，只能留空。
- **样本只有 20 条**。这个量级能发现**系统性错误**（比如 42% 的 dead 是深路径 404），但算不出可信的准确率——95% 置信区间宽度大约 ±20 个百分点。
- **标注是我一个人做的**，没有第二人复核。`alive`/`parked` 这种看标题就能定的还好，`transient`/`blocked` 有解释空间。
- **评估集没有版本概念**。`label` 填的是"标注那一刻"的真值，站点之后可能变化。要长期跟踪得把标注日期也记下来（现在只在 `note` 里人工写）。
