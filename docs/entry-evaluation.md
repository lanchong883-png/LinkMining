# 入口能力评估：Precision、Recall 与未知率

Phase 3 的验收门槛是「多入口可独立存储。固定样本按类型报告 Precision、Recall 和未知率」。
前者在 [入口发现](entry-discovery.md) 里已经交付，这份文档是后者：**怎么量、量出多少、据此改了什么。**

| 项目 | 内容 |
| --- | --- |
| 首次测量 | 2026-12-01 |
| 样本 | found 190 条（5 类能力分层）+ missed 150 个站 |
| 代码 | `eval/entries_sample.py`、`eval/entries_label.py`、`eval/entries_report.py` |
| 标注文件 | `eval/entries-found-2026-12-01.labelled.csv`、`eval/entries-missed-2026-12-01.labelled.csv` |

## 1. 为什么需要两份样本

精度和召回问的不是同一件事，样本也不能混：

- **精度**问「我们说是 `article` 的这 259 条，真是投稿入口的有几条」。样本从
  `resource_entries` 里按能力抽，一条入口一行。
- **召回**问「真有投稿入口的站里，我们找到了几成」。这个问题没法只在「找到的入口」里问
  ——**漏掉的根本不在样本里**。所以要从「判定为没入口的站」里抽，看它们实际上有没有。

只抽第一份，报出来的叫精度；把第二份量出的漏检率乘回去，才有召回：

```
TP = 精度 p × 我们判有该能力的站数 N_pred
FN = 漏检率 q × 我们判没入口的站数 N_none
Recall = TP / (TP + FN)
```

`N_pred` 和 `N_none` 由报告脚本直接从库里读，不手工传。

## 2. 标注口径

**能力标签 = 这个 URL 是不是该类型的入口**，不管它能不能直接填。能不能直接填、要不要
注册、要不要钱，是 [可执行清单](submission-plan.md) 那一层的事——两层混在一起会让同一个
事实被数两次。

| label | 含义 |
| --- | --- |
| `yes` | 打开这个 URL 就是那件事的入口（投稿 / 提交条目 / 发帖 / 建资料） |
| `no` | 不是。可能是登录页、定价页、讲这件事的文章、导航里的目录链接 |
| `unclear` | 看了也定不下来：抓不到、内容全是图、要登录才看得到 |

`unclear` **不进精度分母**，单独报未知率。把「没看清」算成判错会让精度虚低，算成判对会让
精度虚高，两种都是自欺。

两个按系统定义定下来的判断，容易误读，先写清：

- **论坛的 `/register/` 算 `yes`**。`entries.py` 里 `forum` 的路径规则本来就指向
  `ucp.php?mode=register`、`/register`——论坛注册完才能发帖，注册页是唯一稳定可发现的入口。
  这不是错标。
- **分类广告站的注册页算 `directory` 不算 `profile`**。到那儿要做的事是提交一个条目。

## 3. 结果（2026-12-01，规则修完之后的最终一版）

这一版是**改完 4.1 与 4.5 两处规则、并把结论写回库之后**重新抽的样。三轮测量的关系：

| 轮次 | 总体 | 用来回答 |
| --- | --- | --- |
| v1 | 1448 行（未去重） | 首次量 P/R，发现 profile 精度 0% |
| v2 | 190 行 directory（去重后） | 发现 `directory` 掉到 57.6%，定位到"注册页当条目" |
| **v3** | **165 行 directory（删掉注册页分支后）** | **下面这张表** |

`product` / `article` / `profile` / `forum` 四行的样本沿用 v2（这几类的规则这一轮没动，
总体分别只差 0–3 行），`directory` 一行是重抽重标的。

| 能力 | 样本 | 已标 | 精度 | 95% 区间 | 未知率 | 漏检率 | 召回 | 95% 区间 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `directory` | 40 | 40 | **67.6%** | [51%, 80%] | 8% | 0.7% | **63.8%** | [20%, 92%] |
| `product` | 40 | 40 | **87.9%** | [73%, 95%] | 18% | 0.7% | **86.8%** | [50%, 98%] |
| `article` | 40 | 40 | **77.1%** | [61%, 88%] | 12% | 0.0% | **100%** | [40%, 100%] |
| `profile` | 10 | 10 | **62.5%** | [31%, 86%] | 20% | 0.0% | **100%** | [2%, 100%] |
| `forum` | 30 | 30 | **100%** | [89%, 100%] | 0% | 0.7% | **32.1%** | [7%, 73%] |

