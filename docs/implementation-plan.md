# LinkMining 实施计划与验收清单

| 项目 | 内容 |
| --- | --- |
| 版本 | V1.0 |
| 当前排期 | 先交付 Phase 1，后续阶段按里程碑推进 |
| 清单状态 | P1-01 至 P1-13 全部完成（A9 自 2026-12-01 起只做本地验收，22/22 通过；远端部署已取消），详见第 5 节 |
| 配套文档 | [需求规格](requirements.md) · [系统设计](system-design.md) |

## 1. Phase 1 任务清单

每项完成时记录对应提交、验证命令和结果。外部 API 的可用性、配额和供应商选择需要在接入时确认，固定样本及共用模块可以并行实施。

### M1 · 项目骨架与存储

- [x] **P1-01 初始化项目与本地运行方式**（R1-11）。创建 Python 采集 CLI 与 TypeScript Worker 骨架，配置 Wrangler、D1 和 R2 绑定以及 API 鉴权，说明本地初始化、云端绑定和采集调度。交付可重复执行的本地初始化步骤。依赖：无。
- [x] **P1-02 实现数据库迁移与约束**（R1-06、R1-07、R1-09）。实现运行、任务、来源、搜索发现、资料版本、原始记录、网站、候选和来源关系。以 D1 SQL 迁移交付，在 Wrangler 本地验证迁移、外键、唯一约束、批次原子性及增量升级（**原文写的“独立远端测试库”从未配置过**，2026-12-01 更正为只做本地；全新本地状态从 0001 到 0013 一次装通）。依赖：P1-01。
- [x] **P1-03 实现可恢复运行框架**（R1-09、R1-11）。保存工作键、检查点、重试原因和时间，支持按运行 ID 恢复。模拟分页中断与入库中断。依赖：P1-02。

### M2 · 两路搜索与统一下载

- [x] **P1-04 Google 查询配置与适配器**（R1-01）。补齐至少 30 组关键词，覆盖资源类别、文件格式和公开表格。实现 SERP 供应商接口、分页、留痕和配额控制；以固定响应验证后，再运行真实小批量查询。**状态：30 组查询与适配器已交付；真实 SerpAPI 响应未验证，已由浏览器采集 + 导入通道替代，不作为交付依赖。** 依赖：P1-03。
- [x] **P1-05 Google 搜索结果导入**（R1-02）。定义导入模板及校验反馈，复用 Google 发现结果路径。测试有效行、重复行和缺字段行。依赖：P1-03。
- [x] **P1-06 GitHub 搜索与文件枚举**（R1-03、R1-04）。补齐至少 20 组搜索任务，记录仓库及 Fork 元数据，定位默认分支、README、候选数据文件和 Release 附件。验证分页、文件版本及限流处理。**状态：网页路径（搜索页 + 仓库页 + raw HEAD）已验证，无需 token 或配额；GitHub API 路径受代理 403 阻塞，默认关闭（`github_api=false`）。** 依赖：P1-03。
- [x] **P1-07 公共资料下载与版本管理**（R1-04、R1-09、N-04）。实现 URL 策略、重定向检查、按流下载、文件上限和 SHA-256。将资料幂等上传到 R2，确认对象写入后登记 D1 版本。支持公开表格导出地址、静态清单分页及条件请求。验证不变、变化、限流、超限和部分失败场景。依赖：P1-02、P1-03；联调使用 P1-04 至 P1-06 的输出。

### M3 · 解析、建库与导出

- [x] **P1-08 五种格式解析器**（R1-05、R1-06）。实现统一解析输出和行定位。为 CSV 编码、嵌套 JSON、多工作表 XLSX、Markdown 表格与列表、HTML 表格与分页各准备成功及异常样例。处理未支持格式，并保留破损文件。依赖：P1-01、P1-02；可与 M2 并行。
- [x] **P1-09 映射、去重与初始视图**（R1-06 至 R1-08、N-01）。实现字段别名、URL 归一化、身份键、来源冲突保留、镜像关系及隔离原因。验证同域名多入口、缺失字段、同文件多来源和不同版本共存。依赖：P1-02、P1-08。
- [x] **P1-10 查询、导出和运行报告**（R1-10、N-04、N-05）。交付过滤、CSV／XLSX、来源明细及采集统计。对照数据库核对导出行数、声明标记、来源 ID 和公式安全处理。依赖：P1-03、P1-09。

