# LinkMining

外链资源自动发现、采集、清洗与验证系统。

首期（Phase 1）只做一件事：从 Google 和 GitHub 找到互联网上已有的外链名单、公开表格和数据文件，下载原文件、解析、字段映射、去重，落进一个**可追溯**的初始资源库，并支持查询与导出。网站存活检测、Dofollow 验证、评分和管理界面属于后续阶段。

## 架构

| 组件 | 职责 |
| --- | --- |
| `src/linkmining/` | Python 3.12+ 采集 CLI：搜索、下载、解析、标准化、导出 |
| `worker/` | Cloudflare Worker（TypeScript）：鉴权接口、D1 查询与批量写入、R2 原始文件 |
| `worker/migrations/` | D1 SQL 迁移 |
| `config/queries.toml` | Google / GitHub 查询、分页、页面相关性阈值、请求间隔 |

Python 端负责耗时抓取与大文件解析；Worker 负责结构化落库与原始文件存取。原始文件先按 SHA-256 上传 R2，确认对象写入后再把资料、记录、资源关系以 D1 批次提交，两者通过幂等重试协调。

## 快速开始

需要 Python 3.12+ 与 Node.js 20+。

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv/Scripts/activate
python -m pip install -e .
npm --prefix worker ci
cp -n worker/.dev.vars.example worker/.dev.vars   # 设置本地 LINKMINING_TOKEN
```

启动本地存储，另开一个终端：

```bash
npm --prefix worker run migrate:local
npm --prefix worker run dev
```

```bash
export LINKMINING_WORKER_URL=http://127.0.0.1:8787
export LINKMINING_TOKEN=<与 .dev.vars 一致>
linkmining init
```

## 常用命令

```bash
# 采集
linkmining collect --source github --query-limit 1     # 默认走公开网页，无需 token 或 API 配额
linkmining collect --source google --query-limit 1     # 需要 SERPAPI_KEY
linkmining import-search-results --file results.csv    # Google 无凭证时的导入通道
linkmining import-search-results --source github --file results.csv

# 运维
linkmining status --run-id RUN_ID
linkmining resume --run-id RUN_ID
linkmining report --run-id RUN_ID

# 查询与导出
linkmining query --source github --category directory
linkmining export --format csv  --output resources.csv
linkmining export --format xlsx --output resources.xlsx

# 提交入口识别（按站点性质判定能做什么，再找对应入口）
linkmining analyze-entries --limit 60 --dry-run          # 只打印结论，不写库
linkmining analyze-entries --limit 60 --workers 6        # 写库；6 并发约 2 秒/站
linkmining analyze-entries --retry-blocked               # 重试上次抓取失败的站

# 提交条件、链接验证、执行清单
linkmining check-conditions --limit 100                  # 入口要不要钱/注册/互链
linkmining check-conditions --due-days 90                # 复检：只重判 90 天前判过的入口
linkmining verify-link --source SRC --target DST         # 已发布链接还在不在、是否 dofollow
linkmining plan --output submission-plan.xlsx            # 分层清单，已提交的自动排除
linkmining plan --output plan.xlsx --one-per-site        # 同一个站只留一条（992 条 → 716 个站）
linkmining submit-record --entry-id ID --status submitted   # 记一笔提交
linkmining submissions --status no_reply                 # 看哪些该催
linkmining entries --changed                             # 入口页改版过的（内容指纹变了）
linkmining merge-sites --dry-run                         # 目录详情页归并：先看要改多少条
linkmining merge-sites                                   # 写回 merged_into（15168 → 12813 条可见）
linkmining merge-sites --undo                            # 撤销归并，清空 merged_into
linkmining verify-link --from-submissions --target https://mysite.com --due-days 14  # 按记录复检

# 判定质量评估（先抽样，人工填 label，再算指标）
linkmining sample-sites --per-verdict 25 --seed lm --output eval/sites-2026-11-30.csv
linkmining evaluate-sites --input eval/sites-2026-11-30.csv

