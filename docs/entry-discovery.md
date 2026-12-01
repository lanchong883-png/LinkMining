# 提交入口发现：为什么 63.3% 的资源停在域名根

| 项目 | 内容 |
| --- | --- |
| 分析日期 | 2026-11-27（2026-11-30 补全量收尾与多入口，见 5.2.1） |
| 数据基线 | 7801 → 13915 个资源；入口分析已全量跑完，`pending` 归零，`found` 467、入口 628 行 |
| 结论 | 不是"入口藏得深"，而是**多数资源本身不是外链机会**；剩下的是入口不在首页 |

## 1. 三层原因

### 第一层：分类记的是"哪个查询发现的"，不是"这个站是什么"

`resources.category` 由 `infer_category(query, url)` 产出，本质是**发现时的查询标签**。后果：

| 资源 | 被标成 | 实际是什么 | 首页链接 |
| --- | --- | --- | --- |
| `a1caresolutions.com` | guest_post | 医疗账单服务企业站 | `/about/`、`/medical-billing/`、`/contact-us/` |
| `harriscaretracker.com` | guest_post | 医疗追踪 SaaS | 产品页 |
| `pixabay.com` | backlink_list | 图片素材站 | — |
| `leetcode.com` | backlink_list | 刷题平台 | — |

它们来自 `guest post sites list`、`free backlink sites list` 这类清单页——清单说"这站接受投稿"，但站点本身没有投稿入口。**源清单的声明过期或夸大，不是解析错误。**

### 第二层：大部分"资源"本身没有外链机会

35 个分层抽样站点，26 个抓取成功，只有 **4 个（15.4%）** 找到真实入口：

| 站点 | 判定 | 有无入口 | 说明 |
| --- | --- | --- | --- |
| `betalist.com` | directory | ✅ `/submit` | 真实目录，接受提交 |
| `saashub.com` | directory | ✅ `/services/submit` | 真实目录 |
| `gentoo.org` | editorial | ✅ `/get-involved/contribute/` | 开源社区贡献页 |
| `bbb.org` | directory | ✅ `/get-listed` | 商业改进局目录，`/get-listed` 是登记入口 |
| `semrush.com` / `ahrefs.com` / `buzzsumo.com` | platform | ❌ | SEO 工具站，没有投稿入口 |
| `business.google.com` / `bingplaces.com` | platform | ❌ | 商家入驻，不是外链机会 |
| `techcrunch.com` | editorial | ❌ | 媒体，投稿需编辑约稿，无公开入口 |
| `a1caresolutions.com` / `affordableqr.com` | corporate | ❌ | 企业站 |

**15.4% 是这条路径的真实基线**，不是实现缺陷。另有 7 个站点因代理超时未抓到，实际比例可能略高，但不改变结论。

### 第三层：入口确实不在首页（剩余可挖掘部分）

即使站点有入口，首页也未必直接链接：

- 真实入口常在深层：`/blog/write-for-us/`、`/community/write-for-us/`、`/get-involved/contribute/`
- 常在 footer 而非主导航
- 需要看 `/about`、`/contact` 才有线索
- 可用 `sitemap.xml` 直接搜 `write-for-us` 这类路径

## 2. 按站点性质的入口差异（实测）

| 站点性质 | 判定依据 | 入口路径 | 实测样例 |
| --- | --- | --- | --- |
| `directory` | 有 `/submit` 类链接 + "Submit X" 锚文本 | `/submit`、`/add-listing`、`/submit-site`、`/suggest` | `betalist.com/submit`、`saashub.com/services/submit` |
| `directory`（认证型） | `/get-listed`、`/get-accredited` | `/get-listed`、`/list-your-business` | `bbb.org/get-listed` |
| `forum` | meta generator 或 phpBB/Discourse 路径指纹 | phpBB `ucp.php?mode=register`；Discourse `/signup` | `forums.gentoo.org/ucp.php?mode=register` |
| `editorial` | 文章栏目占比、`/blog` 链接数 | `/write-for-us`、`/contribute`、`/guest-post` | `acodez.in/blog/write-for-us/` |
| `profile_site` | 有注册入口 + 分类广告信号 | `/register`、`/signup` | `freeadstime.org/register` |
| `corporate` | 只有 about/services/contact | **无** | `a1caresolutions.com` |
| `platform` | 有注册但无挂资料入口 | **无**（注册不等于外链机会） | `buffer.com`、`99designs.com` |
| `docs` | 域名或标题自述开发者门户 | **无** | `developers.google.com` |

## 2.1 能力矩阵：一个站能做哪些事

