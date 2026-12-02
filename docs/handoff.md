# LinkMining 交接文档

| 项目 | 内容 |
| --- | --- |
| 更新日期 | 2026-11-30 |
| 基线提交 | `cf4b4e2`（Measure verdict accuracy on 118 labelled sites） |
| 当前阶段 | Phase 1 本地闭环完成（A1–A9 通过；A9 自 2026-12-01 起只做本地验收）；Phase 3 完成（多入口 + 证据链 + 按类型 P/R）；Phase 2 存活检测全量跑完（15168 条）并接入连续失败升级、结论按"服务器有没有应答"划界、118 条评估集（0.907，第三次测量撞上环境事故不可比）；Phase 4 条件识别已落地（992 条入口）并接入到期复检（`--due-days`）；Phase 5 链接验证已落地（存在性 / rel / 落点）并支持按提交记录复检；Phase 6 可执行清单 + 提交执行记录已落地（分层清单 + 五态流转）。查询覆盖 38 组，资源 15168（可见 12813），入口分析全量跑完无 pending |
| 配套文档 | [需求](requirements.md) · [设计](system-design.md) · [实施计划](implementation-plan.md) · [复盘](retrospective.md) · [站点健康](site-health.md) · [入口条件](entry-conditions.md) · [链接验证](link-verification.md) · [可执行清单](submission-plan.md) · [提交记录](submission-tracking.md) · [质量评估](evaluation.md) · [验收](acceptance.md) |

## 1. 一页速览

**已经能做的事**：配置好查询 → 采集/导入 → 下载原始文件 → 解析五种格式 → 字段映射与分类 → URL 归一化去重 → 写入 D1 初始库 → 查询、CSV/XLSX 导出、运行报告 → 按站点性质发现提交入口并给出七态结论 → 一个站存多个入口并保留判定证据 → 判断站点是否还活着（五类结论 + 复检间隔 + 连续失败升级）→ 判断入口要不要钱、要不要注册、要不要互链（并按到期时间重判）→ 导出可执行清单（层名只写事实，见 [可执行清单](submission-plan.md) 第 1 节）→ 记录提交结果、让清单自动排除已提交的、按记录复检已发布链接 → 用 118 条分层样本算出判定准确率（最近一次有效测量 0.873，第一次 0.907，上限约 0.87–0.91）→ 把目录详情页归并成站点（15168 条资源 → 12813 个站，可撤销）。断点续跑、重复运行幂等、资料版本变化、限流重试都已验证；重跑时报告给出的是**本次新增**（资源 / 来源关联），不是"又采到多少条"。

**还不能做的事**：观测索引信号（Google 在当前出口全线拦截，需付费通道）、价值分与置信度、管理界面、外部数据源导入。远端 Cloudflare 部署**已决定不做**（见 [验收](acceptance.md)），`wrangler.jsonc` 的 `database_id` 保持全零占位，本地跑不受影响。

**已用数据否掉、明确不做的**：垃圾页的结构特征识别（118 个入口页内联隐藏内容 0 命中，见 [evaluation.md](evaluation.md) 第 6 节）、多语言条件词（非英文站只占 unknown 的 2%，加词后实测 0 精度）、入口页"价格 + fee"顺序规则（3 条命中 2 条是假）。这三条都留了证据，不要重做。

**不依赖任何第三方 API 凭证**：GitHub 走公开网页（搜索页取仓库、仓库页取文件、`raw.githubusercontent.com/.../HEAD/...` 取内容），Google 走浏览器采集后导入。SerpAPI 适配器保留但**未做真实响应验证**，且不是交付依赖。

**当前最大风险**：入口分析已全量跑完，**15168 条资源全部有结论，pending 清零**，但**命中率在长尾衰减**。最后这 5711 条先抽 300 条验算，found 8 条（2.7%）；全量实跑 found 140 条（2.45%），低于前 8104 条的 4.0%。也就是说继续扩查询的边际收益已经很薄——**下一步应该往 Phase 2 走，而不是继续堆资源**。

**当前最大的空档不在工具，在动作**：清单里有 716 个可执行入口（免费可直接填 96 / 已确认表单未标价 314 / 要先注册 205 / 表单性质不明 7 / 要花钱 90 / 不可达 4，按站点收敛后），`submissions` 表 **0 条记录**，`link_checks` 也 **0 条**——一个站都还没投。管线是通的，验证过的部分也够用；剩下的是有人真的去填表。

**2026-12-01 导入了一批外部清单**：Google Sheets 1612 行 → 去重 1566 个域名 → 与库内重叠 312、表单工具 5、占位 1 → 新增 1253、复活 20。全量核实后 alive 1031 / blocked 115 / transient 82 / dead 36 / parked 9；对 1029 个活站跑入口分析，**358 个找到提交入口**（34.8%，远高于长尾的 2.45%——这批是人筛过的外链站），产出 767 条新入口，条件判定后 free 190 / paid 47 / unknown 510。清单从 628 条涨到 1395 条。踩到的坑：入口分析写回时把 `submission_url` 无条件置空，洗掉 818 条人工填的地址（已改 `COALESCE` 并从源表恢复 276 条）。**候选地址验证**：另有 335 个资源有清单地址但没入口行，用 `analyze-entries --from-submission` 逐个验证——只有 **90 条（27%）确认是入口页**，60 条页面根本不是投稿页、16 条指到登录页、23 条地址已失效、109 条抓不到、36 条 robots 拒绝。这 90 条按 `method=candidate` 入库，清单因此涨到 1485 条。

七态分布（合计 15168）：`not_found` 8750 / `no_entry` 2704 / `blocked` 1629 / `dead` 832 / `found` 875 / `disallowed` 378，`pending` 0。入口表 **992 行**覆盖 942 个资源、889 个不同域名，938 个不同 URL（50 个站有多个入口，如 `aiagentslisting.com` 同时有 `/write-for-us` 和 `/submit`），平均 1.05 条。**2026-12-01 起同一 URL 只记一条**：以前 `/submit` 会同时算 product 和 directory，1448 行里 431 行是这种重复。同一天还删掉了「分类广告站注册页算条目」那个分支——它只是把 profile 的误命中搬到 directory。两件事之后 `directory` 从 583 降到 166（见 [入口能力评估](entry-evaluation.md) 4.2、4.5 节）。

**Google 侧只到 17/30——搜索引擎自动采集在当前出口 IP 下被全线拦截**（Google `/sorry`、DDG 与 Mojeek 挑战页、Bing 降级、Brave 429 转人机验证），补剩下 13 组需要 SerpAPI key 或住宅 IP，不是代码问题。A9 已改成只做本地验收并通过（22/22，见 [验收](acceptance.md)），远端部署不再作为待办。`not_found` 8153 条已用三种手段验证过，这批站大多真没有投稿入口，不要再挖。核验方法与证据强度分级见 [retrospective.md](retrospective.md)，入口分析细节见 [entry-discovery.md](entry-discovery.md)。

## 2. 代码地图

