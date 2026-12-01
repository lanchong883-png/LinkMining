# 判定质量评估

## 1. 为什么需要

五类存活结论跑完 13915 条之后，没有任何东西能回答"这批判定准不准"。抽样看一眼说"大概八成对"不算结论——换个样本、换个人看，数字就变。

这一层要解决的是**可复算**：

```bash
linkmining sample-sites --per-verdict 25 --seed lm --output eval/sites-2026-11-30.csv
# 人工在 label 列填 alive/parked/blocked/transient/dead
linkmining evaluate-sites --input eval/sites-2026-11-30.csv
```

输出每类的 precision / recall / F1、混淆矩阵、总体准确率，以及判错的那些站（带宿主名，方便回看）。标注结果进仓库的 [`eval/`](../eval/README.md)，不放 `tmp/`——第一次那 20 条就是这么丢的。

## 2. 抽样必须分层，且不能用 `random`

**分层**：库里 84.3% 是 `alive`，均匀抽 50 条大概 42 条是 `alive`，`parked`（13 条）、`transient` 这些少数类根本进不了样本——而它们恰恰最容易判错。`--per-verdict N` 每个结论抽 N 条。

**不用 `random`**：抽样由 `sha256(seed:id)` 排序决定，取前 N。同一个库、同一个 seed，谁抽都是同一批；换台机器、换个遍历顺序也还是同一批（已验证：把资源列表倒序传入，抽到的 id 集合完全相同）。评估集要能复算，第一步是样本本身稳定。

## 3. 指标口径

- **没判过某一类时 precision 是 `None`，不是 0**。报 0 会让人以为"这一类全判错了"，实际是"一条都没判成这类"。
- **标注为空的行跳过并单独计数**（`unlabeled`）。评估集填了一半就开始算，最容易把数字算得比实际好看。
- **混淆矩阵的行是人工标注，列是系统判定**，不是反过来。

## 4. 第一次标注（20 条）发现了什么

`--per-verdict 4` 抽 20 条，逐条抓页面判读。**结论比数字本身更重要**——四类里三类都有系统性问题。

### 4.1 `dead` 里 42% 是深路径 404，不是域名没了

| dead 的原因 | 条数 |
| --- | --- |
| `dns_failure` | 477 |
| `http_404` | 335 |
| `http_410` | 17 |
| `non_public_address` | 3 |

**352 条（42.3%）是 4xx**。抽到的 `unctad.org` 和 `join-lemmy.org` 都是这种情况：`website_url` 是一个多年前的内页（`/en/Pages/Publications/...`），页面没了，站点好好的。

`check_site` 原来看到 404 直接判 `dead`——把一个还能投稿的站丢掉。已修：**深路径 404 时回探根路径**，根路径 200 再按内容判一遍（防止把停放页当活站），根路径也 404 才算死。新结论的 `reason` 是 `url_404_site_alive`，`evidence` 里记 `url_status` / `root_status` / `root_kind`。

修完重跑 832 条 `dead`，**229 条（27.5%）其实是活的**。结果见第 5 节。

### 4.2 `blocked` 把"我们读不到"和"站点坏了"混在一起

抽到的 4 条 `blocked`：

| 站 | 实际情况 | 判断 |
| --- | --- | --- |
| `showmelocal.com` | 200，标题 `Security Verification`，滑块验证 | 判对 |
| `ghcr.io` | 401（容器镜像仓库要鉴权） | 站点活着，我们读不到 |
| `toolify.ai` | 403 | 读不到，无法判断 |
| `gusto.com` | 403 | 读不到，无法判断 |

`blocked` 这个类别本身是诚实的（"我们没看到"），但**它不能被当成"站点质量差"**。4 条里 1 条是挑战页、1 条是正常的鉴权响应、2 条无法判断——没有一条是"站点坏了"。

### 4.3 `transient` 里混了根本不是"站点抖动"的失败

