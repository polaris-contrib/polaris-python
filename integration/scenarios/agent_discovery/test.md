# Agent 目录订阅与取实例验证

本目录验证 Core SDK 的 AI Agent 目录能力：目录通过常驻订阅每 2 秒刷新并读取本地缓存，
选中服务时用一次性请求查询实例。离线验证只替换 specification 的 gRPC 边界，
SDK Context、插件、刷新任务、写入文件和淘汰逻辑都使用真实实现。

## 脚本作用

从仓库根目录执行：

```bash
./integration/verify.sh --only agent_discovery
./integration/verify_e2e.sh --only agent_discovery
```

统一入口运行 `integration/scenarios/agent_discovery/verify.py`，并保存
console.log、result.json 与 verification.log。
`agent_discovery` 与 `a2a` 场景并列，不依赖示例进程；离线时使用 `AgentCatalogStub`
返回目录与实例，写入文件的目录使用真实原子写队列。

## 测试拓扑

### 拉起进程

| 阶段 | 进程与生命周期 |
| --- | --- |
| 离线 | 1 个验证器进程；首个 context、重启 context、过期淘汰 context 与 fake RPC 边界均在同一进程内。 |
| 远端 | 1 个验证器进程 + 1 个 `examples/a2a/main.py` 子进程；子进程注册 AI Agent 并保持运行，验证结束后停止。 |

### 创建服务与实例

| 阶段 | 服务 | 实例 |
| --- | --- | --- |
| 离线 | Stub 返回 `ns/billing-refunds`、`ns/order-status` 和跨命名空间 `other/exported-agent`。 | 一次性实例查询返回 `billing-refunds-1` 与一个跨命名空间实例。 |
| 远端 | `agent-discover-provider-<时间戳>`，作为 AI Agent 服务注册。 | 1 个普通实例，host 为到 Polaris 的路由源 IP，port `1`。 |

### 服务访问与验证

| 访问关系 | 验证内容 |
| --- | --- |
| AgentDiscoveryAPI → Core 目录缓存 | 读取本地快照、触发一次加载、获取副本，不产生列表 RPC。 |
| 目录订阅流 → 服务端 | `SERVICES(6) + AI_AGENT`，带 revision；每 2 秒刷新，收到 `DataNoChange` 保留快照。 |
| AgentDiscoveryAPI → 一次性实例查询 | `INSTANCE(1) + namespace/name`，独立流，不带 revision，只返回真实归属实例。 |
| 验证器 → 本地备份文件 | `persist_enable=true` 写入 `agent_services` 快照，重启后从磁盘恢复。 |

## 离线验证

1. 首个 context 加载目录，断言请求为 `SERVICES + AI_AGENT`、空服务名、初始 revision 为空，
   条目的命名空间过滤、类型与 metadata 正确，且只发一次列表请求。
2. 修改返回快照后再次读取，确认本地返回副本，缓存未被调用方修改。
3. Stub 隐藏服务端返回的一个 Agent 并递增 revision，等待刷新任务替换快照；
   随后一次刷新无变化收到 `DataNoChange`，快照保持不变；恢复后再次可见。
4. 一次性实例查询只发一次 `INSTANCE` 请求，不带 revision；跨命名空间实例被过滤，
   服务不存在时按业务码 `NotFoundService` 报错；共享实例缓存不出现该实例。
5. 断言目录和实例请求的 metadata 都只带一份 `x-polaris-token`，且使用连接器 token。
6. 模拟连续刷新失败（网络错误），确认目录被标记不可用，读取返回对应错误；
   恢复刷新后重新可读。
7. 成功刷新后等待写入文件完成，校验 `svc#<namespace>#<scope>#agent_services.json`
   的文件名不含 token 原文，内容含 `SERVICE_TYPE_AI_AGENT` 与条目列表。
8. 目录不可用时新建 context，确认从磁盘恢复并标记 `cache_loaded=True`；
   远端刷新成功后清除该标记。
9. 过期场景中加 watch 引用时不被淘汰；释放后条目、流与磁盘文件一并清除。
10. 销毁 context 后检查 SDK 事件线程与写入线程均已停止。

## 执行产物与解读

每次运行保存 `integration/.logs/agent_discovery/verify-<时间>-<编号>/console.log`、
result.json 和 verification.log。console.log 最后一行是包含
`agent_discovery=passed`、`catalog_requests`、`instance_requests`、`persisted_backup`
与 `watch_eviction` 的 JSON。result.json 的 exit_code 为 0 且未超时/中断才判定通过。
polaris/log/ 保存分类日志，polaris/backup/ 保存 agent_services 快照。

## 注册服务与实例

离线不注册服务或实例，Stub 只在内存中返回目录与实例；目录与实例都使用连接器 token，
不提供调用级 token。远端验证注册一个 AI Agent 实例，使用 A2A 示例进程，
host 为连接 Polaris 的本机源 IP，注册端口 `1`，实例 version 与卡片一致。

## 远端验证

这一路不替换 gRPC，使用真实 Polaris 服务端；该服务端需要支持按类型查询 AI Agent
目录和按 token 过滤可见服务。

```bash
export POLARIS_SERVER_ADDRESS=<host>:8091
export POLARIS_SERVICE_TOKEN=<service-token>
export POLARIS_TOKEN=<sdk-token>   # 注册中心要求接入鉴权时才需要
./integration/verify_e2e.sh --only agent_discovery
```

验证器启动 `examples/a2a/main.py` 注册一个带 AgentCard 的实例，随后通过
`AgentDiscoveryAPI.get_agent_services()` 等待目录中出现该服务，确认目录快照来自
订阅刷新，再调用 `discover_agent_instances()` 校验返回的实例列表包含刚注册的
实例 ID。若目标端返回不支持 Agent 目录查询，验证直接失败并说明原因，不会回退为
普通实例发现。命令结束后停止子进程并反注册实例。
