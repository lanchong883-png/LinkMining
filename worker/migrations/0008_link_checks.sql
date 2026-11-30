-- 链接验证（Phase 5）。
--
-- 前四个阶段回答"能不能做"，这张表回答"做了有没有效"。
-- 一条已发布的链接要能被反复观测：这次 dofollow，下次可能被改成 nofollow，
-- 或者整条被删掉。所以每次验证存一行，按 (target, checked_at) 保留历史，
-- 不覆盖上一次的结论。
--
-- verdict 只有四个值：
--   dofollow    链接在，且没有 nofollow/sponsored/ugc
--   nofollow    链接在，但被标记了
--   missing     来源页上没有这条链接了
--   unreachable 来源页抓不到，无法判断
--
-- destination 是另一件事：链接指向的地址还能不能打开。链接挂在页面上、
-- 但目标站 403，这两个事实要分开记。
CREATE TABLE link_checks (
  id TEXT PRIMARY KEY,
  source_url TEXT NOT NULL,           -- 来源页（哪篇文章/哪个目录页挂着这条链接）
  target_url TEXT NOT NULL,           -- 被链接的地址（我们的站）
  verdict TEXT NOT NULL,              -- dofollow / nofollow / missing / unreachable
  found INTEGER NOT NULL DEFAULT 0,
  link_count INTEGER NOT NULL DEFAULT 0,     -- 同页多链的条数
  dofollow_count INTEGER NOT NULL DEFAULT 0,
  rel_values TEXT,                    -- JSON 数组：页面上出现过的 rel 值
  destination TEXT,                   -- ok / http_403 / download_transport_failure
  target_final_url TEXT,              -- 重定向后的落点
  redirect_hops INTEGER NOT NULL DEFAULT 0,
  evidence TEXT,                      -- JSON：href、锚文本、跳转链
  checked_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX idx_link_checks_target ON link_checks(target_url, checked_at DESC);
CREATE INDEX idx_link_checks_source ON link_checks(source_url, checked_at DESC);