579 条 `transient` 的原因分布（2026-11-30 全量）：

| 原因 | 条数 | 是不是"站点抖动" |
| --- | --- | --- |
| `download_transport_failure` | 374 | 是 |
| `http_503` / `http_500` / `http_502` / `52x` | 96 | 是 |
| `download_http_402` | 30 | 不是——支付墙 |
| `download_http_202` | 16 | 不是——服务器应答了 |
| `download_http_400` | 13 | 不是——请求有问题 |
| `redirect_loop` / `redirect_limit` | 15 | 不是——配置问题 |
| `asset_too_large` | 9 | 不是——页面太大 |
| `dns_failure` | 7 | 是（但见下面的坑） |
| 其余 | 19 | 421/405/444/464/451/423/406/204/103、编码不认识、URL 不合法 |

`http_202` 早先已修：202/203/204 是"服务器应答了但没有正文"，站点是活的。

**其余几类 2026-11-30 已全部改判**，判据是"服务器有没有应答"：4xx → `blocked`，2xx → `alive`，5xx 和没应答才是 `transient`。按规则重算 579 条：`transient` 481、`blocked` 70、`alive` 28。详见 [site-health.md](site-health.md) 第 5 节。

同一次改动里还修了一个更危险的东西：`public_address()` 失败原来一律判 `dead`，而 14 并发下解析器会切到 fake-IP（返回 `198.18.2.x` 测试段地址），**507 个活站因此被判死写进库**。现在解析失败判 `transient`，并且一批里过半是环境失败就整批不写回。

### 4.4 `parked` 会把"目录索引页"当成停放

`ia801908.us.archive.org/27/items/youtube-...` 返回的是 nginx 的 `Index of /...` 目录列表，被判 `parked`（正文短 + 命中短语）。它既不是停放域名，也不是能投稿的站——是 archive.org 的对象存储目录。

这类页不该进资源库（`NON_OPPORTUNITY_SUFFIXES` 已经拦 `us.archive.org` 这类整域，但漏了 `ia801908.us.archive.org` 这种带编号的子域）。抽到的另一条 `shellstorm.org` 是 nginx 默认页（判对），`weightlosstriumph.com` 是 `Account Suspended`（判对）。

## 5. 修完重跑的结果

`check-sites --verdict dead --force` 重判 832 条：

| 重判结果 | 条数 |
| --- | --- |
| `alive`（`url_404_site_alive`） | 216 |
| `alive`（`url_410_site_alive`） | 11 |
| `alive`（正常抓通） | 2 |
| `blocked` | 8 |
| `parked` | 1 |
| `transient` | 1 |
| 维持 `dead` | 593 |

**229 条（27.5%）被判错了**，其中 227 条是"页面没了但站点好好的"。全库 `dead` 从 832 降到 593，`http_404` 从 335 降到 109——剩下这些是根路径也 404 的，真死。

清单没变（`unreachable` 仍是 1 条），因为 464 个有入口的站本来就全是 alive。这个修复的意义在别处：以后某个站的入口页搬到新路径，`website_url` 里那条旧链接 404，不会再把整站判死。

## 6. 试过但否掉：用结构特征判垃圾页

R2-02 还要求识别垃圾页（关键词堆砌、隐藏链接）。写了一版只保留两条精度最高的信号，在真实页面上测完**否掉了**：

| 信号 | 设计 | 实测 |
| --- | --- | --- |
| 隐藏文本/链接 | 内联 `display:none`、`visibility:hidden`、`font-size:0`、`text-indent:-9999px`、`hidden` 属性，藏起来 300 字以上或 3 条以上链接 | **118 个入口页里 0 命中** |
| 关键词堆砌 | 同一句 40 字以上的话出现 ≥3 次 | 40 页里 1 命中，**是误判**——命中的是价格说明 `Accepted submissions are a one-time $29 or $49 — approved or your money back.`，正常页面本来就会重复几遍 |

