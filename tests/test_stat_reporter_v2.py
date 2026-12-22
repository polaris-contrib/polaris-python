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

"""Exercise v2 MCP / Agent aggregation, Pull snapshots and Push batches."""

import asyncio
import time

import pytest
from aiohttp import ClientSession, web
from prometheus_client.parser import text_string_to_metric_families

from polaris import Configuration
from polaris.pkg.model.context import new_value_context
from polaris.pkg.model.error import SDKError
from polaris.pkg.model.service import InstanceType, RetStatus, ServiceCallResult, ServiceInfo
from polaris.plugin.stat_reporter.prometheus import PrometheusReporter
from polaris.plugin.stat_reporter.v2 import (
    V2_METRICS,
    V2PushBatch,
    normalize_v2_instance_type,
)
from polaris.plugin_manager import InitContext

AGENT = InstanceType.A2A
MCP = InstanceType.MCP


def reporter_init(**options):
    config = Configuration.from_dict({"global": {
        "admin": {"host": "127.0.0.1", "port": 0},
        "api": {"bindIP": "192.0.2.1"},
        "statReporter": {"plugin": {"prometheus": options}},
    }}, apply_env=False)
    config.set_default()
    config.verify()
    return InitContext(config, new_value_context())


def reporter(**options):
    return PrometheusReporter(reporter_init(**options))


def call(delay=12, **kwargs):
    return ServiceCallResult(namespace="ns", service="svc", host="10.0.0.1", port=8080,
                             ret_status=RetStatus.RetSuccess, ret_code=0, delay=delay,
                             **kwargs)


def samples(data):
    result = {}
    for family in text_string_to_metric_families(data.decode()):
        for sample in family.samples:
            result.setdefault(sample.name, []).append(sample)
    return result


def find(parsed, metric, **labels):
    for sample in parsed.get(metric, []):
        if all(sample.labels.get(key) == value for key, value in labels.items()):
            return sample
    raise AssertionError(f"missing sample metric={metric} labels={labels}")


def test_normalize_v2_instance_type():
    assert normalize_v2_instance_type(InstanceType.MCP) == "mcp"
    assert normalize_v2_instance_type(InstanceType.A2A) == "agent"
    assert normalize_v2_instance_type("agent") == "agent"
    assert normalize_v2_instance_type(" A2A ") == "agent"
    assert normalize_v2_instance_type(InstanceType.MICROSERVICE) == "microservice"
    assert normalize_v2_instance_type(InstanceType.LANGGRAPH) == "microservice"
    assert normalize_v2_instance_type("") == "microservice"
    assert normalize_v2_instance_type(None) == "microservice"


def test_service_call_result_v2_fields_and_validation():
    result = call(tool_name="search", http_status=503, completed_at=1700000000.5,
                  delay_ns=250_000)
    result.validate()
    assert result.get_tool_name() == "search"
    assert result.get_http_status() == 503
    assert result.get_completed_at() == 1700000000.5
    assert result.get_delay_ns() == 250_000
    defaults = call()
    defaults.validate()
    assert (defaults.tool_name, defaults.http_status, defaults.completed_at,
            defaults.delay_ns) == ("", 0, None, None)

    invalid = [
        {"http_status": -1}, {"http_status": 600}, {"http_status": "200"},
        {"completed_at": -1}, {"completed_at": "now"}, {"completed_at": float("nan")},
        {"delay_ns": -1}, {"delay_ns": True}, {"tool_name": 1},
    ]
    for overrides in invalid:
        bad = call(**overrides)
        with pytest.raises(SDKError):
            bad.validate()


