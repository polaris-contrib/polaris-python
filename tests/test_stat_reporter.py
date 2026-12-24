# Tencent is pleased to support the open source community by making polaris-python available.
#
# Copyright (C) 2021 Tencent. All rights reserved.
#
# Licensed under the BSD 3-Clause License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# https://opensource.org/licenses/BSD-3-Clause
#
# Unless required by applicable law or agreed to in writing, software distributed
# under the License is distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR
# CONDITIONS OF ANY KIND, either express or implied. See the License for the
# specific language governing permissions and limitations under the License.

"""Exercise period gauges, actual pull/push HTTP and context lifecycle."""

import asyncio
from types import SimpleNamespace

import pytest
from aiohttp import ClientSession, web
from prometheus_client.parser import text_string_to_metric_families

from polaris import Configuration, ConsumerAPI, ProviderAPI, init_context_by_config
from polaris.api import log
from polaris.pkg.model.context import new_value_context
from polaris.pkg.model.error import SDKError
from polaris.pkg.model.service import InstanceType, RetStatus, ServiceCallResult, ServiceInfo
from polaris.pkg.model.service import Instance
from polaris.pkg.model.server import InstanceRegisterRequest
from polaris.plugin.stat_reporter.prometheus import PrometheusReporter, METRICS, NULL
from polaris.plugin_manager import InitContext
from tests.test_ai import instance, runtime


def reporter_init(**options):
    config = Configuration.from_dict({"global": {"admin": {"host": "127.0.0.1", "port": 0},
        "api": {"bindIP": "192.0.2.1"}, "statReporter": {"plugin": {"prometheus": options}}}}, apply_env=False)
    config.set_default()
    config.verify()
    return InitContext(config, new_value_context())


def reporter(**options):
    return PrometheusReporter(reporter_init(**options))


def call(delay=12, **kwargs):
    return ServiceCallResult(namespace="ns", service="svc", host="127.0.0.1", port=8080,
                             ret_status=RetStatus.RetSuccess, ret_code=200, delay=delay, **kwargs)


def samples(data):
    return {name: [sample for family in text_string_to_metric_families(data.decode())
                   for sample in family.samples if sample.name == name] for name in METRICS}


def test_java_period_gauges_labels_regex_and_idle_cleanup():
    stats = reporter(pathRegexList=["/users/.*"])
    for delay in (12, 7, 20):
        stats.report(call(delay, method="/users/123", caller_service=ServiceInfo("caller", "client"),
                          labels="env=test"))
    stats.aggregate()
    values = samples(stats.render())
    assert [values[name][0].value for name in METRICS] == [3, 3, 39, 20, 7]
    labels = values["upstream_rq_total"][0].labels
    assert labels["callee_method"] == "/users/.*"
    assert labels["caller_namespace"] == "client"
    assert labels["caller_service"] == "caller"
    assert labels["caller_ip"] == "192.0.2.1"
    assert labels["caller_labels"] == "env=test"
    assert labels["metric_name"] == NULL
    stats.aggregate()
    assert samples(stats.render())["upstream_rq_total"][0].value == 0
    stats.aggregate()
    stats.aggregate()
    assert samples(stats.render())["upstream_rq_total"] == []


@pytest.mark.parametrize("instance_type", [
    InstanceType.MICROSERVICE,
    InstanceType.MCP,
    InstanceType.A2A,
    InstanceType.AGENT,
    InstanceType.LANGGRAPH,
])
def test_service_call_result_accepts_supported_instance_types(instance_type):
    result = call(instance_type=instance_type)
    result.validate()
    stats = reporter()
    stats.report(result)
    stats.aggregate()
    labels = samples(stats.render())["upstream_rq_total"][0].labels
    assert labels["callee_instance_type"] == instance_type


@pytest.mark.parametrize("status", list(RetStatus.descriptions))
def test_result_status_and_missing_delay(status):
    stats = reporter()
    result = call(None)
    result.ret_status = status
    result.ret_code = None
    stats.report(result)
    stats.aggregate()
    values = samples(stats.render())
    assert values["upstream_rq_success"][0].value == int(status == RetStatus.RetSuccess)
    assert values["upstream_rq_timeout"][0].value == 0
    assert values["upstream_rq_total"][0].labels["callee_result_code"] == NULL