否掉的原因：

- **内联样式藏内容已经很少见了**。现代站点用 `class="hidden md:block"` 这类工具类（Tailwind），隐藏靠 CSS 规则，不解析 `<style>` 块就看不到。而解析 CSS 块又会把移动端菜单、折叠面板全算成"隐藏内容"——`display:none` 在正常站点里极常见。
- **"重复整句"分不清堆砌和 CTA**。价格说明、行动号召、免责声明本来就会重复。
- **外链密度判不了**。目录站天然是"几百条外链指向几百个不同站"，按链接密度或外链域名数判会把整个目录站群体误杀——而那正是这个项目的主要目标。实测链接密度最高的几条（`draculatheme.com` 180 链/百词、`17nas.com` 139）都是正常主题站/导航站。

也就是说：**"低价值目录站"和"有用的目录站"的差别在语义，不在结构**。用结构特征判，要么全漏要么全误杀。这和 [entry-conditions.md](entry-conditions.md) 里"多语言方向被数据否掉"是同一类结论——不做，并留下证据。

真正可行的是看正文商业性质（"from $X"、"marketplace"、"submit your tool for $29"）或者交给模型，属于另一个量级的工作。

## 7. 第二次标注：118 条，把准确率算出来（2026-11-30）

第一次只有 20 条，能发现系统性问题，算不出准确率。这次按 `--per-verdict 25` 抽 **118 条**（`parked` 全库只有 18 条，全取），逐条独立取证 + 人工标注，结果存进仓库的 [`eval/`](../eval/README.md)——第一次的 20 条标注放在 `tmp/` 里被 gitignore 了，换台机器就复现不了，这是不该犯的错。

取证**不复用 `linkmining.health`**：那是被评估的对象。用同样的 UA（`LinkMining/0.1`）独立抓一遍，把"抓取条件"和"判定逻辑"两个变量分开。

### 7.1 第一次跑 `evaluate-sites` 就崩了

`too many values to unpack (expected 2)`。`read_site_labels` 返回四元组（多带宿主名和 id 给 `misjudged` 用），`metrics()` 却按二元组解包——单元测试直接传二元组，所以一直是绿的。**这个命令此前从没被端到端跑过**，第一次那 20 条是手工算的。

修法：`metrics` 只取每项前两个元素。补了 `test_metrics_accepts_rows_with_hostname`。

### 7.2 结果

| 指标 | 修复前 | 修复后 |
| --- | --- | --- |
| 准确率 | 0.856（101/118） | **0.907（107/118）** |
| `alive` P / R | 0.92 / 0.767 | 0.964 / 0.9 |
| `parked` P / R | 0.667 / 0.923 | 0.923 / 0.923 |
| `blocked` P / R | 0.92 / 0.767 | 0.926 / 0.833 |
| `transient` P / R | 0.72 / 0.9 | 0.72 / 0.9（未动） |
| `dead` P / R | 1.0 / 1.0 | 1.0 / 1.0 |

`dead` 的 25 条一条没错。**`parked` 精度 0.667 是最差的一类**，查下去发现是两条规则在误伤。

### 7.3 修掉的三类判错

**① 停放商链接信号：全库命中 3 次，3 次全错（0/3）。** 原设计是"正文短 + 链到 Sedo/Dan/Afternic 就算停放"。实测命中的是 `afternic.com`（链到自己）、`keyworddiscovery.com`（链 above.com）、`whitebite.github.io`（讲域名查询的页面顺手链了 Sedo）——没有一条是停放页。单条外链本来就不是证据，讲域名的正常站都会链停放商。**删掉这条信号**，`PARKING_HOSTS` 常量留着并在注释里写明"走过、有数据否掉、不要加回来"。

