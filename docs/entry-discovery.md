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

## 3. 判定顺序：先找入口，再定性质

反过来做会两头落空：先判性质，边界站点（企业站带博客、平台带社区）会判错，进而找错入口。

```
1. 论坛指纹？ → 是则只找注册入口
2. 按 guest_post → directory_listing → profile_link 顺序找入口
3. 找到 → 据入口反推性质（editorial / directory / forum / profile_site）
4. 没找到 → 判是否 docs / corporate / platform（这些本来就没有机会）
5. 都不像 → unknown
```

## 4. 必须避开的误判（都踩过）

| 误判 | 现象 | 根因 | 处理 |
| --- | --- | --- | --- |
| 文章标题当入口 | SEJ 的 `/submit-website-chatgpt/596785/` | 锚文本 "How to Submit Your Website to ChatGPT" 命中提交规则 | 入口路径段数 ≤3、不含 4 位以上 ID、锚文本排除 `how to`/`guide`/`tips` |
| SaaS 注册判成论坛 | `buffer.com` → forum | 非论坛站也尝试 `forum_post`，而 `/signup` 是通用路径 | 非论坛站不走 `forum_post` |
| 子串误判论坛 | `business.google.com`、`bbb.org` → forum | 在整页 HTML 搜 `"mybb"`，命中 base64 乱码 `oa3mybb+rs4` 和字段名 `ismybbbredesignenabled` | 只用 meta generator + DOM 标记 + 路径指纹 |
| 服务页当文章 | `a1caresolutions.com` → editorial | `/medical-billing/` 也是长 slug | 文章必须落在 `/blog`、`/news`、`/insights` 等内容栏目下 |
| 营销注册当入口 | SEJ 的 webinar "Register Now" | 锚文本含 register | 排除 webinar/newsletter/event/podcast |
| "Get Started" 当注册 | `99designs.com/web/get-started` | 锚文本太泛 | 从 profile 规则里去掉 |

## 5. 实现与验证

`src/linkmining/entries.py`：

- `discover(html, base_url, category)` → `(site_kind, opportunity, entry_url, score)`
- 入口打分：路径命中 2 分、锚文本命中 1 分、两者都中 3 分；≥2 分才算找到
- 9 个离线单测覆盖上述全部误判场景

实测（26 个成功抓取的站点）：

| 指标 | 结果 |
| --- | --- |
| 找到入口 | 4 / 26（15.4%） |
| 入口 URL 正确 | 4 / 4 |
| 假阳性（把非入口当入口） | 0 |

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