# 按固定清单复检（评估集复测：同一批站、当前规则；只刷库等于没测）
linkmining check-sites --input eval/sites-2026-11-30.csv --force

# 定向复判（改了判定规则之后）
linkmining check-sites --domain example.com --force          # 单站
linkmining check-sites --reason non_public_address --force   # 上次因某个原因判的那批

# 账目对平（改了规则之后，把旧结论按新规则重算；不联网）
linkmining reconcile-sites --dry-run                         # 先看有哪些不自洽
linkmining reconcile-sites                                   # 写回投影，不动 site_checks
```

采集退出码：`0` 队列已处理完；`2` 有失败或待完成任务（按 `report` 里的 ID 调 `resume`）。

## 无 API 运行

整套流程不依赖任何第三方 API 凭证：

- **GitHub** 默认走公开网页——搜索页取仓库、仓库页取文件列表、`raw.githubusercontent.com/.../HEAD/...` 取内容。不需要 token，也不消耗 API 配额。只有确认 API 可用时才把 `github_api` 设为 `true`。
- **Google** 没有免费的官方搜索接口。没有 `SERPAPI_KEY` 时，用浏览器执行查询，把结果导出为 CSV/JSON 再导入：

  ```bash
  linkmining import-search-results --file results.csv
  ```

  CSV 列为 `url` 或 `link`，可附 `query`、`position`、`title`、`snippet`、`source_url`；JSON 支持同样字段的对象数组或 SerpAPI 的 `organic_results` 结构。`collect --source all` 在没有 `SERPAPI_KEY` 时只采集 GitHub，并在 stderr 提示。

## 测试与检查

```bash
# 离线用例（解析、归一化、页面相关性、robots、节流、分类推断）
python -m unittest discover -s tests -v

# 含本地 Wrangler 的集成用例（幂等、断点恢复、版本、重试、导出）
npm --prefix worker run migrate:test   # 迁移到 tmp/test-state
npm --prefix worker run dev:test       # 另开终端；8788 端口 + 隔离状态，不污染开发库
LINKMINING_TEST_URL=http://127.0.0.1:8788 LINKMINING_TOKEN=<token> \
  python -m unittest discover -s tests -v

