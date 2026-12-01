-- 入口页内容指纹：判断"站点改版后入口有没有变"。
--
-- Phase 3 留下的坑。`resource_entries` 已经记了入口页的 `http_status` 和 `final_url`，
-- 但那两样只说明"这个地址当时通不通"。站点改版后投稿页从 `/submit` 搬到 `/submit-tool`、
-- 或者整页换成"我们已停止接收投稿"，状态码可能一直是 200，从状态码上看不出任何变化。
--
-- 指纹只解决"变了没有"，不解决"变成什么"——变了就重新跑一次 `confirm_entry`，
-- 那才是判断入口还成不成立的地方。所以这里宁可敏感（宁可误报也不要漏报）：
-- 误报的代价是多一次确认请求，漏报的代价是拿着一份已经失效的入口去提交。
--
-- `page_hash`          规范化正文的 SHA-256（去 script/style、去标签、压空白）
-- `page_hash_len`      规范化正文的字符数，用来区分"改了几个字"和"整页换掉"
-- `page_hashed_at`     这个指纹是什么时候取的
-- `page_changed_at`    最近一次发现"与上一次的指纹不同"的时间
-- `previous_page_hash` 变化之前的那个指纹，留作回溯
--
-- 写入逻辑在 Worker 的 `/resources/analyze`：新指纹与旧指纹不同才动
-- `page_changed_at` / `previous_page_hash`，相同就只刷 `page_hashed_at`。
-- 没抓到入口页（这一轮没取到内容）时传 NULL，用 COALESCE 保留旧值——
-- 抓取失败不是"页面变了"。
ALTER TABLE resource_entries ADD COLUMN page_hash TEXT;
ALTER TABLE resource_entries ADD COLUMN page_hash_len INTEGER;
ALTER TABLE resource_entries ADD COLUMN page_hashed_at TEXT;
ALTER TABLE resource_entries ADD COLUMN page_changed_at TEXT;
ALTER TABLE resource_entries ADD COLUMN previous_page_hash TEXT;

-- 复检时按"最近变化的入口"取，比全表扫便宜。
CREATE INDEX idx_resource_entries_page_changed
  ON resource_entries(page_changed_at)
  WHERE page_changed_at IS NOT NULL;
