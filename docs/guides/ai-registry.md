# AI Registry

Python SDK 通过普通实例、服务契约和独立 Skill 连接支持 AI Registry。
MCP、A2A、LangGraph 和 Agent 框架适配不增加专用 SDK 依赖。

## 实例快照

- `get_all_instances()`：完整缓存，包括隔离、零权重和不健康实例。
- `get_instances()`：本地路由后的候选实例，不执行负载均衡。
- `get_healthy_instances()`：只执行隔离和恢复路由，默认包含熔断实例。
- `get_one_instance()`：路由后执行负载均衡。

以上方法均有 `async_` 形式，列表结果使用 `.instances` 或 `.get_instances()`。

服务快照提供 `get_service_type()`、`get_service_status()` 和
`get_extended_metadata()`。默认不过滤 `OFFLINE` 服务；需要时设置
`exclude_offline_service=True`。

`get_services()` / `async_get_services()` 返回当前 context 已加载的
`ServiceEventKey`。`watch_service()` / `async_watch_service()` 首次加载并固定服务，
通过回调转发 `OnServiceAdded`、`OnServiceUpdated`、`OnServiceDeleted`；watched 服务不参与
闲置淘汰。关闭返回的 `ServiceWatch` 或调用 `unwatch_service()` 后，从释放时间重新计算淘汰。

首次发现等待远端；网络失败或超时后可使用磁盘备份。`400301` 会清理内存、
Discover 和备份。相同 revision 保留当前快照，成功的空响应替换快照。

## MCP

MCP 复用 `ProviderAPI`、`ConsumerAPI`、`Instance`、Discover 和路由，不提供
MCP 专用请求模型。

注册 metadata：

```python
metadata = {
    "mcp-server-name": "search-mcp",
    "mcp-protocol-version": "2025-06-18",
    "mcp-endpoint-path": "/mcp",
}
```

注册协议支持 `mcp-streamable-http` 和 `mcp-sse`，默认路径分别为
`/mcp` 和 `/sse`。`Instance.version` 表示 MCP Server 版本。

服务契约使用 `ServiceContract` 上报、`GetServiceContractRequest` 查询。服务端按
`namespace`、`service`、有效 `type`、`protocol` 和 `version` 定位契约。有效 `type`
优先取非空的 `type`，为空时取 `name`。两个字段均为空时，SDK 默认取 `service`。
公开版 Polaris 用请求的 `name` 字段计算契约 ID 并查询，不读 `type`，因此 SDK 把
有效 `type` 同时写入 `name` 和 `type`：上报和查询的 wire identity 始终一致，只传
`type` 的查询也能命中按 `name` 上报的契约，不需要特定服务端版本。

```python
from polaris.pkg.model.contract import (
    GetServiceContractRequest,
    InterfaceDescriptor,
    ServiceContract,
    ServiceFeature,
    ServiceFeatureType,
)

features = [
    ServiceFeature(
        ServiceFeatureType.MCP_TOOL,
        "lookup",
        "Look up a document",
        '{"name": "lookup", "inputSchema": {"type": "object"}}',
    ),
]
interfaces = [
    InterfaceDescriptor(
        "lookup", "POST", "/mcp", '{"name": "lookup"}',
        type="mcp", protocol="mcp-streamable-http", version="v1",
    ),
]
contract = ServiceContract(
    namespace="default",
    service="polaris-python-mcp",
    name="mcp",
    type="mcp",
    protocol="mcp-streamable-http",
    version="v1",
    service_features=features,
    interfaces=interfaces,
    metadata={"owner": "team"},
)
provider.report_service_contract(contract)

request = GetServiceContractRequest(
    namespace="default",
    service="polaris-python-mcp",
    name="mcp",
    type="mcp",
    protocol="mcp-streamable-http",
    version="v1",
)
result = consumer.get_service_contract(request)
```

旧调用 `GetServiceContractRequest("default", "svc")` 仍按 `name=type="svc"` 查询。
MCP 契约按约定使用 `name="mcp"`、`type="mcp"`，与 Go MCP 扩展一致。
只传 `type="mcp"` 同样按 `name=type="mcp"` 查询。

查询只发送身份字段；`timeout` 是本地 RPC 毫秒预算。上报会传递 name/type、
namespace/service、protocol/version、revision、content、metadata、service_features
和 interfaces，不发送契约、feature 或 interface 的 `id`。服务端按身份字段计算
契约 ID，并生成 feature ID 和 interface ID，因此把查询结果复制到新版本再上报
不会写回旧版本。公开响应保留服务端返回的 `id`、`status`、`ctime`、`mtime`、
`content_digest` 以及 feature/interface 的服务端生成字段。服务端设置 interface
source 并计算摘要，客户端以响应值为准。

契约上报失败不会回滚已注册实例。SDK 不自动生成 Tool、Resource 或 Prompt 定义，
也不实现 MCP Client、`tools/list`、Tool 调用或协议过滤；这些由 AgentScope/LangGraph
扩展基于公开 Provider/Consumer/契约 API 实现。

应用发现实例后，用 `host`、`port` 和 `mcp-endpoint-path` 自行构造 URL。
IPv6 host 需要加方括号。

## A2A

A2A Agent 使用普通实例，一张实例级 AgentCard 对应一个注册实例：

```text
service           = AgentCard.name
host              = 卡片全部 interface URL 中的同一个 IP
port              = registration_port，默认 1
instance.version  = AgentCard.version
instance.protocol = ""
```