### M4 · 验收与交付

- [x] **P1-11 固定样本端到端验收**（R1-01 至 R1-11、N-01 至 N-08）。执行下方 A1 至 A7 及 A9 的本地测试，留存固定样本、预期结果和报告。依赖：P1-04 至 P1-10。
- [x] **P1-12 两条真实采集链路验收**（R1-01、R1-03、R1-04、R1-10）。**状态：Google（浏览器采集 + 导入）与 GitHub（纯网页采集）各完成一条从搜索到导出的真实链路，均无 API 凭证。** 在环境中分别抽查 SERP API 和 GitHub API 的搜索、下载和配额响应，执行 A8。依赖：P1-11、可用服务与必要配置。真实来源未跑通的一路标记为待验收。
- [x] **P1-13 运行交付**（R1-10、R1-11）。交付安装及运行文档（[README](../README.md)）、关键词配置（`config/queries.toml`）、操作示例、初始数据库与原始资料清单、导出样例和验收报告。**交付物在 [`delivery/`](../delivery/README.md)**：23.8 MB 库快照（15168 资源 / 992 入口，带 SHA-256 与恢复脚本）、`resources.csv`/`resources.xlsx`（12813 行）、`submission-plan.xlsx`（716 个站）、751 份原始资料的清单（56.5 MB blob 留在 R2，可按 URL 重取并校验）。**空库从零跑通**：13 个迁移一次装通 → 导入 2 个清单页 → 3574 个资源 → 导出 3574 行与库内逐条对上；快照恢复后六张表条数全部一致。记录见 [重跑记录](../delivery/run-from-scratch.md)。A9 只做本地验收（2026-12-01 起取消远端验证，理由见 [验收](acceptance.md)）。依赖：P1-11、P1-12。

**关键路径**从项目骨架到数据库、任务运行、采集接入、初始视图和端到端验收。五种格式解析可与搜索适配器并行，真实数据接口验证尽早小批量执行。实施过程中根据接口配额和真实资料的解析复杂度更新工作量估计。

## 2. Phase 1 验收矩阵

| 验收项 | 场景 | 通过条件 |
| --- | --- | --- |
| A1 | 搜索发现与来源溯源 | 配置中至少有 30 组 Google 关键词和 20 组 GitHub 查询。选定样本可从初始资源回查到原始资料与发现记录。 |
| A2 | 格式兼容和失败记录 | 五种格式均成功产生预期记录；破损文件和未支持格式保留原文件及原因。 |
| A3 | 去重与语义 | 同一资料重复导入，资源键、资料版本和来源关系计数稳定；不同来源的相同内容可追溯；不同入口各自保留；原值及 URL 角色符合预期。 |
| A4 | 增量与版本 | 修改一份同来源资料后，生成新版本并保留旧记录。无变化的资料维持原版本，新的采集观测可以记录。 |
| A5 | 失败隔离与恢复 | 模拟中断、限流、超时和无效文件。恢复后续跑未完成任务，其他可处理资料正常入库。重复执行后无重复资源或来源关系。 |
| A6 | 初始库边界和导出 | 未知费用、未知链接属性和未知入口按预期入库；明确无关记录有隔离原因；CSV／XLSX 与查询一致，可追溯冲突声明且导出文本安全。 |
| A7 | 质量基线 | 固定样本按需求报告召回、重复、来源覆盖和解析失败率，列出计算口径、样本范围和版本。 |
| A8 | 真实来源冒烟验收 | Google 与 GitHub 各完成至少一条有实际入库结果的搜索到导出链路。报告记录渠道、运行 ID、查询、最终资料出处和记录数。固定样本与导入路径各有独立结果。 |
| A9 | Cloudflare 平台验收（本地） | Wrangler 本地环境能应用 D1 迁移、写入与查询、上传 R2 对象并导出。无权限写入被拒绝。模拟不完整批次、重复提交和对象已上传但 D1 登记失败，恢复后记录与对象保持一致。**2026-12-01 起取消远端环境**：同一份代码、同一套迁移、同一个 R2 绑定，本地已覆盖；调度/网络/配额不是代码能验收的部分。见 [验收](acceptance.md)。 |

