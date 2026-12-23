# Changelog

## 0.2.0

### 新增

- `AgentDiscoveryAPI`：按命名空间订阅 AI Agent 服务目录（`EventType.AgentServices`）。目录走常驻发现流，按 `consumer.localCache.serviceRefreshInterval` 刷新，调用时读本地缓存；`watch_agent_services()` / `unwatch_agent_services()` 控制空闲淘汰。
- `AgentDiscoveryAPI.discover_agent_instances()`：对选中服务做一次性实例查询，不写入共享实例缓存。
- 新增配置项 `consumer.localCache.persistEnable`（默认 `true`）：关闭后不写、不恢复本地缓存备份。
- 新增错误码 `ErrCodeAgentDiscoveryUnsupported`(1033)、`ErrCodeUnauthorized`(2007)、`ErrCodeRequestLimit`(2008)；`SDKError` 新增 `reason` 字段。

### 变更

- 目录帧里的非 AI Agent 条目会被过滤，只有整帧没有任何 Agent 条目时才返回 `ErrCodeAgentDiscoveryUnsupported`。
- 目录连续 3 次刷新失败（网络错误或非法响应）后标记为不可用，下一次成功刷新后恢复。
- 目录快照按连接器凭证 scope 落盘；启动时只恢复当前 scope，并清理超过 7 天的其它 scope 快照。
- Agent 目录流和一次性实例查询会把 gRPC 状态码映射为具体错误码；存量实例发现流保持原有 `ErrCodeNetworkError` 语义。

### 依赖

- `polaris-python-ai` 需要 `polaris-python>=0.2.0,<0.3`。