| 位置 | 职责 | 备注 |
| --- | --- | --- |
| `src/linkmining/cli.py` | 命令入口、任务调度、批次提交、页面相关性判定、导出 | 核心文件；`work()` 是任务循环 |
| `src/linkmining/collectors.py` | GitHub 网页搜索与文件枚举、SerpAPI 与 GitHub API（可选） | `github_api` 控制走 API 还是网页 |
| `src/linkmining/downloads.py` | 受限下载、SSRF 防护、节流、robots.txt | 见第 5 节安全设计 |
| `src/linkmining/parsers.py` | 五种格式解析、URL 归一化、字段映射、分类推断 | |
| `src/linkmining/entries.py` | 站点性质判定、按能力发现提交入口、入口页验证、放弃判定 | `_collect` 收集全部候选，`discover` 取主入口，`discover_entries` 返回全部；见 [入口发现分析](entry-discovery.md) |
| `src/linkmining/health.py` | 站点存活与性质检测：DNS/HTTP/内容三层，五类结论，复检间隔 | `check-sites` 命令；见 [站点健康](site-health.md) |
| `src/linkmining/conditions.py` | 入口提交条件：费用、注册、互链、表单字段 | `check-conditions` 命令；见 [入口条件](entry-conditions.md) |
| `src/linkmining/verify.py` | 已发布链接验证：存在性、rel 标记、落点与跳转链 | `verify-link` 命令；见 [链接验证](link-verification.md) |
| `src/linkmining/plan.py` | 可执行清单：分层判定与排序、去掉没有下一步动作的层、按站点收敛 | `plan` 命令；见 [可执行清单](submission-plan.md) |
| `src/linkmining/merge.py` | 目录详情页归并：选代表行、算 `merged_into`、撤销 | `merge-sites` 命令；迁移 0013 |
| `src/linkmining/evaluation.py` | 分层抽样与分类指标（混淆矩阵、每类 P/R） | `sample-sites` / `evaluate-sites`；见 [质量评估](evaluation.md) |
| `eval/` | 可复算的判定质量评估集（样本 + 人工标注 + 取证） | 进仓库而不是 `tmp/`——第一次的 20 条就是这么丢的 |
| `eval/entries_sample.py` · `entries_label.py` · `entries_report.py` | 入口能力的 P/R 评估：分层抽两份样本、抓证据、算指标 | 见 [入口能力评估](entry-evaluation.md) |
| `delivery/` | 运行交付：库快照（gz + SHA-256）、恢复脚本、导出样例、原始资料清单、空库重跑记录 | P1-13 交付物；见 [delivery/README.md](../delivery/README.md) |
| `scripts/acceptance_local.py` | A9 本地验收：迁移、鉴权、R2、幂等、恢复、导出 | 需要本地 `wrangler dev`；见 [验收](acceptance.md) |
| `worker/migrations/0009_submissions.sql` | 提交执行记录（`submissions` 表，入口唯一） | `submit-record` / `submissions` 命令；见 [提交记录](submission-tracking.md) |
| `worker/src/index.ts` | 鉴权、R2 读写、D1 批次写入、查询接口 | 单文件约 300 行；`analyzeResources` 同时写 `resources` 与 `resource_entries` |
| `worker/migrations/` | D1 迁移（0001–0013） | `check_batch_progress` 触发器是幂等关键；`0005_multi_entry.sql` 建入口表；`0011_site_reason.sql` 把最近一次检测原因投影到资源上（复检间隔按原因分级）；`0012_entry_page_hash.sql` 加入口页内容指纹；`0013_resource_merge.sql` 加 `merged_into` 做目录详情页归并 |
| `config/queries.toml` | 查询、分页、页面相关性阈值、请求间隔、`github_api` | 30 组 Google + 20 组 GitHub |

## 3. 已完成并验证

### 自动化测试

```bash
python -m unittest discover -s tests -v                 # 128 项离线
LINKMINING_TEST_URL=http://127.0.0.1:8788 \
  LINKMINING_TOKEN=<token> python -m unittest discover -s tests -v   # 共 134 项
```

134 项全通过（128 离线 + 6 集成），其中 6 项集成用例跑在 8788 端口的隔离实例上（`tmp/test-state`），不碰开发库。集成用例覆盖：双渠道采集、断点恢复后续跑、对象先上传后登记失败再补写、资料版本变化、429 进重试队列、CSV/XLSX 导出、放弃资源必须已确认、存活结论只认五类、链接结论只认四类。`EntryDiscoveryTest` 41 项覆盖本文档记录的全部误判场景（词边界、内容页/浏览页排除、`mode=register`、跨站、深挖与 sitemap 候选），`MultiEntryTest` 5 项覆盖多入口保留、`discover` 签名不变、证据字段、主入口与 `submission_url` 一致、同 URL 多能力，`SiteHealthTest` 9 项覆盖停放页宽严、挑战页优先、占位页、账号停用、复检间隔与状态码解析，`AccountStepTest` 3 项覆盖注册页识别与误判边界，`PlanTierTest` 43 项覆盖分层判定、硬排除优先级、表单性质分流（订阅框不算投稿表单）、养号的域名边界匹配与同层排序，`LinkVerifyTest` 11 项覆盖同页多链、rel 多值、跟踪参数、www 归一与落点分离，`LinkPairCsvTest` 3 项覆盖输入解析，`EntryConditionsTest` 30 项覆盖免费/付费/注册/互链/登录入口/内嵌表单判定、`$1` 噪声、站名与表单选项误判、`suspended` 与 `paid_option`，抓取层的证书降级、Host 不带端口、gzip 解压、重定向自循环另有 4 项在 `ParsingTest`。CI 在 `.github/workflows/ci.yml`，分 lint + 离线测试、Worker 类型检查与构建、集成测试三个 job。

**集成测试必须用隔离实例**，否则测试数据会写进本地开发库（本轮核验时发现库里混入了 `example` 查询产生的假资源，已清理）：

```bash
npm --prefix worker run migrate:test    # 迁移到 tmp/test-state
npm --prefix worker run dev:test        # 用 tmp/test-state 启动，不碰开发库
```

### 双渠道真实回归（无任何 API 凭证）

同一轮本地运行，Google 走浏览器采集 + 导入，GitHub 走纯网页采集：

| 渠道 | 发现 | 资料 | 记录 | 隔离 | 资源 |
| --- | --- | --- | --- | --- | --- |
| Google（10 组查询导入） | 89 | 80 | 6009 | 1677 | 3647 |
| GitHub（3 组查询网页采集） | 23 | 117 | 7963 | 3275 | 4504 |
| **合计** | **112** | **197** | **13972** | **5083** | **7801** |

分类分布（7 类，**unknown 为 0**）：backlink list 4268、guest post 1818、directory 501、profile 423、forum 418、comment 210、resource page 163。隔离分布：`source_or_platform_link` 2566、`url_missing_or_invalid` 2292、`low_host_diversity_page` 224、`placeholder_host` 1，占记录 36.4%。

### 入库质量核验（2026-11-27，全量 7801 条）