读这张表的几条注意事项：

- **`directory` 的 67.6% 是这轮真正修完之后的数**。12 条错判可以分成五堆：
  4 条是错页（`shadcnexamples.com/add-product-forms` 是组件示例、`peerspot.com/contact`
  是联系页、`toolsfine.com/success` 是付款验证页、`payoncealternatives.com/submit`
  是域名停放广告），3 条是建议表单（Figma 论坛功能建议、Mixmax 功能建议、data.gov.ie
  数据集建议），2 条是注册/登录页，2 条是"目录页但不是提交页"（`aimaker.dev/directory`、
  `toolsify.ai/es`），1 条是厂商后台。
  **注册页这条线基本收干净了**（剩 2 条），剩下的是零散错页——再往下压得按页面内容判定，
  不是继续改词表。
- **`profile` 只有 10 条，全取了**，所以精度那一格的区间宽到 [31%, 86%]。
  62.5% 的意思是：`Add your business`、`Add your company` 这类页面确实能挂资料，
  但 `Create Profile` 落到通用注册页的那几条（`hackerx.org/vip/`、`peerlist.io/signup`）不是。
- **`article` 的 100% 召回不是好消息**。漏检样本 146 个站里 0 个有投稿页，所以点估计是
  100%；但样本只够把漏检率的上界压到 2.5% 左右，区间下界只有 40%。**「没抽到」不等于
  「没有」**，要收窄得扩样本。
- **`forum` 召回只有 32%**。精度满分、召回三分之一，说明论坛这类**判得准但漏得多**：
  论坛站没被 `_is_forum` 认出来的，它的注册页也不会被当成入口。漏检样本里
  `webhelpforums.net` 就是这种。
- 置信区间用 95% Wilson，不用正态近似——`profile` 的 5/8 和 `forum` 的 30/30 都贴近边界，
  正态近似会给出超过 [0,1] 的区间。

## 4. 五个发现，和据此做的修改

### 4.1 `profile` 精度 0%：81 条里只有 4 条真的是「建资料」

抽到的 31 条有效样本，没有一条是「创建资料页」：25 条是 `/signup`、`/register` 这类产品
开户页，7 条是导航里的 `Business Directory` 链接，10 条是 `Join our community`。

查锚文本分布，三个口子各自漏进来一批：

| 漏进来的锚文本 | 条数 | 原规则为什么放它过 |
| --- | --- | --- |
| `Register` / `Sign up` / `Get Started` | 25 | 分类广告站上 `listing_site` 把 `self_serve` 关掉，只凭 `/signup` 路径就判 profile |
| `Business Directory` | 7 | `(member\|business\|vendor\|company)\s+directory` 不带动词，导航链接也算 |
| `Join our community` | 10 | `join (our\|the) (community\|directory\|network)` 把社区页当成建资料 |

改了三处（`entries.py`）：

1. **锚文本必须带动作词**：`(create|make|set up|build|add|list|submit) + (your/a/an)? +
   (free)? + (member/business/vendor/company/supplier)? + (profile|listing|company|business)`，
   外加 `get listed`、`create yourself`。裸的 `Business Directory`、`Join our community` 不再命中。
2. **profile 不再对分类广告站放宽**。`listing_site` 分支保留，但**记到 `directory`**：
   同一批注册页照样捕获，只是能力归位——用户到那儿要做的是提交条目。
3. 删掉 `LISTING_SIGNAL` 之外已经没人用的旁路。

**代价**：profile 从 81 条掉到个位数，召回也一起掉。这是有意的取舍——一个精度 0% 的能力
等于没有，留着一个大而全的错集合只会让清单里多出几百条"先去注册"的假动作。

**已生效（2026-12-01）**：规则改完后按新规则重跑了这批站。72 个有 profile 入口的 `found`
资源里，47 个直接写回；另 25 个被 `--retry-found` 的保护挡住（重抓判成非 `found` 时不写回，
防止临时抽风改结论），用 `--allow-downgrade` 点名重跑后 23 条降成 `not_found`、1 条
`no_entry`、1 条改判 `directory`。还有 7 条挂在已归并资源上（`analyze-entries` 不碰这类），
确认 `submissions` 为 0 条、无引用风险后直接删行。**最终 profile 10 条**（删前 81 条；
其中 6 条是 4.2 节按 URL 去重时合并掉的，不是规则判错）。4.5 删掉注册页分支之后，
`businessfirms.co` 与 `requstory.com` 这两个锚文本写着 `List your company` 的站又被
profile 自己的规则收回来，**现在是 12 条**。
清单侧的直接后果：33 条"先去注册"的假动作消失，2 个站改指向更准的 URL
（`getlatka.com` `/auth/signup` → `/add`，`thesaasdirectory.com` `/register-here/` →
`/create-listing/`）。