def test_aggregate_is_debug_and_revision_info_is_rate_limited(tmp_path):
    context_log = log.ContextLogger("client", log.LogOptions(level="debug", log_dir=tmp_path))
    stat_log = context_log.get_logger("statReport")
    init_context = reporter_init()
    init_context.logger = context_log
    stats = PrometheusReporter(init_context)
    try:
        stats.aggregate()
        first = stat_log.file_path.read_text()
        assert "[DEBUG]" in first and "aggregate completed" in first and "requests=0" in first
        assert first.count("revision collector inc current revision") == 1

        stats._last_pull_revision_log = float("inf")
        stats.report(call())
        stats.aggregate()
        active = stat_log.file_path.read_text()
        assert "activeSeries=1 requests=1" in active
        assert active.count("revision collector inc current revision") == 1
        assert "[INFO] " not in "\n".join(
            line for line in active.splitlines() if "aggregate completed" in line
        )
    finally:
        context_log.close()


@pytest.mark.asyncio
async def test_real_pull_listener_and_close_release_port(tmp_path):
    context_log = log.ContextLogger("client", log.LogOptions(level="debug", log_dir=tmp_path))
    stat_log = context_log.get_logger("statReport")
    init_context = reporter_init(path="/custom")
    init_context.logger = context_log
    stats = PrometheusReporter(init_context)
    await stats.start(None)
    stats.report(call(method="echo"))
    stats.aggregate()
    port = stats.port
    assert stats.meta_info() == {"target": "prometheus", "port": port, "path": "/custom", "protocol": "http"}
    try:
        async with ClientSession() as client:
            async with client.get(f"http://127.0.0.1:{port}/custom") as response:
                assert response.status == 200
                assert b'callee_method="echo"' in await response.read()
            async with client.get(f"http://127.0.0.1:{port}/unknown") as response:
                assert response.status == 404
    finally:
        await stats.close()
        context_log.close()
    assert stats.runner is None and stats.task is None
    assert stats.meta_info() is None
    text = stat_log.file_path.read_text()
    assert "reporter started path=/custom" in text
    assert "endpoint ready port=" in text
    assert "aggregate completed" in text
    assert "served path=/custom" in text
    assert "reporter stopped" in text
    server = await asyncio.start_server(lambda reader, writer: writer.close(), "127.0.0.1", port)
    server.close()
    await server.wait_closed()


@pytest.mark.asyncio
async def test_disabled_pull_reporter_logs_reason_without_false_stop(tmp_path):
    context_log = log.ContextLogger("client", log.LogOptions(log_dir=tmp_path))
    config = Configuration.from_dict({
        "global": {
            "admin": {"host": "127.0.0.1", "port": -1},
            "statReporter": {"plugin": {"prometheus": {}}},
        },
    }, apply_env=False)
    config.set_default()
    config.verify()
    init_context = InitContext(config, new_value_context())
    init_context.logger = context_log
    stats = PrometheusReporter(init_context)
    await stats.start(None)
    await stats.close()
    text = context_log.get_logger("statReport").file_path.read_text()
    context_log.close()
    assert "reporter disabled because global.admin.port < 0" in text
    assert "reporter stopped" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True])
async def test_push_concurrent_call_is_retained_on_success_and_failure(fail):
    received, entered, release = [], asyncio.Event(), asyncio.Event()
    status = 503 if fail else 200

    async def accept(request):
        received.append((request.path, request.headers, await request.read()))
        entered.set()
        await release.wait()
        return web.Response(status=status)

    app = web.Application()
    app.router.add_post("/{path:.*}", accept)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    stats = reporter(type="push", address=[f"127.0.0.1:{port}"], openGzip=True)
    await stats.start(None)
    assert stats.meta_info() is None
    try:
        stats.report(call())
        pending = asyncio.create_task(stats.push())
        await asyncio.wait_for(entered.wait(), 3)
        stats.report(call(8))
        release.set()
        if fail:
            with pytest.raises(SDKError, match="HTTP 503"):
                await pending
            assert stats.period == 0
        else:
            await pending
            assert stats.period == 1
        assert received[0][0].endswith(f"/metrics/job/polaris-client/instance/{stats.client_id}")
        assert received[0][1]["Content-Encoding"] == "gzip"
        assert samples(received[0][2])["upstream_rq_total"][0].value == 1
        stats.aggregate(advance=False)
        assert samples(stats.render())["upstream_rq_total"][0].value == (2 if fail else 1)
        status = 200
        await stats.push()
        assert stats.period == (1 if fail else 2)
    finally:
        await stats.close()
        await runner.cleanup()