核验口径：字段完整性、分类枚举、URL 去重、噪声路径、隔离泄漏。发现并修复 4 个缺陷：

| 缺陷 | 表现 | 根因 | 修复 |
| --- | --- | --- | --- |
| 分类膨胀 | 147 个"分类"，43 条是整句（`b2b lead generation demand generation...`） | `map_record` 把源表 `category`/`type`/`niche` 列原值直接当分类 | 源值只作 `infer_category` 的推断输入，未命中落 `unknown` |
| 同站重复 | `https://dev.to` 出现 5 次（forum/comment/communities/profile/backlink list） | 资源身份 `stable(hostname, category, ...)` 含分类，同一站被不同查询拆成多条 | 身份去掉分类，分类降为属性 |
| www 不归一 | `www.dev.to` 与 `dev.to` 算两个站 | `normalize_url` 保留 `www.` 前缀 | 统一去掉 `www.` |
| 非机会入库 | `t.me/xxxBot` 38 条、`example2.com` 模板行、`examples.md` 文件名 | 社交渠道与文档扩展名未排除；`.md` 是真实 ccTLD | 加社交/Telegram 主机、占位域名、文件扩展名三类拦截 |

修复前后对比：

| 指标 | 修复前 | 修复后 |
| --- | --- | --- |
| 分类数 | 147 | 7 |
| 长句分类 | 43 | 0 |
| 同 URL 多条 | 116 组 / 250 条 | 28 组 |
| 平台/占位域名 | 87 | 12 |
| 测试数据污染 | 4 条 | 0 |
| 资源数 | 8147 | 7801 |

**仍然存在的精度差距**（不是解析错误，是范围未做）：

- **63.3% 的资源只有域名根路径**：入口识别已全量跑完，`found` 467 条有主入口（`resource_entries` 628 行）；其余 8153 条 `not_found` 说明入口不在首页，深挖与 sitemap 实测收益分别只有 0/120 和 1/120，不再投入。
- **28 组同站多资源**：同一站点在不同证据下仍会拆条（如 `neilpatel.com/blog` 两条），差异来自 `source_page_url`/`target_url` 不同，属"同站不同入口"，是否合并取决于 Phase 2 的入口识别结果。
- **38 条可疑路径**是核验脚本的粗正则误报（`/api/search`、`cartviral` 含 `cart`），人工抽查后确认多为合法的 API 文档或社区页，未做进一步过滤。
- **`openaddict.com` 有 104 条来源**，XLSX 单元格放不下，导出时压成"总数 + 前 5 条"，完整证据链只在 CSV。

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
| A9 / P1-13 | **已完成（2026-12-01）** | A9 本地 22/22；P1-13 交付物在 [`delivery/`](../delivery/README.md)：库快照 + 恢复脚本 + 导出样例 + 原始资料清单 + 空库重跑记录。远端部署已取消 |
| ~~重做标注~~（500 条 / ±5pp→±2pp / 第二人盲标 / `dead` 隔月回看） | **已取消（2026-12-01）** | 四个子项全部换成不需要人的做法，见下节 |
| SerpAPI 自动采集（R1-01） | 可选，未验证 | 无 key；当前环境代理对 `serpapi.com` 返回 403。已由"浏览器采集 + 导入"替代，不是阻塞 |
| GitHub API 路径（R1-03） | 可选，未验证 | 代理对 `api.github.com` 返回 403。默认已改为网页路径，`github_api=false` |
| ~~profile 入口按新规则重跑~~ | 已完成 | 2026-12-01 收紧了 profile 的三个误命中口子后重跑：72 个站里 47 个直接写回，25 个用 `--allow-downgrade` 点名重跑（23 降 `not_found`、1 `no_entry`、1 改判 `directory`），另 7 条挂在已归并资源上直接删行。profile 81 → **10** 条 |
| 管理界面 | 未开始 | Phase 6 范围 |

### 为什么"重做标注"整条取消了

原来那四个子项都要人，所以一直卡着。逐个换成算法之后，它不再是一条待办：

| 原子项 | 换成什么 | 落在哪 |
| --- | --- | --- |
| 500 条 | 按判定分层抽样，`parked` 全取 | `eval/sample.py` |
| ±5pp→±2pp | Wilson 区间；**需要多少条由实测准确率反推**，不拍 | `eval/report.py` |
| 第二人盲标 | 跨类冲突率（注册层 / 爬虫层 / 我们之间） | `eval/report.py` |
| `dead` 隔月回看 | 快照 + 重跑，用 RDAP 注册时间区分"误杀"和"域名重新注册" | `eval/dead_watch.py` |

**顺带查出一个数字错误**：原计划写的是"500 条 → ±2pp"，实际 `p=0.9` 时
500 条的 95% 区间是 **±2.64pp**，要 ±2pp 得 865 条。而且准确率越高需要的样本
越少（`p=0.95` 只要 457 条），所以必须**先测再反推**，不能事先拍一个数。

调度写进了 `eval/schedule.json`，一条命令跑完整轮（`eval/monthly.py`），
定时任务每月 1 号跑一次。方法见 [evaluation.md](evaluation.md) 第 8 节。

### 已做但还没验证的（欠账，别当成做完了）

| 项 | 现状 | 怎么补 |
| --- | --- | --- |
| `page_hash` 基线 | 回填过 489 条，但抹时间戳那次改了算法，旧指纹不可比，**已全部清空**（现在 0 条） | 下次 `check-conditions` 会重新记基线，第一次记录不判改版 |
| 归并后判定是否更准 | 只验了结构（15168 → 12813、幂等、导出），**没验判定质量** | 归并只影响重复检测和重复导出，判定逻辑没动；要验就按 `hostname` 分组比同一站的结论 |
| `root_fallback` 真实比例 | 样本估计 0/20，全量还没跑过 | 下次全量 `check-sites` 看汇总里的 `root_fallback` |
| 评估集干净读数 | 0.873 是最后一次有效值；0.797 被 WAF 污染不可用 | **已换路子（2026-12-01）**：不再靠"隔天重跑 / 扩标注"，改用 RDAP + Wayback + urlscan 三条公开通道当"另一个证人"，见 [evaluation.md](evaluation.md) 第 8 节、`eval/oracle.py` |
| DoH 熔断 | 只在压测里触发过（三端点全失败），生产没遇到 | 看 `check-sites` 汇总的 `doh_gave_up` / `dns_unchecked` |

## 5. 关键设计（改代码前必读）

