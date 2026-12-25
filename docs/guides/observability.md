# 可观测性

SDK 支持应用上报调用结果、内部 RPC 统计和指标导出。

**公有云当前默认支持 Pushgateway。** 公有云部署优先使用 push 模式，将指标主动
推送到 Pushgateway；Prometheus pull 更适合自建环境或由应用自行抓取的场景。

## 公有云 Pushgateway

推荐配置：

```yaml
global:
  statReporter:
    enable: true
    chain: [pushgateway]
    plugin:
      prometheus:
        type: push
        address: []
        pushInterval: 10s
        openGzip: true
```

`address: []` 时先使用 `plugin.prometheus.namespace/service` 发现监控入口。插件
namespace/service 未成对配置时，才使用 `global.system.monitorCluster`：

```yaml
global:
  statReporter:
    plugin:
      prometheus:
        namespace: Polaris
        service: polaris.pushgateway
```

寻址顺序为 `plugin.prometheus.address` →
`plugin.prometheus.namespace/service` →
`global.system.monitorCluster.namespace/service`。两处服务发现配置都不可用时，
推送会记录明确错误；显式 `address` 始终优先且不经过服务发现。

也可以直接配置地址：

```yaml
plugin:
  prometheus:
    type: push
    address: ["pushgateway.example.com:9091"]
```

关键行为：

- `chain: [pushgateway]` 是 Prometheus push 模式的别名。
- 使用该别名时，`plugin.prometheus.type` 必须为 `push`。
- Push 模式不启动指标 HTTP 监听。
- `pushInterval` 最小为 1 秒，默认 10 秒。
- 推送失败不会推进周期，当前数据保留到后续尝试。
- `pathRegexList` 按顺序完整匹配 method，用正则文本生成低基数标签。
- `openGzip` 控制 Push 请求是否 gzip。

## MCP / Agent v2 指标

`reportVersion: 2` 开启 v2 七项窗口指标（缺省仍为 `1`）。v1 的指标集合、
`pushInterval`、method 聚合和 `delay` 耗时口径保持不变；本 PR 额外允许
`InstanceType.AGENT` / `"agent"` 通过 `ServiceCallResult.validate()`，v1 原样输出，
v2 归一为 `agent`：

```yaml
global:
  statReporter:
    enable: true
    chain: [prometheus]
    plugin:
      prometheus:
        type: pull                 # push 模式改为 push
        reportVersion: 2
        interval: 30s              # v2 窗口封存周期，最小 1 秒，默认 30 秒
```

v2 行为：

- 七项指标为 `upstream_rq_total`、`upstream_rq_success`、`upstream_rq_4xx`、`upstream_rq_5xx`、
  `upstream_rq_timeout`（窗口内有效调用耗时之和，小数毫秒）、`upstream_rq_max_timeout`、
  `upstream_rq_min_timeout`。每个 `interval` 封存后重新开窗，无调用的分组不输出 0 序列。
- 4xx/5xx 只按真实 HTTP 状态（`http_status` 在 400–499 / 500–599）计数；HTTP 200 下的
  业务错误只影响 `upstream_rq_success`。`upstream_rq_max_timeout` / `upstream_rq_min_timeout`
  仅在窗口内存在有效耗时样本时输出。
- v2 标签在 v1 基础上新增 `callee_tool`（MCP Tool 名；Agent 与微服务为空串）；
  Pull 样本的 `metric_name` 为指标族名称，并返回 `X-Polaris-Metrics-Window-ID` 响应头。
  `callee_method` 与 `callee_tool` 缺失时使用空串，其余缺失标签使用 `__NULL__`。
  类型归一和 Push 路由由同一张映射表驱动：`mcp` → `mcp`，`a2a`/`agent` → `agent`，
  `microservice` → `microservice`，`langgraph` 当前显式归一为 `microservice`；其他未知类型
  不会被静默降级，v2 reporter 会在 `ServiceCallResult.validate()` 阶段拒绝并计数。
- Pull v2 对所有 `ServiceCallResult` 生效，并完全替换 v1 Pull 序列；启动时会记录显式
  warning。Pull 快照只保留最近一个已封存窗口，不补历史 0 值，因此抓取周期必须不大于
  `interval`，否则中间窗口会被跳过且无法事后补回。响应正文和
  `X-Polaris-Metrics-Window-ID` 由同一个快照锁原子返回。Pull `close()` 会在取消采集任务后
  补做一次最终 `aggregate_v2()`，把关闭前的活动窗口发布为最终快照。
- Push v2 只发送归一后为 `mcp` / `agent` 的调用：
  按 `(callee_instance_type, UTC 完成分钟)` 封存不可变批次，发送到
  `/metrics/job/polaris-client/callee_instance_type/<mcp|agent>`，请求头包括
  `X-Polaris-Metrics-Version: 2`、`X-Polaris-Metrics-SDK-Context-ID`、
  `X-Polaris-Metrics-Batch-ID`、`X-Polaris-Metrics-Completed-Minute`，正文去掉
  `callee_instance_type` 与 `metric_name` 标签；普通微服务继续以 v1 路径
  `/metrics/job/polaris-client/instance/<SDKContextID>` 推送。
