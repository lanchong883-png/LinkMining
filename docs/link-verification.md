# 链接验证（Phase 5）

| 项目 | 内容 |
| --- | --- |
| 完成日期 | 2026-11-30 |
| 代码 | `src/linkmining/verify.py`、`verify-link` 命令、迁移 0008 |
| 数据 | `link_checks` 表，一条链接每次验证存一行 |
| 结论 | 链接存在性、rel 标记、落点可访问三项已可自动判定；索引信号未做（搜索引擎在当前出口被拦） |

## 1. 为什么需要

前四个阶段回答的都是「能不能做」：入口在哪（Phase 3）、要不要钱要不要注册（Phase 4）。它们都基于**抓取那一刻**的页面。

链接发出去之后是另一回事：

- 目录站可能把收录页删了，`submission_url` 一个字都不会变
- 审核通过时给的是 dofollow，过几个月悄悄改成 `rel="nofollow"`
- 链接还在，但 href 被换成首页或推广页——形式上存在，实际上没有指向你的内容
- 同一条链接在页面上出现两次（正文 + 作者卡），一条 dofollow 一条 nofollow

这四种情况只有**回访来源页**才能发现。所以 Phase 5 的输入不是入口 URL，而是「来源页 + 目标地址」这一对。

## 2. 判定什么

| 项 | 怎么判 | 为什么重要 |
| --- | --- | --- |
| 存在性 | 解析来源页所有 `<a href>`，按 host + path 匹配 | 链接被删是最常见的失效方式 |
| rel 标记 | `rel` 拆词，命中 `nofollow`/`sponsored`/`ugc` 即不算数 | 决定这条外链有没有价值 |
| 落点 | 抓一次目标地址，记录最终 URL 与跳转链 | 被重定向到首页等于失效 |
| 同页多链 | 全部保留，不取第一条 | 多链里可能一条 dofollow 一条 nofollow |

匹配用 host + path，**忽略查询串和锚点**：`?utm_source=feed` 还是同一条链接。`www.` 与不带 `www.` 视为同一站点，末尾斜杠也归一。

`noopener`、`noreferrer` 只记录不判定——它们不影响权重传递，和 `nofollow` 不是一回事。

## 3. `verdict` 与 `destination` 必须分开

这是本模块唯一一处设计上的关键取舍。

一条链接挂在页面上，但目标站返回 403——这两件事都要记，但不能混成一个结论：

| 字段 | 取值 | 含义 |
| --- | --- | --- |
| `verdict` | `dofollow` / `nofollow` / `missing` / `unreachable` | 链接本身在不在、算不算数 |
| `destination` | `ok` / `http_403` / `download_transport_failure` … | 链接指向的地址还能不能打开 |

第一版把两者合成一个 `verdict`，实测 `radar.cloudflare.com` 那条链接被判成 `unreachable`——链接明明好好挂在 Hacker News 上，只因为目标站对抓取返回 403。**把「没看到」当成「没有」**，和当初把 `blocked` 当成 `no_entry` 是同一个错误。

现在 `found=True, verdict=dofollow, destination=download_http_403`，两个事实各自成立。

## 4. 实测

用 Hacker News 首页当来源页，从页面上取真实外链回查（2026-11-30）：

| 来源 | 目标 | verdict | 落点 | 说明 |
| --- | --- | --- | --- | --- |
| `news.ycombinator.com` | `cyrusjavan.com/posts/solving-with-uniqueness/` | dofollow | ok | 正常 |
| `news.ycombinator.com` | `joshuawolk.com/writing/…` | dofollow | ok，跳转 1 次 | 目标地址带尾斜杠，被 301 到规范地址，跳转链已记录 |
| `news.ycombinator.com` | `radar.cloudflare.com/post-quantum` | dofollow | `http_403` | 链接存在，目标站拒绝抓取——两个事实分开记 |
| `news.ycombinator.com` | `example.com/not-on-this-page` | missing | — | 页面上没有这条链接 |