def test_v2_config_validation_and_defaults():
    config = Configuration.from_dict({"global": {"statReporter": {"plugin": {
        "prometheus": {"type": "pull", "reportVersion": 2, "interval": "15s"}}}}}, apply_env=False)
    config.set_default()
    config.verify()
    options = config.get_global().get_stat_reporter().get_prometheus()
    assert options.report_version == 2
    assert options.interval == 15000
    assert options.push_gateway_batch_semantics is False

    defaults = Configuration()
    defaults.set_default()
    defaults.verify()
    options = defaults.get_global().get_stat_reporter().get_prometheus()
    assert (options.report_version, options.interval, options.push_gateway_batch_semantics) == \
        (1, 15000, False)

    invalid = [
        {"reportVersion": 3}, {"reportVersion": True}, {"interval": "1ms"},
        {"type": "push", "reportVersion": 2},
        {"pushGatewayBatchSemantics": "yes"},
    ]
    for overrides in invalid:
        with pytest.raises(SDKError):
            config = Configuration.from_dict({"global": {"statReporter": {"plugin": {
                "prometheus": overrides}}}}, apply_env=False)
            config.set_default()
            config.verify()

    config = Configuration.from_dict({"global": {"statReporter": {"plugin": {
        "prometheus": {"type": "push", "reportVersion": 2,
                       "pushGatewayBatchSemantics": True}}}}}, apply_env=False)
    config.set_default()
    config.verify()
    assert config.get_global().get_stat_reporter().get_prometheus().push_gateway_batch_semantics


