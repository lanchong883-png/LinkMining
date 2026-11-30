# 入口提交条件识别

| 项目 | 内容 |
| --- | --- |
| 实现日期 | 2026-11-30 |
| 代码 | `src/linkmining/conditions.py`、`check-conditions` 命令、迁移 `0007_entry_conditions.sql` |
| 数据 | `resource_entries` 加 7 列：`cost`、`price_hint`、`registration`、`reciprocal`、`fields_json`、`condition_evidence`、`conditioned_at` |
| 实测 | 621 条入口：free 70、paid 53、unknown 493、抓取失败 5 |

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

## 4. 三条防线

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

免费目录常把 `Premium plan starts at $99/mo` 放在页脚。免费信号（`free submission`、`no fee`、`free of charge`）优先于付费信号，所以这类页面判 `free` 而不是 `paid`。

### `not free` 优先于 `free`

顺序反了，所有写「This is not free — see pricing」的收费站都会被判成免费。

## 5. 实测

**621 条入口全部判定**（10 并发，约 12 分钟）：

| cost | 条数 | 占比 |
| --- | --- | --- |
| unknown | 493 | 79.4% |
| free | 70 | 11.3% |
| paid | 53 | 8.5% |
| 抓取失败 | 5 | 0.8% |

| registration | 条数 |
| --- | --- |
| unknown | 587 |
| required | 20 |
| none | 9 |

| reciprocal | 条数 |
| --- | --- |
| unknown | 588 |
| required | 27 |
| none | 1 |

**可直接执行（免费且不要求互链）63 条**，付费 53 条，要求互链 27 条。

## 6. 局限

- **unknown 太多（79%）**：只认英文短语，中文、日文、德文站的费用说明全部漏判。`17nas.com` 这类中文目录站必然落到 unknown。
- **付费判定的召回靠关键词**：`$15 per submission` 能命中，但「提交费用见下方表格」这种要人工看。
- **注册判定只看页面文本**：表单是否真的要求登录才能提交，得实际访问才知道。
- **字段归一有上限**：只认 6 类标准字段，`submit_type`、`plan` 这类业务字段不归类。
- **互链判定偏保守**：只认明确的 `reciprocal link` 表述，含蓄的「建议互加链接」会漏。