1. **幂等批次**：每次写入带 `batch_id`（内容哈希）与 `cursor`/`attempts` 期望值，`applied_batches` 记录指纹，`check_batch_progress` 触发器拒绝检查点已变的写入。**改 `batch()` 的参数或顺序会让旧批次冲突，必须同步升 fingerprint 语义。**
2. **先传 R2 再登记 D1**：对象键就是 SHA-256，上传成功但 D1 登记失败时，恢复任务复用同一键补写。**不要改成先登记后上传。**
3. **SSRF 防护**：DNS 解析后 pin 住 IP 直连（`PublicConnection`），校验所有解析结果为全局地址，每次重定向重新校验；代理路径必须显式白名单（`LINKMINING_PROXY_DOWNLOAD_HOSTS`）。**不要为了省事换回普通 `httpx.get`。**
4. **页面相关性**：HTML 与 Markdown 只有在「外部域名数 ≥ `min_page_hosts`」且「域名数 / 链接数 ≥ `min_page_host_ratio`」时才当作名单页；否则记录保留但标记 `low_host_diversity_page` 隔离。文章页、社交帖子、短 README 的外部域名很少，靠这一条挡在库外。CSV/JSON/XLSX 豁免（结构化数据文件通常是刻意整理的名单）。
5. **分类来源**：`infer_category(查询, URL)`，查询优先、URL 兜底。**源表的 `category`/`type`/`niche` 列只作推断输入，绝不直接当分类**——那些列里常是整句业务描述，直接采信会产出上百个"分类"。分类是"发现时的候选分类"，不是实测结论。
6. **资源身份不含分类**：`stable(hostname, 提交入口或站点, 来源页, 目标页)`。分类是资源属性，一旦进身份，同一站被两个查询发现就会变成两条资源。`www.` 前缀在 `normalize_url` 里统一去掉，`asset_url` 比较时也要对齐，否则同源自链判断会失效。
7. **非机会拦截**：社交/Telegram 主机（`SOCIAL_HOSTS`）、占位域名（`example2.com`、`*.example`）、文档扩展名 TLD（`.md`、`.csv` 等）、博客归档页（`/category/`、`/tag/`）、分享按钮（`/submit?url=`）、平台根域名（`reddit.com/`）六类不进库。新增规则时要跑 `tmp/audit_quality.py` 看噪声比例，别只看单测。
8. **相对 URL 与自链**：`website_url` 会相对资料地址解析；解析后若落在资料自身域名上，判为 `self_link`，不作为资源，但仍让兜底扫描继续找其它列里的真实 URL（否则会把整行误隔离）。
9. **网页抓取注意**：请求 GitHub 页面必须带 `Accept: text/html`。带 `Accept: application/json` 时 GitHub 返回的页面里没有文件链接，会静默抓不到任何文件。
10. **表格工作表门槛**：XLSX 逐表处理，表头有 URL 列才全量读；表头不规范时先抽样 20 行，行里出现过 URL 也继续读；两者都没有就跳过整表，只留一条 `{sheet, headers}` 记录作为证据。没有这一层，`filetype:xlsx` 查到的政府招标表、商品编码表会一次灌进上万条无 URL 记录。
11. **Worker 调用不走代理**：`cli.py` 用两个 client——外部抓取用默认 client（遵守 `HTTP_PROXY`），Worker 调用用 `trust_env=False` 的 client。本地 `127.0.0.1` 请求一旦被送进代理就会 `worker_transport_failure`。

## 6. 已知技术债

- **查询覆盖扩到 38 组，资源 +78%，边际收益递减**：GitHub 跑满 20 组（网页通道，不需凭证），Google 补到 17 组（原 10 + Brave 抢到 7 组）。资源 7801 → 13915、独立 hostname 6962 → 11560、记录 13982 → 53480。**实测只有 1.78 倍，不是先前推算的 3–4 倍**——新查询大量指向已采过的同一批站。最后一批 5711 条的入口命中率掉到 2.45%（前 8104 条是 4.0%），继续扩查询不划算。
- **扩大输入的噪声已处理（411 条改判）**：新增 `NON_OPPORTUNITY_SUFFIXES` 整域规则（内容平台 reddit/quora/medium/stackoverflow、应用商店 chrome store/addons/apps.microsoft、包注册表 ghcr.io/npmjs/pypi/hub.docker、商品市场 amazon/ebay/rapidapi），按 host 后缀匹配而不是按路径——问题出在整个站，`/r/IMadeThis/` 和根路径一样都不是提交入口。已入库的 411 条改判 `no_entry` + `dropped`（`entry_reason='non_opportunity_host'`），新采集的在映射阶段直接隔离。**注意 `amazon.com` 后缀会连带拦掉 `aws.amazon.com`（18 条 AWS 文档），这是期望行为。**
- **入口分析已全量跑完（当时 13915 条，pending 清零；2026-12-01 导入新批次后为 15168 条、found 892）**：那一轮 found 467（3.4%）、no_entry 2695（已 dropped）、dead 834（已 dropped）、not_found 8153、blocked 1426、disallowed 340。全量分三轮：8104 条 5.7 小时 + 5711 条约 1 小时（16 并发）+ blocked 重跑。**重跑把 444 条清出 `blocked`，其中 37 条直接变成 `found`**——根因是 `Host` 头带端口导致 301 自循环（206 条）、证书校验失败直接放弃（91 条）、gzip 正文被判成不支持的编码（10 条），全是代码问题不是反爬。抽样判读真入口约 76–85%。原因分析与精度核验见 [entry-discovery.md](entry-discovery.md)。
- **多入口的"多"要分清两种**：`resource_entries` 628 行覆盖 464 个资源，但其中只有 **38 个站是不同 URL 的多入口**（`aiagentslisting.com` 的 `/write-for-us` + `/submit`），另外 112 个站是同一 URL 命中两种能力（`/submit` 同时算 product 和 directory）。后者不是重复写入——能力和用途确实不同（投稿 vs 提交产品）——但如果要统计"一个站有几个入口"，必须按 `count(distinct entry_url)` 数，不能按行数。
- **证据链已到入口页状态这一层**：`evidence` 存了 `anchor_text`/`matched_path`/`source_page`/`method`，627/628 行有锚文本；`http_status` 与 `final_url` 已接通并回填 **574/628**。205 条的最终地址字符串和入口地址不同，但**只有 25 条真的换了 host 或路径**（`weebly.com/signup` → `app.squareup.com/signup`、`tutsplus.com/write-for-us` → `/teach`），其余是末尾斜杠与 `www.` 规范化——"字符串不同"不等于"跳到别处了"。页面内容指纹（`page_hash`）**已补上**（迁移 `0012_entry_page_hash.sql`）：确认入口页和条件复检时各算一次 SHA-256（规范化正文 + 表单字段名），指纹与上一次不同才写 `page_changed_at`、并把旧值留在 `previous_page_hash`；没抓到内容就传 NULL 保留旧值，抓取失败不算改版。查改版过的入口用 `linkmining entries --changed`。见 [entry-discovery.md](entry-discovery.md) 5.2.2。
- **目录站详情页被当成独立资源，造成 2355 次重复抓取**：13915 条资源只对应 11560 个独立 hostname，3279 条资源位于多页站点上（`reddit.com` 71、`chrome.google.com` 62、`ghcr.io` 57、`marketingtoolslist.com` 44）。根因是资源身份含 `target_url`，而「在哪能留外链」这个目标下一个目录站只需判定一次。这同时放大了 `not_found` 的占比。修法是给目录详情页加归并层，不要动资源身份（改了要全量重放）。
- **剩余 10% 误判是语义问题**：卖 guest post 的服务页（`linkdr.com/guest-post-service`）和收 guest post 的投稿页路径几乎一样、都有表单。要区分得看正文商业性质（价格、"from $X"、"marketplace"），或者交给模型，属 Phase 2。
- **`blocked` 剩 943 条（12.1%），瓶颈是出口 IP 不是工具**：响应高度一致——`server: cloudflare`、带 `cf-ray`、正文固定 ~5900 字节、标题 `Just a moment...`，即 Cloudflare Managed Challenge。实测 `curl_cffi` 换 TLS 指纹 20 条只救回 4 条，`patchright`（Playwright 隐身补丁）5 条过 2 条且 10–17 秒/站。在拿到住宅代理前，这批不该反复重试。
- **`profile` 只剩 16 条**：改成"锚文本必须点名 profile/member directory"后召回大幅下降。这是有意的取舍——第一版靠路径判定，33 条命中里几乎全是 SaaS 开户。要提升召回得看 footer/子页，而不是放宽首页规则。
- **设计文档与实现仍有轻微漂移**：`system-design.md` 已加"实现对照"说明，但 `runs` 的统计列、`domains` 的首次/最近出现时间仍未落地。
- **声明粒度偏粗，但改它没有收益**：`resource_sources.claims` 是一整块 JSON（`{"dr": "91", "link_type": "DoFollow"}`）。实测全库 23012 条 source 行里只有 **808 条带声明**（3.5%），共 **986 个声明对**，只涉及 4 个字段：`dr` 605、`da` 178、`link_type` 121、`pricing` 82。同一资源同一字段出现**不同值**的只有 **1 例**（`vocal.media` 的 `link_type`：一个来源写 `DoFollow`，另一个写 `Unknown`）。拆成独立声明行的唯一好处是"冲突能按时间排"，而冲突一共就一条，为此加表、加写入路径、回填 808 行不划算。按声明查询也不需要新表——`json_extract(claims,'$.dr')` 全表扫 23k 行 4.7ms，例：
  `select r.hostname from resource_sources rs join resources r on r.id=rs.resource_id where cast(json_extract(rs.claims,'$.dr') as integer) >= 80`。