def test_v2_pull_metrics_labels_and_decimal_delays():
    stats = reporter(reportVersion=2)
    assert stats.v2_pull is not None and stats.v2_aggregator is not None
    # Agent: two SendMessage successes, one SendStreamingMessage success, one 403.
    stats.report(ServiceCallResult(namespace="ns", service="agent-svc", host="10.0.0.1",
        port=8080, ret_status=RetStatus.RetSuccess, ret_code=0, method="SendMessage",
        instance_type=AGENT, http_status=200, delay_ns=10_000_000, completed_at=60.0))
    stats.report(ServiceCallResult(namespace="ns", service="agent-svc", host="10.0.0.1",
        port=8080, ret_status=RetStatus.RetSuccess, ret_code=0, method="SendMessage",
        instance_type=AGENT, http_status=200, delay_ns=20_000_000, completed_at=60.0))
    stats.report(ServiceCallResult(namespace="ns", service="agent-svc", host="10.0.0.1",
        port=8080, ret_status=RetStatus.RetSuccess, ret_code=0,
        method="SendStreamingMessage", instance_type=AGENT, http_status=200,
        delay_ns=5_000_000, completed_at=60.0))
    stats.report(ServiceCallResult(namespace="ns", service="agent-svc", host="10.0.0.1",
        port=8080, ret_status=RetStatus.RetFail, ret_code=403, method="SendMessage",
        instance_type=AGENT, http_status=403, delay_ns=250_000, completed_at=60.0))
    # MCP groups.
    stats.report(ServiceCallResult(namespace="ns", service="mcp-svc", host="10.0.0.2",
        port=9000, ret_status=RetStatus.RetSuccess, ret_code=0, method="tools/call",
        instance_type=MCP, tool_name="search", http_status=200, delay_ns=10_000_000,
        completed_at=60.0))
    stats.report(ServiceCallResult(namespace="ns", service="mcp-svc", host="10.0.0.2",
        port=9000, ret_status=RetStatus.RetSuccess, ret_code=0, method="tools/call",
        instance_type=MCP, tool_name="lookup", http_status=200, delay_ns=15_000_000,
        completed_at=60.0))
    stats.report(ServiceCallResult(namespace="ns", service="mcp-svc", host="10.0.0.2",
        port=9000, ret_status=RetStatus.RetFail, ret_code=403, method="tools/call",
        instance_type=MCP, tool_name="search", http_status=403, delay_ns=20_000_000,
        completed_at=60.0))
    stats.report(ServiceCallResult(namespace="ns", service="mcp-svc", host="10.0.0.2",
        port=9000, ret_status=RetStatus.RetFail, ret_code=503, method="tools/call",
        instance_type=MCP, tool_name="search", http_status=503, delay_ns=30_000_000,
        completed_at=60.0))
    stats.report(ServiceCallResult(namespace="ns", service="mcp-svc", host="10.0.0.2",
        port=9000, ret_status=RetStatus.RetFail, ret_code=-1, method="tools/call",
        instance_type=MCP, tool_name="lookup", http_status=200, delay_ns=50_000_000,
        completed_at=60.0))

    stats.aggregate_v2()
    parsed = samples(stats.render())
    assert set(parsed) == set(V2_METRICS)
    assert sum(len(items) for items in parsed.values()) == 56

    # Agent groups: normalized type, empty tool, exact numbers.
    agent_total = find(parsed, "upstream_rq_total", callee_service="agent-svc",
                       callee_instance_type="agent", callee_tool="", callee_method="SendMessage",
                       callee_result="success")
    assert agent_total.value == 2
    assert find(parsed, "upstream_rq_success", callee_service="agent-svc",
                callee_instance_type="agent", callee_tool="",
                callee_method="SendMessage") is not None
    assert find(parsed, "upstream_rq_timeout", callee_service="agent-svc",
                callee_instance_type="agent", callee_tool="",
                callee_method="SendMessage", callee_result="success").value == 30.0
    assert find(parsed, "upstream_rq_max_timeout", callee_service="agent-svc",
                callee_instance_type="agent", callee_tool="",
                callee_method="SendMessage", callee_result="success").value == 20.0
    assert find(parsed, "upstream_rq_min_timeout", callee_service="agent-svc",
                callee_instance_type="agent", callee_tool="",
                callee_method="SendMessage", callee_result="success").value == 10.0
    # Streaming operation separate group.
    stream_total = find(parsed, "upstream_rq_total", callee_service="agent-svc",
                        callee_method="SendStreamingMessage")
    assert stream_total.value == 1
    # 403 group: 4xx counted, success 0, sub-millisecond delay exported as decimal ms.
    denied = find(parsed, "upstream_rq_total", callee_service="agent-svc",
                  callee_method="SendMessage", callee_result="fail")
    assert denied.value == 1
    assert denied.labels["callee_result_code"] == "403"
    assert denied.labels["metric_name"] == "upstream_rq_total"
    assert find(parsed, "upstream_rq_4xx", callee_service="agent-svc",
                callee_method="SendMessage", callee_result="fail").value == 1
    assert find(parsed, "upstream_rq_5xx", callee_service="agent-svc",
                callee_method="SendMessage", callee_result="fail").value == 0
    assert find(parsed, "upstream_rq_success", callee_service="agent-svc",
                callee_method="SendMessage", callee_result="fail").value == 0
    assert find(parsed, "upstream_rq_timeout", callee_service="agent-svc",
                callee_method="SendMessage", callee_result="fail").value == 0.25
    assert find(parsed, "upstream_rq_max_timeout", callee_service="agent-svc",
                callee_method="SendMessage", callee_result="fail").value == 0.25
    assert find(parsed, "upstream_rq_min_timeout", callee_service="agent-svc",
                callee_method="SendMessage", callee_result="fail").value == 0.25

    # MCP groups keep the concrete Tool label.
    search_ok = find(parsed, "upstream_rq_total", callee_service="mcp-svc",
                     callee_tool="search", callee_result="success")
    assert search_ok.value == 1
    assert search_ok.labels["callee_instance_type"] == "mcp"
    assert search_ok.labels["callee_method"] == "tools/call"
    assert find(parsed, "upstream_rq_4xx", callee_service="mcp-svc",
                callee_tool="search", callee_result_code="403").value == 1
    assert find(parsed, "upstream_rq_5xx", callee_service="mcp-svc",
                callee_tool="search", callee_result_code="403").value == 0
    assert find(parsed, "upstream_rq_4xx", callee_service="mcp-svc",
                callee_tool="search", callee_result_code="503").value == 0
    assert find(parsed, "upstream_rq_5xx", callee_service="mcp-svc",
                callee_tool="search", callee_result_code="503").value == 1
    # HTTP 200 tool error: fail without 4xx/5xx.
    tool_error = find(parsed, "upstream_rq_total", callee_service="mcp-svc",
                      callee_tool="lookup", callee_result="fail")
    assert tool_error.labels["callee_result_code"] == "-1"
    for metric in ("upstream_rq_4xx", "upstream_rq_5xx", "upstream_rq_success"):
        assert find(parsed, metric, callee_service="mcp-svc",
                    callee_tool="lookup", callee_result="fail").value == 0
    lookup_ok = find(parsed, "upstream_rq_total", callee_service="mcp-svc",
                     callee_tool="lookup", callee_result="success")
    assert lookup_ok.value == 1


