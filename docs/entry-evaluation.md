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

## 3. 结果（2026-12-01）

| 能力 | 样本 | 已标 | 精度 | 95% 区间 | 未知率 | 漏检率 | 召回 | 95% 区间 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `directory` | 40 | 40 | **84.2%** | [70%, 93%] | 5% | 0.7% | **87.8%** | [52%, 98%] |
| `product` | 40 | 40 | **83.8%** | [69%, 92%] | 8% | 0.7% | **87.0%** | [50%, 98%] |
| `article` | 40 | 40 | **78.8%** | [62%, 89%] | 18% | 0.0% | **100%** | [41%, 100%] |
| `profile` | 40 | 40 | **0.0%** | [0%, 11%] | 22% | 0.0% | **0.0%** | [0%, 100%] |
| `forum` | 30 | 30 | **100%** | [88%, 100%] | 10% | 0.7% | **32.2%** | [7%, 73%] |

读这张表的几条注意事项：

- **这张表测的是去重前的总体**。`directory` 那一行的召回分母还是当时的 583 行；2026-12-01
  按 URL 去重后 `directory` 只剩 190 行，**这一行要重测才能引用**（见 4.2 节）。
- **`article` 的 100% 召回不是好消息**。漏检样本 146 个站里 0 个有投稿页，所以点估计是
  100%；但样本只够把漏检率的上界压到 2.5% 左右，区间下界只有 41%。**「没抽到」不等于
  「没有」**，要收窄得扩样本。
- **`forum` 召回只有 32%**。精度满分、召回三分之一，说明论坛这类**判得准但漏得多**：
  论坛站没被 `_is_forum` 认出来的，它的注册页也不会被当成入口。漏检样本里
  `webhelpforums.net` 就是这种。
- **`profile` 精度 0%**，见下节。
- 置信区间用 95% Wilson，不用正态近似——`profile` 的 0/31 和 `forum` 的 27/27 都贴近边界，
  正态近似会给出超过 [0,1] 的区间。

## 4. 四个发现，和据此做的修改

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
其中 6 条是 4.2 节按 URL 去重时合并掉的，不是规则判错）。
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

**这张表要重测**。上面第 3 节的 P/R 是在去重前的总体里抽的样，`directory` 的样本里混着
product 那批的影子，召回公式的分母（判有该能力的站数）也还是 583。去重后 `directory`
只剩 190 行，样本要重新分层重抽、重新标注才能报数。**在那之前，`directory` 那一行的
召回不要引用。** 精度受影响小一些（标的是"这页是不是该类入口"，页面本身没变）。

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

## 5. 局限（别把上面的数字当定论）

1. **标注不是独立第三方**。标的人（和写规则的人）是同一个，读的是同一批页面。这能测出
   「存的标签和页面实际是不是一回事」，测不出「另一个懂行的人会不会同意」。真正的盲标要
   第二个人，这里没有。
2. **召回的分母混了 `no_entry`**。`N_none` = `not_found` 7454 + `no_entry` 2011 = 9465。
   `no_entry` 是我们判定「结构上没有机会」的站（文档站、公司站），它们本来就不该有入口。
   把它们算进分母会让漏检率偏低、召回偏高。要更严，得按 `no_entry` 单独算一遍。
3. **样本量只够给方向**。每类 30–40 条，区间半宽 10–20pp。`article` 召回 100% 这种点估计
   不能引用成结论。
4. **同一天重抓有噪声**。评估期间同一批页面重抓，约 1.4% 的结论会变（JS 渲染、A/B 变体）。
   见 [可执行清单](submission-plan.md) 第 2 节。
5. **`comment` 和 `community` 没有样本**。需求 R3-01 点名八类，库里 `comment` 0 条、
   `community` 0 条、`page` 1 条。这三类无法评估，不是评估漏了。

## 6. 复现

```bash
# 1. 抽两份样本（固定种子，同样的库得到同一份）
python eval/entries_sample.py --mode found  --output eval/entries-found-2026-12-01.csv
python eval/entries_sample.py --mode missed --size 150 --output eval/entries-missed-2026-12-01.csv

# 2. 抓证据（会访问外站，robots.txt 与节流都走 linkmining 的抓取层）
python eval/entries_label.py --mode found  --input eval/entries-found-2026-12-01.csv \
    --output eval/entries-found-2026-12-01.evidence.csv
python eval/entries_label.py --mode missed --input eval/entries-missed-2026-12-01.csv \
    --output eval/entries-missed-2026-12-01.evidence.csv

# 3. 填 label / capabilities_found（人做，见第 2 节口径）

# 4. 出报告
python eval/entries_report.py \
    --found  eval/entries-found-2026-12-01.labelled.csv \
    --missed eval/entries-missed-2026-12-01.labelled.csv
```

`entries_label.py` 会顺手给一个 `suggested` 建议标签，**那只是起点**。第一版建议把
`write-for-us` 页因为页脚有登录框判成 `no`、把注册页因为正文提到 forum 判成 `yes`，
按它直接出数会得到一份自己骗自己的报告。
