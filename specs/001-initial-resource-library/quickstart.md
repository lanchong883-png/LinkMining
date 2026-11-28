# 首期开发与验收

## 本地启动

需要 Python 3.12+ 和 Node.js 20 或更高版本。在项目根目录安装：

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
npm --prefix worker ci
cp -n worker/.dev.vars.example worker/.dev.vars
```

编辑 worker/.dev.vars，设置本地 LINKMINING_TOKEN。将同一值通过本地环境配置注入 CLI。

```bash
npm --prefix worker run migrate:local
npm --prefix worker run dev
```

在另一个终端激活 .venv 后运行：

```bash
linkmining init
LINKMINING_TEST_URL=http://127.0.0.1:8787 python -m unittest discover -s tests -v
```

只有设置 LINKMINING_TEST_URL 才会运行 Wrangler 集成测试。固定样本模拟 Google 和 GitHub 响应，实际使用本地 Worker、D1 和 R2。

## 采集、续跑和导出

通过环境注入 SERPAPI_KEY 以启用 Google 搜索。GitHub 默认走公开网页，不需要 token 或 API 配额：搜索页取仓库、仓库页取文件列表、`raw.githubusercontent.com/.../HEAD/...` 取内容；只有在确认 GitHub API 可用时才把配置项 `github_api` 设为 true。配置文件 config/queries.toml 包含两路查询、语言及分页参数；也可用 `--config` 指定单独批次的 TOML，配置 json_record_path 和 field_paths 以映射嵌套 JSON。使用可信托管代理的运行环境可配置 LINKMINING_PROXY_DOWNLOAD_HOSTS，以逗号分隔允许通过 HTTPS_PROXY 下载的公开主机；代理下载的每次跳转都受同一列表约束。

页面相关性由 `min_page_hosts`（外部域名数下限）与 `min_page_host_ratio`（域名数／链接数比值）控制：HTML 页面不达标时，记录保留但标记 `low_host_diversity_page` 隔离，不生成资源。`request_delay` 为同一主机两次请求的最小间隔（秒），下载前会先检查该主机 robots.txt，被禁止时记录 `robots_disallowed`。

```bash
linkmining collect --source google --query-limit 1
linkmining collect --source github --query-limit 1
linkmining import-search-results --file results.csv
linkmining status --run-id RUN_ID
linkmining resume --run-id RUN_ID
linkmining report --run-id RUN_ID
linkmining query --source github --category directory
linkmining export --format csv --output resources.csv
linkmining export --format xlsx --output resources.xlsx
```

无 API 的情况下，可从 Google 或 GitHub 的公开搜索页面收集结果并导入。GitHub 使用 `linkmining import-search-results --source github --file results.csv`，另提供 source_url（仓库页面），url 列填写原始资料下载地址。

CSV 搜索导入列为 url 或 link，可附 query、position、title、snippet。JSON 支持相同字段的对象数组及 organic_results 响应。可通过系统调度触发 collect，运行报告若仍有到期待重试任务，按对应 ID 调用 resume。采集退出码为 0 时表示队列已处理完毕，2 表示有失败或待完成任务。报告中的 discoveries、assets、records、isolated、resources 和 resource_observations 分别反映发现、资料、解析、隔离、资源和资源来源观测数。

## 云端验收

在独立 Cloudflare 测试环境配置 Worker 的 D1 数据库 ID、R2 桶和 Worker Secret（LINKMINING_TOKEN 用于采集写入，可选 LINKMINING_READ_TOKEN 用于只读访问），应用远端迁移。将 LINKMINING_WORKER_URL 指向测试 Worker。验证两路搜索 API 与各来源下载主机可达，配置供应商凭证后分别实际完成搜索、下载、入库和导出。

按 [A1–A9](../../docs/implementation-plan.md#2-phase-1-验收矩阵) 记录运行 ID、输出和阻塞。Wrangler 构建检查可用 `npm --prefix worker run check`。