**② 标题正则允许"域名 … for sale"隔 20 个字符。** `Homefinder.com® | Homes for Sale, Apartments & Houses for Rent` 就这样被判成停放——那是**卖房子**的站。改成 `for sale` 必须紧跟域名（中间只允许 `is` / `is now` / `may be`）。真停放页的标题 `gingeroil.com for sale`、`Acrion.com is For Sale`、`Orbic.ai for sale` 都还能命中，三条都验过。

**③ Akamai / WAF 的 200 挑战页被判 `alive`。** `khanacademy.org`、`addons.mozilla.org`、`jstor.org`、`pypi.org` 返回 200，标题 `Client Challenge`，正文是"页面某部分加载不了"。`ups.com` 是 200 + `Access Denied` + `You don't have permission to access`。挑战页标记表里都没有这些，于是判成 `alive`——**把"我们被挡在门外"说成"站点正常"，比判错更糟**，因为 `alive` 会被当成可以提交的目标。补了 `client challenge`、`a required part of this site could`、`you don't have permission to access`（只收整句，不收 `access denied`——那会命中讲访问控制的正常文章）。

按标题扫全库，`alive` 里像挑战页/拒绝页的有 32 条，剔掉 `cryptopals.com`、`edabit.com` 这类真讲"挑战"的站，实际改判 **32 条 `blocked`**（`addons.mozilla.org` 一家就 26 条）。

### 7.4 剩下的 11 条判错，性质完全不同

| 类型 | 条数 | 说明 |
| --- | --- | --- |
| 定义差异 | 5 | 402 支付墙 4 条、202 无正文 1 条。系统判 `transient`，但 [site-health.md](site-health.md) 自己的定义里 `transient` 是"超时 / 5xx / 连接重置"——**服务器应答过的属于 `blocked`**。系统偏离了自己的文档 |
| 抓取不稳定 | 4 | `getstencil.com` 首探 200、串行三次全 403；`gusto.com` 403/403/200；`pypi.org` 同一次复判里 1 条 alive、2 条 blocked。同一站在不同时刻结论不同 |
| 标注本身可疑 | 2 | `weightlosstriumph.com`、`hoppersroppers.org` 取证时连不上（标 `transient`），系统后来抓到了。我的证据比系统弱 |

**`transient` 精度 0.72 是定义问题，不是判定逻辑问题。** 它同时装着"真抖动"和"应答了但用不了"，两类在指标里必然互相污染。**这条已经修了**（2026-11-30，见 7.6）：结论按"服务器有没有应答"划界，4xx → `blocked`，2xx → `alive`。

### 7.5 我自己的规则也犯了同一个错

第一版标注规则写的是"标题含 `for sale` 就判停放"，结果把 `homefinder.com` 判成停放——**和系统犯的完全一样的错**。所以规则判完必须逐条看证据：`note` 列写着每条依据，18 条人工复核过的标了"人工复核"。

### 7.6 第三次测量：撞上环境事故，数不可比

修完"结论按服务器有没有应答划界"之后，同一批样本重测：**准确率 0.881（104/118），比修复前的 0.907 低**。

这个数**不能用来评价规则改动**，因为重测窗口正好撞上本机解析器故障（切到 fake-IP 模式，全部返回 `198.18.2.x` 测试段地址）。14 条判错逐条查下来：

| 类型 | 条数 | 说明 |
| --- | --- | --- |
| 环境事故 | 4 | `vis.occrp.org` 被写成 `non_public_address`；`grouparoo.com`/`lohud.com`/`delawareonline.com` 重测时连不上（这三条原本正是 402 支付墙，改对之后应该判 `blocked`） |
| 定义之争 | 3 | `the-eye.eu`（`asset_too_large` → `alive`）、`data.humdata.org`（202 无正文 → `alive`）、`renovarenergy.com`（域名待售但我们只看到 403）。我按"我拿不到内容"标 `transient`/`blocked`，系统按"服务器应答了"标 `alive`。两个都对，口径不同 |
| 标注本身可疑 | 7 | `weightlosstriumph.com`、`hoppersroppers.org`、`milbank.org`、`chrome.google.com`、`launched.io`、`101.datascience.community`、`devopsnipp.com`——系统在重测里抓到了我取证时抓不到的东西（或拿到 403 而我的证据显示正常） |

