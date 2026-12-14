# Polaris Python SDK

[English](README.md)

北极星服务治理 Python 客户端，支持服务注册发现、治理、AI Registry、
可观测性和 TLS。

发行包名为 `polaris-python`，导入名为 `polaris`。

分类文档入口见 [docs/README.md](docs/README.md)。

## 安装

要求 Python 3.12+。

```bash
uv sync --group dev --locked
uv run pytest
```

项目使用 `src` 布局。`uv sync` 会以可编辑方式安装 `src/polaris/`，源码修改立即生效。

正式版本、开发包发布及安装方式见 [版本与发布](docs/project/version-release.md)。

## 配置

```yaml
global:
  serverConnector:
    addresses:
      - ${POLARIS_SERVER_ADDRESS:127.0.0.1:8091}
    token: ${POLARIS_TOKEN:}
```

YAML 使用 `Configuration.from_file()`，环境变量使用 `Configuration.from_env()`，
代码 mapping 使用 `Configuration.from_dict()`。Python 时长单位为整数毫秒；
YAML 也支持 `500ms`、`1s`、`1m30s`。

详细说明：

- [配置参数说明](docs/config/configuration-reference.md)
- [最小 YAML 示例](docs/config/polaris.yaml)
- [环境变量与优先级](docs/config/environment-variables.md)
- [最小文件配置](examples/sdkconfig/file/polaris.yaml)

## Context

每个 `SDKContext` 独立持有配置快照、clientId、插件、连接、缓存、任务和日志。
需要共享同一客户端时，用同一个 context 创建 API。

```python
from polaris import Configuration, init_context_by_config

config = Configuration()
config.set_default()
config.get_global().get_server_connector().addresses = ["127.0.0.1:8091"]

context = init_context_by_config(config)
try:
    ...
finally:
    context.destroy()
```

`destroy()` 后继续调用 API 会抛出 `SDKError`。

## Provider

`ProviderAPI` 提供同步方法及对应的 `async_` 方法。`register_instance()`
默认开启 SDK 自动心跳。

```python
from polaris.pkg.model.server import InstanceRegisterRequest

response = provider.register_instance(InstanceRegisterRequest(
    service="demo",
    service_token="service-token",
    namespace="default",
    host="127.0.0.1",
    port=8080,
    ttl=5,
))
```

服务令牌用于注册、心跳和反注册，与连接 Polaris 的 `POLARIS_TOKEN` 不同。

连续 2 次 `400202` 且超过 `provider.minRegisterInterval` 后自动重注册。
反注册前停止心跳任务。
销毁 context 不会隐式反注册实例。

注册和反注册按实例地址持锁，直到服务端应答。每次注册成功都会保留地址和实例 ID，
因此只带实例 ID 的反注册会排在同一地址尚未完成的覆盖注册之后。
取消 `async_` 调用或 `asyncio.wait_for` 超时，只停止调用方等待：写入继续在 SDK
事件循环上执行并持有锁，直到服务端应答。
RPC 结束时服务端仍未应答，则结果未知，调用抛出 `result_unknown=True` 的
`SDKError`，该地址保持"未落定"标记。
该实例在 context 生命周期内保持"未落定"：服务端可能在这笔写入之后的任何时刻才提交它，
后续任何应答都无法证明它已经落库。
之后同一实例的注册和反注册仍按地址持锁执行，但即使服务端应答，结果也抛出
`result_unknown=True`。
显式指定、且不属于该地址的实例 ID 不会被替换成该地址上已注册的实例。

## Consumer

每个 context 内复用 `ConsumerAPI`。同步入口包括 `get_one_instance()`、
`get_instances()`、`get_all_instances()`、`get_healthy_instances()` 和
`get_services()`；查询方法均有 `async_` 版本。`watch_service()` 固定已加载资源并转发
缓存生命周期事件，`unwatch_service()` 解除固定。

```python
from polaris.pkg.model.service import GetOneInstanceRequest

instance = consumer.get_one_instance(GetOneInstanceRequest(
    namespace="default",
    service="demo",
))
```

实际调用下游后，用 `update_service_call_result()` 或
`async_update_service_call_result()` 上报结果。

缓存淘汰、磁盘重试和异常重启恢复见示例和
[配置参数说明](docs/config/configuration-reference.md)。

## AI Registry

- MCP、A2A 使用普通 `Instance` 注册发现。
- 服务契约使用 `report_service_contract()` / `get_service_contract()`。
- `SkillAPI` 通过独立连接提供只读查询、列表和下载。
- Skill 网络失败时可按版本从本地备份降级。

详见 [AI Registry API](docs/guides/ai-registry.md)：

- [MCP 示例](examples/mcp/README-zh.md)
- [A2A 示例](examples/a2a/README-zh.md)
- [Skill 示例](examples/skill/README-zh.md)

## 插件

| 类型 | 名称 |
| --- | --- |
| 服务端连接器 | `grpc` |
| 本地缓存 | `inmemory`、`file` |
| 服务路由 | `isolatedRouter`、`metadataRouter`、`recoverRouter` |
| 负载均衡 | `weightedRandom`、`random` |
| 熔断 | `composite` |
| 统计上报 | `prometheus`（push 模式可用 `pushgateway` 链别名） |
| 事件上报 | `pushgateway` |

旧名称 `wr`、`err_count` 会规范化为 `weightedRandom`、`composite`。
当前支持拉取远端无损规则；远端熔断、路由、限流和配置规则仍未启用，也不启用主动健康探测。

## 可观测性与安全

公有云当前默认支持 Pushgateway 主动推送；Prometheus pull 适用于自建或自定义抓取环境，
见 [可观测性](docs/guides/observability.md)。

每个 context 有独立事件中心，仅暴露已实现的实例缓存和本地熔断事件，
并支持可选 Pushgateway 事件上报，见 [事件中心](docs/guides/events.md)。

注册中心连接和 Skill 连接分别支持 TLS / mTLS。证书配置错误会拒绝启动，
不会降级为明文，见 [TLS](docs/guides/tls.md)。

## 示例

从仓库根目录执行，Quickstart 读取相邻的 `polaris.yaml`：

```bash
export POLARIS_SERVER_ADDRESS=127.0.0.1:8091
export POLARIS_TOKEN=
make -C examples run DEMO=quickstart/provider ARGS='--service-token "" --port 0'
# 另一个终端设置相同环境后执行
make -C examples run DEMO=quickstart/consumer ARGS='--port 18080'
```

`--service-token` 必填；未开启服务鉴权时可传空字符串。
脚本以前台运行，多进程示例使用多个终端或 `&`。

```bash
make -C examples logs ARGS='--only quickstart --latest --tail 30'
make -C examples cleanup ARGS='--only quickstart --dry-run'
make -C examples cleanup ARGS='--only quickstart'
```

示例目录、Makefile 和日志清理选项见 [examples/README-zh.md](examples/README-zh.md)。

验证与集成测试产物由 `integration/` 管理：

```bash
./integration/verify.sh --only quickstart
./integration/verify_e2e.sh --only quickstart
```

测试步骤与产物说明见 [集成测试说明](integration/README-zh.md) 和
[quickstart 测试](integration/scenarios/quickstart/test.md)。

云端真实 E2E 支持本地构建部署包、云端运行、云端打包日志及本地导入分析：

```bash
./examples/cloud-package.sh
./integration/cloud/import-logs.sh <returned-logs.tar.gz>
```

完整流程见 [云端验证说明](integration/cloud/README-zh.md)。

## 许可证

[BSD 3-Clause](LICENSE)