- **阈值仍有硬编码**：单文件 8MB、单记录 40KB、单文件 25000 条、重试 3 次、重定向 12 跳仍在代码里；分页、页面相关性、请求间隔已进配置。
- **GitHub 网页路径只扫仓库根目录**：`repository_web` 只看仓库首页列出的文件，不递归子目录。深层 `data/xxx.csv` 依赖 README 里的链接被 markdown 链接规则带到。
- **`examples.md` 这类值会被 `.md` TLD 规则拦掉**：代价是真实的摩尔多瓦 `.md` 站点也会被拒。外链场景里可忽略，但如果以后要支持，得改成"仅当值不带 scheme 且形如文件名时才拦"。
- **Python 类型检查只到"能查出错"这一层**：mypy 已接入（2026-12-01，`[tool.mypy]` 开 `check_untyped_defs`，46 个错误清零），CI 现在跑 lint → mypy → 离线测试。但**没有开 `disallow_untyped_defs`**——项目里大多数函数仍然没写返回注解，`def probe(item):` 的参数和返回值都是 Any，函数体内部查得住，函数之间传错类型查不住。要做到真正有保证，得逐个补注解，那是另一件事。前端暂无代码，所以没有 eslint。
- **测试集中在一个文件**：`tests/test_phase1.py`，HTML 分页、编码识别、Worker 参数校验的错误分支覆盖不足。
- **本地数据迁移脚本在 `tmp/`**：`tmp/rebuild_resources.py` 是这次修复用的重放脚本，未进仓库。云端如需重建，应走 `/v1/runs/{id}/batches` 重放而不是直接改 D1。

## 7. 下一步优先级

**先看 [retrospective.md](retrospective.md)**：那里把每条结论的证据强度分了级，标「弱」的别当结论用。

1. ~~跑满配置里的 50 组查询~~ **已做（2026-11-29）**：GitHub 跑满 20 组，Google 只到 17/30
   （搜索引擎全线拦截，见下条）。资源 7801 → 13915（+78%，不是推算的 3–4 倍）。
2. ~~跑新增 5811 条 `pending` 的入口分析~~ **已做（2026-11-30）**：先 `--dry-run --limit 300`
   抽验（found 2.7%），再全量跑，found 140 条，pending 清零。命中率低于前批的 4.0%。
3. ~~多入口独立存储与证据链~~ **已做（2026-11-30）**：迁移 `0005_multi_entry.sql`，
   `discover_entries` 保留全部候选，`--retry-found` 回填 457 个资源、621 条入口（后续涨到 628）、100% 带锚文本证据。
4. ~~Phase 2 网站清洗~~ **部分完成（2026-11-30）**：五类判定 + 复检间隔 + `site_checks` 表已落地，
   全量 13915 条实测（alive 11792）；464 个有入口的站里 463 个 alive，没有死站。
   ~~连续失败计数转 `dead`~~ **已做（2026-11-30）**：`resources.site_failures`（迁移 0010）+ `health.escalate()`，
   连续 3 次 `transient` 降为 `dead`；同一天重复检测不累加（否则 `--force` 连跑三轮就能判死）；
   `blocked` 打断计数但不下结论。~~服务器应答过的 `transient` 不算失败~~ **已彻底改掉（2026-11-30）**：
   结论本身按"服务器有没有应答"划界，`FAILURE_CODES` 一张表同时给出结论和"算不算失败证据"——
   4xx → `blocked`、2xx → `alive`、5xx 与没应答才是 `transient`。分布因此变成
   alive 11839 / blocked 1082 / transient 579 / dead 402 / parked 13（2026-12-01 最终）。
   **同一次改动还修了一个更危险的东西**：`public_address()` 失败原来一律判 `dead`，而 14 并发下
   解析器会切到 fake-IP（返回 `198.18.2.x` 测试段），**507 个活站被判死写进库**。现在解析失败判
   `transient` 交给连续升级，并且一批里过半是本机失败就整批不写回（`ENV_FAILURE_RATIO`）。
   复盘见 [site-health.md](site-health.md) 第 5 节。
   **同一轮还查出两处更隐蔽的**（2026-11-30）：①系统证书库缺 Cloudflare 新根，握手失败在
   我们这一侧，而 `fetch` 把任何 `SSLCertVerificationError` 都当成"站点证书不可信"降级成
   `CERT_NONE` 重试——等于对这类站点静默关掉证书校验。改成 certifi + 系统库取并集，降级后
   `Download.tls_unverified` 留痕、汇总里能数出来。②~~fake-IP 有独立错误码 `dns_intercepted`~~
   **这个判断后来被推翻了，见下条**。
   ~~规则切换后的存量怎么办~~ **已做**：`reconcile-sites` 按现行规则重算库里的结论，不联网；
   修掉 476 条 `dead`+`dns_failure`+失败 0 次（现行规则下不可能出现的组合，而 `dead` 复检
   要等 90 天）。写回只更新投影、**不写 `site_checks`**，避免伪造检测历史。
   ~~可重复的有效性评估集~~ **已做（2026-11-30）**：`sample-sites`（分层抽样，sha256 排序可复算）+
   `evaluate-sites`（混淆矩阵 + 每类 P/R）。**扩到 118 条并算出准确率**：修复前 0.856、修复后 0.907，
   `dead` 25/25 全对。标注结果进仓库 `eval/`（第一次的 20 条放在 `tmp/` 被 gitignore，丢了）。
   这一轮据此修掉三类判错：停放商链接信号（全库 0/3 精度，删掉）、停放标题正则把
   `Homefinder.com® | Homes for Sale`（卖房子）判成停放、Akamai/WAF 的 200 挑战页
   （`khanacademy.org`、`addons.mozilla.org` 等 32 条从 `alive` 改判 `blocked`）。
   见 [evaluation.md](evaluation.md)、[eval/README.md](../eval/README.md)。
   第一次标注 20 条还查出**`dead` 里 352 条（42%）是深路径 404**
   ——`unctad.org` 的老内页没了、站点好好的，原来直接判死。已改成回探根路径再下结论，202/203/204 判 alive。
   ~~垃圾页识别~~ **用结构特征否掉了（2026-11-30）**：118 个入口页内联隐藏内容 **0 命中**（现代站点用 CSS 类
   隐藏，不解析 `<style>` 就看不到），重复整句唯一命中是价格说明（误判）。结构特征判不了"低价值目录站"，
   差别在语义。证据留在 evaluation.md 第 6 节。