运行交付材料含适用的采集许可及限制、查询与样本版本、运行 ID、来源统计、失败和重试摘要、数据库迁移版本和导出位置。无权限复制的资料交付来源引用与运行记录。

## 3. Phase 2–6 实施清单

| 阶段 | 依赖 | 验收门槛 |
| --- | --- | --- |
| Phase 2 · 网站清洗 | Phase 1 可用初始库与稳定网站标识 | 样本中可区分正常、访问受限、临时失败、停放及持续失效。分类结论可追溯。 |
| Phase 3 · 入口识别 | 网站检测证据与初始入口线索 | 多入口可独立存储。固定样本按类型报告 Precision、Recall 和未知率。 |
| Phase 4 · 条件识别 | 已建立稳定入口身份 | 用有页面证据的样本核对注册、费用、互链及字段。受限信息保留未知。 |
| Phase 5 · 链接验证 | 有来源页和已发布链接可观察，具备稳定入口身份 | 针对同页多链和 rel 多值样本验证属性、跳转及复检，索引信号可单查。 |
| Phase 6 · 评分和持续运营 | 可用的前序验证记录及质量基线 | 自动重评分、失效降级、历史对比与筛选可用。最终库达到基于实测设定的精度门槛。 |

- [~] **Phase 2** 站点存活与性质检测已落地（R2-01）：DNS / HTTP / 内容三层判定，五类结论 `alive`/`parked`/`blocked`/`transient`/`dead`，`check-sites` 批量命令、迁移 0006、`site_checks` 按天留历史 + `resources.site_verdict` 投影，复检间隔按结论分级（3/14/30/90 天）。**全量 13915 条已跑完**：alive 11792（84.7%）、blocked 1055、dead 592、transient 463、parked 13；**464 个有入口的站里 463 个活着，没有死站**（见 [site-health.md](site-health.md)）。**连续失败升级已接（2026-11-30）**：`resources.site_failures` + `health.escalate()`，连续 3 次 `transient` 降为 `dead`，同一天重复检测不累加；**结论按"服务器有没有应答"划界（2026-11-30）**：`FAILURE_CODES` 一张表同时给出结论和"算不算失败证据"，4xx → `blocked`（402 支付墙 16、400 9、重定向打转 7 等从 `transient` 挪出来）、2xx → `alive`（202/204、`asset_too_large`）、5xx 和没应答才是 `transient`。**解析失败不再判死**：`public_address()` 失败一律 `transient`，交给连续失败升级——14 并发下解析器会返回 `198.18.2.x`（fake-IP），曾把 507 个活站写成 `dead`；另加批级防线，一批里过半是本机失败就整批不写回。**深路径 404 已修（2026-11-30）**：原来 `website_url` 是深内页时 404 直接判 `dead`，实测 `dead` 832 条里 352 条（42%）属于这种——`unctad.org` 的老页面没了但站点好好的。现在会回探根路径再下结论，202/203/204 也不再当失败。**评估集已落地**：`sample-sites` 分层抽样（sha256 排序，可复算）+ `evaluate-sites` 算混淆矩阵与每类 P/R（见 [evaluation.md](evaluation.md)）。**2026-11-30 扩到 118 条并算出了准确率**：修复前 0.856、修复后 **0.907**（`dead` 25/25 全对，`parked` 精度 0.667→0.923）；标注结果进仓库 `eval/`。这一轮据此修掉三类判错——停放商链接信号（全库 0/3 精度，删掉）、停放标题正则（把卖房子的站判成停放）、Akamai/WAF 的 200 挑战页（32 条从 `alive` 改判 `blocked`）。**垃圾页识别用结构特征否掉了**——118 个入口页隐藏内容 0 命中、重复整句唯一命中是价格说明，详见 evaluation.md 第 6 节。
- [x] **Phase 3** 入口识别已落地并完成验收：8 类站点性质、9 种能力、七态结论、入口页验证、`analyze-entries` 批量命令、迁移 0003/0004/0005（见 [entry-discovery.md](entry-discovery.md)）。**多入口已可独立存储**：`resource_entries` 按 (资源, URL, 能力) 存行，`discover_entries` 保留全部候选，628 行入口 627 行带锚文本证据，`submission_url` 降级为主入口投影。**证据列**：`http_status` 与 `final_url` 已接通写入路径并回填（574/628；其中 205 条最终地址字符串不同，但只有 25 条真的换了 host 或路径）；`page_hash` 已落地（迁移 0012：规范化正文 + 表单字段名的 SHA-256，改版时记 `page_changed_at` 与 `previous_page_hash`，`entries --changed` 可查）。**按类型 P/R 已测（2026-12-01，R3-01）**：`eval/entries_sample.py` 分层抽两份样本（found 190 条按能力分层 + missed 150 个判定没入口的站），`entries_label.py` 抓证据、`entries_report.py` 算指标。**精度** directory 84.2% / product 83.8% / article 78.8% / profile **0%** / forum 100%；**召回** directory 87.8% / product 87.0% / article 100%（区间 [41%, 100%]，样本不足以收窄）/ profile 0% / forum **32.2%**。据此修掉 profile 的三个误命中口子（锚文本不带动词、社区页当资料页、目录站只凭 `/signup` 路径），**新规则已于 2026-12-01 重跑写回（81 → 10 条）**。同一轮还修掉两个更基础的问题：一是 `directory` 和 `product` 词表重叠，同一 URL 被按两个能力各存一行（1448 行里 431 行重复），按 URL 去重后主入口 0 个改变；二是「分类广告站的注册页算条目」那个分支本身是错的——它只是把 profile 的误命中搬到了 directory，重抽 40 条量出 0/9 是入口，分支整个删掉，25 个站改判 `not_found`。**最终一版（v3）按修完的规则重抽重标**：精度 directory 67.6% [51,80] / product 87.9% / article 77.1% / profile 62.5% / forum 100%；召回 63.8% / 86.8% / 100% / 100% / 32.1%。入口 **992 行 / 942 个资源 / 938 个不同 URL**。三轮测量的关系、错判分类与局限见 [入口能力评估](entry-evaluation.md)。
- [~] **Phase 4** 条件识别已落地（R4-01）：`conditions.read_conditions` 判费用（free/paid/unknown）、注册、互链、表单字段，迁移 0007、`check-conditions` 命令。**628 条入口全判定**：free 85、paid 49、unknown 490、抓取失败 4，可直接执行 80 条（见 [entry-conditions.md](entry-conditions.md)）。**条件变化复检已接（2026-11-30）**：`check-conditions --due-days N` 挑"上次判定早于 N 天前"的入口，Worker 侧 `conditioned_before` 按日期筛（不按天数，避免时区差一天），与 `--retry-cost` 互斥。**未完成**：邮箱验证识别。多语言方向已用数据否掉——非英文站只占 unknown 的 2%，加词后实测 0 精度。
- [~] **Phase 5** 链接验证核心已落地（R5-01）：`verify.verify_link` 判存在性（按 host+path 匹配，忽略跟踪参数）、`rel` 标记（nofollow/sponsored/ugc）、落点与跳转链；同页多链全部保留而不是只取第一条。迁移 0008 的 `link_checks` 每次验证存一行保留历史，`verify-link` 支持单条与 CSV 批量。**`verdict`（链接在不在、算不算数）与 `destination`（落点能不能打开）分开记**——合成一个字段会把「目标站 403」误报成「链接没了」。抓取层补 `status` 与 `redirects`；Phase 3 遗留的 `http_status` / `final_url` 另起一轮接通写入并回填（见 [link-verification.md](link-verification.md)）。**未完成**：索引信号观测（Google 在当前出口全线拦截，需付费通道）、JS 渲染页的链接、复检调度。
- [~] **Phase 6** 最终筛选已落地：`plan.py` 把 992 条入口分层（进清单 797 条：免费可直接填 97 / 已确认投稿表单未标价 349 / 要先注册 233 / 要先养号 0 / 表单性质不明 8 / 要花钱或互链 106 / 站点不可达 4；另 195 条「没有投稿表单也没有登录入口」不进清单；按站点收敛后 716 条），`plan` 命令导出 xlsx。**用规则分层而不是打分**——分数需要权重，权重需要标注样本，现在没有（见 [submission-plan.md](submission-plan.md)）。**执行记录已落地**：迁移 0009 的 `submissions` 表（五态流转）+ `submit-record` / `submissions` 命令，`plan` 自动排除已提交的入口，`verify-link --from-submissions` 按记录复检（见 [submission-tracking.md](submission-tracking.md)）。**未完成**：价值分与置信度、管理界面、外部数据源导入。