"有没有入口"不是一个布尔值。站点支持的具体动作不同，入口路径和判定依据也不同，所以按
**能力**记录，一个站可以同时具备多种能力。

需求里点名的六种：**发表评论 `comment`、发布产品 `product`、发表文章 `article`、
新建博客 `blog`、新建网页 `page`、新建宣传材料 `promo`**。实现上另有三种从清单页场景
必然要带上的：`forum`（论坛发帖）、`directory`（提交目录条目）、`profile`（建个人资料）。

| 能力 | 含义 | 判定依据 | 入口路径 |
| --- | --- | --- | --- |
| `article` | 发表文章 | 路径 + 锚文本 | `/write-for-us`、`/contribute`、`/guest-post` |
| `comment` | 发表评论 | 评论系统特征 | 在具体文章页，首页只能确认有评论系统 |
| `product` | 发布产品 | 路径 + 锚文本 | `/submit-product`、`/launch` |
| `blog` | 新建博客 | **只看锚文本** | "start your blog"、"create a blog" |
| `page` | 新建网页 | **只看锚文本** | "create a free website"、"start building" |
| `promo` | 新建宣传材料 | **只看锚文本** | "create a design"、"make a poster" |
| `forum` | 论坛发帖 | 必须先确认是论坛 | `ucp.php?mode=register`、Discourse `/signup` |
| `directory` | 提交目录条目 | 路径 + 锚文本 | `/submit`、`/add-listing`、`/get-listed` |
| `profile` | 建个人资料 | **锚文本点名 profile/membership**（目录站可放宽） | `/register`、`/create-account` |

### 为什么分两类判定

**投稿类**（article / directory / product / forum）看路径，因为入口路径很有特征，
`/write-for-us` 几乎不可能是别的东西。

**自建类**（blog / page / promo）必须看锚文本，因为它们的入口路径就是 `/signup`——而
`/signup` 是每个 SaaS 都有的。`buffer.com/signup` 只是开个账号，不能因此断定它能建博客。
只有出现 "start your blog"、"create a free website" 这类锚文本，才能确认能力。

**profile 也归到自建类**，这条是踩坑后改的。60 条样本里 profile 只出现 3 次看不出问题，
跑到 400 条时暴露了：`huggingface.co/join`、`jsonbin.io/create-account`、
`ipgeolocation.io/signup`、`sproutsocial.com/signup`、`ads.google.com/signup` 全被判成
"有资料入口"。它们确实能注册，但那是产品开户，不是能挂外链的资料页。现在 profile 必须
锚文本点名 "create your profile"、"member directory"、"join the directory" 才算；
**唯一例外**是站点本身是分类广告/目录站（首页写着 "post an ad"、"add a listing"）——
这种站注册就是在挂条目，路径命中即可。

**forum** 还多一道前置条件：必须先通过引擎指纹确认这站是论坛。否则任何带注册的站都会被
判成论坛。

**comment** 无法从首页判定：评论区在具体文章页上。首页只能通过 `wp-comments`、`disqus`、
`comment-form` 这类特征确认"这站有评论系统"，标记能力但不算找到入口。

## 3. 判定顺序：先判性质，再定能力，再找入口

顺序错了会两头落空：直接按路径找入口，会把文章标题、营销页、通用注册页当入口；先判性质
再找入口，边界站点（企业站带博客、平台带社区）又会判错。最终顺序是：

```
1. 是 docs 域名？（developers./docs./api. 前缀）→ 直接判 docs，注册是产品开户，不是机会
2. 是论坛？meta generator / DOM 标记 / 路径指纹 → 只尝试 forum 能力
3. 是平台？（/profiles、/designers、/experts 大量出现）→ 查已知平台能力表
4. 逐个能力找入口，按「路径命中 + 锚文本命中」打分，≥2 分算找到
5. 找到 → 取分最高者作为 opportunity，并用它反推站点性质
6. 没找到 → 按标题、/blog 占比、about/services 占比判 editorial / corporate
7. 都不像 → unknown
```

第 1 步必须在第 2 步之前：`docs.appgoat.ai` 的注册指向 `dash.appgoat.ai`，锚文本是
"Create a free account"，先判论坛/注册就会把它当成外链机会。

## 4. 必须避开的误判（都踩过）

