-- 提交执行记录。
--
-- 在此之前，系统只知道"这 621 个入口可以做"，不知道"哪几个已经做了"。
-- 后果是三处断链：plan 每次都把已提交的混在待办里；verify-link 只能手工喂 URL；
-- 复检间隔没有依据（不知道什么时候提交的）。
--
-- 一个入口一行，不按事件留历史：状态变更就地覆盖。留历史要等到需要"这条链接
-- 什么时候从 dofollow 变成 nofollow"这类问题时再做——那个信息在 link_checks 里，
-- 不需要在这张表重复存。
--
-- 为什么还存 resource_id 和 entry_url：`analyze-entries` 重跑时会先
-- `DELETE FROM resource_entries WHERE resource_id=?` 再重建。站点改版后某个能力
-- 的入口消失，submissions.entry_id 就成了指向空行的悬空外键，只靠 entry_id
-- 查不出"这是哪个站、当时投的哪个地址"。把这两列冗余存一份，记录本身自足。
CREATE TABLE submissions (
  id TEXT PRIMARY KEY,
  entry_id TEXT NOT NULL UNIQUE,     -- resource_entries.id，形如 `<resource_id>:<capability>`
  resource_id TEXT NOT NULL,         -- 冗余：入口被重建后仍能回溯到站点
  entry_url TEXT NOT NULL,           -- 冗余：当时提交的地址，站点换 URL 后仍可对照
  status TEXT NOT NULL,              -- submitted / approved / rejected / no_reply / removed
  published_url TEXT,                -- 收录页地址，审核通过后才有
  note TEXT,
  submitted_at TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX idx_submissions_status ON submissions(status, submitted_at DESC);
CREATE INDEX idx_submissions_resource ON submissions(resource_id);
