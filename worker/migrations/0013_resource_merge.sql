-- 目录站归并：同一个 hostname 下只留一条资源当代表，其余指向它。
--
-- 起因：资源身份含 `target_url`，同一个目录站的不同详情页各自成了独立资源
-- （`addons.mozilla.org` 26 条、`reddit.com` 71 条）。13915 条资源只对应
-- 11560 个域名，多出来的 2355 条会被重复检测、重复分析、在导出里重复出现。
--
-- **不删数据**：被归并的行照旧在 `resources` 里，`merged_into` 指向代表行。
-- 默认查询隐藏它们（`/resources` 不带 `include_merged=true` 时过滤），
-- 撤销就是把这一列清空，没有任何信息损失。
--
-- 为什么不搬 `resource_entries`：`submissions.entry_id` 引用的是
-- `<resource_id>:<capability>`，把入口改挂到代表资源上会让已记录的提交
-- 指向不存在的入口。归并只作用于资源层，入口层去重由 `plan --one-per-site` 负责。
ALTER TABLE resources ADD COLUMN merged_into TEXT;

-- 默认查询就是 `merged_into IS NULL`，部分索引正好覆盖。
CREATE INDEX idx_resources_merged ON resources(merged_into)
  WHERE merged_into IS NOT NULL;