| 误判 | 现象 | 根因 | 处理 |
| --- | --- | --- | --- |
| 文章标题当入口 | SEJ 的 `/submit-website-chatgpt/596785/` | 锚文本 "How to Submit Your Website to ChatGPT" 命中提交规则 | 入口路径段数 ≤3、不含 4 位以上 ID、锚文本排除 `how to`/`guide`/`tips` |
| SaaS 注册判成论坛 | `buffer.com` → forum | 非论坛站也尝试 `forum_post`，而 `/signup` 是通用路径 | 非论坛站不走 `forum_post` |
| 子串误判论坛 | `business.google.com`、`bbb.org` → forum | 在整页 HTML 搜 `"mybb"`，命中 base64 乱码 `oa3mybb+rs4` 和字段名 `ismybbbredesignenabled` | 只用 meta generator + DOM 标记 + 路径指纹 |
| 服务页当文章 | `a1caresolutions.com` → editorial | `/medical-billing/` 也是长 slug | 文章必须落在 `/blog`、`/news`、`/insights` 等内容栏目下 |
| 营销注册当入口 | SEJ 的 webinar "Register Now" | 锚文本含 register | 排除 webinar/newsletter/event/podcast |
| "Get Started" 当注册 | `99designs.com/web/get-started` | 锚文本太泛 | 从 profile 规则里去掉 |
| SaaS 开户当资料入口 | `huggingface.co/join`、`jsonbin.io/create-account`、`ads.google.com/signup` | profile 只看路径，而 `/signup` 谁都有 | profile 改成必须锚文本点名 profile/membership |
| 跨站链接当入口 | `ahrefs.com` → `signin.letaido.com/sign-up` | 锚文本 "Sign Up" + 路径 `/sign-up` 双命中，但目标不在本站 | 入口必须与页面同站（含子域） |
| 登录地址当注册地址 | `wattes.nl/forum/member.php?action=login` | 论坛的登录/注册是同一个文件，只差查询参数 | 查询参数 `action=login` 直接判 0 分 |
| CMS 开账号当建网页 | `flagstaff.az.gov/MyAccount/ProfileCreate`，锚文本 "Create a Website Account" | 政府站 CMS 模板固定文案，`create a website` 命中 | 锚文本含 "account" 一律排除 |
| 模板页当发布入口 | `shareglint.com/en/templates/launch-day` | 路径规则 `/(launch)` 匹配了 `launch-day` | `launch`、`submit` 后面必须跟 `/?#.` 或结尾 |
| 帮助文档当提交页 | `baileyprintinginc.com/help-center/submitting-your-files/` | `/(submit)` 匹配了 `submitting` 的前缀 | 同上，卡住词边界 |

## 5. 实现与验证

`src/linkmining/entries.py`：

- `discover(html, base_url, category)` → `(site_kind, capability, entry_url, score, capabilities)`
- 入口打分：路径命中 2 分、锚文本命中 1 分、两者都中 3 分；自建类只有锚文本命中得 2 分；≥2 分才算找到
- `analyze(html, base_url, category)` → 落库字段（含 `entry_status`）
- `blocked(reason)` → 抓取失败时的结论，保留待重试
- 26 个离线单测覆盖上述全部误判场景

实测（26 个成功抓取的站点，早期单能力版本）：

| 指标 | 结果 |
| --- | --- |
| 找到入口 | 4 / 26（15.4%） |
| 入口 URL 正确 | 4 / 4 |
| 假阳性（把非入口当入口） | 0 |

## 5.1 什么情况下才允许放弃一个站

用户要求"把没有入口的标出来，这个站就放弃"，但**放弃必须有依据**。所以入口分析状态分成
七种，只有两种能放弃：

| entry_status | 含义 | status | 是否放弃 |
| --- | --- | --- | --- |
| `pending` | 还没分析 | `initial` | ❌ 不能 |
| `found` | 找到入口，且入口页已验证 | `active` | ❌ 保留 |
| `no_entry` | 分析后确认结构上没有入口 | `dropped` | ✅ **可以** |
| `dead` | 域名解析不了 / 首页 404 / 410 | `dropped` | ✅ **可以**（站点已经没了） |
| `not_found` | 站点可能有入口，但首页没找到 | `initial` | ❌ 保留待深挖 |
| `blocked` | 抓取失败（403/超时/重定向循环/5xx） | `initial` | ❌ 保留待重试 |
| `disallowed` | robots.txt 拒绝抓取 | `initial` | ❌ 保留（合规边界，不抓也不判） |

判定规则：

- `found`：首页找到候选入口 **且** 入口页通过验证（有可填表单，或页面明确在讲提交/投稿）
- `no_entry`：站点性质属于 `corporate` / `docs` / `platform` **且**没有任何能力 → 放弃
- `dead`：DNS 失败、首页 404/410 → 站点不存在，放弃
- `disallowed`：robots.txt 明确禁止 → 不抓、不重试、不判
- `not_found`：站点性质属于 `editorial` / `directory` / `forum` / `unknown`，或具备能力但入口
  不在首页（如 comment 需要文章页、平台的创建流程在登录后），或候选入口没通过验证 → 保留
