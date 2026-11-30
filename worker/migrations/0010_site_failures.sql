-- 连续失败计数：让 `transient` 有机会变成 `dead`。
--
-- 现状：一次 5xx 或超时判 `transient`，下次复检还是超时又判 `transient`，
-- 永远停在 `transient`——库里 578 条卡在这个状态，其中不少站其实早就没了。
-- 但反过来把单次 5xx 直接判死会误杀正在维护的站点，所以需要"连续"这个概念。
--
-- 计数由 `check-sites` 维护（它知道上次的结论），Worker 只负责存：
-- 判定规则留在 `health.escalate()` 里，可以单测，不用改一行 TS 去调阈值。
--
-- 只在 `transient` 上累加；`alive` / `parked` / `blocked` 都清零：
--   - blocked 是我们被反爬挡在门外，站点可能好好的，算进失败会把
--     Cloudflare 站点全判死（库里 953 条）
--   - parked 是确定的停放结论，不是"没连上"
ALTER TABLE resources ADD COLUMN site_failures INTEGER NOT NULL DEFAULT 0;

-- 已经判死的站不需要计数，保持 0 即可；这里只给现有数据一个明确的起点。
CREATE INDEX idx_resources_site_failures ON resources(site_failures) WHERE site_failures > 0;
