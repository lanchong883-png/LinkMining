# 入口提交条件识别

| 项目 | 内容 |
| --- | --- |
| 实现日期 | 2026-11-30 |
| 代码 | `src/linkmining/conditions.py`、`check-conditions` 命令、迁移 `0007_entry_conditions.sql` |
| 数据 | `resource_entries` 加 7 列：`cost`、`price_hint`、`registration`、`reciprocal`、`fields_json`、`condition_evidence`、`conditioned_at` |
| 实测 | 628 条入口：free 85、paid 49、unknown 490、抓取失败 4 |

## 1. 为什么需要

Phase 3 只回答"入口在哪"。知道 URL 不等于能提交——一个 `/submit` 可能是：

- 免费目录，填个表单就进
- $99 付费收录，要先付款
- 必须先注册登录，表单才出现
- 要求你先在自家站挂他的链接（互链）

这四种在库里长得一模一样，都是 `submission_url` 加一个能力标签。差别只有真去提交时才会暴露，代价是白跑一趟。

## 2. 三个维度

| 维度 | 取值 | 判据 |
| --- | --- | --- |
| `cost` | free / paid / unknown | 价格必须和提交语义相邻，或者出现明确免费短语 |
| `registration` | none / required / unknown | "为了提交而注册"的表述，不是页面上随便一个 Sign up |
| `reciprocal` | none / required / unknown | `reciprocal link`、`link back`、`in exchange for a link` |
| `fields` | title/url/description/email/category/tags | 表单 input/textarea 的 name 归一 |

## 3. 判定原则：宁可 unknown，不要猜错

这些结论要拿去执行。判成 `free` 实际收费，等于让人白跑一次提交；判 `unknown` 至少让人去看一眼。所以只有明确短语才下结论。

推论是 **unknown 占大多数（80%）**，这不是失败。真实情况是大部分入口页根本不写费用——默认免费是行业惯例，但没证据就不能断言。

`is_actionable` 的设计也据此：只排除 `paid` 和「要求互链」，`unknown` 仍然可执行，只是排序靠后。

## 4. 六条防线

### 价格必须和提交语义相邻

第一版用 `\$\s?\d` 认价格。抽 40 条真实入口时，**9 条免费目录被判成付费**，命中的是 `$1`、`$0`、`$2`——页面里的脚本变量、浏览量计数、价格表零头。

现在要求价格和提交词相邻：

```
$15 per submission
listing fee is $49
fee of $99
paid submission
```

单独一个 `$` 加数字不再算。修正后同一批 40 条里 paid 从 9 降到 4，且 4 条全为真（`admiretheweb.com` 的 `$15 per submission`、`aiagentslist.com` 的 `paid submission`）。

### 页脚价格不算提交费用

免费目录常把 `Premium plan starts at $99/mo` 放在页脚。免费信号（`free submission`、`listing is free`）优先于付费信号，所以这类页面判 `free` 而不是 `paid`。

### `not free` 优先于 `free`

顺序反了，所有写「This is not free — see pricing」的收费站都会被判成免费。

### 泛化的免费说法必须和提交语义相邻，且来自正文

`no charge`、`100% free`、`completely free` 单独出现不能算。实测 10 条这类命中**只有 4 条是提交费**，其余全是宣传语或表单选项：

| 站点 | 命中上下文 | 实际含义 |
| --- | --- | --- |
| `wix.com/start/blog` | It's completely free to start a blog | 产品宣传 |
| `freedesignresources.net/submit/` | License **100% Free** | 表单里的许可证选项 |
| `iq69.com/register` | Register Now It's 100% FREE | 注册免费，不是提交免费 |
| `marinespecies.org/contribute.php` | content is open-access at no charge | 内容开放获取 |
| `loganix.com/guest-post-service/` | replace the link at no cost | 售后承诺 |
| `hackerx.org/sign-up/` | 7-day free trial — no charge | 试用期 |

所以弱信号要过两道关：左右 60 字符内必须有提交语义词（submit / publish / listing / suggest 等），**并且**这句话得来自正文而不是表单控件——表单里的文字描述的是「被提交的东西」，不是提交费用。

### 免费档和付费档同时存在时记 `paid_option`

目录站最常见的形态是「免费档 + 付费档」：`free and paid submissions`、`Free listings go live once approved. Paid plans publish right after payment.`

判 `free` 会让人以为全免费，判 `paid` 会让人直接放弃，两种都是错的。这类记 `cost=free` 并在证据里标 `paid_option`，清单里单独一列提示「有付费档」。

**不能只认 `freemium` 这个词**：提交表单里的产品定价下拉框就有 `Free / Freemium / Free trial / Paid` 四个选项，那是被提交产品的属性。`insidr.ai` 因此被误判过。

### 免费但当前暂停 → unknown

`suspended free listings`、`no longer accepting submissions` —— 免费档存在但当前关着，等于现在做不了。判 `free` 会让人白跑一趟。

## 5. 实测

**628 条入口全部判定**，三轮：首轮 10 并发约 12 分钟；规则收紧后用 `--retry-cost unknown` 和 `--retry-cost free` 重判存量；第三轮因写回路径的 bug 丢过一次数据，全量重跑恢复（见 [submission-tracking.md](submission-tracking.md) 第 8 节）。