- `blocked`：其余抓取失败 → 保留待重试

**`blocked` 绝不能当放弃。** 抽样时 35 个站里有 7 个因为代理超时没抓到，如果把它们当
"没有入口"处理，会直接误杀 20% 的样本。Worker 端也做了硬约束：`status=dropped` 只接受
`no_entry` 和 `dead`，其余一律拒绝写入。

### 为什么 `blocked` 必须拆成三种

第一版把抓取失败全记成 `blocked`。全量跑完 7801 条后发现这个桶里混了三件性质完全不同的事：

| 失败原因 | 数量 | 真实含义 | 处理 |
| --- | --- | --- | --- |
| `dns_failure` / `404` / `410` | 488 | 站点已经不存在 | `dead` → 放弃 |
| `robots_disallowed` | 237 | 站点拒绝被抓 | `disallowed` → 保留，不重试 |
| `403` / 传输失败 / 重定向循环 / `5xx` | 1290 | 暂时不知道 | `blocked` → 重试 |

代价是可算的：725 条已经能下结论的站躺在重试队列里，每一轮重跑都在重复请求同一批死站。
`ubuntuforums.org`（已迁到 Discourse）、`topix.com`（已关站）都在这个桶里——它们不是
"抓取失败"，是"站点没了"。

## 5.2 全量实测（7801 条）

`linkmining analyze-entries` 分批跑完全量，5 小时 42 分（6 并发、约 2 秒/站，命中候选的
还要多抓一次入口页）。之后修掉三个抓取 bug、把 1387 条 `blocked` 重跑了一遍（12 分钟）。

| entry_status | 首轮 | 占比 | 重跑后 | 占比 | status | 说明 |
| --- | --- | --- | --- | --- | --- | --- |
| `not_found` | 3936 | 50.5% | 4250 | 54.5% | `initial` | 首页没有可确认的入口，保留待深挖 |
| `no_entry` | 1464 | 18.8% | 1524 | 19.5% | `dropped` | docs/corporate/platform，结构性无机会 |
| `blocked` | 1387 | 17.8% | 943 | 12.1% | `initial` | 403 反爬为主，待浏览器/住宅 IP |
| `dead` | 488 | 6.3% | 506 | 6.5% | `dropped` | 域名解析不了 / 404 / 410 |
| `found` | 289 | 3.7% | **326** | 4.2% | `active` | 入口页已验证 |
| `disallowed` | 237 | 3.0% | 252 | 3.2% | `initial` | robots.txt 拒绝抓取 |

重跑把 444 条从 `blocked` 里清了出去：37 条直接变成 `found`，314 条变成 `not_found`
（页面读到了但没入口），60 条判 `no_entry`，18 条 `dead`，15 条 `disallowed`。

能力分布（按 `capabilities` 数组统计，一条资源可同时具备多种能力，故合计大于站点数）：article 161、directory 90、product 85、comment 32、profile 30、forum 23、blog 2、page 1（首轮 289 条口径）。

站点性质分布（`site_kind`，每条资源唯一）：editorial 160、directory 87、forum 23、profile_site 16、platform 3（首轮 289 条口径）。

### 5.2.1 全量收尾：pending 清零与多入口

查询覆盖扩到 38 组后新增 5711 条 `pending`。先抽 300 条 `--dry-run` 验算命中率：

| 抽样 300 条 | found | not_found | no_entry | blocked | dead | disallowed |
| --- | --- | --- | --- | --- | --- | --- |
| 条数 | 8（2.7%） | 198 | 43 | 27 | 16 | 8 |

命中率 **2.7%，低于前 8104 条的 4.0%**——后 25 组查询是长尾，质量在衰减。全量实跑结果与抽样吻合：
5711 条里 found 140（2.45%）。跑完 `pending` 归零，13915 条资源全部有结论。

**七态终态（合计 13915）**：

| entry_status | 条数 | 占比 | status |
| --- | --- | --- | --- |
| `not_found` | 8153 | 58.6% | `initial` |
| `no_entry` | 2695 | 19.4% | `dropped` |
| `blocked` | 1426 | 10.2% | `initial` |
| `dead` | 834 | 6.0% | `dropped` |
| `found` | 467 | 3.4% | `active` |
| `disallowed` | 340 | 2.4% | `initial` |

#### 多入口：候选一直在，只是被丢掉了

改造前 `resources.submission_url` 一站只存一个入口。根因不在抓取，在 `find_entry`：

```python
best, best_score = None, 0
for anchor in soup.find_all("a", href=True):
    ...
    if score > best_score:
        best, best_score = target, score
return best, best_score          # 其余候选直接丢弃
```

