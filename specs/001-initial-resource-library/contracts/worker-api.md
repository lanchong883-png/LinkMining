# Worker API · 草案 v1

| 路由 | 用途 |
| --- | --- |
| PUT /v1/assets/{sha256} | 上传原始资料到 R2，验证哈希及大小并确认对象已保存 |
| GET /v1/assets/{sha256} | 为续跑读取已校验的原始内容 |
| GET /v1/asset-validators | 查找最近版本与条件下载验证字段 |
| POST /v1/runs | 创建采集批次 |
| POST /v1/runs/{id}/batches | 写入经校验的资料版本、来源、资源或任务结果，与对应检查点原子提交 |
| GET /v1/runs/{id} | 查询状态、检查点及统计 |
| GET /v1/runs/{id}/jobs | 获取下一个到期任务 |
| GET /v1/runs/{id}/jobs/{jobId} | 查询指定任务的最新检查点 |
| GET /v1/resources | 按来源、类别、域名或状态筛选初始库，游标分页 |

写入使用作用域受限的凭证。按运行 ID 和批次键实现幂等。CSV／XLSX 由 CLI 按分页结果生成。无效输入、未授权、受限及可重试失败返回明确状态和错误码，错误正文避免包含凭证。