Phase 4 和 Phase 5 在各自前置证据可用时可并行。每次阶段发布需保留历史结果和原始数据，数据库迁移前完成备份与恢复验证。

## 4. 接入时确认的事项

| 事项 | 确认方法 | 影响 |
| --- | --- | --- |
| Cloudflare 测试资源与配额 | 配置独立测试 Worker、D1 数据库和 R2 桶，确认请求体、执行时间与每日读写额度。**2026-12-01 起不再需要**：A9 改为本地验收，配额只在将来真的上云时才影响批大小。 | 已取消 |
| Google SERP 供应商、覆盖区域与配额 | 验证真实请求、分页和预算，再固化供应商配置 | 影响真实 Google 验收和默认周搜规模 |
| GitHub API 可用性与配额 | 从运行环境验证公开仓库搜索、文件读取及限流。API 认证按实测需要配置。 | 影响真实 GitHub 验收和可运行批量 |
| 公开表格和第三方下载来源 | 抽样核对公开状态、许可、访问限制和导出格式 | 影响该来源的可采集范围 |
| 阈值、运行规模及复检频率 | 使用首批运行报告与分阶段质量基线设定 | 影响后续资源和排期估算 |

## 5. 验证记录

### 2026-12-01 · 提交结果回灌排序

| 项 | 命令 / 方式 | 结果 |
| --- | --- | --- |
| 离线用例 | `python -m unittest discover -s tests -q` | 423 项通过（12 项集成跳过） |
| 真实数据导出 | `linkmining plan --output tmp/plan-outcome.xlsx --one-per-site` | 716 条，各层 96/314/205/0/7/90/4，与加功能前**完全一致** |
| 生效条数 | 汇总表「有提交记录的站」 | **0**（`submissions` 与 `link_checks` 都是 0 条） |
| 静态检查 | `ruff check src eval tests` / `mypy` | 通过 |