跳转链确实有用：第二条的目标 URL 少了尾斜杠，实际落点带尾斜杠，`redirect_hops=1`、`target_final_url` 记录的是规范地址。只看 href 会以为链接指错地方。

## 5. 抓取层的配套改动

`Download` 之前只有 body/url/content_type/etag/last_modified，**没有状态码，也没有跳转链**。`fetch` 只在 200 时返回，状态码被丢在 `CollectionError` 的 code 字符串里（`download_http_403` 这种），调用方拿不到数字。

这次加了两个字段：

- `status: int = 200` —— 恒为 200，但让调用方拿到「确认过的 200」而不是自己假设
- `redirects: tuple[str, ...]` —— 跳转经过的地址，不含最终地址

**这里有个我写错过的记录**：上一轮说「顺带补上了 `resource_entries.http_status` 的空缺」，实际只给 `Download` 加了字段，写入路径一直没接——查库时 `http_status` 还是 0/621。这一轮才把 `_attach_page` 接到入口分析的三条路径（首页 / 深挖 / sitemap）上，并重跑 467 个已 found 的资源回填：**574/628 条入口有状态码和最终地址**，其余 54 条是这次重抓失败的。

回填还顺带发现 205 条入口地址抓回来的字符串和原地址不同，但**只有 25 条真的换了 host 或路径**（其余是末尾斜杠和 `www.` 规范化）。真换了的比如 `weebly.com/signup` 跳到 `app.squareup.com/signup`、`tutsplus.com/write-for-us` 跳到 `/teach`——正好印证前一个根本不是投稿页。

## 6. 用法

```bash
# 单条
python -m linkmining.cli verify-link \
  --source https://directory.example/my-listing \
  --target https://mysite.example/

# 批量：CSV 两列，认表头也认无表头
python -m linkmining.cli verify-link --input links.csv --workers 4

# 按提交记录复检：只验「已收录 + 有收录页地址 + 到了复检日子」的
python -m linkmining.cli verify-link --from-submissions \
  --target https://mysite.example/ --due-days 14
```

输出每条的 `verdict`、`rel`、`destination`，写进 `link_checks`。同一对 (来源, 目标) 每次验证新增一行，**不覆盖**——「这次 dofollow、下次被改成 nofollow」这件事本身就是要观测的信号。

`--from-submissions` 从 `submissions` 表里取 `approved` 且有 `published_url` 的记录当来源页，目标统一用 `--target`。到期判断取 `/v1/link-checks/latest`（每个 pair 最近一次验证），没到 `--due-days` 的跳过，避免每天重抓同一批页面。见 [submission-tracking.md](submission-tracking.md)。

## 7. 局限

- **索引信号没做**：`R5-01` 要求观测索引状态，但当前出口 IP 下 Google 全线拦截（见 [handoff.md](handoff.md) 的查询覆盖一节），没有可靠来源。这一项需要 SerpAPI 之类的付费通道才能补。
- **只认 HTML 里的 `<a href>`**：JS 注入的链接、`<link>` 标签、图片外链都抓不到。目录站常见 JS 渲染，这类站会误判 `missing`。
- **落点只跟第一条**：同页多链时只对第一条抓目标地址。多链指向同一目标，落点结论通用；但如果多链指向不同 URL（比如一条指首页一条指内页），落点只反映第一条。
- **`missing` 不等于「被删」**：可能是 JS 渲染、可能是页面结构变了、也可能是链接挪到了分页。判 `missing` 时应该人工看一眼再下结论。
- **复检调度只到「按天跳过期」这一层**：`--from-submissions --due-days N` 能跳过没到期的，但没有"每天自动跑一次"的机制（要 cron 或 Workers Cron Trigger），间隔也是拍的 14 天——真实失效频率还不知道。等有几十条收录记录再按实测调。
