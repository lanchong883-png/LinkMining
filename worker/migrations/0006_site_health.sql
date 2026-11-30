-- 站点存活与性质检测（Phase 2）。
--
-- 入口发现回答的是"这站有没有投稿入口"，不回答"这站还活着吗"。13915 条资源里
-- 有 834 条 dead，但那是抓入口时顺带发现的（DNS 解析不了 / 404），不是系统性检测：
-- 一个站今天返回 200、下个月变成停放页，现在的库里看不出来。
--
-- 五类判定对应验收门槛"可区分正常、访问受限、临时失败、停放及持续失效"：
--   alive     正常可访问
--   parked    域名停放或待售（200，但内容不是真站点）
--   blocked   访问受限（403/429、Cloudflare 挑战、robots 拒绝）
--   transient 临时失败（超时、5xx、连接重置）——过几天可能就好了，不能当死站
--   dead      持续失效（DNS 无解析、404/410、域名过期）
CREATE TABLE site_checks (
  -- resource_id + 检测时间，同一天同一站只留一条，复检覆盖当天结果。
  id           TEXT PRIMARY KEY,
  resource_id  TEXT NOT NULL,
  checked_at   TEXT NOT NULL,
  verdict      TEXT NOT NULL,
  reason       TEXT,
  -- DNS 层
  dns_ok       INTEGER NOT NULL DEFAULT 0,
  address      TEXT,
  -- HTTP 层
  http_status  INTEGER,
  final_url    TEXT,
  elapsed_ms   INTEGER,
  -- 内容层：normal / parked / for_sale / placeholder / null（没读到正文）
  content_kind TEXT,
  -- JSON：命中的特征词、页面标题、正文长度、判定依据
  evidence     TEXT,
  created_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE UNIQUE INDEX idx_site_checks_unique ON site_checks(resource_id, checked_at);
CREATE INDEX idx_site_checks_resource ON site_checks(resource_id, checked_at DESC);
CREATE INDEX idx_site_checks_verdict ON site_checks(verdict, checked_at DESC);

-- 最近一次检测结果投影到 resources，查询和导出不用每次 join 子查询。
-- 完整的检测历史留在 site_checks 里，复检时用来判断"连续 N 次失败"。
ALTER TABLE resources ADD COLUMN site_verdict TEXT;
ALTER TABLE resources ADD COLUMN site_checked_at TEXT;

CREATE INDEX idx_resources_site_verdict ON resources(site_verdict);
