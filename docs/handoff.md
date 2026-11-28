# LinkMining 交接文档

| 项目 | 内容 |
| --- | --- |
| 更新日期 | 2026-11-27 |
| 基线提交 | `8aea9b5`（Implement LinkMining initial collection pipeline） |
| 当前阶段 | Phase 1 代码完成，本地双渠道真实链路已验证；远端 Cloudflare 部署待验收 |
| 配套文档 | [需求](requirements.md) · [设计](system-design.md) · [实施计划](implementation-plan.md) |

## 1. 一页速览

**已经能做的事**：配置好查询 → 采集/导入 → 下载原始文件 → 解析五种格式 → 字段映射与分类 → URL 归一化去重 → 写入 D1 初始库 → 查询、CSV/XLSX 导出、运行报告。断点续跑、重复运行幂等、资料版本变化、限流重试都已验证。

**还不能做的事**：判断网站是否还活着、判断链接是不是 Dofollow、识别真实提交入口、打分排序、管理界面。这些是 Phase 2–6。

**不依赖任何第三方 API 凭证**：GitHub 走公开网页（搜索页取仓库、仓库页取文件、`raw.githubusercontent.com/.../HEAD/...` 取内容），Google 走浏览器采集后导入。SerpAPI 适配器保留但**未做真实响应验证**，且不是交付依赖。

**当前最大风险**：远端 Cloudflare 部署（A9）完全没做；另外真实数据下的抽取精度依赖 `min_page_hosts` 阈值，需要更多样本校准，不能只看一轮数字。

## 2. 代码地图

| 位置 | 职责 | 备注 |
| --- | --- | --- |
| `src/linkmining/cli.py` | 命令入口、任务调度、批次提交、页面相关性判定、导出 | 核心文件；`work()` 是任务循环 |
| `src/linkmining/collectors.py` | GitHub 网页搜索与文件枚举、SerpAPI 与 GitHub API（可选） | `github_api` 控制走 API 还是网页 |
| `src/linkmining/downloads.py` | 受限下载、SSRF 防护、节流、robots.txt | 见第 5 节安全设计 |
| `src/linkmining/parsers.py` | 五种格式解析、URL 归一化、字段映射、分类推断 | |
| `worker/src/index.ts` | 鉴权、R2 读写、D1 批次写入、查询接口 | 单文件约 260 行 |
| `worker/migrations/` | D1 迁移 | `check_batch_progress` 触发器是幂等关键 |
| `config/queries.toml` | 查询、分页、页面相关性阈值、请求间隔、`github_api` | 30 组 Google + 20 组 GitHub |

## 3. 已完成并验证

### 自动化测试

```bash
python -m unittest discover -s tests -v                 # 14 项离线
LINKMINING_TEST_URL=http://127.0.0.1:8787 \
  LINKMINING_TOKEN=<token> python -m unittest discover -s tests -v   # 共 17 项
```

17 项全通过。集成用例覆盖：双渠道采集、断点恢复后续跑、对象先上传后登记失败再补写、资料版本变化、429 进重试队列、CSV/XLSX 导出。CI 在 `.github/workflows/ci.yml`，分 lint + 离线测试、Worker 类型检查与构建、集成测试三个 job。

### 双渠道真实回归（无任何 API 凭证）

同一轮本地运行，Google 走浏览器采集 + 导入，GitHub 走纯网页采集：

| 渠道 | 发现 | 资料 | 记录 | 隔离 | 资源 |
| --- | --- | --- | --- | --- | --- |
| Google（10 组查询导入） | 89 | 80 | 6009 | 1677 | 3647 |
| GitHub（3 组查询网页采集） | 23 | 117 | 7963 | 3275 | 4504 |
| **合计** | **112** | **197** | **13972** | **4952** | **8144** |

分类分布：backlink list 4570、guest post 1718、profile 489、forum 469、comment 216、resource page 173、marketing 39、construction 36，**unknown 为 0**。隔离分布：`source_or_platform_link` 2520、`url_missing_or_invalid` 2189、`low_host_diversity_page` 243，占记录 35%。

### 阈值校准（同一批 89 条 Google 结果，加工作表门槛前后）

| 指标 | 加门槛前 | 加门槛后 |
| --- | --- | --- |
| 记录 | 45347 | 6009 |
| 隔离 | 40996 | 1677 |
| 资源 | 3661 | 3647 |

87% 的记录是表格噪音（政府招标表、商品编码表），真实资源几乎没损失。`min_page_hosts=8` / `min_page_host_ratio=0.25` 在 10 组查询上没有出现明显误杀，暂不调整；样本继续扩大后再看。

抽样核对：Google 侧 `10times.com`、`24-7pressrelease.com`、`about.me` 均为真实客座投稿/资料页站点；GitHub 侧 `screamingfrog.co.uk`、`respona.com`、`searchatlas.com` 来自 awesome-seo 类清单。残留噪音域名 2 个（`goodreads.com`、`yellowpages.com`），来自真实名单页的原始声明，属于"来源确实这么写"，不是解析错误——是否值得投稿是 Phase 6 的评分问题，不是 Phase 1 的建库问题。

## 4. 未完成与阻塞