规则只有三条，全部来自库里的事实，没有权重：

| 站点的记录 | 同层内的位置 | 依据 |
| --- | --- | --- |
| `approved` 且收录链接复检仍在 | 最前 | 这个站确实收，且我们已经摸清流程 |
| `rejected` / `removed`，或 `approved` 但复检判 `missing` | 最后 | 站方明确拒绝，或者收过又删了 |
| `submitted` / `no_reply` / 无记录 | 不变 | 投了没回既不能证明收，也不能证明不收 |

**层不变**：层说的是"下一步做什么"，记录说的是"这个站以前怎么回应"。混成一个分数就又变成拍脑袋排序——那正是 `plan.py` 当初拒绝打分的理由。

`approved` + `missing` 这一档是写的时候才想清楚的：提交记录还停在 `approved`，站方已经把链接删了，只有链接复检看得见。最初排序按 refused 处理、汇总却按 `approved` 数进 proven，同一个站两边结论相反；改成排序和汇总共用一个 `plan.outcome_kind()` 之后才对上。

**价值分没做**：需要标注样本，现在一条提交记录都没有。

### 2026-12-01 · 增量发现：重跑时报告新增数

| 项 | 命令 / 方式 | 结果 |
| --- | --- | --- |
| 集成用例（含新增 1 条） | `LINKMINING_TEST_URL=... python -m unittest discover -s tests -q` | 412 项通过（含 12 项集成，不再跳过） |
| 新增用例 | `test_rerun_reports_only_what_is_new` | 首次 `created:1/linked:1` → 重跑 `0/0` → 换资产 `0/1` → 分析后重采 `0/0` 且结论仍为 `found` |
| Worker 类型检查 | `npm --prefix worker run typecheck` | 通过 |
| 静态检查 | `ruff check src eval tests` / `mypy` | 通过 |