5. ~~跑全量 13915 条的站点检测~~ **已做（2026-11-30，2026-12-01 修正）**：13915 条全部有
   `site_verdict`，alive 11839、blocked 1082、transient 579、dead 402、parked 13。
   464 个有入口的站里 463 个 alive。`dead` 每条都有硬证据（NXDOMAIN 285 / 404 112 / 410 5）。
6. ~~Phase 5 链接验证~~ **核心已做（2026-11-30）**：`verify.py` + `verify-link` + 迁移 0008，判存在性、rel（nofollow/sponsored/ugc）、落点与跳转链；同页多链全部保留。抓取层补了 `status` 与 `redirects` 两个字段；Phase 3 遗留的 `http_status` / `final_url` 是**另一轮**才接通的（第一轮只加了字段没接写入，见 [link-verification.md](link-verification.md) 的自我纠错记录）。**还剩**：索引信号（Google 被拦，需付费通道）、JS 渲染页的链接抓不到。
7. ~~Phase 6 可执行清单 + 执行记录~~ **已做（2026-11-30）**：`plan.py` 分层（1485 条入口 → 1205 条进清单：165/488/380/0/13/155/4，其中「要先养号」当前为空；另 280 条因为「没有投稿表单也没有登录入口」不进清单）；迁移 0009 的 `submissions` 表（五态）+ `submit-record` / `submissions` 命令，`plan` 自动排除已提交的入口；`verify-link --from-submissions --due-days N` 按记录复检，到期判断取 `/v1/link-checks/latest`。见 [submission-plan.md](submission-plan.md)、[submission-tracking.md](submission-tracking.md)。**还剩**：价值分与置信度、管理界面。
8. ~~等本机出口恢复后重跑评估集~~ **已做（2026-12-01），而且"网络坏了"这个前提本身是错的**：
   `198.18.0.0/15` 不是解析器故障，是本机 TUN 代理的正常 fake-IP 模式，直连虚拟地址能拿到真
   内容（证书是真的）。真正的问题是 `is_global` 对这一段返回 False，我们把它当成"URL 写了内网
   地址"直接拒了，**从来没去连过**——505 个站不是死了，是没被访问。修好之后重跑评估集，
   准确率 **0.873（103/118）**，`dead` 召回 0.84（之前因为 fake-IP 对任何域名都返回虚拟地址，
   `dns_failure` 永不触发，召回掉到 0.36；补了 DoH 判 NXDOMAIN 之后回升）。
   同一轮还修了：请求头太裸被 WAF 挂起（`canada.ca` 30 秒不响应）、非 ASCII 跳转被记成
   `invalid_url`（`chrome.google.com`）、解压没有上限（压缩炸弹）。见
   [site-health.md](site-health.md) 第 5 节、[evaluation.md](evaluation.md) 7.7。
   **测量上限大概在 0.87–0.91**，剩下的差异主要来自标注时效和定义分歧，继续调规则收益很低。
   之后又做了两件事：**同一站点一次运行只判一次**（库里 57 个 hostname 结论互相矛盾，改成按
   hostname 分组、代表 URL 取根路径、结论扇出，省掉 2355 次重复请求），以及 **DoH 三端点故障
   转移**（`1.1.1.1/dns-query` 被 RST 后 `dead` 从 22 条静默掉到 8 条，日志无异常；现在轮换
   `dns.google` / `cloudflare-dns.com` / `doh.pub`，连续三次全失败就熔断并报 `dns_unchecked`）。
   第五次测量 0.797 **不可用**：一小时内对同一批 118 个站跑了 5 轮，出口 IP 被 WAF 记住，
   `httpx` 独立复核也 403。详见 [evaluation.md](evaluation.md) 7.8——**同一个 IP 上高频重测，
   测出来的是对方的风控，不是判定质量**。**这条后来没走"隔天重跑"，而是换了个问法**：
   不再让人替系统再抓一遍——同一台机器、同一个出口 IP，两个证人会一起错。改用 RDAP 查域名
   是否还注册、Wayback 看别人抓到什么、urlscan 看不同 IP 扫到什么。2026-12-01 实测 118 条：
   硬错判 2 条（1.7%），且都是 11-30 的旧快照——当前代码重测 25 条 `dead` 样本，**0 条误杀**；
   18 条 `blocked` 第一次拿到"站活着、我们读不到"的正面证据。见 [evaluation.md](evaluation.md) 第 8 节。
9. **Phase 4 剩余：条件覆盖度**：现在 78% 的入口落在 `unknown`，抽样分桶后确认**不是语言问题**（非英文站只占 2%，多语言规则实测 0 精度，已放弃）；25% 的页面确实不写费用，16% 是抓取失败。**到期重判已经做了**——`check-conditions --due-days N` 换算成截止日交给 `/entries?conditioned_before=`，见 [entry-conditions.md](entry-conditions.md) 第 6 节（这一条原来写的是"没有 due 查询"，已过时）。全库 `conditioned_at` 都是 2026-11-30，`--due-days 90` 现在到期 0 条，机制要等时间真的过去才有数据。缺的是**默认节奏**：站点检测有 `next_check_at` 按结论分级，入口条件只能手工传天数。
10. **补齐 Google 侧剩余 13 组查询**：需要 SerpAPI key 或住宅 IP。当前出口 IP 下 5 个引擎实测
   4 个直接拦截、Bing 降级，**这不是代码问题，改代码解决不了**。