### 4.2 同一个 URL 被两个能力各记一行：`directory` 有 2/3 是 `product` 的影子

改完 profile 之后顺手核了一遍"一个站有几个入口"，发现更基础的问题：`directory` 和
`product` 的锚文本词表大面积重叠，`Submit a Tool`、`Submit your startup` 这类锚文本两边
都命中，于是**同一个 URL 按两个能力各存一行**。去重前的 1448 行里 431 行是这种重复：

| 被删掉的那一行 | 条数 | 典型 |
| --- | --- | --- |
| `directory` | 393 | `tooldirs.com/submit`（锚文本 `Submit Your Tool`，同时算 product） |
| `product` | 32 | 少数站 product 分低，directory 才是主标签 |
| `profile` | 6 | `sooperarticles.com/list-your-business`（`List Your Business` 两边都收） |

后果很具体：问"这个站有几个入口"会算成两个，实际只有一个表单；`directory` 583 行里
393 行是 product 那行的影子，**目录站这个桶里其实大半是产品发布站**。

修法是在 `entries.analyze()` 里按 URL 去重，`ranked` 已按 `(-score, CAPABILITY_ORDER)`
排好，先到先得留下的就是证据最强的那条。**主入口一个都没变**（0 个资源的主能力改变），
所以清单本身不受影响——变的只是"能力分布"这个统计口径。去重不丢信息：完整能力列表在
`resources.capabilities` 里本来就是 `["product", "directory"]`。

去重后：**1017 行 / 959 个资源 / 963 个不同 URL**，能力分布 product 496 / article 287 /
directory 190 / forum 32 / profile 10 / blog 1 / page 1。

**已重测**。去重后 `directory` 只剩 190 行，重抽 40 条标出来的精度是 57.6%——比去重前的
84.2% 低得多，但那不是"去重把好的删了"，而是**剩下的桶里混着一批注册页**，见 4.5 节。
4.5 把那批注册页清掉之后 `directory` 是 165 行，第 3 节的表用的是这一版的数。

### 4.3 `article` 未知率 18%：`write-for-us` 页常常没有表单

`yes` 26 / `no` 7 / `unclear` 7。`unclear` 全是政策页和指南页：`submission-guidelines`、
`submission-policy`、`Guest Posting Terms and Guidelines`——页面在讲「我们收什么样的稿」，
投稿方式是邮件，页面上没有表单。

这类页算不算入口，取决于口径。本文按「是不是入口」算，所以判 `no` 或 `unclear`；
[可执行清单](submission-plan.md) 按「能不能直接填」算，会落到「没有投稿表单」。**同一批页
在两个口径下结论不同是正常的**，不要拿一边的数去核另一边。

### 4.4 `forum` 召回 32%：精度满分，但只在认出来的论坛上生效

`forum` 的前提是 `_is_forum(paths, soup)` 先认出这站是论坛。认不出就没有 forum 候选，
注册页也不会被当成入口。146 个漏检站里 1 个是这种（`webhelpforums.net`，标题
"Webmaster Forums"）。

召回低不代表错，只说明**论坛这条线的召回受制于站点性质判定**。要提高得先提高 `_is_forum`
的召回，那是另一件事。

### 4.5 把 profile 的误命中"搬"到 directory，等于没修

4.1 里为了保住分类广告站的召回，留了一个分支：这类站上 `/signup`、`/register` 也算入口，
只是记到 `directory` 而不是 `profile`。听上去是把标签归位，实际是**把误差换了个桶**。

按 URL 去重之后重抽 40 条 `directory`（v2 那一轮），精度从 84.2% 掉到 **57.6%**。
看样本就明白了：9 条是这种注册页，**没有一条是入口**——

| 锚文本 | 站点 |
| --- | --- |
| `Register` | `devdome.com`、`thesaasdirectory.com` |
| `Sign up` | `optimistfi.com`、`aifly.tools`、`beamtools.com` |
| `No account? Sign up!` | `newsnow.co.uk` |
| `Sign Up` | `showmysites.com` |

剩下的是"目录页但不是提交页"（`aimaker.dev/directory` 是资源清单文章、
`aixuanfeng.com/links/` 是友情链接交换）、论坛建议帖、厂商后台。

