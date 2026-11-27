# 数据模型

[完整实体定义](../../docs/system-design.md#2-数据模型) 沿用既有设计。

- runs 和 jobs 保存运行批次、检查点及失败原因。批次内工作键唯一。
- sources 和 discoveries 记录出处、渠道、搜索及发现时间。
- content_blobs 按 SHA-256 唯一，关联 R2 对象；raw_assets 按来源、资料身份及哈希记录版本。
- raw_records 保存版本、原始字段和定位信息。
- domains 与 opportunities 区分网站、网站级线索和具体提交入口；opportunity_sources 保留每个候选的来源和原始声明。
- processing_issues 保存隔离记录和失败历史。

同一 D1 数据库支持首期候选视图及后续证据与评分视图。一次更新追加可追溯的新版本，重复输入保持业务实体稳定。