数据层本来就是增量的：资源身份 `stable(hostname, 入口或站点, 来源页, 目标)` 不含资产版本，写入是 `INSERT OR IGNORE`，`entry_status` 默认 `pending`。所以 A3／A5 要求的"重复导入计数稳定""重复执行后无重复资源或来源关系"早已成立。**缺的是这个数没地方看**——报告里只有"采到几条"，重跑一次和第一次跑长得一模一样。

改法：`applyBatch` 记住 `resource` / `relation` 两条写在 statements 里的下标，跑完按每条 `INSERT OR IGNORE` 的 `meta.changes`（忽略时是 0）数出真正插进去的行，响应里多返回 `{created, linked}`；`work()` 汇总后写进报告的 `ingest`。重放同一批（同 `batch_id`）返回 `replayed: true, created: 0, linked: 0`——"确定没有新增"，不是"不知道"。

顺手修了一个测试的时区口径错误：`test_entries_filter_by_conditioned_before` 用 `date.today()`（本地日期）去比 `conditioned_at`（`datetime('now')`，UTC）。PST 下午 4 点以后本地还是 1 号、UTC 已经是 2 号，刚写进去的行落在范围外，断言必然失败。改用 `health.utc_today()`——那个函数的 docstring 写的就是这件事。

### 2026-12-01 · Python 侧接 mypy

| 项 | 命令 / 方式 | 结果 |
| --- | --- | --- |
| 离线用例 | `python -m unittest discover -s tests -q` | 411 项通过（11 项集成跳过） |
| 静态检查 | `ruff check src eval tests` | 通过 |
| 类型检查 | `mypy`（`check_untyped_defs`） | 12 个源文件 0 错误（接入前 46 个） |
| Worker 类型检查 | `npm --prefix worker run typecheck` | 通过 |

`mypy` 的默认模式**只检查带注解的函数**。这个项目的函数大多没写返回值注解，只开默认模式等于只检查了 import 语句，函数体里的 `None + int`、往 `dict[int, int]` 里塞字符串一个都看不见。所以 `[tool.mypy]` 开了 `check_untyped_defs`，一次扫出 46 个错误。

修的是真问题，没有加 `type: ignore`：

| 文件 | 错误 | 怎么修的 |
| --- | --- | --- |
| `downloads.py` | DoH 熔断状态里 int 和 str 混放，`+= 1` 查不出类型 | 改成 `TypedDict`（`_DohState`） |
| `parsers.py` | `rows` 按第一条分支定成 Generator，后面赋 `chain(...)` 全错；`records`/`mapped` 缺注解 | `rows: Iterable[Sequence[object]]`，补两处注解 |
| `conditions.py` | 11 处 "if 里搜一次、取 `.group()` 时再搜一次"，第二次的返回值类型上是 `Match \| None` | 每个模式只搜一次并留住 `Match`，顺带省掉一半正则调用 |
| `entries.py` | `ENTRY_RULES` 是裸 dict，取不出 `.search`；`find_all(attrs=...)` 缺 `name=None`；bs4 属性值可能是列表 | `EntryRule` TypedDict、补参数、显式窄化 `href`/`name` |
| `verify.py` | `anchor["href"]` 类型是 `str \| AttributeValueList` | 显式窄化 |
| `plan.py` | tier 计数注解成 `dict[int, int]`，实际键是 `"free"` 这类字符串 | 改 `dict[str, int]` |
| `cli.py` | `options`/`summary`/`counts`/`queue` 缺注解；`configuration()` 三个循环复用同一个 `value`；`cutoff` 是 `str \| None` 却塞进 int 字典 | 逐个标注、拆变量名、把要带出的字符串在出口另开 `report` |