**根因不是标签选错，是"注册页等于提交页"这个假设本身不成立。** 所以那个分支整个删掉了
（连带 `LISTING_SIGNAL` 与 `_has_listing_signals` 一起，它们只为这个分支存在）。删掉之后：

- 纯注册页不再产生入口，那 25 个站变成 `not_found`——**这是诚实的结论**，
  我们确实没在那站上找到提交入口；
- 锚文本真写着 `List your company` 的（`businessfirms.co`、`requstory.com`）仍会被收，
  由 profile 自己的规则收（路径 `/user/register` 加锚文本命中得 3 分），
  所以那个分支留着也只是重复一遍；
- `directory` 从 190 行降到 165 行，重抽重标后精度 **67.6%**（v3）。

对那 25 个站按新规则重跑了一遍（`--retry-found --allow-downgrade`）：14 个 `not_found`、
3 个 `blocked`、7 个仍有入口（其中 2 个改判 `profile`、5 个是别的能力）。

## 5. 局限（别把上面的数字当定论）

1. **标注不是独立第三方**。标的人（和写规则的人）是同一个，读的是同一批页面。这能测出
   「存的标签和页面实际是不是一回事」，测不出「另一个懂行的人会不会同意」。真正的盲标要
   第二个人，这里没有。
2. **召回的分母混了 `no_entry`**。`N_none` = `not_found` 7491 + `no_entry` 2012 = 9503
   （2026-12-01 去重与规则修正后的数）。`no_entry` 是我们判定「结构上没有机会」的站
   （文档站、公司站），它们本来就不该有入口。把它们算进分母会让漏检率偏低、召回偏高。
   要更严，得按 `no_entry` 单独算一遍。
3. **样本量只够给方向**。每类 30–40 条，区间半宽 10–20pp。`article` 召回 100% 这种点估计
   不能引用成结论。
4. **同一天重抓有噪声**。评估期间同一批页面重抓，约 1.4% 的结论会变（JS 渲染、A/B 变体）。
   见 [可执行清单](submission-plan.md) 第 2 节。
5. **`comment` 和 `community` 没有样本**。需求 R3-01 点名八类，库里 `comment` 0 条、
   `community` 0 条、`page` 1 条。这三类无法评估，不是评估漏了。
6. **五个能力不是同一次抽样的**。`directory` 是删掉注册页分支之后重抽的（v3），
   `product` / `article` / `profile` / `forum` 沿用 v2——这四类的规则这一轮没动，总体分别
   只差 0–3 行，但没有跟着重抽。跨能力比较精度时记着这一点。
7. **抓取失败算 `unclear`，不算 `no`**。这一轮外网抖动明显：`directory` 40 条里最初有
   20 条拿不到页面，分批重试 4 轮后剩 4 条（未知率 8%）。失败率高的时候未知率会跟着涨，
   数字看起来"更保守"，实际是噪声。

## 6. 复现

```bash
# 1. 抽两份样本（固定种子，同样的库得到同一份）
python eval/entries_sample.py --mode found  --output eval/entries-found-2026-12-01-v3.csv
python eval/entries_sample.py --mode missed --size 150 --output eval/entries-missed-2026-12-01.csv

# 2. 抓证据（会访问外站，robots.txt 与节流都走 linkmining 的抓取层）
python eval/entries_label.py --mode found  --input eval/entries-found-2026-12-01-v3.csv \
    --output eval/entries-found-2026-12-01-v3.evidence.csv
python eval/entries_label.py --mode missed --input eval/entries-missed-2026-12-01.csv \
    --output eval/entries-missed-2026-12-01.evidence.csv

# 3. 填 label / capabilities_found（人做，见第 2 节口径）

# 4. 出报告
python eval/entries_report.py \
    --found  eval/entries-found-2026-12-01-v3.labelled.csv \
    --missed eval/entries-missed-2026-12-01.labelled.csv
```

第 3 节的表用的是 `-v3` 那份 found 样本：`directory` 是重抽重标的，其余四类是从 `-v2`
并过来的（口径相同，规则没动）。v1、v2 的 CSV 留在 `eval/` 里是为了留下"改了什么、
数字怎么动"的痕迹，不要删。

`entries_label.py` 会顺手给一个 `suggested` 建议标签，**那只是起点**。第一版建议把
`write-for-us` 页因为页脚有登录框判成 `no`、把注册页因为正文提到 forum 判成 `yes`，
按它直接出数会得到一份自己骗自己的报告。