- SDK 将 HTTP 200/202 视为接收成功，持久化、跨副本去重和按完成分钟聚合由网关侧负责。
- 每次发送尝试都会重新解析 Pushgateway 地址，保留显式地址列表和服务发现的负载均衡、
  故障转移行为。批次请求超时 5 秒且不跟随重定向；可重试状态使用相同批次号按
  1–30 秒指数退避，`pushMaxRetries` 默认 8 次，超限后丢弃该批次并继续发送队尾，
  避免单个永久失败批次阻塞整条流水线。指数在计算前封顶，不会因长时间失败溢出。
- Push v2 每种类型默认最多排队 64 个批次，队列满时先回并到活动窗口；若活动窗口也达到
  `windowCapacity`，被丢弃的已封存分组和调用数会单独计数并告警，不再与 `observe()`
  的单次观测丢弃混用。容量丢弃日志会带上触顶的 `instanceType` 和按类型统计的
  `activeGroups`。Pull 快照按分组隔离失败：单个分组发布失败时保留该组上一窗口的
  序列；若整窗全部失败则不推进 window ID。Push 编码失败会把已封存分组回并到活动窗口
  并单独计数告警。
- Push 关闭时在 `pushShutdownBudget` 内封存并尝试发送剩余批次。运行期重试耗尽由
  `retry_exhausted` 计数；关闭预算内仍未送达的批次保留在队列并只计入
  `undelivered_on_close`，不会重复算作运行期重试耗尽。Pull 没有 Push 的延迟重试预算，
  只在关闭时做最终封存。
- `interval` 只控制 v2 Pull 快照和 Push 批次封存；`pushInterval` 继续控制 v1 微服务
  Push。`reportVersion: 2` + `type: push` 下两个周期同时生效。v1 不读取也不校验
  v2 专属配置；YAML 中无效的 v2 duration/int 会回落到字段默认值而不是留下错误类型，
  因此不会阻止 v1 启动。`reportVersion` 接受整数或数字字符串（如 `"2"`），
  `POLARIS_STAT_REPORTER_*` 环境变量也可覆盖 v2 开关和参数。
- v2 reporter 在聚合前执行 `ServiceCallResult.validate()`；非法 `completed_at`、
  `delay`、`delay_ns`、`http_status`、类型等输入统一拒绝、计数并节流告警，不再静默兜底；
  `completed_at`、`delay` 与 `delay_ns` 都有有限上界，避免超大整数触发 `OverflowError`。
  `ret_code` 由 SDK 按“成功 0、HTTP 4xx/5xx 为状态码、其他失败 -1”派生；调用方显式
  传入不一致值时使用派生值，并记录 mismatch 计数和告警。
- v1 继续使用 `delay`（整数毫秒），忽略新增的 `delay_ns`；v2 优先使用 `delay_ns`
  （保留小数毫秒），未提供时按 `delay * 1_000_000` 换算。同一结果同时设置两个字段时，
  调用方应保持二者一致，以避免 v1/v2 耗时口径差异。
- reporter 自监控与业务指标隔离。Pull `/metrics` 在业务序列外额外输出 **13 条**
  `polaris_stat_reporter_v2_*` 序列：3 个 Gauge（活动分组、窗口容量、窗口周期）和
  5 个 Counter（各含 `_total` 与 `_created`），覆盖观测丢弃、merge-back 丢弃、无效结果
  和 retCode mismatch。
- Push 模式使用独立 registry，不向 v1 `/instance/<SDKContextID>` body 或 v2 Agent/MCP
  batch 添加任何自监控序列；独立 registry 共 33 条序列，包含 Pull 的 13 条以及 Push
  投递/拒绝/重试耗尽/重试次数/队列满合并/未送达和队列深度、容量、退避配置。需要诊断时
  可调用 `reporter.render_v2_self_metrics()` 读取。

代码配置：

```python
settings = config.get_global().get_stat_reporter().get_prometheus()
settings.type = "push"
settings.address = ["pushgateway.example.com:9091"]
settings.report_version = 2
settings.interval = 30000
settings.window_capacity = 1024
settings.push_queue_capacity = 64
settings.push_request_timeout = 5000
settings.push_initial_backoff = 1000
settings.push_max_backoff = 30000
settings.push_max_retries = 8
settings.push_shutdown_budget = 5000
settings.push_interval = 10000
settings.open_gzip = True
```

## 自建 Prometheus Pull

```yaml
global:
  admin:
    host: 0.0.0.0
    port: 28080
  statReporter:
    enable: true
    chain: [prometheus]
    plugin:
      prometheus:
        type: pull
        path: /metric
```

