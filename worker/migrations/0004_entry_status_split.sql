-- 把 `blocked` 拆成三种结论。
--
-- 全量跑完 7804 条后发现，`blocked` 里混了三件性质完全不同的事：
--
--   dead        域名解析不了 / 首页 404 / 410 —— 站点已经不存在，没有入口是确定的
--   disallowed  robots.txt 拒绝抓取 —— 合规边界，既不能重试，也不能算"没有入口"
--   blocked     403 / 传输失败 / 重定向循环 / 5xx —— 暂时不知道，必须重试
--
-- 混在一个桶里的代价是可算的：7804 条里有 491 条 dead、237 条 disallowed，共 728 条
-- 已经能下结论，却永远躺在重试队列里，每一轮重跑都在重复请求同一批死站。
--
-- 只有 dead 允许把 status 置为 dropped。disallowed 保留 initial：站点是活的，
-- 只是我们不去抓，它到底有没有入口仍然未知。
--
-- entry_reason 保持原样（已经写明 dns_failure / download_http_404 等），
-- 结论的区分靠 entry_status，不靠拼字符串。

UPDATE resources
   SET entry_status = 'dead',
       status = 'dropped'
 WHERE entry_status = 'blocked'
   AND (entry_reason LIKE '%dns_failure%'
        OR entry_reason LIKE '%download_http_404%'
        OR entry_reason LIKE '%download_http_410%');

UPDATE resources
   SET entry_status = 'disallowed',
       status = 'initial'
 WHERE entry_status = 'blocked'
   AND entry_reason LIKE '%robots_disallowed%';