一个站同时有 `/write-for-us`、`/submit`、`/register` 是常态，这三个分属 article、product、profile
三种能力，取最高分等于把另外两个入口扔掉。改法是拆成三层：

- `_collect()` 收集全部候选，返回 `{capability: (url, score, anchor_text, matched_path)}`
- `discover()` 保持原签名，取 `ranked[0]`（41 项入口用例不受影响）
- `discover_entries()` 返回全部候选，给写库用

落库用迁移 `0005_multi_entry.sql` 的 `resource_entries`，按 (资源, URL, 能力) 一行，
唯一索引 `(resource_id, entry_url, capability)`，重跑走 `INSERT OR REPLACE`。
`resources.submission_url` 保留为 `is_primary=1` 那行的投影，所以既有查询、导出、报告代码不用改
——回填后核对主入口与 `submission_url` **不一致 0 条**。

回填用 `--retry-found`（只补入口，不改已有结论；重抓判成 `not_found` 的 10 条保留原结论）：

| 指标 | 数值 |
| --- | --- |
| 入口行数 | 628 |
| 覆盖资源 | 464 |
| 平均每资源 | 1.35 条 |
| 不同 URL 的多入口站 | **38** |
| 同 URL 多能力（`/submit` 既是 product 又是 directory） | 112 |
| 带锚文本证据 | 627 / 628 = 99.8% |

**统计"一个站有几个入口"必须用 `count(distinct entry_url)`**，按行数会把 112 个同 URL 多能力的站算成多入口。

真多入口的例子（不同 URL、不同能力，各自有用）：

| 站点 | 入口 |
| --- | --- |
| `aiagentslisting.com` | article → `/write-for-us`；product → `/submit` |
| `enterpriseleague.com` | article → `/blog/write-for-us/`；profile → `/register` |
| `lovemydress.net` | article → `/submissions`；profile → `/register` |
| `allbusiness.com` | article → `/guest-post-overview`；profile → `/business-directory` |

#### 证据链只到锚文本这一层

`evidence` 存 `anchor_text`、`matched_path`、`source_page`、`method`，能回溯"这条入口是凭什么判出来的"：

```json
{"anchor_text": "SUBMIT A GUEST POST", "matched_path": "/guest-blog-post-form/",
 "source_page": "https://amraandelma.com/", "method": "homepage"}
```

574/628 条有状态码和最终地址，其余 54 条是重抓失败。
其中 205 条的 `final_url` 和 `entry_url` 字符串不同，但**只有 25 条真的换了 host 或路径**——
其余是末尾斜杠和 `www.` 规范化。真换了地址的里面最典型的是 `weebly.com/signup` →
`app.squareup.com/signup`（正好印证它根本不是投稿页）和 `tutsplus.com/write-for-us` → `/teach`。
`page_hash` 补上了（迁移 `0012_entry_page_hash.sql`），用来回答状态码回答不了的问题：投稿页从"接收投稿"改成"已停止接收投稿"，`http_status` 一直是 200，从状态码和最终地址上都看不出变化。见 5.2.2。

### 5.2.2 入口页内容指纹（`page_hash`）

只解决"变了没有"，**不解决"变成什么"**——变了就重新跑一次 `confirm_entry`，那才是判断入口还成不成立的地方。所以宁可敏感：误报的代价是多一次确认请求，漏报的代价是拿着一份已经失效的入口去提交。

指纹 = SHA-256(规范化正文 + 表单字段名)：

| 处理 | 为什么 |
| --- | --- |
| 去掉 `script`/`style`/`noscript` | 里面常有时间戳、nonce、构建号，每次都不同 |
| 压掉空白 | 排版改动不该算改版，否则每次改样式都要重判一遍入口 |
| 抹掉正文里的时间和日期（`<time>`/`<date>` 占位） | 页脚"生成于 21:58"一分钟变一次，跟投稿页有没有改毫无关系。见下面那次误报 |
| 附上 `form` 里 `input`/`textarea`/`select` 的 `name`（排序） | 投稿页从"填网址"改成"留邮箱等通知"时，正文可能只改一句话，表单结构却完全不同 |

**只抹时间，不抹数字**：价格从 `$99` 变 `$199` 是真的变了，必须报出来。

同时存正文长度 `page_hash_len`，用来区分"改了几个字"和"整页换掉"——它只做解释，不参与判定。

#### 第一次跑就抓到一次误报

回填 628 条入口之后，只有一条被标成"改版"：`freehostforum.com/register`，指纹在 15 分钟里出现了三个不同值，**正文长度却一直是 2415 字符**——长度没变说明不是内容改了。查下来是页脚：