def test_v2_pull_consecutive_windows_and_missing_duration():
    stats = reporter(reportVersion=2)
    stats.report(call(tool_name="search", instance_type=MCP, method="tools/call",
                      http_status=200, delay_ns=0))
    stats.aggregate_v2()
    first_window = stats.v2_pull.window_id()
    parsed = samples(stats.render())
    assert parsed["upstream_rq_total"]
    # Zero is a valid measured duration sample.
    assert find(parsed, "upstream_rq_max_timeout") is not None
    assert find(parsed, "upstream_rq_min_timeout").value == 0
    # Scrapes before the next seal return the same snapshot and window id.
    assert stats.v2_pull.window_id() == first_window
    assert samples(stats.render())["upstream_rq_total"] == parsed["upstream_rq_total"]

    # A new call without duration counts in totals but omits max/min series.
    stats.report(call(tool_name="nodur", instance_type=MCP, method="tools/call",
                      http_status=200, delay=None, delay_ns=None))
    stats.aggregate_v2()
    assert stats.v2_pull.window_id() != first_window
    parsed = samples(stats.render())
    totals = parsed["upstream_rq_total"]
    assert len(totals) == 1 and totals[0].value == 1
    assert find(parsed, "upstream_rq_timeout").value == 0
    assert "upstream_rq_max_timeout" not in parsed
    assert "upstream_rq_min_timeout" not in parsed

    # Next idle window deletes every series instead of publishing zeros.
    stats.aggregate_v2()
    parsed = samples(stats.render())
    assert all(metric not in parsed for metric in V2_METRICS)


def test_v2_pull_applies_to_microservice_and_normalizes_langgraph():
    stats = reporter(reportVersion=2)
    stats.report(call(method="/users/1", instance_type=InstanceType.MICROSERVICE,
                      delay_ns=1_000_000))
    stats.report(call(method="langgraph.invoke", instance_type=InstanceType.LANGGRAPH,
                      delay_ns=2_000_000))
    stats.aggregate_v2()
    parsed = samples(stats.render())
    by_method = {sample.labels["callee_method"]: sample for sample in
                 parsed["upstream_rq_total"]}
    assert by_method["/users/1"].labels["callee_instance_type"] == "microservice"
    assert by_method["langgraph.invoke"].labels["callee_instance_type"] == "microservice"
    assert by_method["langgraph.invoke"].labels["callee_tool"] == ""


@pytest.mark.asyncio
async def test_v2_pull_endpoint_window_header_and_close():
    stats = reporter(reportVersion=2)
    await stats.start(None)
    try:
        stats.report(call(tool_name="search", instance_type=MCP, method="tools/call",
                          http_status=200, delay_ns=1_000_000))
        stats.aggregate_v2()
        port = stats.port
        async with ClientSession() as client:
            async with client.get(f"http://127.0.0.1:{port}/metric") as response:
                assert response.status == 200
                assert response.headers["X-Polaris-Metrics-Window-ID"] == stats.v2_pull.window_id()
                body = await response.read()
        parsed = samples(body)
        assert find(parsed, "upstream_rq_total", callee_tool="search").value == 1
    finally:
        await stats.close()
    assert stats.task is None


def test_v1_default_report_keeps_tool_name_as_method_and_ignores_v2():
    stats = reporter()
    stats.report(call(method="tools/call", tool_name="search", instance_type=MCP,
                      http_status=503, delay_ns=250_000))
    stats.aggregate()
    parsed = samples(stats.render())
    labels = parsed["upstream_rq_total"][0].labels
    assert labels["callee_method"] == "search"
    assert labels["metric_name"] == "__NULL__"
    assert labels["callee_instance_type"] == "mcp"
    assert "callee_tool" not in labels
    assert "upstream_rq_4xx" not in parsed


def _push_app(handler):
    app = web.Application()
    app.router.add_put("/{path:.*}", handler)
    app.router.add_post("/{path:.*}", handler)
    return app