应用写入的业务 metadata 必须包含：

```text
ai-agent-name
ai-agent-card
ai-a2a-version
```

`ai-a2a-version` 是 AgentCard schema 版本，只能是 `0.3` 或 `1.0`，不是
`supportedInterfaces[].protocolVersion`。`1.0` 卡片使用 `supportedInterfaces`；
`0.3` 卡片使用顶层 `url`、`preferredTransport` 和 `additionalInterfaces`，其顶层
`protocolVersion=0.3.0` 归一化为 metadata 值 `0.3`。

实例发现结果还可能由注册中心追加 `region`、`zone`、`campus` 和 `version` 等系统
metadata。调用方应校验必需业务 key，并拒绝未知业务 key 或旧版 `a2a.*` key；不能
要求发现结果与注册请求的 metadata 完全相同。

一张卡片内的所有 URL 必须使用同一个具体 IP。不同业务端口、path、scheme 和
`protocolBinding` 都保留在卡片中，仍只注册一个实例。`registration_port` 只用于实例
身份，不是 Agent 监听端口；同一 service、IP 和注册端口重复注册时覆盖为最新卡片。

调用方必须从 AgentCard interface 获取真实 endpoint，不能使用
`instance.host + instance.port` 拼装 A2A 地址。SDK 不提供 A2A Server、远程 AgentCard
获取或框架注册器；AgentCard 的版本解析、单 IP 校验和原样序列化由应用或
`polaris-python-ai` 完成。

## LangGraph

LangGraph Server 同样使用普通实例。扩展层可写入以下 metadata：

```text
langgraph.graph-id
langgraph.path
langgraph.protocol
```

`host`、`port` 指向已启动的 LangGraph Server，`langgraph.path` 是 server base
path，`langgraph.protocol` 为 `http` 或 `https`。SDK 不依赖 LangGraph，也不包装
`RemoteGraph`；注册、发现和调用上报由 `polaris-python-ai[langgraph]` 基于公开
Provider/Consumer API 完成。

## 调用指标

`ServiceCallResult` 可带：

- `method`
- `instance_type="mcp"`、`"a2a"` 或 `"langgraph"`
- `caller_service`
- `labels`

同步上报使用 `update_service_call_result()`，异步使用
`async_update_service_call_result()`。详见 [可观测性](observability.md)。

## Skill

Skill 使用独立 gRPC 连接：

```python
from polaris import Configuration, SkillAPI, init_context_by_config
from polaris.pkg.model.skill import SkillGetRequest

config = Configuration()
config.set_default()
config.get_ai().get_skill().get_server_connector().addresses = ["127.0.0.1:8094"]

context = init_context_by_config(config)
try:
    api = SkillAPI(context)
    skill = api.get_skill(SkillGetRequest("default", "search"))
    print(skill.content)
finally:
    context.destroy()
```

接口：

- `get_skill()`：读取 published 内容和版本。
- `list_skills()`：按名称、tag、owner、scope、keyword 分页查询。
- `download_skill()`：支持 Markdown 和 ZIP；ZIP 分片会拼成完整字节流。
- `get_mounted_skill()` / `download_mounted_skill()`：从服务挂载记录解析 Skill。

均有 `async_` 形式。未找到资源 `400202` 作为结果返回，其他业务错误抛
`SDKError`。SDK 不自动解压或执行下载内容。

Skill 协议只提供 `GetSkill`、`GetSkillList` 和 `DownloadSkill`，SDK 不创建、发布、
覆盖或删除 Skill。E2E 在未指定名称时可以自动发现已发布资源；命名空间为空时会通过
商业版控制面 `POST /skill/v1/skills` 创建并发布固定夹具
`polaris-python-e2e-skill-fixture`。该夹具会保留，后续 E2E 优先检查并复用。

`SkillAPI` 支持 `destroy()`、`close()` 和 `with` 生命周期；`create_skill_by_context()`
共享调用方 context，`create_skill_by_config()`、`create_skill_by_file()` 和
`create_skill_by_default_config_file()` 创建并持有独立 context。为方便 Java 迁移，
`SkillGetResponse.resource_version` 等价于 `version`，
`SkillDownloadResponse.zip_content` 等价于 `data`。

默认查询超时 5 秒，ZIP 下载超时 30 秒。请求自带 `timeout` 时优先。

配置位于 `ai.skill.serverConnector`。完整字段见
[配置参数说明](../config/configuration-reference.md)。Skill token 为空时可继承主注册中心 token。

查询和下载成功后异步写入版本化备份。网络错误且
`fallbackToLocalCache=true` 时读取同命名空间、名称、版本和格式的备份。
业务错误不降级；列表查询不持久化。

`loaded_from_file=True` 表示本地结果。备份写入使用原子替换、FIFO 队列和读写重试；
销毁 context 会排空已接受写入并关闭独立 gRPC 通道。

## TLS

主注册中心和 Skill 连接分别支持 `trustedCAFile`、`certFile` 和 `keyFile`。
证书配置错误会拒绝启动，不降级为明文。详见 [TLS](tls.md)。

## 示例

```bash
./integration/verify.sh --only mcp,skill,a2a,monitoring
./integration/verify_e2e.sh --only mcp
./integration/verify_e2e.sh --only skill
```

真实服务验证由 `integration/verify_e2e.sh` 自动设置测试环境，不需要手动导出
`POLARIS_E2E`。