@pytest.mark.parametrize("options", [
    {"type": "other"}, {"pushInterval": "1ms"}, {"address": ["bad"]},
    {"pathRegexList": ["["]}, {"openGzip": "yes"}, {"address": ["http://user:pass@host:80"]},
])
def test_invalid_monitor_configuration(options):
    with pytest.raises(SDKError):
        config = Configuration.from_dict({"global": {"statReporter": {"plugin": {"prometheus": options}}}},
                                         apply_env=False)
        config.set_default()
        config.verify()


def test_code_configuration_getter_keeps_assignments():
    config = Configuration()
    config.set_default()
    options = config.get_global().get_stat_reporter().get_prometheus()
    options.path = "/custom"
    assert config.get_global().get_stat_reporter().get_prometheus().path == "/custom"


def test_pushgateway_stat_chain_is_prometheus_push_alias():
    config = Configuration.from_dict({"global": {"statReporter": {
        "chain": ["pushgateway"],
        "plugin": {"prometheus": {"type": "push", "address": ["127.0.0.1:9091"]}},
    }}}, apply_env=False)
    config.set_default()
    config.verify()
    assert config.get_global().get_stat_reporter().get_chain() == ["pushgateway"]
    assert config.get_global().get_stat_reporter().get_prometheus().type == "push"


def test_pushgateway_stat_chain_rejects_pull_mode():
    config = Configuration.from_dict({"global": {"statReporter": {
        "chain": ["pushgateway"], "plugin": {"prometheus": {"type": "pull"}},
    }}}, apply_env=False)
    config.set_default()
    with pytest.raises(SDKError, match="requires prometheus.type=push"):
        config.verify()


def test_pushgateway_stat_chain_starts_prometheus_reporter():
    from polaris import init_context_by_config

    config = Configuration.from_dict({"global": {
        "admin": {"port": -1},
        "statReporter": {
            "chain": ["pushgateway"],
            "plugin": {"prometheus": {"type": "push", "address": ["127.0.0.1:9091"]}},
        },
    }}, apply_env=False)
    config.set_default()
    config.verify()
    context = init_context_by_config(config)
    try:
        assert config.get_global().get_stat_reporter().get_chain() == ["pushgateway"]
        assert type(context.engine.stat_reporter).__name__ == "PrometheusReporter"
        assert context.engine.stat_reporter.config.type == "push"
    finally:
        context.destroy()


def test_internal_register_and_application_reports_share_context_metrics(runtime):
    _, context, _ = runtime
    provider, consumer = ProviderAPI(context), ConsumerAPI(context)
    provider.register(InstanceRegisterRequest(namespace="ns", service="svc", service_token="token", host="127.0.0.1", port=8080))
    consumer.update_service_call_result(call(method="echo", instance_type="a2a"))
    stats = context.engine.stat_reporter
    stats.aggregate()
    methods = {sample.labels["callee_method"] for sample in samples(stats.render())["upstream_rq_total"]}
    assert methods == {"register", "echo"}


def test_a2a_and_mcp_metric_conventions_use_instance_type_and_method():
    stats = reporter()
    stats.report(call(method="message/send", instance_type="a2a"))
    stats.report(call(method="search_tool", instance_type="mcp", labels="agent=demo"))
    stats.aggregate()
    values = samples(stats.render())["upstream_rq_total"]
    labels = {(item.labels["callee_instance_type"], item.labels["callee_method"],
               item.labels["caller_labels"]) for item in values}
    assert labels == {("a2a", "message/send", "__NULL__"), ("mcp", "search_tool", "agent=demo")}


def test_sdk_client_report_contains_pull_endpoint(runtime):
    import time
    stub, context, _ = runtime
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and not any(item[0] == "ReportClient" for item in stub.calls):
        time.sleep(0.01)
    request = next(item[1] for item in stub.calls if item[0] == "ReportClient")
    assert len(request.stat) == 1
    assert request.stat[0].target.value == "prometheus"
    assert request.stat[0].port.value == context.engine.stat_reporter.port
    assert request.stat[0].path.value == "/metric"
    assert request.stat[0].protocol.value == "http"


@pytest.mark.asyncio
async def test_async_report_and_destroyed_context(runtime):
    _, context, _ = runtime
    api = ConsumerAPI(context)
    await api.async_update_service_call_result(call())
    context.destroy()
    with pytest.raises(SDKError):
        await api.async_update_service_call_result(call())


def test_fixed_monitor_port_conflict_releases_failed_context(runtime, tmp_path):
    _, context, _ = runtime
    config = context.config
    config.get_global().get_admin().port = context.engine.stat_reporter.port
    with pytest.raises(SDKError, match="Cannot bind"):
        init_context_by_config(config)
    assert not context.is_destroy()
    context.engine.stat_reporter.report(call())