```
All times are GMT-5. This page was generated at 21:58 PM.
```

XenForo 一类论坛的页脚带分钟级时间戳，一分钟换一个值。这类页面如果不抹时间，**每次复检都会报改版**，改版信号就废了。

补了 `_VOLATILE` 四条正则（时/分、`2026-12-01`、`12/01/2026`、`Nov 30, 2026`），把时间替换成定长占位符（长度也从 2415 变成 2413，稳定）。修完同一个地址隔 60 秒抓两次，指纹一致。

顺手量了一下整体抖动：取 20 条已有指纹的入口，隔 75 秒各抓两次，**19 条一致、0 条变化、1 条抓取失败**——指纹本身是稳的，之前那次是个例。

因为算法改过，库里 489 条旧基线不可比（拿旧指纹和新指纹比，每一条带时间戳的页都会假报改版），已全部清空；下一次 `check-conditions` 会重新记基线，**第一次记录不判改版**。

写入有两条路径，改版判定规则必须一致（两边都写了同样的 `CASE`）：

1. **入口发现**（`/resources/analyze`）：确认入口页时顺手算一次，`_attach_page` 里。
2. **条件复检**（`/entries/conditions`）：`check-conditions` 本来就要抓入口页，多算一次 SHA-256 不额外发请求。**这是日常来源**——入口发现只跑过一轮，靠它才补得满库。

变化时才动 `page_changed_at` 和 `previous_page_hash`；没抓到内容（403、超时、编码认不出）就传 NULL，用 `COALESCE` 保留旧值——**抓取失败不是"页面变了"**。查改版过的入口：

```bash
linkmining entries --changed --limit 50
```

实测（2026-12-01）：`check-conditions` 抓到 2 条入口页、2 条都写进了指纹，4 条抓取失败的不写；把一条的旧指纹人为改坏再复检，`page_changed_at` 被置为当时时间、`previous_page_hash` 留下被改坏的值，`entries --changed` 正好选出这一条。

### 5.3 精度：为什么必须验证入口页

第一版全量跑完得到 524 条 `found`。抽样 50 条读入口页标题，**约 25% 是错的**：

| 误判 | 实例 | 根因 |
| --- | --- | --- |
| 登录墙 | `icma.org` 标题 "Login Required"，正文却写 "Sign In or Create an Account" | 只看正文语义，没先看标题 |
| 成员名录浏览页 | `gpwa.org/members/index.asp?sort=A`、`publicpower.org/directory-search-results` | 锚文本写着 "member directory"，于是被当成"能挂资料" |
| 别人的资料页 | `seo-forum.se/u/hasan` | `/u/<用户名>` 命中了 profile |
| 讲客座博客的文章 | `ahrefs.com/blog/guest-blogging/`、`linkbuilder.io/guest-posts/` | `/blog/` 下的内容被当成投稿页 |
| 首页当入口 | `activecampaign.com/`、`btugraph.com/` | 把根路径记成 `submission_url`，等于没有入口 |

根因只有一个：**`found` 完全来自首页锚文本的猜测，从来没验证过那个 URL 是不是真的入口页。**

所以加了两道关：

1. **候选筛选**（首页）：路径必须卡词边界（`/wiki/Joint-stock_company` 曾命中 `/join`）、
   排除浏览页/内容区/文件/根路径、论坛脚本必须带 `mode=register`。
2. **入口页验证**：抓候选 URL，页面必须有可填表单，或正文/表单里明确出现"提交、投稿、
   添加条目、创建资料"这类语义；标题写着登录/注册的一律判负。

三轮收敛（同一批站点反复重跑）：

| 轮次 | found | 变化 |
| --- | --- | --- |
| 只靠首页锚文本 | 524 | — |
| + 入口页验证 | 317 | −39% |
| + 浏览页/内容区/论坛脚本收紧 | 292 | −8% |
| + 词边界与登录页优先判负 | **289** | −1% |

### 5.4 剩余精度与已知误判

对 289 条抽样 50 条人工判读：

| 判定 | 数量 | 说明 |
| --- | --- | --- |
| 真入口 | 38（76%） | `/write-for-us/`、`/submit`、`/ucp.php?mode=register`、`/add-listing` |
| 边界 | 7（14%） | 付费投放服务页（`linkdr.com/guest-post-service`）、"建议补充来源"（`gnews.io/suggest-a-missing-source`）——花钱能发或能进库，但不是免费投稿 |
| 明确错误 | 5（10%） | 清单文章（`linkbuilder.io/guest-posts/`）、对比文（`backlinkgpt.com/compare/guest-post-marketplaces`）、产品反馈表单（`forum.figma.com/suggest-a-feature-11`）、arXiv 投稿协议页 |

