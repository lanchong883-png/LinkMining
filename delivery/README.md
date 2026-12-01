# 运行交付（P1-13）

这份目录是 [实施计划](../docs/implementation-plan.md) 里 P1-13「运行交付」的实物：
安装运行文档在 [README](../README.md)，关键词配置在 [config/queries.toml](../config/queries.toml)，
验收报告在 [docs/acceptance.md](../docs/acceptance.md)，本目录放**数据库、导出样例和原始资料清单**。

数据截止 **2026-12-01**，来自本地 Wrangler 状态（`worker/.wrangler/state`）。

## 文件清单

| 文件 | 大小 | 内容 |
| --- | --- | --- |
| `linkmining-initial.sqlite.gz` | 23.8 MB | 初始库快照，15168 条资源 / 1017 条入口 / 53480 条原始记录 |
| `linkmining-initial.sha256` | 96 B | 上面那份快照的 SHA-256 |
| `restore.py` | 3.8 KB | 把快照装回 Wrangler 本地 D1 状态目录 |
| `resources.csv` | 9.5 MB | 资源导出样例，12813 行（可见资源，已排除被归并的 2355 条） |
| `resources.xlsx` | 1.8 MB | 同上，xlsx 格式 |
| `submission-plan.xlsx` | 117 KB | 可执行清单样例，729 个站 / 3 张表 |
| `assets-manifest.csv` | 277 KB | 751 份原始资料的清单：哈希、大小、来源地址、许可 |
| `sample-search-results.csv` | 320 B | 固定导入样例（两个 Markdown 清单页），空库重跑用 |
| `run-from-scratch.md` | — | 全新状态重跑记录：命令、输出、六张表核对 |

## 怎么把库装回去

```bash
# 1. 校验并写入（默认装到 worker/.wrangler/state）
python delivery/restore.py

# 想看会写到哪里、不动文件
python delivery/restore.py --dry-run

# 装到隔离实例（集成测试用的那个）
python delivery/restore.py --persist tmp/test-state
```

脚本会先校验 SHA-256，对不上直接退出；目录里已有库会先备份成 `*.sqlite.before-restore`；
`-wal` / `-shm` 残留会清掉——那是上一个库的页，混进新库会让 SQLite 读出脏数据。

装好后启动：

```bash
npm --prefix worker run dev
export LINKMINING_WORKER_URL=http://127.0.0.1:8787
export LINKMINING_TOKEN=<与 worker/.dev.vars 一致>
linkmining status
```

**迁移不用重跑**：快照里已经是最新 schema（0001–0013）。空库从零装通的那条路验过，
见 [docs/acceptance.md](../docs/acceptance.md)。

## 原始资料为什么不在仓库里

`assets-manifest.csv` 是清单，不是文件本身。751 份原始资料合计 **56.5 MB**，全在本地 R2
（对象键就是内容的 SHA-256）。没进仓库有两个原因：一是体积，二是这些文件本来就能按
`requested_url` 重新取回，并用 `blob_hash` 校验是否一致——把公开页面内容塞进 git 历史
既没必要，也不好清理。

清单里每行都有：

| 列 | 用途 |
| --- | --- |
| `blob_hash` | R2 对象键，也是内容的 SHA-256；重取后拿它校验 |
| `size_bytes` | 重取后的大小比对 |
| `requested_url` / `final_url` | 从哪取、跳到了哪 |
| `license` | 原始资料记录的许可或未知状态 |
| `blob_in_r2` | 快照生成时本地 R2 里在不在（751/751 都在） |

要重取某一份：

```bash
linkmining collect --source github --query-limit 1     # 或重新导入当时的搜索结果
# 取回后对比 assets-manifest.csv 里那行的 blob_hash
```

## 这份快照里有什么、没有什么

**有**：资源、来源声明、原始记录、入口（含判定证据）、站点检测历史、入口条件、提交记录表结构。

**没有**：提交执行记录（`submissions` 0 条）、链接验证记录（`link_checks` 0 条）——
这两张表本来就是空的，不是快照漏了。清单里有 729 个可执行站，一个都还没投。

**已知偏差**：`page_hash`（入口页内容指纹）在抹时间戳改算法后清空过，快照里是 0 条，
下次 `check-conditions` 会重新记基线。详见 [docs/handoff.md](../docs/handoff.md) 第 4 节。
