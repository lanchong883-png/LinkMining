-- 提交入口分析结论。
--
-- entry_status 必须区分"确认没有入口"和"这次没找到"：
--   pending   尚未分析，不能据此放弃
--   found     已找到入口
--   no_entry  分析后确认结构上没有入口（文档站/企业站/平台商家页）→ 可放弃
--   not_found 站点类型可能有入口，但首页没找到 → 保留，待深挖 footer/子页
--   blocked   抓取失败（403/超时/5xx）→ 保留，待重试
--
-- 只有 no_entry 才会把 status 置为 dropped。把 blocked 或 not_found 当放弃会误杀站点。
ALTER TABLE resources ADD COLUMN site_kind TEXT;
ALTER TABLE resources ADD COLUMN opportunity TEXT;
-- capabilities 是 JSON 数组，记录这站能做哪些事：
--   ["article"]          发表文章
--   ["comment"]          发表评论
--   ["product"]          发布产品
--   ["blog"]             新建博客
--   ["page"]             新建网页
--   ["promo"]            新建宣传材料
--   ["forum"]            论坛发帖
--   ["directory"]        提交目录条目
--   ["profile"]          建个人资料
-- 一个站可以同时具备多种能力，用单值 opportunity 表达不了。
ALTER TABLE resources ADD COLUMN capabilities TEXT;
ALTER TABLE resources ADD COLUMN entry_status TEXT NOT NULL DEFAULT 'pending';
ALTER TABLE resources ADD COLUMN entry_reason TEXT;
ALTER TABLE resources ADD COLUMN entry_checked_at TEXT;

CREATE INDEX idx_resources_entry_status ON resources(entry_status);
CREATE INDEX idx_resources_site_kind ON resources(site_kind);