**规则改动的效果用另外两条独立证据衡量**：

1. **全库逐条重算**：579 条 `transient` 按新规则重新分类，**70 条 → `blocked`、28 条 → `alive`**，剩下 481 条留 `transient`。这是规则本身的直接产物，不依赖网络。
2. **样本里"服务器应答过"的 35 条**：31 条判对，其中 `knoxnews.com` 的 402 支付墙从 `transient` 改判 `blocked`，和标注一致——上一轮它正是"定义差异"里的一条。

样本里的 `transient` 精度因此**没法在这一轮重算**（4 条被环境打回 `transient`）。等网络稳定后应该重跑一次 `eval/refresh.py` + `evaluate-sites`，把这一格补上。

### 7.7 补上了：第四次测量 0.873（2026-12-01）

7.7 原来写的是"网络还没恢复，所以没跑"。**那个判断是错的**——网络一直是好的，详见 [site-health.md](site-health.md) 第 5 节"事故的根因判错了"。查清之后重跑，得到第四次测量：

| 指标 | 第二次（0.907） | 第四次（0.873） |
| --- | --- | --- |
| 准确率 | 0.907（107/118） | **0.873（103/118）** |
| `alive` P / R | 0.964 / 0.9 | 0.871 / 0.9 |
| `parked` P / R | 0.923 / 0.923 | 0.846 / 0.846 |
| `blocked` P / R | 0.926 / 0.833 | 0.933 / 0.933 |
| `transient` P / R | 0.72 / 0.9 | 0.727 / 0.8 |
| `dead` P / R | 1.0 / 1.0 | 0.955 / 0.84 |

这一轮**先把 118 条按当前规则重新抓了一遍**（新加的 `check-sites --input eval/sites-2026-11-30.csv`），而不是只刷库——库里那几行是采样那一刻用旧规则写的，只刷新等于没测。

期间改的三件事里，两件会改变结论、一件会改变"我们拿到的事实"：允许连代理虚拟地址、DoH 补 NXDOMAIN、请求头与编码修复。

**`dead` 召回从 1.0 掉到 0.84 不是判定退步。** 4 条漏判（`vim.org`、`datosabiertos.gob.pe`、`developers.decathlon.com`、`launched.io`）用 `httpx` 独立复核也连不上，但 DoH 显示域名还在——按现行口径就是 `transient`，是**标注在旧环境下做的**（那时解析真的失败，直接判死）。同理 `houstontx.gov` 标 `dead` 而实际首页正常（深路径 404、根路径活）。

15 条错判的性质：

| 类型 | 条数 | 例子 |
| --- | --- | --- |
| 标注与现状不符 | 4 | `houstontx.gov`、`vim.org`、`datosabiertos.gob.pe`、`developers.decathlon.com` |
| 定义之争 | 4 | `renovarenergy.com`（待售但只看到 403）、`the-eye.eu`（内容超体积上限）、`data.humdata.org`（202 无正文）、`toolify.ai` |
| 抓取不稳定 | 3 | `copy.ai` 这次抖成 `transient`；`vis.occrp.org`、`101.datascience.community` 反向 |
| 停放判定缺硬证据 | 4 | `aisupersmart.com`（判 alive / 标 parked）、`weightlosstriumph.com`（判 parked / 标 transient） |

**结论：判定逻辑没有退步，但这台机器的测量上限大概在 0.87–0.91。** 剩下的差异主要来自标注时效和定义分歧——继续调规则收益很低，该做的是把标注重做一遍（第二人盲标、`dead` 隔月回看）。

### 7.8 第五次测量 0.797，但这一次不是代码的问题（2026-12-01）