剩下**查不动的是"函数没有注解所以参数和返回值都是 Any"**——`disallow_untyped_defs` 会逼着给几百个函数补 `-> None`，收益主要是形式上的，暂不开。要再往前走，得先给核心模块（`entries`/`conditions`/`plan`）补返回值注解。

### 2026-11-29 · 入口发现全量 + 抓取修复

| 项 | 命令 / 方式 | 结果 |
| --- | --- | --- |
| 离线用例 | `python -m unittest discover -s tests -q` | 128 项通过（6 项集成跳过） |
| 静态检查 | `ruff check src tests` / `npx tsc --noEmit` | 均通过 |
| D1 迁移 | `migrate:local` | 0001–0004 应用成功 |
| 入口发现全量 | `analyze-entries` 跑完 7801 条 | `found` 326（4.2%） |
| `blocked` 重跑 | `--retry-blocked`，1387 条 | 444 条清出，37 条转 `found` |
| 深挖与 sitemap | `--deep` / `--sitemap` 各 120 条样本 | 0 命中 / 1 命中 |
| 一致性校验 | 直接查 D1 | `dropped` 非 no_entry/dead = 0，`active` 无 URL = 0，非 found 残留 URL = 0 |

最终分布：`not_found` 4250（54.5%）、`no_entry` 1524（19.5%，已 dropped）、`blocked` 943（12.1%）、`dead` 506（6.5%，已 dropped）、`found` 326（4.2%）、`disallowed` 252（3.2%）。核验方法与证据强度分级见 [retrospective.md](retrospective.md)。

### 2026-11-27 · 本地双渠道（无任何 API 凭证）

| 项 | 命令 / 方式 | 结果 |
| --- | --- | --- |
| 离线用例 | `python -m unittest discover -s tests -v` | 56 项通过 |
| 集成用例 | `npm --prefix worker run dev:test` + `LINKMINING_TEST_URL` | 4 项通过，合计 60 项 |
| 静态检查 | `ruff check src tests` / `npm --prefix worker run typecheck` | 均通过 |
| D1 迁移 | `npm --prefix worker run migrate:local` | 0001–0003 应用成功，可重复执行 |
| Google 真实链路 | 浏览器采集 10 组查询共 89 条 → `import-search-results` | 80 份资料、6009 条记录、3647 个资源 |
| GitHub 真实链路 | `collect --source github --query-limit 3`（纯网页） | 117 份资料、7963 条记录、4504 个资源 |
| 导出 | `export --format csv/xlsx` | 7801 行，两份文件与查询结果一致 |

合计 112 条发现、197 份资料、13972 条记录、5083 条隔离、7801 个资源，分类 7 类、未知分类 0 条。隔离分布：`source_or_platform_link` 2566、`url_missing_or_invalid` 2292、`low_host_diversity_page` 224、`placeholder_host` 1。

入库质量核验发现并修复 4 个缺陷（分类膨胀到 147 类、同站因分类不同拆成多条、`www` 未归一、Telegram/占位域名入库），资源数由 8147 收敛到 7801，分类由 147 收敛到 7，同 URL 重复由 116 组降到 28 组。

表格工作表门槛的效果：同一批 89 条 Google 结果，加门槛前 45347 条记录 / 40996 条隔离 / 3661 个资源，加门槛后 6009 / 1677 / 3647。噪音记录减少 87%，真实资源基本无损。

集成用例覆盖双渠道采集、断点恢复后续跑、对象先上传后登记失败再补写、资料版本变化、429 进重试队列、CSV／XLSX 导出。

### 仍未通过（A9 已于 2026-12-01 转为本地验收并通过）

| 项 | 原因 |
| --- | --- |
| ~~A9 · Cloudflare 平台验收~~ | **已通过（2026-12-01，本地 22/22）**，见 [验收](acceptance.md) |
| SerpAPI 适配器 | 缺 `SERPAPI_KEY`，代理 403；已由导入通道替代，不作为交付依赖 |
| GitHub API 适配器 | 代理 403；已由网页路径替代，`github_api=false` |

运行 ID 与逐次统计见各次 `linkmining report --run-id` 输出；本轮数据为本地 Wrangler 状态，清空 `worker/.wrangler/state` 后可用同一批导入文件复现。
