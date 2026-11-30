-- 入口提交条件（Phase 4）。
--
-- Phase 3 只回答"入口在哪"。知道 URL 不等于能提交：一个 /submit 可能是免费目录，
-- 也可能是 $99 付费收录，还可能必须先注册登录才有表单。这三类在库里长得一模一样，
-- 执行时才发现白跑一趟。
--
-- 判定原则是宁可 unknown 不要猜错：这些结论要拿去执行，标 unknown 至少让人工看一眼，
-- 猜错等于浪费一次提交机会。
ALTER TABLE resource_entries ADD COLUMN cost TEXT;              -- free / paid / unknown
ALTER TABLE resource_entries ADD COLUMN price_hint TEXT;        -- "$49" 这类原文片段
ALTER TABLE resource_entries ADD COLUMN registration TEXT;      -- none / required / unknown
ALTER TABLE resource_entries ADD COLUMN reciprocal TEXT;        -- none / required / unknown
-- 表单字段归一到 title/url/description/email/category/tags
ALTER TABLE resource_entries ADD COLUMN fields_json TEXT;
-- JSON：命中的短语、正文长度、是否有表单
ALTER TABLE resource_entries ADD COLUMN condition_evidence TEXT;
ALTER TABLE resource_entries ADD COLUMN conditioned_at TEXT;

CREATE INDEX idx_resource_entries_conditioned ON resource_entries(conditioned_at);
CREATE INDEX idx_resource_entries_cost ON resource_entries(cost);