| 项 | 状态 | 说明 |
| --- | --- | --- |
| A9 / P1-13 远端 Cloudflare 验收 | 未做 | 需配置独立测试 Worker、D1、R2 与 Secret |
| SerpAPI 自动采集（R1-01） | 可选，未验证 | 无 key；当前环境代理对 `serpapi.com` 返回 403。已由"浏览器采集 + 导入"替代，不是阻塞 |
| GitHub API 路径（R1-03） | 可选，未验证 | 代理对 `api.github.com` 返回 403。默认已改为网页路径，`github_api=false` |
| 管理界面 | 未开始 | Phase 6 范围 |

## 5. 关键设计（改代码前必读）

1. **幂等批次**：每次写入带 `batch_id`（内容哈希）与 `cursor`/`attempts` 期望值，`applied_batches` 记录指纹，`check_batch_progress` 触发器拒绝检查点已变的写入。**改 `batch()` 的参数或顺序会让旧批次冲突，必须同步升 fingerprint 语义。**
2. **先传 R2 再登记 D1**：对象键就是 SHA-256，上传成功但 D1 登记失败时，恢复任务复用同一键补写。**不要改成先登记后上传。**
3. **SSRF 防护**：DNS 解析后 pin 住 IP 直连（`PublicConnection`），校验所有解析结果为全局地址，每次重定向重新校验；代理路径必须显式白名单（`LINKMINING_PROXY_DOWNLOAD_HOSTS`）。**不要为了省事换回普通 `httpx.get`。**
4. **页面相关性**：HTML 与 Markdown 只有在「外部域名数 ≥ `min_page_hosts`」且「域名数 / 链接数 ≥ `min_page_host_ratio`」时才当作名单页；否则记录保留但标记 `low_host_diversity_page` 隔离。文章页、社交帖子、短 README 的外部域名很少，靠这一条挡在库外。CSV/JSON/XLSX 豁免（结构化数据文件通常是刻意整理的名单）。
5. **分类来源**：`infer_category(查询, URL)`，查询优先、URL 兜底。分类是"发现时的候选分类"，不是实测结论。
6. **相对 URL 与自链**：`website_url` 会相对资料地址解析；解析后若落在资料自身域名上，判为 `self_link`，不作为资源，但仍让兜底扫描继续找其它列里的真实 URL（否则会把整行误隔离）。
7. **网页抓取注意**：请求 GitHub 页面必须带 `Accept: text/html`。带 `Accept: application/json` 时 GitHub 返回的页面里没有文件链接，会静默抓不到任何文件。
8. **表格工作表门槛**：XLSX 逐表处理，表头有 URL 列才全量读；表头不规范时先抽样 20 行，行里出现过 URL 也继续读；两者都没有就跳过整表，只留一条 `{sheet, headers}` 记录作为证据。没有这一层，`filetype:xlsx` 查到的政府招标表、商品编码表会一次灌进上万条无 URL 记录。

## 6. 已知技术债

- **设计文档与实现仍有轻微漂移**：`system-design.md` 已加"实现对照"说明，但 `runs` 的统计列、`domains` 的首次/最近出现时间仍未落地。
- **声明粒度偏粗**：`resource_sources.claims` 是一整块 JSON，冲突声明的时间只能通过 `assets.observed_at` 间接推导，不能直接按声明查询。
- **阈值仍有硬编码**：单文件 8MB、单记录 40KB、单文件 25000 条、重试 3 次、重定向 6 跳仍在代码里；分页、页面相关性、请求间隔已进配置。
- **GitHub 网页路径只扫仓库根目录**：`repository_web` 只看仓库首页列出的文件，不递归子目录。深层 `data/xxx.csv` 依赖 README 里的链接被 markdown 链接规则带到。
- **静态检查覆盖有限**：已加 ruff（E/F/W/I/UP）与 `tsc --noEmit`，CI 会跑 lint、类型检查、构建校验和集成测试；但没有 mypy，也没有 eslint（暂无前端代码）。
- **测试集中在一个文件**：`tests/test_phase1.py`，HTML 分页、编码识别、Worker 参数校验的错误分支覆盖不足。

## 7. 下一步优先级

1. **配独立 Cloudflare 测试环境跑 A9**（迁移、鉴权、R2 上传、幂等写入、导出）——目前唯一未验收的里程碑。
2. **继续扩大真实样本**：换 20 组以上查询跑两轮，重点看 `backlink list` 这类大类的精度，必要时分渠道调阈值。
3. **声明粒度改造**：把 `claims` 拆成独立声明行（来源、时间、原值），支撑冲突查询。
4. **GitHub 子目录扫描**（如果真实样本显示深层数据文件占比高）。
5. **加 mypy**，把类型检查补到 Python 侧。

## 8. 踩过的坑

- `python -m linkmining.cli` 曾经静默空转（缺 `if __name__ == "__main__"`），已修复；建议统一用 `linkmining` 入口命令。
- 抓 GitHub 页面必须 `Accept: text/html`，否则返回的页面没有文件链接，表现为"任务全 done 但 0 份资料"。
- `repository_web` 要排除 `package.json` / `package-lock.json`，否则会把 `registry.npmjs.org` 当成资源入库。
- `filetype:xlsx` 这类查询会命中政府招标目录、商品编码表等超大无关表格（见过单表 11711 行、全部无 URL）。解析器的工作表门槛就是为这个加的，别去掉。
- 本地 D1 状态在 `worker/.wrangler/state`，做对比实验前删掉它再 `migrate:local`，否则旧数据会污染统计。
- `npm --prefix worker run dev` 的输出被管道缓冲，别等日志，直接探 `http://127.0.0.1:8787/v1/health`（无 token 返 401 即为就绪）。
