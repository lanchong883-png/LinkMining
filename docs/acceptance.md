# 验收：A9 本地运行

A9 原来的口径是「Wrangler 本地和独立远端环境均能应用迁移、写入与查询、上传 R2 对象并导出；无权限写入被拒绝；模拟不完整批次、重复提交和对象已上传但 D1 登记失败，恢复后记录与对象保持一致」。

远端那半需要单独一套 Cloudflare Worker / D1 / R2。**2026-12-01 起改成只做本地验收**：跑的是同一份 Worker 代码、同一套迁移脚本、同一个 R2 绑定（`wrangler dev` 的本地模拟）。差别只剩 Cloudflare 的调度、网络和真实 R2 的延迟/限流——那不是我们的代码能验收的部分，而且没有真实的额度与计费信息，验了也只是走一遍形式。

## 怎么跑

```bash
# 终端 1：主本地库（.wrangler/state）
cd worker && npx wrangler dev

# 终端 2
python scripts/acceptance_local.py
```

全新状态（空库）上重跑，验证迁移从零开始也能装起来：

```bash
cd worker
rm -rf ../tmp/test-state
npm run migrate:test          # 0001–0013 全部应用
npm run dev:test              # 端口 8788，--persist-to ../tmp/test-state

# 另一个终端
LINKMINING_URL=http://127.0.0.1:8788 \
LINKMINING_D1_PERSIST=../tmp/test-state \
python scripts/acceptance_local.py
```

`LINKMINING_D1_PERSIST` 必须和 dev server 的 `--persist-to` 一致，否则脚本用 SQL 校验的那个库和接口写入的那个库是两个库，会出现"接口说写成功、库里查不到"的假失败（第一版脚本就踩了）。

## 覆盖了什么

| A9 要求 | 怎么验 | 结果 |
| --- | --- | --- |
| 应用 D1 迁移 | 探两列：`resources.merged_into`（0013）、`resource_entries.page_hash`（0012） | 通过 |
| 无权限写入被拒绝 | 无 token / 错 token 读 → 401；无 token 写 `/resources/merge` → 401 | 通过 |
| 写入与查询 | 建运行 + 提交批次 → `/runs/{id}` 报 `resources=1 status=complete`，`/resources?domain=` 查得到 | 通过 |
| 上传 R2 对象 | PUT 对象 200；重复 PUT 幂等；哈希不匹配 400；GET 取回内容逐字节一致 | 通过 |
| 重复提交（幂等） | 同一 `batch_id` 重放 → `applied: true`，行数不变 | 通过 |
| 重复提交（冲突） | 同 `batch_id` 不同内容 → 409；作业已完成后再提交 → 409 | 通过 |
| 对象已上传但 D1 未登记 | `blob` 大小不符 → 409 `missing_blob`；对象已在 R2 时补登记批次 → 200 | 通过 |
| 导出 | `linkmining export --format csv`，**导出结果里必须能找到刚写进去的那条资源** | 通过 |

两套环境都跑过：主本地库（13915 条资源，导出 11561 行含测试资源）和全新空库（1 条资源，导出 1 行）。**22/22 项通过**。

导出那一项原来是「行数 > 0」，这条断言在满库上永远成立、在空库上永远不成立，两头都证明不了东西。改成"导出里必须有刚写进去的那条资源"才真的验到了写入→导出的通路。

## 验收过程中发现的三个事实

1. **本地 D1 是开着外键约束的**。第一次跑，批次写入直接 503 `storage_failure`——`resources.hostname` 外键指向 `domains`，而测试批次只写了 `resource` 没写 `domain`。这不是脚本写错，是验收真的拦住了一次非法写入。
2. **`wrangler d1 execute --command` 带多条语句时，外键检查不在每条之后做**。清理的 12 条 DELETE 按父子顺序排好、逐条执行全部成功，拼成一条命令就整批报 `FOREIGN KEY constraint failed`。所以清理逻辑改成逐条执行。
3. **CLI 认的环境变量是 `LINKMINING_WORKER_URL`**，不是 `LINKMINING_URL`（`--worker-url` 的默认值来源）。脚本里只给前者时，导出会打到 8787 那个库上，明明验的是 8788 的空库，导出却是满库的 11560 行。

## 明确不覆盖

- Cloudflare 的调度、网络与边缘行为（`wrangler dev` 是本地 workerd 模拟）。
- 真实 R2 的延迟、并发上限、计费。
- 真实 D1 的写入配额、跨区复制延迟。
- 多实例并发写同一批次（本地单实例，验不出竞态；幂等靠 `applied_batches` 的主键和 `check_batch_progress` 触发器，逻辑上成立但没在真实并发下压过）。

这些如果将来要验，得等真的有远端环境；在那之前，`wrangler.jsonc` 的 `database_id` 保持全零占位，本地跑不受影响。