| cost | 条数 | 占比 |
| --- | --- | --- |
| unknown | 490 | 78.0% |
| free | 85 | 13.5% |
| paid | 49 | 7.8% |
| 抓取失败（无结论） | 4 | 0.6% |

| registration | 条数 |
| --- | --- |
| unknown | 595 |
| required | 20 |
| none | 9 |

| reciprocal | 条数 |
| --- | --- |
| unknown | 596 |
| required | 27 |
| none | 1 |

- **可直接执行（免费且不要求互链）80 条**
- 免费档里 **21 条同时有付费档**（`paid_option`），6 条免费档当前暂停（`suspended`）
- 免费入口的能力分布：`directory` 42、`product` 36、`article` 6、`forum` 1

### 重判的效果

规则收紧后重跑 97 条 `free`：83 条维持、13 条退回 `unknown`、1 条改判 `paid`。退回的 13 条里有 6 条是上面表格里点名的宣传语误判——`wix.com`、`freedesignresources.net`、`iq69.com`、`marinespecies.org`、`loganix.com`、`hackerx.org`。

同时新捞回 27 条真免费：`aitoolsmarketer.com` 的 `Submitting costs nothing`、`golangprojects.com` 的 `Posting a job is FREE`、`aidirectory.website` 的 `Free listings go live once approved`。

## 6. 到期复检

条件会变：免费档转收费、免费档暂停、表单加了必填项。但没变过的入口重判是白花请求——628 条全量重抓要 12 分钟，而一年里真正改条件的可能就几十条。

```bash
linkmining check-conditions --due-days 90 --limit 200
```

`--due-days N` 传的是"上次判定早于 N 天前"的入口，实际换算成日期交给 Worker：

```python
cutoff = (date.fromisoformat(health.utc_today()) - timedelta(days=due_days)).isoformat()
params = {"conditioned_before": cutoff}
```

**传日期而不是天数**，是因为"今天"必须由调用方定。Worker 里取 `now()` 是 UTC，CLI 在本机时区跑，跨时区时两边算出的截止日会差一天，这种偏差在复检里表现为"某条入口今天到期却今天没跑、明天跑了两遍"。所以 CLI 侧也统一用 `health.utc_today()` 而不是 `date.today()`——和 `site_checked_at` 用同一把尺子（这条是 `check-sites` 那次时区 bug 之后一起改的）。

三个边界：

| 传参 | 行为 |
| --- | --- |
| 不传 `--due-days` | 只挑**从未判定**的入口（`conditioned=false`） |
| `--due-days 0` | 今天到期的全算，即所有判定过的入口 |
| `--due-days -1` | 报错。负天数等于"未来到期"，会把全部入口当成到期重抓一遍 |

`--due-days` 与 `--retry-cost` 互斥：前者按时间挑，后者按结论挑，同时给谁都说不清该按哪个。这条在 2026-11-30 之前是**按真值判断**的（`if retry_cost and due_days`），于是 `--due-days 0` 被当成"没传"，静默退化成"挑未判定的入口"——实测库里有 4 条未判定入口被它当成到期捞出来，而 628 条判过的全被跳过。改成 `is not None` 判断，并补了 `test_zero_days_means_due_today_not_unset`。

当前库里的状态：628 条入口的 `conditioned_at` 全是 `2026-11-30`（那天全量重跑过），所以 `--due-days 90` 的截止日是 `2026-09-01`，**到期 0 条**。这个机制要等时间真的过去才有数据可看，现在能验的只有"筛选条件选对了哪些入口"。

复检还会顺手写入口页内容指纹（`page_hash`，见 [entry-discovery.md](entry-discovery.md) 5.2.2）：这一页本来就要抓，多算一次 SHA-256 不额外发请求。汇总里的 `hashed` 是这次写进指纹的条数——它比 `written` 小多少，就是有多少入口页这次没抓到（403、超时、编码认不出）。指纹变了不会自动改条件结论，只会在 `page_changed_at` 上留个时间戳，`entries --changed` 能查出来。

## 7. 局限

- **unknown 仍占 78%**：抽样 80 条 unknown 分桶后看清了原因，**不是语言问题**——非英文站只占 2%，多语言规则的天花板就在那里（加了中文/日文/法文/德文词后实测命中 2 条，全是误判：命中的是页面里介绍别人的法语文案）。
  - 49% 的页面含 `free` 字样，但绝大多数是 `Free Account`、`Free Plan`、`Free Trial`
  - 25% 的页面完全没有费用信号——大多数入口页根本不写费用
  - 16% 是抓取失败，重抓能回收
- **付费判定的召回靠关键词**：`$15 per submission` 能命中，但「提交费用见下方表格」这种要人工看。
- **价格在 fee 前面的写法抓不到**：`$1,000 administrative fee`（`allbusiness.com`）这种顺序漏判。试过加「价格 + fee」规则，实测 3 条命中 2 条是假（`$10` 数据导出费、`$100` 会员费），精度不够，放弃。
- **注册判定只看页面文本**：表单是否真的要求登录才能提交，得实际访问才知道。
- **字段归一有上限**：只认 6 类标准字段，`submit_type`、`plan` 这类业务字段不归类。
- **互链判定偏保守**：只认明确的 `reciprocal link` 表述，`backlink badge` 这种软要求不算（算了会把可用入口误排除）。