11. ~~配独立 Cloudflare 测试环境跑 A9~~ **改为本地验收并通过（2026-12-01，22/22）**：`scripts/acceptance_local.py` 覆盖迁移、鉴权、R2 上传、幂等写入、冲突拒绝、对象已上传但 D1 未登记时的恢复、导出，主本地库和全新空库各跑一遍。远端部署不再做——同一份代码、同一套迁移、同一个 R2 绑定，本地已经验到；剩下的调度/网络/配额不是我们的代码能验收的。见 [验收](acceptance.md)。
12. ~~归并目录详情页~~ **已做（2026-12-01）**：迁移 `0013_resource_merge.sql` 加 `resources.merged_into`，
    `merge-sites` 按 hostname 选代表行（有入口的优先），把其余 2355 条指过去。**不删数据**——
    被归并的行照旧在库里，默认查询隐藏它们，`include_merged=true` 看全量，`--undo` 清空即撤销。
    实测 15168 → **12813 条可见**（正好等于域名数），重跑 `changing: 0` 幂等。
    **入口行没跟着搬**：`submissions.entry_id` 引用 `<resource_id>:<capability>`，改挂会让已记录的
    提交指向不存在的入口，所以入口层的去重由 `plan --one-per-site` 负责（797 → 716 个站）。
    两层的分工见 [submission-plan.md](submission-plan.md) 5.1。
13. **`not_found` 8153 条不要再挖**：页脚下探 120 条 0 命中、sitemap 120 条 1 命中、
   常见路径探测 10 个全 404。这批站大多真没有投稿入口（`inc42.com` 的「Contribute」指向 `/contact/`）。
   收益已低于成本，继续做只是给对端站点制造无意义请求。`blocked` 1426 条需要住宅 IP，
   换 TLS 指纹只救回 4/20，也先放着。
14. ~~声明粒度改造（`claims` 拆成独立声明行）~~ **已否掉（2026-12-01，有数据）**：动机是
    "冲突声明的时间只能靠 `assets.observed_at` 间接推导"。查了一遍：986 个声明对里
    **只有 1 例冲突**（`vocal.media` 的 `link_type`），另外"不能直接按声明查询"这条也不成立
    ——`json_extract` 全表扫 4.7ms 就出结果，示例写在上面第 6 节局限里。
    什么时候该重开：某个来源开始批量报 `dr`/`da`/`pricing`（现在 `dr` 一家占 605/986），
    或者需要"同一个站三个月前说 dofollow、现在说 nofollow"这种**声明历史**——
    那是审计需求，不是现在的查询需求。
15. ~~GitHub 子目录扫描~~ **已否掉（2026-12-01，有数据）**：问题问错了——不是"要不要加功能"，
    而是**两条采集路径覆盖面不同**。`repository_api` 走 `git/trees?recursive=1`，
    **本来就递归整棵树**；`repository_web` 只解析仓库首页的 blob 链接（根目录）。
    我们因为没 token 走的是 web 路径。实测三条：① `github.com/tree/` 被 robots.txt 拒绝
    （`robots_disallowed`），网页侧列目录不合规；② 用 API 抽 12 个仓库，子目录 .md 有
    3698 个，但抽 28 个深度 2 的文件打开数外链，**22 个一个外链都没有**（skill 定义、
    changelog、PR 模板），只有 21% 是清单；③ 有清单的集中在少数"清单型仓库"
    （`wotakumoe/wotaku` 的 `docs/games.md` 190 条、`bregman-arie/devops-resources` 的
    `resources/*.md`）。**结论**：不做无差别的子目录扫描；真要提高召回，只对名字/描述含
    awesome/list/links/directory 的仓库走 API 递归树并限量，那是另一件事。
16. ~~加 mypy~~ **已做（2026-12-01）**：`pyproject.toml` 加 `[tool.mypy]`（`files = ["src"]`、
    `check_untyped_defs = true`），dev extras 加 `mypy` + `types-openpyxl`，CI 在 Lint 与 Test
    之间插一步 `mypy`。默认模式只查**带注解的函数**，而这个项目几乎没写返回值注解，只开默认
    等于只查了 import；打开 `check_untyped_defs` 后一次扫出 46 个错误，全部修完。
    修的是真问题不是加 `type: ignore`：`_DOH_STATE` 里 int 和 str 混放（改成 TypedDict）、
    `conditions.py` 里"if 里搜一次、取 group 再搜一次"（改成每个模式只搜一次，11 处）、
    `configuration()` 三个循环复用同一个 `value` 变量（拆名）、`ENTRY_RULES` 裸 dict
    （改成 TypedDict）。剩下真正查不动的只有"函数没有注解所以全是 Any"，那是下一步。
17. ~~JS 渲染页的链接兜底~~ **已否掉（2026-12-01，有数据）**：先量了"壳页"到底有多少
    （壳 = `<a href>` < 10 且正文 < 500 字且 `<script>` ≥ 2）。**`no_entry` 40 条抽样里壳页
    2 条（5%）**，但那批根本不该看链接——`no_entry` 是**按站点性质**判的（`docs` 1503 +
    `corporate` 483，占 2012 条的 98.6%），判定在"找入口"之前就发生了，渲染与否无关。
    **`not_found` 40 条抽样里壳页 5 条（12%）**，这才是可能被漏掉的；把这 5 条的脚本
    bundle 抓下来 grep 入口路径（`ENTRY_RULES` 的 path 正则）：
    `3cols.com` 0 命中、`aiagentsbase.com` 域名已过期（正文就是 Namecheap 的续费提示），
    另外 3 条只命中 `/signup`、`/register`、`/start`、`/new`、`/build`——**全是注册页和
    "新建内容"的路径，没有一条是投稿入口**。而"`/register` 当入口"正是上一轮删掉的误判
    （profile 精度 0% 的根因，见 [entry-evaluation.md](entry-evaluation.md) 4.5）。
    所以兜底不但救不回真入口，还会把已经删掉的误判重新引进来。什么时候该重开：
    真装浏览器渲染一遍 40 条 `not_found`，看**渲染后的 DOM 里**有没有 `article`/`directory`
    类入口——那是另一笔成本（10–17 秒/站，见 `blocked` 那批的实测），不是 grep 能替代的。

