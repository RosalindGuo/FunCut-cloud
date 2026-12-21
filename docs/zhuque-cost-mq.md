# 朱雀费用 MQ 接收

费用接收器随本地服务启动，有配置时连接 RabbitMQ；缺少配置时不会连接，不影响剪辑。管理后台显示连接状态，并支持按任务查询费用。费用数据保存到 storage/zhuque_costs.sqlite3，与积分账本分开。

在 config.toml 添加配置（或使用下列对应环境变量）。不要提交真实连接凭据：

```toml
[cost_mq]
url = "" # ZHUQUE_COST_MQ_URL，amqps://用户名:密码@主机:端口/vhost，路径和凭据需要URL编码
queue = "" # ZHUQUE_COST_MQ_QUEUE，FunCut 专用队列，不使用其他业务的消费队列
routing_key = "" # ZHUQUE_COST_MQ_ROUTING_KEY，使用朱雀确认的完整业务标识
exchange = "phoenix_estimate_price_exchange" # ZHUQUE_COST_MQ_EXCHANGE
create_queue = false # ZHUQUE_COST_MQ_CREATE_QUEUE；默认检查已有队列；true时创建持久队列并绑定
price_unit = "" # ZHUQUE_COST_PRICE_UNIT；确认后填 yuan 或 fen
currency = "" # ZHUQUE_COST_CURRENCY；人民币填 CNY
```

正式连接时必须使用公司提供的 broker 地址和凭据，不能用 HTTP 网关地址、任务 Code 或 API 认证字段代替。当前提供的截图只有 exchange、routingKey 模板和消息字段，不能从中推导连接地址。默认使用既有专用队列时应由运维确认绑定，不会自动改现有绑定。

消息字段遵循截图：task_id、estimate_price、extra_json。文本、ASR、TTS、人声分离统一携带 funcut_job_id、funcut_stage、funcut_request_id；人声分离线程传播上下文。费用优先按透传请求编号关联，本地保存的 task_no 可作为同编号时的后备，不假定 PGG 编号一定等于 task_no。

费用按 task_id 去重；重复交付不重复累加；同编号不同金额保留两版、标记冲突，不擅自决定最终价格。无效消息写入隔离表后确认，数据库写入失败不确认消息。网络断线自动重连。消息不包含可关联信息时仍保留，之后补齐本地 task_no 关联即可查询。历史任务未采集调用信息，不显示零成本。

接口（仅管理员）：GET /api/admin/costs/status；GET /api/admin/jobs/{job_id}/costs。amount_cny 仅在单位与币种都明确时返回。received 只代表当前已知调用都有关联记录，不代表账单终结，不保证网关内部的额外调用费用已经齐全。失败调用若收到费用同样入账，不因任务退积分而抹掉费用。

上线前应以公司测试 MQ 消息验证队列绑定与全链路透传。此实现不主动触发付费模型、不创建公网回调，也不修改朱雀端配置。
