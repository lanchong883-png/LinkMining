# 提交执行记录

## 1. 为什么要有这张表

在做这张表之前，系统知道「这 628 个入口可以做」，但不知道「哪几个已经做了」。三处断链：

| 断链 | 表现 |
| --- | --- |
| 清单 | `plan` 每次都把已提交的混在待办里，628 行里那几十行已经做过的会一直被当成"还没做" |
| 验证 | `verify-link` 只能手工喂来源页和目标地址，因为不知道投过哪些站、投在哪个页面 |
| 复检 | 没有提交时间，就没有复检间隔的依据——不知道"这条是上周投的还是三个月前投的" |

一张表补上这三处：`submissions`（迁移 `0009_submissions.sql`）。

## 2. 五个状态

| 状态 | 含义 | 下一步 |
| --- | --- | --- |
| `submitted` | 已提交，还没回音 | 等；超过约定期限改 `no_reply` |
| `approved` | 审核通过，已收录 | 用 `published_url` 做 `verify-link` 定期复检 |
| `no_reply` | 提交了但没回应 | 可以催一次，或换站 |
| `rejected` | 明确被拒 | 同一入口不必再试 |
| `removed` | 曾收录又被删掉 | 这个入口不能再用，注意它不是"还没提交" |

`no_reply` 和 `rejected` 必须分开：前者还能催，后者只能换站。`removed` 也不能和 `rejected` 合并——被拒是没进去过，被删是进去过又没了，后者往往意味着这个站的收录策略变了。

## 3. 一个入口一行，不留事件历史

`entry_id` 上有唯一约束，状态变更就地覆盖，`submitted_at` 保留首次提交时间。

为什么不按事件留历史：留历史是为了回答"这条链接什么时候从 dofollow 变成 nofollow"——那个信息在 `link_checks` 里，每次验证一行，不需要在 `submissions` 里重复存一份。

唯一的例外是**重新提交**：从 `approved`/`rejected`/`removed`/`no_reply` 回到 `submitted` 时，`submitted_at` 会刷新成新时间。那是一次新的提交，日期必须重算，否则复检间隔会算成"从第一次提交起"。这个判断在 SQL 里：

```sql
submitted_at = CASE
  WHEN excluded.status='submitted' AND submissions.status<>'submitted'
    THEN COALESCE(excluded.submitted_at, datetime('now'))
  ELSE submissions.submitted_at END
```

## 4. 为什么冗余存 resource_id 和 entry_url

`analyze-entries` 重跑时会清理站点上已经不存在的入口。如果 `submissions` 只存 `entry_id`，站点改版后那个入口被删，提交记录就成了指向空行的悬空外键——查不出"这是哪个站、当时投的哪个地址"。

所以表里冗余存一份 `resource_id` 和 `entry_url`：

- `resource_id` 让记录在入口消失后仍能回溯到站点；
- `entry_url` 是**提交当时**的地址。入口后来换 URL 时，这一列不该跟着变——它是历史事实，用来和 `verify-link` 抓到的落点对照。

`GET /v1/submissions` 用 `LEFT JOIN` 取 `hostname` 和 `capability`，入口被删时这两列为空，但记录本身完整。

## 5. 用法

```bash
# 记一笔
linkmining submit-record --entry-id "abc123...:article" --status submitted --note "首次提交，等审核"

# 收录后补地址
linkmining submit-record --entry-id "abc123...:article" --status approved \
  --published-url "https://example.com/best-tools#our-site"

# 批量：CSV 列 entry_id,status,published_url,note
linkmining submit-record --input submissions.csv

# 看哪些该催
linkmining submissions --status no_reply
```

`submit-record` 会先拉一遍 `/v1/entries` 校验 `entry_id` 真实存在，并从入口行补齐 `resource_id` / `entry_url`。**拼错的 id 直接报错，一条都不写**——记录指向不存在的入口后，按记录取链接、算复检间隔全都是错的，而且错得很安静。

## 6. 和清单、验证的关系

