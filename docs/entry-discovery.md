# 提交入口发现：为什么 63.3% 的资源停在域名根

| 项目 | 内容 |
| --- | --- |
| 分析日期 | 2026-11-27 |
| 数据基线 | 7801 个资源，其中 4937 条（63.3%）只有域名根路径，`submission_url` 100% 为空 |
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
五种，只有一种能放弃：

| entry_status | 含义 | status | 是否放弃 |
| --- | --- | --- | --- |
| `pending` | 还没分析 | `initial` | ❌ 不能 |
| `found` | 找到入口 | `active` | ❌ 保留 |
| `no_entry` | 分析后确认结构上没有入口 | `dropped` | ✅ **只有这一种** |
| `not_found` | 站点可能有入口，但首页没找到 | `initial` | ❌ 保留待深挖 |
| `blocked` | 抓取失败（403/超时/5xx） | `initial` | ❌ 保留待重试 |

判定规则：

- `found`：首页找到可直达的入口 URL
- `no_entry`：站点性质属于 `corporate` / `docs` / `platform` **且**没有任何能力 → 放弃
- `not_found`：站点性质属于 `editorial` / `directory` / `forum` / `unknown`，或具备能力但入口
  不在首页（如 comment 需要文章页、平台的创建流程在登录后）→ 保留
- `blocked`：抓取失败 → 保留

**`blocked` 绝不能当放弃。** 抽样时 35 个站里有 7 个因为代理超时没抓到，如果把它们当
"没有入口"处理，会直接误杀 20% 的样本。Worker 端也做了硬约束：`status=dropped` 必须
同时 `entry_status=no_entry`，否则拒绝写入。

## 5.2 接入流程后的实测（460 条真实资源）

`linkmining analyze-entries --limit 460 --workers 6`，一次跑完约 15 分钟（6 并发、2 秒/站）：

| entry_status | 数量 | 占比 | status | 说明 |
| --- | --- | --- | --- | --- |
| `found` | 33 | 7.2% | `active` | 首页有可直达的入口 URL |
| `no_entry` | 86 | 18.7% | `dropped` | corporate / docs / platform，结构性无机会 |
| `not_found` | 237 | 51.5% | `initial` | 保留待深挖 footer / 子页 |
| `blocked` | 104 | 22.6% | `initial` | 403 / transport_failure，保留待重试 |

能力分布：article 16、forum 8、product 7、directory 2。

### 精度核验

对 33 条 `found` 逐条人工判读，并把入口 URL 全部再抓一遍：

| 指标 | 结果 |
| --- | --- |
| 入口当场可打开 | 28 / 33 |
| 抓取失败 | 5（transport_failure / 403，**没有一条 404**） |
| 人工判定为真入口 | 29 / 33（88%） |
| 明确误判 | 2（`rankingchamps.com`、`linkdr.com` 是"卖 guest post"的服务页，不是收稿入口） |
| 边界情况 | 3（`lazarus.day`、`themexpert.com`、`mipsregistry` 是提交数据/报告，不是投稿） |

对照第一版规则（同一批 460 条，`found` 71 条）：人工判读只有约 35 条是真入口（**49%**），
其中 33 条来自 `profile` 误判。修正后 `found` 从 71 降到 33，精度从 49% 升到 88%，
代价是 6 条可能成立的 profile 入口退回 `not_found`（仍在库里，只是不再标成"已找到"）。

### 修正的 4 类误判

| 现象 | 根因 | 处理 |
| --- | --- | --- |
| `huggingface.co/join`、`jsonbin.io/create-account`、`ads.google.com/signup` 等 33 条被判成"有资料入口" | `profile` 只看路径，而 `/register`、`/signup` 每个 SaaS 都有 | `profile` 改成必须锚文本点名 profile / member directory |
| `steubenrec.com`、`washingtonelectric.coop`、`asahq.org` 判成资料入口 | 锚文本 "Become a member" 被当成 profile | 会员是客户身份，从 profile 锚文本里去掉 |
| `aitoolsaver.com/tools/hostinger-...`、`brightlocal.com/reputation-manager/` 判成"能建网页" | 测评页写着 "Create a free website"，指向联盟链接 | 自建类（blog/page/promo）只对已知平台站成立 |
| `ahrefs.com` → `signin.letaido.com/sign-up` | 跨站链接，锚文本和路径双命中 | 入口必须与页面同站 |

**22.6% 的 `blocked` 是本地网络环境问题**（代理对部分站点返回 403、部分站点重定向死循环），
不是站点没有入口。这批要等网络稳定后 `--retry-blocked` 重跑。

吞吐：6 并发下约 2 秒/站。全量 7801 条约 4.3 小时，需分批执行。

## 6. 还能怎么提升召回

当前只看了首页。按性价比排序：

1. **footer + `/about` 二次抓取**：入口常藏在 footer。约多 1 次请求/站。
2. **`sitemap.xml` 搜关键词**：直接找 `/write-for-us` 类路径，不依赖导航结构。1 次请求，覆盖深页。
3. **常见路径探测**：`HEAD /write-for-us`、`/submit`、`/add-listing`。命中即用，但 404 多。
4. **源数据里已给的入口直接采信**：现有 97 条资源带 `/write-for-us`、`/guest-post`，这些不用探测。

## 7. 对"backlink list"类别的重新判断

`backlink_list` 占 4268 条（54.7%），是最大类别。但它混了两类东西：

- **索引页**：真正的"外链清单"，价值在于继续挖掘它列出的站
- **被清单列出的站**：本身是不是机会，要按上面的规则单独判定

这两类在库里没有区分，导致"资源"里混入了大量索引页和被推荐站。**建议 Phase 2 拆成 `index_page`（继续挖掘）和 `target_site`（做入口发现）**，否则 54.7% 这个大类永远说不清。