18. ~~增量发现~~ **已做（2026-12-01）**：数据层本来就是增量的——资源身份
    `stable(hostname, 入口或站点, 来源页, 目标)` 不含资产版本，写入是 `INSERT OR IGNORE`，
    `entry_status` 默认 `pending`，所以重跑既不重复建资源，也不会把分析过的结论打回队列
    （`A3`/`A5` 早就验过计数稳定）。缺的是**这个数没地方看**：报告里只有"采到几条"，
    重跑一次和第一次跑长得一模一样。现在 `applyBatch` 按每条 `INSERT OR IGNORE` 的
    `meta.changes` 数出真正插进去的行，返回 `{created, linked}`；`work()` 汇总后写进
    报告的 `ingest`。实测（`test_rerun_reports_only_what_is_new`）：首次 `{created:1, linked:1}`
    → 同样内容重跑 `{created:0, linked:0}` → 同一批 URL 换了新资产 `{created:0, linked:1}`
    （资源还是那一个，"这个来源也提到过它"是新的）→ 分析成 `found` 后再采一次仍是
    `{created:0, linked:0}` 且结论保持 `found`。顺手修了一个测试的时区口径错误：
    `test_entries_filter_by_conditioned_before` 用 `date.today()`（本地）比
    `conditioned_at`（UTC），PST 下午 4 点以后必然失败，改用 `health.utc_today()`。

19. ~~自动重评分~~ **已做（2026-12-01）**：提交记录回灌排序，但**只动同层内的顺序，
    不动层**。规则三条，全部是事实：同站有 `approved` 且收录链接还在 → 这个站的其它入口
    排同层最前；同站有 `rejected`/`removed`，或 `approved` 但链接复检判 `missing`
    （站方悄悄删了）→ 排最后；`submitted`/`no_reply` 不动。判断写在一个函数
    `plan.outcome_kind` 里，排序和汇总都调它，避免两处各写一遍在边界上对不上
    （"收录了但链接被删"就是这么发现的：排序已经按 refused 走，汇总还数在 proven 里）。
    清单加一列「站点记录」写状态和条数（"已收录 1 条，链接已失效 1 条"），汇总表加三行
    覆盖情况。**实测当前生效 0 条**：716 条清单、各层条数与加这个功能之前完全一致
    （96/314/205/0/7/90/4），因为 `submissions` 和 `link_checks` 都是 0 条。
    这不是失败——是"机制装好了但还没有输入"，汇总表里如实写 0，不会让人误以为
    "没有站收过"。
    ~~价值分~~ **不做，理由和当初拒绝打分一样**：分数需要权重，权重需要标注样本，
    现在一条提交记录都没有。硬凑出来的权重只会让清单看起来精确、实际无法解释——
    有人问"为什么这条 78 分那条 72 分"时答不上来。这个功能要重开，先得有几十条
    真实提交结果，而且得先想清楚用什么当标签。

## 8. 踩过的坑

- `python -m linkmining.cli` 曾经静默空转（缺 `if __name__ == "__main__"`），已修复；建议统一用 `linkmining` 入口命令。
- 抓 GitHub 页面必须 `Accept: text/html`，否则返回的页面没有文件链接，表现为"任务全 done 但 0 份资料"。
- `repository_web` 要排除 `package.json` / `package-lock.json`，否则会把 `registry.npmjs.org` 当成资源入库。
- `filetype:xlsx` 这类查询会命中政府招标目录、商品编码表等超大无关表格（见过单表 11711 行、全部无 URL）。解析器的工作表门槛就是为这个加的，别去掉。
- 本地 D1 状态在 `worker/.wrangler/state`，做对比实验前删掉它再 `migrate:local`，否则旧数据会污染统计。
- **8787 端口被上次会话遗留的 `workerd` 占着时，新的 `wrangler dev` 照样打印 "Ready on http://127.0.0.1:8787"，但请求打到的是旧进程**。表现是 token 突然 401，而且换成 `.dev.vars` 里的值也没用——因为旧进程读的是它启动时的那个 token。排查方法：`Get-NetTCPConnection -LocalPort 8787` 看 OwningProcess 的启动时间，不是刚才那个就 `Stop-Process` 掉所有 `workerd` 再起。
- **跑集成测试必须用 `dev:test`（`--persist-to ../tmp/test-state`）**。用 `npm run dev` 跑测试会把 `example` 查询和假资源写进开发库，本轮就是这么混进去 4 条 `example2.com` / `listing.example` 的。
- **环境有 `HTTP_PROXY` 时，httpx 会把 `127.0.0.1` 也发给代理**，表现为集成测试 `worker_transport_failure`。Worker 调用要单独用 `trust_env=False` 的 client，外部抓取才走代理。
- **`.example` 不能当测试里的"真实站点"**：加了占位域名拦截后，所有用 `*.example` 当 website 的用例全部失败。测试数据要用 `listing-site.com` 这类非保留域名。
- **改 `map_record` 的返回结构会连带改资源身份**：`identifier` 一改，旧库里的资源全部对不上，必须重放。重放时 `low_host_diversity_page` 这类"解析阶段判定"的 issue 无法从 `records.original` 重算，要沿用原值，否则会把 224 条页面相关性隔离静默放行。
- **绝不在整页 HTML 里做引擎子串搜索**：判断论坛时搜 `"mybb"`，会命中 Google 页面的 base64 乱码 `oa3mybb+rs4` 和 BBB 的字段名 `ismybbbredesignenabled`，把商家页全判成论坛。只用 meta generator、明确的 DOM 标记和路径指纹。
- **"先判性质再找入口"会两头落空**：企业站带博客会被判成媒体站，平台站带社区会被判成论坛。正确顺序是先找入口，再据入口反推性质。
- **`INSERT OR REPLACE` 在 SQLite 里是先删后插**：`analyzeResources` 原来用 `DELETE` + `INSERT OR REPLACE` 写入口表，重跑一次就把 Phase 4 判出来的 `cost`/`registration`/`fields_json`/`condition_evidence` 全清成 NULL——628 行只剩 4 行。改成 `ON CONFLICT(id) DO UPDATE` 只更新自己负责的列。**任何"这张表还有别的列由别的流程写"的场景都不能用 `INSERT OR REPLACE`。**
- **"最终地址和原地址字符串不同"不等于"跳到别处了"**：回填 `final_url` 后统计出 205 条不同，一度写成"205 条会被重定向"；按 host+path 比只有 25 条，其余是末尾斜杠和 `www.` 规范化。统计跳转要归一化后再比。
- **404 不等于站点死了**：`website_url` 常常是多年前的内页。`dead` 832 条里 352 条（42%）是深路径 404，重判后 **229 条（27.5%）被救回**，`unctad.org`、`join-lemmy.org` 的首页都好好的。现在 404/410 会回探根路径，且根路径 200 还要过一遍内容判定——停放域名也给 200。
- **抓取层"非 200 即错误"是给资产采集定的**：202 的正文多半是 `{"status":"queued"}`，当文件解析会产出垃圾记录。但健康检查不该跟着错——202/203/204 是"服务器应答了"，站点是活的。同一个函数被两种用途共用时，错误口径要分开看。
- **`blocked` 不能当站点质量指标**：4 条抽样里 1 条挑战页、1 条正常鉴权响应（`ghcr.io` 401）、2 条 403 无法判断。它只说明"我们没看到"。
- **`/signup` 不能当作论坛特征**：所有 SaaS 都有，非论坛站绝不能尝试 `forum_post`。
- `npm --prefix worker run dev` 的输出被管道缓冲，别等日志，直接探 `http://127.0.0.1:8787/v1/health`（无 token 返 401 即为就绪）。
