# 实施方案 001 · 初始外链资源库

**规格** [spec.md](spec.md) · **状态** 已确认，进入实施

## 技术背景与架构

Python 3.12+ CLI 执行查询、公开资料下载、解析、标准化和 CSV／XLSX 导出。Cloudflare TypeScript Worker 提供鉴权接口，D1 保存结构化资源、采集进度及来源关系，R2 保存原始资料。Wrangler 用于本地开发和 D1 SQL 迁移。

## 实施顺序

1. 搭建 Python CLI、Worker、Wrangler 本地绑定和 D1 迁移。
2. 实现可恢复任务、两路发现适配器及按哈希登记的资料存储。
3. 接入五类解析、字段映射、来源关系、去重和隔离。
4. 完成查询、导出和报告，在本地和独立测试环境按 A1–A9 验收。

## 设计决策与验证

保留原始文件及来源声明。D1 参数化批次提交与唯一约束确保重复处理安全，R2 与 D1 之间按确定性对象键续跑。限制下载目的地、重定向范围和批次大小。通过固定样本复现流程，通过真实采集与远端部署验证外部依赖。

[项目原则](../../.specify/memory/constitution.md) 核对通过。架构聚焦当前阶段，改动限定首期，验收标准可执行，管理界面另期实施。

## 设计材料

- [接入与验证决策](research.md)
- [数据模型](data-model.md)
- [Worker 接口契约](contracts/worker-api.md)
- [计划中的本地启动和验收](quickstart.md)
- [整体系统设计](../../docs/system-design.md)
- [里程碑与验收矩阵](../../docs/implementation-plan.md)