把"付费投放"也算机会的话，可用率约 90%。**剩下 10% 是语义问题，不是路径问题**：
"卖 guest post 的服务页"和"收 guest post 的投稿页"路径几乎一样，表单也都有。这一层要靠
页面正文判断商业性质（出现价格、"from $X"、"marketplace"），或者交给模型，属于 Phase 2。

### 5.5 修正的误判清单

| 现象 | 根因 | 处理 |
| --- | --- | --- |
| `huggingface.co/join`、`ads.google.com/signup` 等 33 条被判成"有资料入口" | `profile` 只看路径，而 `/register`、`/signup` 每个 SaaS 都有 | `profile` 改成必须锚文本点名 profile / member directory |
| `steubenrec.com`、`washingtonelectric.coop` 判成资料入口 | 锚文本 "Become a member" 被当成 profile | 会员是客户身份，从 profile 锚文本里去掉 |
| `aitoolsaver.com`、`brightlocal.com` 判成"能建网页" | 测评页写着 "Create a free website"，指向联盟链接 | 自建类（blog/page/promo）只对已知平台站成立 |
| `ahrefs.com` → `signin.letaido.com/sign-up` | 跨站链接，锚文本和路径双命中 | 入口必须与页面同站 |
| `en.wikipedia.org/wiki/Joint-stock_company` | `/Joint-` 命中 `/join` | 路径片段必须卡词边界 |
| `agencyspotter.com`、`alltrails.com` 的 `/signup` 单独过线 | 首页出现裸的 "list your" 就把 profile 降级成"路径即可" | `list your` 必须带宾语 |
| `forum.earlybird.club/forums/suggestions-feedback` | `suggest` 没有词边界 | 改成 `suggest(?=[/?#._-]|$)` |
| `advertising.amazon.com/.../new-product-campaigns` | `new-product` 太泛 | 从 product 路径里去掉 |
| `embedsocial.com/blog/submit-guest-post.md` | 仓库里的 Markdown 文档 | 路径带文件扩展名的一律排除 |

### 5.6 blocked 重跑：三个抓取 bug 与反爬实测

首轮 1387 条 `blocked` 按失败原因拆开，**近四分之一根本不是反爬**：

| 原因 | 条数 | 真实性质 |
| --- | --- | --- |
| `download_http_403` | 563 | 真反爬，Cloudflare challenge 为主 |
| `transport` | 258 | 网络层失败，可重试 |
| `redirect_limit` | 206 | **代码 bug** |
| `tls_verification_failed` | 91 | **代码 bug** |
| `503/429/500/502/520/521/530` | 105 | 服务端暂时故障，可重试 |
| `402` | 25 | 付费墙，不是反爬 |
| `unsupported_content_encoding` | 10 | **解压逻辑 bug** |
| `invalid_url` | 6 | 脏数据 |

#### `redirect_limit` 的根因：Host 头带了端口

`http.client.HTTPConnection.default_port` 固定是 80。连 443 端口时它认为端口非默认，
于是发出 `Host: example.com:443`。nginx 见到带端口的 Host 会 301 回规范域名，
而 301 的 `Location` 又是同一个 URL——`fetch` 判定重复就报 `redirect_limit`。

诊断走了不少弯路才定位：`httpx` 和 `curl` 访问同一个站都是 200，只有我们的连接 301；
换 User-Agent、换 Accept-Encoding、查 DNS 记录、试 ALPN 协商，全都不改变结果；
最后手动用裸 socket 发一个不带端口的 `Host`，立刻 200。

修法是 `PublicConnection.__init__` 里一行：`self.default_port = port`。

#### 三处修复与实测收益

| 修复 | 抽样重抓 | 救回 |
| --- | --- | --- |
| Host 不带端口 + 重定向 6→12 跳 + 循环检测 | 8 条 | **5 条** |
| 证书校验失败时降级重试一次（记录 `insecure`） | 8 条 | **3 条** |
| 按 `Content-Encoding` 解压 gzip/deflate，而不是判失败 | 8 条 | **7 条** |

全量重跑 1387 条的结果：**37 条变成 `found`**，314 条变成 `not_found`，60 条 `no_entry`，
18 条 `dead`，15 条 `disallowed`，剩 943 条仍 `blocked`。

#### 剩下的 943 条：需要换 IP，不是换工具

对 403 站点做过两组对照实验：

| 方案 | 许可证 | 实测 |
| --- | --- | --- |
| `curl_cffi`（TLS/JA3 指纹） | MIT | 20 条样本，403→200 只有 4 条；另有 3 条本来就该重试成功 |
| `patchright`（Playwright 隐身补丁） | Apache-2.0 | CF challenge 5 条过 2 条，10–17 秒/站 |