@pytest.mark.asyncio
async def test_push_default_service_discovery_override_host_and_cancel_merge():
    from tests.test_ai import instance
    requests, entered = [], asyncio.Event()

    async def accept(request):
        requests.append(await request.read())
        entered.set()
        await asyncio.sleep(30)
        return web.Response()

    app = web.Application()
    app.router.add_post("/{path:.*}", accept)
    runner = web.AppRunner(app, shutdown_timeout=0.01)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    node = Instance(instance("gateway", port), ServiceInfo("polaris.pushgateway", "Polaris"))
    node.instance.host.value = "unreachable.example"
    queries = []

    async def discover(request):
        queries.append((request.namespace, request.service))
        return node

    stats = reporter(type="push", overrideHost="127.0.0.1")
    await stats.start(SimpleNamespace(_async_get_one_instance=discover))
    try:
        stats.report(call())
        pending = asyncio.create_task(stats.push())
        await asyncio.wait_for(entered.wait(), 3)
        stats.report(call(8))
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert queries == [("Polaris", "polaris.pushgateway")]
        assert stats.period == 0 and not stats.pushing
        stats.aggregate(advance=False)
        assert samples(stats.render())["upstream_rq_total"][0].value == 2
    finally:
        await stats.close()
        await runner.cleanup()


@pytest.mark.asyncio
async def test_push_address_precedes_plugin_and_monitor_service_discovery():
    stats = reporter(type="push", address=["127.0.0.1:9091"],
                     namespace="plugin", service="plugin.pushgateway")
    monitor = stats.global_config.get_system().get_monitor_cluster()
    monitor.namespace, monitor.service = "Polaris", "polaris.monitor"

    async def discover(request):
        raise AssertionError("explicit address must not use service discovery")

    stats.engine = SimpleNamespace(_async_get_one_instance=discover)
    try:
        assert await stats._address() == "127.0.0.1:9091"
    finally:
        await stats.close()


@pytest.mark.asyncio
async def test_push_plugin_service_precedes_monitor_cluster():
    stats = reporter(type="push", namespace="plugin", service="plugin.pushgateway")
    monitor = stats.global_config.get_system().get_monitor_cluster()
    monitor.namespace, monitor.service = "Polaris", "polaris.monitor"
    queries = []

    async def discover(request):
        queries.append((request.namespace, request.service))
        node = Instance(instance("gateway", 9091),
                        ServiceInfo("plugin.pushgateway", "plugin"))
        return node

    stats.engine = SimpleNamespace(_async_get_one_instance=discover)
    try:
        assert await stats._address() == "127.0.0.1:9091"
        assert queries == [("plugin", "plugin.pushgateway")]
    finally:
        await stats.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("namespace, service", [
    ("", ""), ("plugin", ""), ("", "plugin.pushgateway"),
])
async def test_push_monitor_cluster_is_used_when_plugin_service_is_not_configured(namespace, service):
    stats = reporter(type="push", namespace=namespace, service=service)
    monitor = stats.global_config.get_system().get_monitor_cluster()
    monitor.namespace, monitor.service = "Polaris", "polaris.monitor"
    queries = []

    async def discover(request):
        queries.append((request.namespace, request.service))
        return Instance(instance("gateway", 9091),
                        ServiceInfo("polaris.monitor", "Polaris"))

    stats.engine = SimpleNamespace(_async_get_one_instance=discover)
    try:
        assert await stats._address() == "127.0.0.1:9091"
        assert queries == [("Polaris", "polaris.monitor")]
    finally:
        await stats.close()


@pytest.mark.asyncio
async def test_push_without_address_or_discovery_service_is_rejected():
    stats = reporter(type="push", namespace="", service="")
    try:
        with pytest.raises(SDKError, match="plugin\\.prometheus or global\\.system\\.monitorCluster"):
            await stats._address()
    finally:
        await stats.close()


@pytest.mark.asyncio
async def test_monitor_context_isolation_and_independent_destroy(runtime):
    _, first, create = runtime
    second = create()
    first.engine.stat_reporter.report(call(method="first"))
    second.engine.stat_reporter.report(call(method="second"))
    first.engine.stat_reporter.aggregate()
    second.engine.stat_reporter.aggregate()
    assert first.engine.stat_reporter.port != second.engine.stat_reporter.port
    first.destroy()
    async with ClientSession() as client:
        async with client.get(f"http://127.0.0.1:{second.engine.stat_reporter.port}/metric") as response:
            payload = await response.read()
            assert b'callee_method="second"' in payload
            assert b'callee_method="first"' not in payload
    assert not second.is_destroy()
