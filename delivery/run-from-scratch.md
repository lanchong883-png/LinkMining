# 全新状态重跑记录（P1-13）

P1-13 要求「用全新 Wrangler 本地状态按文档重跑」。这份记录是 2026-12-01 那次实际执行的
命令与输出，不是复述文档。**空库路径和交付快照恢复两条都验了。**

## 一、空库从零跑通

全新状态目录 `tmp/delivery-state`（不存在 → 从零创建），端口 8789，与开发库隔离。

### 1. 应用迁移

```bash
cd worker
npx wrangler d1 migrations apply DB --local --persist-to ../tmp/delivery-state
```

结果：**0001–0013 全部 ✅**，13 个迁移一次装通，没有手工补 SQL。

### 2. 启动

```bash
npx wrangler dev --port 8789 --persist-to ../tmp/delivery-state
```

`GET /v1/health` 返回 **401** 即为就绪（无 token 被拒是正常的，说明鉴权生效）。

### 3. 初始化并导入样例

```bash
export LINKMINING_WORKER_URL=http://127.0.0.1:8789
export LINKMINING_TOKEN=<与 worker/.dev.vars 一致>
linkmining init
linkmining import-search-results --file delivery/sample-search-results.csv
```

`init` 返回 `{"ok": true}`。导入用的是 `delivery/sample-search-results.csv`——两个
Markdown 清单页（`jivoi/awesome-osint`、`public-apis/public-apis`），固定地址，不依赖搜索接口。

| 指标 | 结果 |
| --- | --- |
| 发现 | 2 |
| 资料 | 6 |
| 记录 | 4602 |
| 隔离 | 974 |
| 资源 | **3574** |
| 资源来源关系 | 3628 |

### 4. 导出

```bash
linkmining export --format csv --output tmp/delivery-check.csv
```

导出行数 **3574**（加表头 3575 行），与库内 `resources` 表 **3574** 条逐条对上。

### 5. 直接查库核对

| 表 | 条数 |
| --- | --- |
| `resources` | 3574 |
| `records` | 4602 |
| `assets` | 6 |
| `discoveries` | 2 |
| `resource_sources` | 3628 |

## 二、交付快照能恢复

```bash
python delivery/restore.py --persist tmp/restore-test
```

输出：哈希校验通过 → 写入 `tmp/restore-test/v3/d1/miniflare-D1DatabaseObject/9ba2b04….sqlite`，
解开后 **71.3 MB**。

恢复后逐表核对，**六张表全部与快照声明一致**：

| 表 | 恢复后 | 期望 |
| --- | --- | --- |
| `resources` | 15168 | 15168 |
| `resource_entries` | 1017 | 1017 |
| `records` | 53480 | 53480 |
| `assets` | 751 | 751 |
| `sources` | 271 | 271 |
| `site_checks` | 16405 | 16405 |

`d1_migrations` 里 13 条记录，最后一条是 `0013_resource_merge.sql`，说明快照带的是最新 schema，
装回去**不需要重跑迁移**。

## 三、这次重跑暴露的问题

**没有新问题。** 但有两处值得记下来：

1. **`restore.py` 的目标文件名不是人能猜的**。`wrangler dev` 的本地 D1 是
   `<persist>/v3/d1/miniflare-D1DatabaseObject/<hash>.sqlite`，`<hash>` 由绑定名和库名算出。
   脚本里硬编码了当前这个值（`CANONICAL`），同时优先沿用目录里已有的 `.sqlite` 文件名——
   换了绑定名或库名会走后者，不会写错地方。
2. **`-wal` / `-shm` 必须清**。直接覆盖 `.sqlite` 而留着旧 `-wal`，SQLite 会把上一个库的页
   混进来。脚本里已经处理，注释也写了原因。

## 四、和 A9 验收的关系

[acceptance.md](../docs/acceptance.md) 的 A9 验的是 **Worker 接口层**：迁移、鉴权、R2 上传、
幂等写入、冲突拒绝、对象已上传但 D1 未登记时的恢复、导出，22/22 通过。

这份记录验的是 **交付层**：一个新人拿到仓库和 `delivery/`，能不能按文档把系统跑起来、
把库装回去。两者不重复——A9 用脚本打接口，这里用 CLI 走完整用户路径。

## 五、复现命令汇总

```bash
# 空库从零
cd worker && npx wrangler d1 migrations apply DB --local --persist-to ../tmp/delivery-state
npx wrangler dev --port 8789 --persist-to ../tmp/delivery-state
# 另开终端
export LINKMINING_WORKER_URL=http://127.0.0.1:8789
export LINKMINING_TOKEN=<token>
linkmining init
linkmining import-search-results --file delivery/sample-search-results.csv
linkmining export --format csv --output tmp/delivery-check.csv

# 装回交付快照
python delivery/restore.py --persist tmp/restore-test
```
