-- 多入口独立存储与证据链。
--
-- 现状：resources.submission_url 一站只能存一个入口。而入口发现的打分逻辑
-- （entries.find_entry）本来会扫到多个候选，只是最后 return best 把其余丢掉了。
-- 一个站常常同时有 /write-for-us（投稿）、/submit（提交产品）、/register（注册），
-- 它们是三个不同能力的三个入口，塞进一个字段必然互相覆盖。
--
-- 这张表按 (resource_id, entry_url, capability) 存每一行，一个站可以有多行。
-- resources.submission_url 保留，作为 is_primary=1 那行的冗余投影，
-- 这样既有的查询、导出、报告代码不用改。
CREATE TABLE resource_entries (
  id          TEXT PRIMARY KEY,
  resource_id TEXT NOT NULL,
  entry_url   TEXT NOT NULL,
  -- article / comment / product / blog / page / promo / forum / directory / profile
  capability  TEXT NOT NULL,
  -- 入口是怎么被发现的：homepage（首页链接）、footer、nav、sitemap、deep（下探子页）
  method      TEXT NOT NULL DEFAULT 'homepage',
  -- 打分器给出的分数，用来判断这条入口的可信度，也用来选 is_primary
  score       INTEGER NOT NULL DEFAULT 0,
  -- 结构化证据，JSON：
  --   anchor_text   命中的锚文本
  --   source_page   在哪个页面上找到的
  --   matched_path  命中的路径规则
  --   page_hash     发现时页面内容的指纹，用来判断站点是否改版
  --   discovered_at 发现时间
  evidence    TEXT,
  -- 入口页验证结果
  http_status INTEGER,
  final_url   TEXT,
  verified_at TEXT,
  is_primary  INTEGER NOT NULL DEFAULT 0,
  created_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- 同一个站点的同一个 URL 同一个能力只存一次；重复分析走 UPDATE 而不是插新行。
CREATE UNIQUE INDEX idx_resource_entries_unique
  ON resource_entries(resource_id, entry_url, capability);
CREATE INDEX idx_resource_entries_resource ON resource_entries(resource_id);
CREATE INDEX idx_resource_entries_capability ON resource_entries(capability);
-- 按主入口查最常用（导出、报告）。
CREATE INDEX idx_resource_entries_primary ON resource_entries(resource_id, is_primary);