# 静态检查
python -m pip install -e ".[dev]"
ruff check src tests
mypy                                  # 配置在 pyproject.toml 的 [tool.mypy]
npm --prefix worker run typecheck      # tsc --noEmit
npm --prefix worker run check          # wrangler 构建校验
```

`mypy` 只查 `src`，并且开着 `check_untyped_defs`。默认模式只检查**带注解的函数**，而这个项目的函数大多没写返回值注解——只开默认模式等于只查了 import，函数体里 `None + int` 这种错一个都看不见。

CI 在 `.github/workflows/ci.yml`：三个 job 分别跑 lint + 类型检查 + 离线测试、Worker 类型检查与构建、以及启动本地 Wrangler 后的集成测试。

## 文档

| 文档 | 内容 |
| --- | --- |
| [docs/requirements.md](docs/requirements.md) | 产品需求规格（R1-01~11、N-01~08） |
| [docs/system-design.md](docs/system-design.md) | 系统设计与数据模型 |
| [docs/implementation-plan.md](docs/implementation-plan.md) | 里程碑、任务清单与 A1–A9 验收矩阵 |
| [docs/entry-discovery.md](docs/entry-discovery.md) | 提交入口识别：站点性质分类、能力矩阵、七态判定 |
| [docs/entry-evaluation.md](docs/entry-evaluation.md) | 入口能力的 Precision / Recall / 未知率：两份样本、标注口径、量出什么 |
| [docs/site-health.md](docs/site-health.md) | 站点存活与性质检测：五类结论、复检间隔（按结论与原因分级）、连续失败升级、停放页误判防线 |
| [docs/evaluation.md](docs/evaluation.md) | 判定质量评估：分层抽样、混淆矩阵、118 条标注的准确率与修掉的判错 |
| [eval/README.md](eval/README.md) | **可复算的评估集**：118 条样本 + 人工标注 + 取证，修复前后各一份 |
| [docs/entry-conditions.md](docs/entry-conditions.md) | 入口提交条件：费用、注册、互链、六条判定防线、到期复检 |
| [docs/link-verification.md](docs/link-verification.md) | 链接验证：存在性、rel 标记、落点与跳转链 |
| [docs/submission-plan.md](docs/submission-plan.md) | 可执行清单：分层判定、为什么分层不打分、哪些不进清单 |
| [docs/submission-tracking.md](docs/submission-tracking.md) | 提交执行记录：五态流转、为什么一个入口一行、冗余列的作用 |
| [docs/handoff.md](docs/handoff.md) | **交接文档**：当前进度、已验证项、阻塞、下一步 |
| [delivery/README.md](delivery/README.md) | **运行交付**：初始库快照、恢复脚本、导出样例、原始资料清单 |
| [docs/retrospective.md](docs/retrospective.md) | **复盘**：核验方法、误判类型、投入产出账、哪些结论还不成立 |
| [specs/001-initial-resource-library/](specs/001-initial-resource-library/) | Spec Kit 产物（spec / plan / tasks / data-model / 接口契约） |

## 当前状态

**Phase 1 本地闭环完成**（A1–A9 通过；A9 自 2026-12-01 起只做本地验收，22/22）。**Phase 2 过了验收门槛**（站点存活五类，118 条评估集准确率 0.907，最近一次有效测量 0.873）。**Phase 3 过了验收门槛**（按类型 P/R 已测：directory 67.6% / product 87.9% / article 77.1% / profile 62.5% / forum 100%，召回 63.8% / 86.8% / 100% / 100% / 32.1%；三轮测量与两次规则修正的经过见 [入口能力评估](docs/entry-evaluation.md)）。**Phase 4/5/6 核心已落地但没过门槛**：分别缺条件覆盖率、索引信号、自动重评分。

本地 D1/R2 与两条真实链路（Google 导入、GitHub 网页采集）已验证。当前库：

| 项目 | 数量 |
| --- | --- |
| 资源 | **15168**（可见 12813，已归并 2355） |
| 独立域名 | **12813**（待归并的重复组 0） |
| 提交入口 | **992** 条，覆盖 942 个资源 / 889 个域名（938 个不同 URL，50 个站有多入口） |
| 站点检测记录 | **16405** 次 |
| 采集来源 | 271 个查询（Google 141 + GitHub 130） |
| 原始资料 | 751 份，53480 条记录 |

站点结论（每站最新）：`alive` 12870 / `blocked` 1193 / `transient` 652 / `dead` 433 / `parked` 20。
入口结论：`not_found` 8750 / `no_entry` 2704 / `blocked` 1629 / **`found` 875** / `dead` 832 / `disallowed` 378，**`pending` 已清零**。

可执行清单按站点收敛后 **716 个站**：免费可直接填 96 / 已确认表单未标价 314 / 要先注册 205 / 表单性质不明 7 / 要花钱或互链 90 / 站点不可达 4。分层规则见 [docs/submission-plan.md](docs/submission-plan.md)。

**未做**：条件覆盖率（费用 72% 是 `unknown`）、索引信号、自动重评分、价值分、管理界面、增量发现。**已决定不做**：远端 Cloudflare 部署——本地验收已覆盖同一份代码与同一套迁移，见 [docs/acceptance.md](docs/acceptance.md)。

**最大的空档不在工具，在动作**：`submissions` 0 条、`link_checks` 0 条——清单里有 716 个可执行站，一个都还没投。管线是通的，剩下的是有人真的去填表。

Google 侧只到 17/30——不是代码问题，是搜索引擎自动采集在当前出口 IP 下被全线拦截（Google `/sorry`、DDG 与 Mojeek 挑战页、Bing 结果降级、Brave 429 后转人机验证）。要补齐剩下 13 组需要 SerpAPI key 或住宅 IP。GitHub 侧已跑满 20 组。