- `admin.port=-1` 关闭 pull。
- `admin.port=0` 使用临时端口。
- 多个 context 必须使用不同端口。
- `/-/healthy` 返回相同指标。

## 分类日志

SDK 默认按分类落盘，便于分别排查网络、缓存和指标链路：

```text
<log_dir>/
  base/polaris-<clientId>.log
  network/polaris-network-<clientId>.log
  cache/polaris-cache-<clientId>.log
  route/polaris-route-<clientId>.log
  circuitbreaker/polaris-circuitbreaker-<clientId>.log
  statReport/polaris-statReport-<clientId>.log
  event/polaris-event-<clientId>.log
  lossless/polaris-lossless-<clientId>.log
  admin/polaris-admin-<clientId>.log
```

- `base`：引擎初始化与配置摘要、后台任务、心跳/注册生命周期和 `reportClient`。
- `network`：连接、注册/反注册、心跳、Discover 流和 RPC 失败。
- `cache`：本地缓存初始化、写入、读取、删除和关闭。
- `route`：路由链初始化及逐级过滤、负载均衡选择（明细为 `DEBUG`）。
- `circuitbreaker`：熔断链初始化和状态变化。
- `statReport`：指标上报启停、周期聚合、Pull 请求和 Push 导出。
- `event`：事件中心启停、事件分发和上报。
- `lossless`：无损上下线规则拉取、健康检查与预热。
- `admin`：管理端口启用/禁用、监听、请求结果和关闭。

默认级别为 `INFO`。只有初始化、状态变化和实际数据更新记录 `INFO`；重复刷新、
无变化的缓存检查、空闲指标聚合、心跳成功、路由逐步过滤和 admin 请求明细记录在
`DEBUG`，避免长运行日志膨胀。指标 revision 摘要与 Go 一致，每 30 分钟记录一次
`INFO`；缓存文件加载、写入和删除等实际 I/O 记录 `INFO`。日志目录可通过
`LogOptions(log_dir=...)` 或 `POLARIS_LOG_PATH` 指定。

## 调用上报

```python
from polaris.pkg.model.service import RetStatus, ServiceCallResult

consumer.update_service_call_result(ServiceCallResult(
    called_instance=instance,
    method="/search",
    ret_status=RetStatus.RetSuccess,
    ret_code=200,
    delay=12,
    labels="env=production",
))
```

异步入口为 `async_update_service_call_result()`。
`instance_type` 支持 `microservice`、`mcp`、`a2a`、`agent` 和 `langgraph`。

MCP / A2A v2 监控可选字段：

| 字段 | 说明 |
| --- | --- |
| `tool_name` | MCP Tool 名（`params.name`），其他类型为空串。v1 忽略该字段并继续使用 `method`；仅 v2 输出为 `callee_tool`。 |
| `http_status` | 最后一次实际 Send / `tools/call` POST 的 HTTP 状态码；无响应为 `0`。 |
| `completed_at` | 客户端判定完成的 UTC Unix 秒；用于 v2 Push 的 UTC 完成分钟。缺省时使用当前时间，非法值会被拒绝。 |
| `delay_ns` | 完整逻辑调用耗时（纳秒），v2 优先使用并保留小数毫秒；未提供时按 `delay * 1_000_000` 换算。v1 忽略该字段，继续使用 `delay`。 |

v2 下 `ret_code` 由 SDK 派生：成功为 `0`，HTTP 4xx/5xx 为实际状态码，其余失败为 `-1`。
调用方传入的 `ret_code` 与派生值不一致时不会进入指标标签，reporter 会记录 mismatch。

## 指标

指标是周期 Gauge，不是累计 Counter。v1（默认 `reportVersion: 1`）：

- `upstream_rq_total`
- `upstream_rq_success`
- `upstream_rq_timeout`
- `upstream_rq_max_timeout`
- `upstream_rq_min_timeout`

v2（`reportVersion: 2`）使用七项窗口指标：

- `upstream_rq_total`
- `upstream_rq_success`
- `upstream_rq_4xx`
- `upstream_rq_5xx`
- `upstream_rq_timeout`（窗口内有效耗时之和，小数毫秒）
- `upstream_rq_max_timeout`
- `upstream_rq_min_timeout`

标签覆盖 callee、caller、method、`callee_tool`（v2）、instance type、结果码和用户 labels。
`callee_method` 与 `callee_tool` 缺失时为空串，其余标签缺失值为 `__NULL__`。
高基数标签由应用控制。

`polaris_stat_reporter_v2_*` 是 reporter 自监控指标，不属于七项业务调用指标；按
`callee_instance_type` 过滤业务序列时不会混入这些指标。Pull `/metrics` 会固定多出
13 条自监控序列（包含 Counter 的 `_total` 和 `_created`）；Push 模式的自监控保存在
独立 registry，不会污染 v1/v2 Push body。

完整配置见 [configuration-reference.md](../config/configuration-reference.md)，
运行示例见 [examples/monitoring](../../examples/monitoring/README-zh.md)。