顽固 403 的响应高度一致：`server: cloudflare`、带 `cf-ray`、正文固定 ~5900 字节、
标题 `Just a moment...`——都是 Cloudflare Managed Challenge。这类拦截靠 TLS 指纹过不去，
必须真正执行 JS 或换住宅 IP。

结论：**换指纹收益有限，换出口 IP 才是关键**。在拿到住宅代理之前，这 943 条不应该反复重试
（只是给对端增加无意义的请求）。

## 6. 还能怎么提升召回

首页只能覆盖 4.2%。**但先说清楚归因**：4.2% 低，主要不是因为入口规则差，而是**输入太少**。
2026-11-29 已把查询覆盖从 13 组扩到 38 组（GitHub 20 组跑满，Google 17/30——搜索引擎全线拦截），
资源从 7801 涨到 **13915（+78%）**，独立站点从 6962 涨到 11560。在给定输入下，
规则的精度是 76–90%，召回低是源数据规模问题。

**Google 侧还剩 13 组补不了**：当前出口 IP 下 Google `/sorry`、DDG 与 Mojeek 挑战页、
Bing 结果降级、Brave 429 转人机验证。需要 SerpAPI key 或住宅 IP，不是代码问题。

下面四条下探手段都已实测，收益依次递减：

1. **`sitemap.xml` 路径搜索**（已实现，`--sitemap`；实测收益 0.8%）：解析 sitemap，
   index 时优先取 page 类子 sitemap，只认路径首段。**120 条样本只命中 1 条**
   （`awesome.tools/submit`，已验证是带表单的真入口）。收益非零但极低，且每站要 7 次额外请求；
   按此推算全量 4250 条约需 3 小时换 35 条，性价比远低于修那三个抓取 bug（12 分钟换 37 条）。
2. **页脚/导航子页深挖**（已实现，`--deep`；实测收益 0）：`crawl_targets` 优先取 footer 里的
   contact / write-for-us / advertise 等链接，再退到全页，每站最多 4 个额外请求。
   **拿 120 条 `not_found` 实测：`found` 0 条，114 条仍是 `not_found`，6 条 `blocked`。**
   抽样诊断过几条：`inc42.com` 的「Contribute On Inc42」其实指向 `/contact/`（联系表单），
   `seochat.com` 首页没有任何投稿语义链接。结论是这批站的页脚里本来就没有投稿入口，
   继续在导航上做文章没有意义。
3. **常见路径探测**（已试，性价比低）：对 `inc42.com`、`seochat.com`、`hensonefron.com`
   各试 10 个常见路径（`/write-for-us/`、`/contribute/`、`/guest-post/`、`/advertise/` 等），
   **全部 404**。这类站没有公开投稿页，探测只会制造无效请求。
4. **源数据里已给的入口**（已做）：现有资源中本身带 `/write-for-us`、`/guest-post` 的，
   直接在首页就能匹配到，不需要额外探测。

**一个必须澄清的判断**：`not_found` 不等于「入口藏在别处」。三种手段都试过了——
页脚下探 0/120、常见路径探测 0/30、sitemap 1/120。这批站大多是真的没有投稿入口。
把「没查到」默认成「有但没找到」，只会在 4250 条上反复做无效抓取、给对方站点增加无意义请求。
继续加码的收益已经低于成本，**应该把力气转到扩大源数据，而不是继续榨这 4250 条**。

## 7. 对"backlink list"类别的重新判断

`backlink_list` 占 4268 条（54.7%），是最大类别。但它混了两类东西：

- **索引页**：真正的"外链清单"，价值在于继续挖掘它列出的站
- **被清单列出的站**：本身是不是机会，要按上面的规则单独判定

这两类在库里没有区分，导致"资源"里混入了大量索引页和被推荐站。**建议 Phase 2 拆成 `index_page`（继续挖掘）和 `target_site`（做入口发现）**，否则 54.7% 这个大类永远说不清。

这个问题的规模已经量化：7801 条资源只对应 **6962 个独立 hostname**，367 组站存在多页，
造成 839 次（10.8%）重复抓取。最极端 `marketingtoolslist.com` 有 44 条资源，每条是一个工具
详情页（`/accu-ranker`、`/pitchbox`、`/yoast-seo`…），全部 `not_found`。对「在哪能留外链」
这个目标来说，一个目录站只需判定一次。这同时放大了 `not_found` 的占比——`not_found` 本身
是全局现象（多页站 58.5% vs 单页站 53.8%），但 44 倍重复会把单个站的结论重复计入统计。
