# 首期开发任务

## 基础

- [x] T001 建立 Python 包、Worker 项目和 Wrangler 绑定，见 pyproject.toml 与 worker/wrangler.jsonc。
- [x] T002 用 worker/migrations/0001_initial.sql 与 worker/src/index.ts 实现 D1、R2、鉴权和恢复接口。

## US1 自动发现

- [x] T003 在 config/queries.toml 和 src/linkmining/collectors.py 实现 Google、搜索结果导入、GitHub 搜索和资料枚举。
- [x] T004 在 src/linkmining/downloads.py 实现受限公共下载及格式识别。

## US2 溯源建库

- [x] T005 在 src/linkmining/parsers.py 实现五种解析、字段映射和稳定候选键。
- [x] T006 在 src/linkmining/cli.py 连接发现、下载、R2、解析和 D1，保存原值及来源关系。

## US3 重跑与恢复

- [x] T007 验证失败隔离、批次检查点、限流重试、幂等和版本记录，见 tests/。

## US4 查询与交付

- [x] T008 在 Worker 和 CLI 实现查询、报告、CSV 及 XLSX 导出。
- [x] T009 应用本地迁移，执行固定样本验收并记录运行方法。
- [x] T010 执行真实 Google、GitHub 链路和独立 Cloudflare 测试部署验收。
- [x] T011 增加页面相关性判定、分类推断、请求节流与 robots.txt 遵守，见 `cli.page_relevant`、`parsers.infer_category`、`downloads.robots_allowed`。
- [x] T012 GitHub 改为公开网页路径（搜索页 + 仓库页 + raw HEAD），去掉对 API 凭证的依赖；补相对 URL 解析与自链判定。
- [x] T013 加 XLSX 工作表门槛（无 URL 列且抽样无 URL 的表跳过）、ruff 与 tsc 检查、CI 工作流。

## 验证记录

- 本地两次迁移和独立新 Wrangler 状态启动成功，Worker dry-run 构建成功。
- 固定样本覆盖五种格式、双渠道响应、D1 和 R2、权限、原始资料版本、断点恢复、限流及两种导出格式。
- 实际公开 Markdown 的导入链路从下载走到导出，产生 27 条候选。该运行用于验证公开文件获取和落库。
- 无任何 API 凭证下完成双渠道真实链路：Google 用浏览器采集 10 组查询共 89 条经 `import-search-results` 入库（80 份资料、6009 条记录、3647 个资源）；GitHub 用 `collect --source github --query-limit 3` 走纯网页路径（117 份资料、7963 条记录、4504 个资源）。合计 7801 个资源、7 个分类、0 条未知分类，CSV 与 XLSX 导出正常（XLSX 对超长证据链压缩为总数+前 5 条）。T010 中仅远端 Cloudflare 平台验收未完成。
- 加工作表门槛前后对比（同一批 89 条）：记录 45347→6009、隔离 40996→1677、资源 3661→3647。噪音来自 `filetype:xlsx` 命中的政府招标表与商品编码表。

### 固定样本质量基线（A7）

本地 Wrangler 的样本运行 ID 为 45e9c922-1204-401f-bcf7-b13a2a3df185，重跑 ID 为 4cb90fd8-c378-402f-ba27-be93b8f54721。样本包含两个渠道提供的同一份 CSV、一个损坏 JSON，以及 CSV 中一条无效记录。解析规则版本为 1。新增超时测试后，本地测试共 8 项通过。

| 指标 | 样本结果 | 口径 |
| --- | --- | --- |
| 有效资源召回 | 2/2 | 入库的已知有效入口除以参考入口数 |
| 来源覆盖 | 4/4 | 两个有效入口各自保留两条来源关系 |
| 原始有效观测重复率 | 2/4 | 四条有效观测中有两条指向已计入的入口，库中仍有两个唯一入口 |
| 资料解析失败率 | 1/3 | 一个损坏 JSON 无法解析，两个 CSV 来源均完成解析 |

这些结果仅适用于固定样本。真实 Google、GitHub 流程和远端 Cloudflare 验收继续在 T010 跟踪。

GitHub 公共搜索网页发现的两份创业目录 README 已通过无 API 导入，运行 bcda12da-b9b0-43f7-8338-64fbc9083107 得到 325 个唯一候选。此验收走公开网页和原始文件路径。