加完"同一站点一次运行只判一次"（`deduped`）之后重测，得到 **0.797（94/118）**，比上一轮低 9 条。为了分清是代码还是噪声，**用同一份代码连跑三轮**：

| 轮次 | 准确率 |
| --- | --- |
| 1 | 0.797 |
| 2 | 0.771 |
| 3 | 0.797 |

同代码抖动 3 条。所以 0.873 → 0.797 里有 6 条是系统性的，但**方向不是"规则变差了"**。逐行对比 16 条变化，13 条是活站翻成 `blocked` / `transient`；用 `httpx`（另一个客户端，TLS 指纹和请求头都不同）独立复核：

| 站点 | `httpx` 复核 | 我们的判定 | 说明 |
| --- | --- | --- | --- |
| `clippings.me` | **403** | `blocked` | 对方真在挡，判对了 |
| `parse.ly` | 超时 | `transient` | 同上 |
| `showmelocal.com` | 200 但 0 字节 | `alive` | 口径分歧，不是错判 |

`httpx` 也 403，说明**不是我们被识别成脚本，是这批站开始拒这个出口 IP 了**。

**一小时内对同一批 118 个站跑了 5 轮**，被 Cloudflare 一类的 WAF 记住是迟早的事。这条教训比任何一次具体数字都重要：

- `label` 是**某一个时刻**的状态。反复测同一批站，标注越来越旧，准确率会**随时间单调下降**，跟代码无关。
- 同代码抖动 3 条 ≈ 2.5 个百分点，**单次点估计没有意义**，至少要看区间。
- 再测要**隔天**、换样本、或换出口 IP。连跑只会把自己测成"规则退步"。

所以 0.797 这个数**不进对比表**，它测的是对方的风控，不是我们的判定质量。下一步要么隔天重跑，要么直接把标注扩到 500 条重做——后者本来就在计划里。

## 8. 局限

- **循环论证**：`dead` 的标注如果靠"再抓一次还是失败"，算出来的只是复现性，不是准确率。真值要么隔一段时间回看（域名是否恢复），要么人工确认域名已注销。第一次标注里 `toolify.ai` / `gusto.com`（403）就属于没法判断、只能按"我们读不到"标 `blocked` 的情况。
- **118 条算得出准确率，但置信区间还宽**：0.907 的 95% 区间大约 ±5 个百分点。要收窄到 ±2 得 500 条以上，人工标注的成本会线性涨。
- **测量依赖本机网络**：7.6 那次重测撞上 fake-IP 事故，一批活站被判 `non_public_address`。同一批样本、同一份标注，网络好坏能让准确率差 3 个百分点——所以**改动前后的对比必须在同一网络条件下做**，否则测出来的是环境不是代码。第四次测量（7.7）的条件是"TUN 代理 + DoH 补 NXDOMAIN"，和第二次（0.907）也不完全同构，两个数只能看量级，不能当精确对比。
- **测量也依赖测量频率**：7.8 里一小时内对同一批站跑 5 轮，出口 IP 被 WAF 记住，准确率从 0.873 掉到 0.797，用 `httpx` 独立复核也是 403。同一 IP 上高频重测，测出来的是对方的风控，不是我们的判定质量。评估要么隔天做，要么换样本、换出口。
- **标注是我一个人做的**，没有第二人复核。`alive`/`dead` 这种看状态码和内容就能定的还好，`transient`/`blocked` 有解释空间——7.4 里"定义差异"那 5 条就是这个问题的直接体现。
- **同一个域名可能进多条**：抽样按资源分层，`addons.mozilla.org` 一家进了 26 条资源，样本的有效量比 118 小。按域名去重会改变分层比例，暂时没做。
- **`label` 是快照**：记的是 2026-11-30 的状态。文件名带日期，`-after.csv` 是同一天修完规则后的重测，两次用同一份 `label` 比才有意义。