@pytest.mark.asyncio
async def test_v2_push_batch_protocol_retry_and_body_labels():
    received = []
    statuses = [503, 200]

    async def accept(request):
        body = await request.read()
        received.append((request.path, dict(request.headers), body))
        index = min(len(received) - 1, len(statuses) - 1)
        return web.Response(status=statuses[index])

    runner = web.AppRunner(_push_app(accept))
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    stats = reporter(type="push", reportVersion=2, pushGatewayBatchSemantics=True,
                     address=[f"127.0.0.1:{port}"])
    stats.v2_push.initial_backoff = 0.01
    stats.v2_push.max_backoff = 0.05
    stats.v2_push.request_timeout = 1.0
    await stats.start(None)
    completed_at = 1_700_000_045.0
    minute = (int(completed_at) // 60) * 60
    try:
        stats.report(ServiceCallResult(namespace="ns", service="mcp-svc", host="10.0.0.2",
            port=9000, ret_status=RetStatus.RetSuccess, ret_code=0, method="tools/call",
            instance_type=MCP, tool_name="search", http_status=200,
            completed_at=completed_at, delay_ns=10_000_000))
        stats.v2_push.seal()
        deadline = time.monotonic() + 3
        while len(received) < 2 and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert len(received) == 2
        deadline = time.monotonic() + 1
        while stats.v2_push.queues["mcp"] and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert not stats.v2_push.queues["mcp"]
    finally:
        await stats.close()
        await runner.cleanup()

    (path1, headers1, body1), (path2, headers2, body2) = received
    assert path1 == path2 == "/metrics/job/polaris-client/callee_instance_type/mcp"
    assert body1 == body2
    for headers in (headers1, headers2):
        assert headers["X-Polaris-Metrics-Version"] == "2"
        assert headers["X-Polaris-Metrics-SDK-Context-ID"] == stats.client_id
        assert headers["X-Polaris-Metrics-Batch-ID"] == headers1["X-Polaris-Metrics-Batch-ID"]
        assert headers["X-Polaris-Metrics-Completed-Minute"] == str(minute)
        assert headers["Content-Type"] == "text/plain; version=0.0.4; charset=utf-8"
    parsed = samples(body1)
    assert set(parsed) == set(V2_METRICS)
    total = parsed["upstream_rq_total"][0]
    assert total.value == 1
    assert total.labels["callee_tool"] == "search"
    assert "callee_instance_type" not in total.labels
    assert "metric_name" not in total.labels
    assert find(parsed, "upstream_rq_timeout").value == 10.0
    assert stats.v2_push.delivered == 1


@pytest.mark.asyncio
async def test_v2_push_partitions_by_type_and_minute_and_keeps_microservice_v1():
    received = []

    async def accept(request):
        body = await request.read()
        received.append((request.path, bytes(body)))
        return web.Response(status=202)

    runner = web.AppRunner(_push_app(accept))
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    stats = reporter(type="push", reportVersion=2, pushGatewayBatchSemantics=True,
                     address=[f"127.0.0.1:{port}"])
    stats.v2_push.initial_backoff = 0.01
    await stats.start(None)
    try:
        stats.report(ServiceCallResult(namespace="ns", service="agent-svc", host="10.0.0.1",
            port=8080, ret_status=RetStatus.RetSuccess, ret_code=0, method="SendMessage",
            instance_type=AGENT, http_status=200, completed_at=120.0, delay_ns=1_000_000))
        stats.report(ServiceCallResult(namespace="ns", service="mcp-svc", host="10.0.0.2",
            port=9000, ret_status=RetStatus.RetSuccess, ret_code=0, method="tools/call",
            instance_type=MCP, tool_name="search", http_status=200,
            completed_at=120.0, delay_ns=1_000_000))
        stats.report(ServiceCallResult(namespace="ns", service="mcp-svc", host="10.0.0.2",
            port=9000, ret_status=RetStatus.RetSuccess, ret_code=0, method="tools/call",
            instance_type=MCP, tool_name="search", http_status=200,
            completed_at=240.0, delay_ns=1_000_000))
        # Microservice must stay on the v1 path under reportVersion 2 push.
        stats.report(call(method="/users/1", instance_type=InstanceType.MICROSERVICE))
        stats.v2_push.seal()
        deadline = time.monotonic() + 3
        while len(received) < 3 and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        paths = sorted(path for path, _ in received)
        assert paths == [
            "/metrics/job/polaris-client/callee_instance_type/agent",
            "/metrics/job/polaris-client/callee_instance_type/mcp",
            "/metrics/job/polaris-client/callee_instance_type/mcp",
        ]
        # v1 push still carries the microservice call.
        await stats.push()
        v1_bodies = [body for path, body in received if "/instance/" in path]
        assert len(v1_bodies) == 1
        assert find(samples(v1_bodies[0]), "upstream_rq_total", callee_method="/users/1").value == 1
    finally:
        await stats.close()
        await runner.cleanup()


@pytest.mark.asyncio
async def test_v2_push_drops_non_retryable_4xx_and_does_not_follow_redirects():
    requests = []

    async def reject(request):
        await request.read()
        requests.append(request.path)
        return web.Response(status=400)

    runner = web.AppRunner(_push_app(reject))
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    stats = reporter(type="push", reportVersion=2, pushGatewayBatchSemantics=True,
                     address=[f"127.0.0.1:{port}"])
    stats.v2_push.initial_backoff = 0.01
    await stats.start(None)
    try:
        stats.report(call(tool_name="search", instance_type=MCP, method="tools/call",
                          http_status=200, delay_ns=1_000_000, completed_at=60.0))
        stats.v2_push.seal()
        deadline = time.monotonic() + 3
        while stats.v2_push.rejected < 1 and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert stats.v2_push.rejected == 1
        assert stats.v2_push.queues["mcp"] == type(stats.v2_push.queues["mcp"])()
        assert len(requests) == 1
    finally:
        await stats.close()
        await runner.cleanup()


@pytest.mark.asyncio
async def test_v2_push_redirect_is_not_followed():
    requests = []
    followed = []

    async def redirect(request):
        await request.read()
        requests.append(request.path)
        return web.Response(status=302, headers={"Location": "/unexpected"})

    async def unexpected(request):
        followed.append(request.path)
        return web.Response(status=200)

    app = _push_app(redirect)
    app.router.add_put("/unexpected", unexpected)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    stats = reporter(type="push", reportVersion=2, pushGatewayBatchSemantics=True,
                     address=[f"127.0.0.1:{port}"])
    stats.v2_push.initial_backoff = 0.01
    stats.v2_push.max_backoff = 0.02
    await stats.start(None)
    try:
        stats.report(call(tool_name="search", instance_type=MCP, method="tools/call",
                          http_status=200, delay_ns=1_000_000, completed_at=60.0))
        stats.v2_push.seal()
        deadline = time.monotonic() + 3
        while len(requests) < 2 and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert len(requests) >= 2
        assert followed == []
        assert requests[0] == requests[1]
    finally:
        await stats.close()
        await runner.cleanup()


def test_v2_push_queue_full_merges_groups_back():
    stats = reporter(type="push", reportVersion=2, pushGatewayBatchSemantics=True,
                     address=["127.0.0.1:9091"])
    stats.v2_push.queue_capacity = 1
    stats.report(call(tool_name="search", instance_type=MCP, method="tools/call",
                      http_status=200, delay_ns=1_000_000, completed_at=60.0))
    stats.report(call(tool_name="search", instance_type=MCP, method="tools/call",
                      http_status=200, delay_ns=1_000_000, completed_at=120.0))
    stats.v2_push.queues["mcp"].append(
        V2PushBatch("mcp", 0, "existing", b""))
    stats.v2_push.seal()
    assert stats.v2_push.queue_full_drops == 2
    assert stats.v2_aggregator.active_count() == 2
    active = stats.v2_aggregator.seal()
    assert sorted(group.total for group in active) == [1, 1]


@pytest.mark.asyncio
async def test_v2_push_close_flushes_remaining_batches_within_budget():
    received = []

    async def accept(request):
        body = await request.read()
        received.append((request.path, body))
        return web.Response(status=200)

    runner = web.AppRunner(_push_app(accept))
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    stats = reporter(type="push", reportVersion=2, pushGatewayBatchSemantics=True,
                     address=[f"127.0.0.1:{port}"])
    stats.v2_push.initial_backoff = 0.01
    stats.v2_push.shutdown_budget = 1.0
    await stats.start(None)
    stats.report(call(tool_name="search", instance_type=MCP, method="tools/call",
                      http_status=200, delay_ns=1_000_000, completed_at=60.0))
    await stats.close()
    await runner.cleanup()
    assert len(received) == 1
    assert received[0][0].endswith("/callee_instance_type/mcp")
    assert stats.v2_push.undelivered_on_close == 0