- `plan` 会拉一遍 `submissions`，把有记录的入口从待办里排除，并在输出里报 `already_submitted`。清单是待办，不是全量——混在一起时"还剩多少要做"这个问题永远算不准。
- `verify-link --from-submissions` 直接按记录复检：

  ```bash
  linkmining verify-link --from-submissions --target https://oursite.com --due-days 14
  ```

  只验 `approved` 且有 `published_url` 的记录（其余三种状态没有链接可验），来源页取 `published_url`，目标取 `--target`。没到 `--due-days` 的跳过——上次验证时间从 `/v1/link-checks/latest` 取，那是"每个 (来源页, 目标) 最近一次验证"。

  `latest` 用相关子查询取 id，不是 `JOIN MAX(checked_at)`：同一秒内验两次时时间戳完全相同，JOIN 会返回两行，"上次看的结论"就成了歧义。这个边界不是假设——集成测试库里同一条链接 8 行记录只有 2 个不同时间戳，JOIN 确实会多返。

## 7. 局限

- **没有复检调度**：表里有时间，但没有"到日子提醒你复检"的机制。现在要靠 `submissions` 自己看。
- **`published_url` 不会自动发现**：收录页地址要人工填。想自动发现得抓站点 sitemap 或搜索 `site:`，前者可行、后者被拦。
- **状态靠人推**：`submitted` → `approved` 没人自动判，因为"对方有没有收录"只能靠抓取确认，而这正是 `verify-link` 的活，还没接上。
- **没有催办记录**：催过几次、催的方式都没存。要做得加一张事件表，现在不值得。
- **`entry_id` 依赖入口 id 稳定**：id 是 `<resource_id>:<capability>`，只要资源 id 不变、能力不变就稳定。但如果某个能力从站点上消失又被重新发现，中间那段记录会指向被删的行（`resource_id`/`entry_url` 仍在，所以不丢信息）。

## 8. 这一轮写错过的记录

做这张表的时候发现一个已经发生的**数据丢失**，不是这张表引起的，但正好在验证 `plan` 输出时暴露出来：

`plan` 输出里 `contact` 层突然从 113 涨到 574、`ready` 层从 53 掉到 0。查库发现 `resource_entries` 628 行里只有 4 行还有 `cost` / `registration` / `fields_json` / `condition_evidence`。

根因在 `worker/src/index.ts` 的 `analyzeResources`：写回入口时是

```sql
DELETE FROM resource_entries WHERE resource_id=?;
INSERT OR REPLACE INTO resource_entries (id, ..., http_status, final_url, verified_at) VALUES (...);
```

`INSERT OR REPLACE` 在 SQLite 里是**先删后插**。上一轮为了回填 `http_status` 跑了 `analyze-entries --retry-found`，每重跑一个资源就把它的 Phase 4 条件判定全部清成 NULL——628 行只剩 4 行。

修法：去掉整表 `DELETE`，改成

```sql
INSERT INTO resource_entries (...) VALUES (...)
ON CONFLICT(id) DO UPDATE SET entry_url=..., method=..., score=..., evidence=...,
  is_primary=..., http_status=..., final_url=..., verified_at=...
-- 再删掉不在本次结果里的旧入口
DELETE FROM resource_entries WHERE resource_id=? AND id NOT IN (?, ?, ...)
```

`ON CONFLICT DO UPDATE` 只更新分析负责的列，条件列原样保留。已重跑 `check-conditions --retry-cost all` 全量恢复：628 条里 623 条写入成功（5 条抓取失败），free 85 / paid 49 / unknown 490，清单回到 53/321/68/116/69/1——和丢失前一致（入口从 621 涨到 628，各层多的几条来自新增入口）。

**教训**：`INSERT OR REPLACE` 在 SQLite 里等于删除重建，任何"这张表还有别的列由别的流程写"的场景都不能用它。项目里还有几处 `INSERT OR REPLACE`（`site_checks`、`resource_entries` 的历史写法），只有"整行都由同一条语句产生"的地方才安全。
