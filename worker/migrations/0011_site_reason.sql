-- 把最近一次的检测原因投影到资源上。
--
-- 复检间隔要按原因分级：同样是 transient，"没应答/5xx" 3 天后就该再看，
-- 而 "402 支付墙/redirect_loop/asset_too_large" 是稳定状态，三天后再看结果一样。
-- 没有这一列，调度时只能按结论分级，那 100 条活站每 3 天白探一次。
ALTER TABLE resources ADD COLUMN site_reason TEXT;

-- 从历史回填。按 (checked_at, rowid) 取每站最后一次，和 latestLinkChecks 的口径一致：
-- 同一秒内写过多次时，rowid 大的那条才是最后写的。
UPDATE resources SET site_reason = (
  SELECT s.reason FROM site_checks s
   WHERE s.resource_id = resources.id
   ORDER BY s.checked_at DESC, s.rowid DESC LIMIT 1
);
