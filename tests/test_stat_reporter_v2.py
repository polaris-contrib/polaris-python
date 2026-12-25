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
import threading
import time
from types import SimpleNamespace

import pytest
from aiohttp import ClientSession, web
from prometheus_client.parser import text_string_to_metric_families

from polaris import Configuration
from polaris.pkg.config.loader import _build_object, build_configuration
from polaris.pkg.config.stat_reporter import PrometheusConfig
from polaris.pkg.model.context import new_value_context
from polaris.pkg.model.error import SDKError
from polaris.pkg.model.service import (
    MAX_COMPLETED_AT_SECONDS,
    MAX_DELAY_MILLISECONDS,
    MAX_DELAY_NANOSECONDS,
    InstanceType,
    RetStatus,
    ServiceCallResult,
    ServiceInfo,
)
from polaris.plugin.stat_reporter.prometheus import PrometheusReporter
from polaris.plugin.stat_reporter.v2 import (
    NULL,
    V2_METRICS,
    V2_PULL_SELF_SERIES_COUNT,
    V2_PUSH_SELF_SERIES_COUNT,
    V2_SELF_COUNTER_HELP,
    V2_SELF_GAUGE_HELP,
    V2PushBatch,
    V2Group,
    V2WindowAggregator,
    build_v2_labels,
    normalize_v2_instance_type,
    v2_completed_minute,
    v2_duration_ns,
    v2_ret_code,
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


def samples(data, names=None):
    """Parse samples; Pull v2 adds 13 self series, so business checks pass names."""
    result = {}
    for family in text_string_to_metric_families(data.decode()):
        for sample in family.samples:
            if names is not None and sample.name not in names:
                continue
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
    assert normalize_v2_instance_type(InstanceType.AGENT) == "agent"
    assert normalize_v2_instance_type("") == "unknown"
    assert normalize_v2_instance_type(None) == "unknown"
    assert normalize_v2_instance_type("future-type") == "unknown"


def test_v2_labels_keep_contract_sentinels_and_reject_invalid_utf8():
    labels = build_v2_labels(call(method=None, tool_name=None, caller_service=None))
    assert labels["callee_method"] == ""
    assert labels["callee_tool"] == ""
    assert labels["caller_namespace"] == NULL
    assert build_v2_labels(call(method="\ud800")) is None


def test_v2_group_add_handles_missing_duration_both_orders():
    labels = build_v2_labels(call(tool_name="search", instance_type=MCP,
                                  method="tools/call", delay_ns=5_000_000))
    empty = V2Group(labels)
    timed = V2Group(labels)
    timed.duration_count = 1
    timed.sum_ns = 5_000_000
    timed.max_ns = 5_000_000
    timed.min_ns = 5_000_000
    empty.add(timed)
    assert (empty.duration_count, empty.sum_ns, empty.max_ns, empty.min_ns) == (
        1, 5_000_000, 5_000_000, 5_000_000)

    kept = V2Group(labels)
    kept.duration_count = 1
    kept.sum_ns = 7_000_000
    kept.max_ns = 7_000_000
    kept.min_ns = 7_000_000
    kept.add(V2Group(labels))
    assert (kept.duration_count, kept.sum_ns, kept.max_ns, kept.min_ns) == (
        1, 7_000_000, 7_000_000, 7_000_000)


def test_v2_window_active_count_is_per_instance_type():
    aggregator = V2WindowAggregator(capacity=2)
    mcp = call(tool_name="search", instance_type=MCP, method="tools/call")
    agent = call(method="SendMessage", instance_type=AGENT)
    assert aggregator.observe(mcp, build_v2_labels(mcp))
    assert aggregator.observe(agent, build_v2_labels(agent))
    assert aggregator.active_count() == 2
    assert aggregator.active_count("mcp") == 1
    assert aggregator.active_count("agent") == 1
    assert aggregator.active_counts() == {"mcp": 1, "agent": 1}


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
        {"completed_at": 10**400}, {"completed_at": MAX_COMPLETED_AT_SECONDS + 1},
        {"delay_ns": -1}, {"delay_ns": True}, {"delay_ns": 10**400},
        {"delay_ns": MAX_DELAY_NANOSECONDS + 1},
        {"delay": -1}, {"delay": True}, {"delay": 10**400},
        {"delay": MAX_DELAY_MILLISECONDS + 1},
        {"tool_name": 1},
        {"instance_type": "future-type"},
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

    defaults = Configuration()
    defaults.set_default()
    defaults.verify()
    options = defaults.get_global().get_stat_reporter().get_prometheus()
    assert (options.report_version, options.interval) == (1, 30000)
    assert (options.window_capacity, options.push_queue_capacity) == (1024, 64)
    assert (options.push_request_timeout, options.push_initial_backoff) == (5000, 1000)
    assert (options.push_max_backoff, options.push_max_retries) == (30000, 8)
    assert options.push_shutdown_budget == 5000

    invalid = [
        {"reportVersion": 2, "interval": "1ms"},
        {"reportVersion": 2, "windowCapacity": 0},
        {"reportVersion": 2, "pushQueueCapacity": 0},
        {"reportVersion": 2, "pushRequestTimeout": "0ms"},
        {"reportVersion": 2, "pushInitialBackoff": "-1ms"},
        {"reportVersion": 2, "pushInitialBackoff": "2s", "pushMaxBackoff": "1s"},
        {"reportVersion": 2, "pushMaxRetries": -1},
        {"reportVersion": 2, "pushShutdownBudget": "-1ms"},
        {"reportVersion": 3}, {"reportVersion": True},
    ]
    for overrides in invalid:
        with pytest.raises(SDKError):
            config = Configuration.from_dict({"global": {"statReporter": {"plugin": {
                "prometheus": overrides}}}}, apply_env=False)
            config.set_default()
            config.verify()

    config = Configuration.from_dict({"global": {"statReporter": {"plugin": {
        "prometheus": {"type": "push", "reportVersion": 2}}}}}, apply_env=False)
    config.set_default()
    config.verify()
    assert config.get_global().get_stat_reporter().get_prometheus().report_version == 2

    # v1 never reads v2-only fields, so ineffective values must not reject it.
    for interval in ("1ms", "not-a-duration"):
        v1 = Configuration.from_dict({"global": {"statReporter": {"plugin": {
            "prometheus": {"reportVersion": 1, "interval": interval,
                           "pushMaxRetries": -1}}}}}, apply_env=False)
        v1.set_default()
        v1.verify()


def test_v2_config_accepts_numeric_strings_and_env_overrides():
    config = build_configuration({"global": {"statReporter": {"plugin": {
        "prometheus": {
            "reportVersion": "2",
            "interval": "15s",
            "windowCapacity": "128",
            "pushQueueCapacity": "8",
            "pushMaxRetries": "3",
        }}}}}, apply_env=False)
    config.set_default()
    config.verify()
    options = config.get_global().get_stat_reporter().get_prometheus()
    assert (options.report_version, options.interval) == (2, 15000)
    assert (options.window_capacity, options.push_queue_capacity) == (128, 8)
    assert options.push_max_retries == 3

    env = {
        "POLARIS_STAT_REPORTER_TYPE": "push",
        "POLARIS_STAT_REPORTER_REPORT_VERSION": "2",
        "POLARIS_STAT_REPORTER_INTERVAL": "20s",
        "POLARIS_STAT_REPORTER_WINDOW_CAPACITY": "256",
        "POLARIS_STAT_REPORTER_PUSH_QUEUE_CAPACITY": "16",
        "POLARIS_STAT_REPORTER_PUSH_REQUEST_TIMEOUT": "3s",
        "POLARIS_STAT_REPORTER_PUSH_INITIAL_BACKOFF": "250ms",
        "POLARIS_STAT_REPORTER_PUSH_MAX_BACKOFF": "5s",
        "POLARIS_STAT_REPORTER_PUSH_MAX_RETRIES": "4",
        "POLARIS_STAT_REPORTER_PUSH_SHUTDOWN_BUDGET": "2s",
    }
    config = build_configuration({}, apply_env=True, environ=env)
    config.set_default()
    config.verify()
    options = config.get_global().get_stat_reporter().get_prometheus()
    assert (options.type, options.report_version, options.interval) == ("push", 2, 20000)
    assert (options.window_capacity, options.push_queue_capacity) == (256, 16)
    assert options.push_request_timeout == 3000
    assert options.push_initial_backoff == 250
    assert options.push_max_backoff == 5000
    assert options.push_max_retries == 4
    assert options.push_shutdown_budget == 2000


def test_v1_ignored_v2_values_fall_back_to_defaults():
    config = _build_object(PrometheusConfig, {
        "report_version": 1,
        "interval": "not-a-duration",
        "window_capacity": "not-an-int",
        "push_queue_capacity": "not-an-int",
        "push_max_retries": "not-an-int",
    }, "prometheus")
    config.verify()
    assert config.interval == 30000
    assert config.window_capacity == 1024
    assert config.push_queue_capacity == 64
    assert config.push_max_retries == 8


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
    rendered = stats.render()
    parsed = samples(rendered, V2_METRICS)
    assert set(parsed) == set(V2_METRICS)
    assert sum(len(items) for items in parsed.values()) == 56
    exported_self = samples(rendered)
    expected_self = set(V2_SELF_GAUGE_HELP)
    for name in V2_SELF_COUNTER_HELP:
        expected_self.add(name)
        expected_self.add(name.removesuffix("_total") + "_created")
    actual_self = {
        name: items for name, items in exported_self.items()
        if name.startswith("polaris_stat_reporter_v2_")
    }
    assert set(actual_self) == expected_self
    assert sum(len(items) for items in actual_self.values()) == V2_PULL_SELF_SERIES_COUNT
    assert b"# TYPE polaris_stat_reporter_v2_dropped_observations_total counter" in rendered
    assert exported_self["polaris_stat_reporter_v2_active_groups"][0].value == 0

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


def test_v2_ret_code_rule_normalizes_inconsistent_input():
    success = ServiceCallResult(
        namespace="ns", service="svc", host="10.0.0.1", port=8080,
        ret_status=RetStatus.RetSuccess, ret_code=503, http_status=503,
        delay=12,
    )
    denied = ServiceCallResult(
        namespace="ns", service="svc", host="10.0.0.1", port=8080,
        ret_status=RetStatus.RetFail, ret_code=0, http_status=403,
        delay_ns=1_000_000,
    )
    tool_error = ServiceCallResult(
        namespace="ns", service="svc", host="10.0.0.1", port=8080,
        ret_status=RetStatus.RetFail, ret_code=403, http_status=200,
        delay_ns=1_000_000,
    )
    timeout = ServiceCallResult(
        namespace="ns", service="svc", host="10.0.0.1", port=8080,
        ret_status=RetStatus.RetTimeout, ret_code=504, http_status=0,
        delay_ns=1_000_000,
    )
    assert v2_ret_code(success) == 0
    assert v2_ret_code(denied) == 403
    assert v2_ret_code(tool_error) == -1
    assert v2_ret_code(timeout) == -1

    stats = reporter(reportVersion=2)
    stats.report(denied)
    stats.aggregate_v2()
    parsed = samples(stats.render(), V2_METRICS)
    assert find(parsed, "upstream_rq_total", callee_result="fail").labels[
        "callee_result_code"] == "403"
    assert stats.v2_ret_code_mismatches == 1


def test_v2_time_and_duration_helpers_reject_invalid_values():
    assert v2_completed_minute(None, now=60.5) == 60
    for invalid in (-1, float("nan"), float("inf"), "now", True,
                    10**400, MAX_COMPLETED_AT_SECONDS + 1):
        with pytest.raises(ValueError):
            v2_completed_minute(invalid)
    assert v2_duration_ns(call(delay=None, delay_ns=None)) is None
    assert v2_duration_ns(call(delay=2, delay_ns=None)) == 2_000_000
    assert v2_duration_ns(call(delay=None, delay_ns=3)) == 3
    for overrides in ({"delay": -1, "delay_ns": None},
                      {"delay": None, "delay_ns": -1},
                      {"delay": True, "delay_ns": None},
                      {"delay": None, "delay_ns": True},
                      {"delay": 10**400, "delay_ns": None},
                      {"delay": None, "delay_ns": 10**400}):
        with pytest.raises(ValueError):
            v2_duration_ns(call(**overrides))


def test_v2_invalid_results_are_rejected_and_counted():
    stats = reporter(reportVersion=2)
    stats.report(call(completed_at=-1))
    stats.report(call(delay_ns=-1))
    stats.report(call(instance_type="future-type"))
    stats.report(call(completed_at=10**400))
    stats.report(call(delay_ns=10**400))
    stats.report(call(method="\ud800"))
    assert stats.v2_aggregator.active_count() == 0
    assert stats.v2_invalid_results == 6
    rendered = samples(stats.render())
    assert rendered["polaris_stat_reporter_v2_invalid_results_total"][0].value == 6


def test_v2_observe_capacity_drop_is_counted():
    aggregator = V2WindowAggregator(capacity=1)
    first = build_v2_labels(call(tool_name="search", instance_type=MCP,
                                 method="tools/call"))
    second = build_v2_labels(call(tool_name="lookup", instance_type=MCP,
                                  method="tools/call"))
    assert aggregator.observe(call(tool_name="search", instance_type=MCP,
                                   method="tools/call"), first)
    assert not aggregator.observe(call(tool_name="lookup", instance_type=MCP,
                                       method="tools/call"), second)
    assert aggregator.dropped == 1
    assert aggregator.active_count() == 1


def test_v2_concurrent_observe_and_seal_preserves_totals():
    aggregator = V2WindowAggregator(capacity=64)
    result = call(tool_name="search", instance_type=MCP, method="tools/call",
                  http_status=200, delay_ns=1_000_000, completed_at=60.0)
    labels = build_v2_labels(result)
    sealed = []
    errors = []

    def observe():
        try:
            for _ in range(2000):
                aggregator.observe(result, labels)
        except BaseException as error:  # pragma: no cover - asserted below
            errors.append(error)

    def seal():
        try:
            for _ in range(200):
                sealed.extend(aggregator.seal())
        except BaseException as error:  # pragma: no cover - asserted below
            errors.append(error)

    threads = [threading.Thread(target=observe), threading.Thread(target=seal)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    sealed.extend(aggregator.seal())

    assert errors == []
    assert sum(group.total for group in sealed) == 2000
    assert aggregator.dropped == 0


@pytest.mark.asyncio
async def test_v2_pull_metrics_uses_one_atomic_snapshot():
    stats = reporter(reportVersion=2)
    stats.v2_pull.snapshot = lambda: (b"body", "window-1")
    stats.v2_pull.render = lambda: (_ for _ in ()).throw(
        AssertionError("render must not be used by the HTTP handler"))

    response = await stats._metrics(SimpleNamespace(path="/metric"))

    assert response.body.endswith(b"body")
    assert response.headers["X-Polaris-Metrics-Window-ID"] == "window-1"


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


@pytest.mark.asyncio
async def test_v2_pull_close_publishes_active_window():
    stats = reporter(reportVersion=2)
    await stats.start(None)
    try:
        stats.report(call(tool_name="search", instance_type=MCP, method="tools/call",
                          http_status=200, delay_ns=1_000_000))
        await stats.close()
    finally:
        if stats.started:
            await stats.close()
    parsed = samples(stats.render(), V2_METRICS)
    assert find(parsed, "upstream_rq_total", callee_tool="search").value == 1
    assert stats.v2_pull.generation == 1


def test_v2_pull_apply_skips_failed_group_and_preserves_previous_snapshot(monkeypatch):
    stats = reporter(reportVersion=2)
    stats.report(call(tool_name="keep", instance_type=MCP, method="tools/call",
                      http_status=200, delay_ns=1_000_000))
    stats.aggregate_v2()
    first_generation = stats.v2_pull.generation

    gauge = stats.v2_pull.gauges["upstream_rq_total"]
    original_labels = gauge.labels

    def fail_keep(*args, **kwargs):
        if len(args) >= 4 and args[3] == "keep":
            raise RuntimeError("injected label failure")
        return original_labels(*args, **kwargs)

    monkeypatch.setattr(gauge, "labels", fail_keep)
    stats.report(call(tool_name="keep", instance_type=MCP, method="tools/call",
                      http_status=200, delay_ns=1_000_000))
    stats.report(call(tool_name="new", instance_type=MCP, method="tools/call",
                      http_status=200, delay_ns=1_000_000))
    groups, skipped = stats.aggregate_v2()

    assert groups == 2
    assert skipped == 1
    assert stats.v2_pull.generation == first_generation + 1
    parsed = samples(stats.render(), V2_METRICS)
    assert find(parsed, "upstream_rq_total", callee_tool="keep").value == 1
    assert find(parsed, "upstream_rq_total", callee_tool="new").value == 1

    # If every group fails, keep both the snapshot and its window ID unchanged.
    stats.report(call(tool_name="keep", instance_type=MCP, method="tools/call",
                      http_status=200, delay_ns=1_000_000))
    generation_before = stats.v2_pull.generation
    monkeypatch.setattr(gauge, "labels", lambda *a, **k: (_ for _ in ()).throw(
        RuntimeError("injected all-group failure")))
    _, skipped = stats.aggregate_v2()
    assert skipped == 1
    assert stats.v2_pull.generation == generation_before
    parsed = samples(stats.render(), V2_METRICS)
    assert find(parsed, "upstream_rq_total", callee_tool="keep").value == 1


def test_v1_default_report_ignores_tool_name_and_v2_fields():
    stats = reporter()
    stats.report(call(method="tools/call", tool_name="search", instance_type=MCP,
                      http_status=503, delay_ns=250_000))
    stats.aggregate()
    parsed = samples(stats.render())
    labels = parsed["upstream_rq_total"][0].labels
    assert labels["callee_method"] == "tools/call"
    assert labels["metric_name"] == "__NULL__"
    assert labels["callee_instance_type"] == "mcp"
    assert "callee_tool" not in labels
    assert "upstream_rq_4xx" not in parsed


def test_v1_keeps_delay_and_ignores_delay_ns():
    stats = reporter()
    stats.report(call(delay=12, delay_ns=1_500_000))
    stats.aggregate()
    parsed = samples(stats.render())
    assert find(parsed, "upstream_rq_timeout").value == 12
    assert find(parsed, "upstream_rq_max_timeout").value == 12
    assert find(parsed, "upstream_rq_min_timeout").value == 12


def test_v1_path_regex_runs_on_method_not_tool_name():
    stats = reporter(pathRegexList=[r"tools/.*"])
    stats.report(call(method="tools/call", tool_name="search", instance_type=MCP))
    stats.aggregate()
    labels = samples(stats.render())["upstream_rq_total"][0].labels
    assert labels["callee_method"] == "tools/.*"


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

    stats = reporter(type="push", reportVersion=2,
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

    stats = reporter(type="push", reportVersion=2,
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
        v1_samples = samples(v1_bodies[0])
        assert find(v1_samples, "upstream_rq_total", callee_method="/users/1").value == 1
        assert not any(
            name.startswith("polaris_stat_reporter_v2_") for name in v1_samples
        )
        push_self = samples(stats.render_v2_self_metrics())
        assert sum(len(items) for items in push_self.values()) == V2_PUSH_SELF_SERIES_COUNT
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

    stats = reporter(type="push", reportVersion=2,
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

    stats = reporter(type="push", reportVersion=2,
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


@pytest.mark.asyncio
async def test_v2_push_resolves_address_for_every_batch():
    received = []
    resolved = []

    async def accept(request):
        await request.read()
        received.append(request.path)
        return web.Response(status=202)

    runner = web.AppRunner(_push_app(accept))
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    address = f"127.0.0.1:{port}"

    stats = reporter(type="push", reportVersion=2, address=[address])
    stats.v2_push.initial_backoff = 0.01

    async def resolve():
        resolved.append(address)
        return address

    stats.v2_push._address_provider = resolve
    await stats.start(None)
    try:
        for completed_at in (60.0, 120.0):
            stats.report(call(tool_name="search", instance_type=MCP,
                              method="tools/call", http_status=200,
                              delay_ns=1_000_000, completed_at=completed_at))
        stats.v2_push.seal()
        deadline = time.monotonic() + 3
        while len(received) < 2 and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert len(received) == 2
    finally:
        await stats.close()
        await runner.cleanup()

    assert resolved == [address, address]


@pytest.mark.asyncio
async def test_v2_push_retry_exhaustion_unblocks_following_batches():
    attempts = {}

    async def accept(request):
        await request.read()
        batch_id = request.headers["X-Polaris-Metrics-Batch-ID"]
        attempts[batch_id] = attempts.get(batch_id, 0) + 1
        return web.Response(status=503 if batch_id == "bad" else 200)

    runner = web.AppRunner(_push_app(accept))
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    stats = reporter(type="push", reportVersion=2,
                     address=[f"127.0.0.1:{port}"])
    stats.v2_push.initial_backoff = 0.01
    stats.v2_push.max_backoff = 0.01
    stats.v2_push.max_retries = 1
    await stats.start(None)
    try:
        stats.v2_push.queues["mcp"].append(V2PushBatch("mcp", 60, "bad", b"metrics"))
        stats.v2_push.queues["mcp"].append(V2PushBatch("mcp", 120, "good", b"metrics"))
        stats.v2_push.wake["mcp"].set()
        deadline = time.monotonic() + 3
        while (stats.v2_push.queues["mcp"] or stats.v2_push.delivered < 1
               or stats.v2_push.retry_exhausted < 1) and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert not stats.v2_push.queues["mcp"]
        assert stats.v2_push.retry_exhausted == 1
        assert stats.v2_push.delivered == 1
        assert stats.v2_push.retries == 1
    finally:
        await stats.close()
        await runner.cleanup()

    assert attempts == {"bad": 2, "good": 1}


def test_v2_push_retry_delay_caps_the_exponent():
    stats = reporter(type="push", reportVersion=2,
                     address=["127.0.0.1:9091"])
    stats.v2_push.initial_backoff = 1.0
    stats.v2_push.max_backoff = 30.0
    assert stats.v2_push._retry_delay(1) == 1.0
    assert stats.v2_push._retry_delay(2) == 2.0
    assert stats.v2_push._retry_delay(6) == 30.0
    assert stats.v2_push._retry_delay(5000) == 30.0


def test_v2_force_seal_bypasses_queue_capacity():
    stats = reporter(type="push", reportVersion=2,
                     address=["127.0.0.1:9091"])
    stats.v2_push.queue_capacity = 1
    stats.v2_push.queues["mcp"].append(V2PushBatch("mcp", 0, "existing", b""))
    for completed_at in (60.0, 120.0):
        stats.report(call(tool_name="search", instance_type=MCP,
                          method="tools/call", http_status=200,
                          delay_ns=1_000_000, completed_at=completed_at))

    assert stats.v2_push.seal(force=True) == 2
    assert len(stats.v2_push.queues["mcp"]) == 3


@pytest.mark.asyncio
async def test_v2_push_close_is_idempotent_before_and_after_start():
    stats = reporter(type="push", reportVersion=2,
                     address=["127.0.0.1:9091"])
    stats.report(call(tool_name="search", instance_type=MCP,
                      method="tools/call", http_status=200,
                      delay_ns=1_000_000, completed_at=60.0))
    await stats.v2_push.close()
    await stats.v2_push.close()
    assert stats.v2_push.undelivered_on_close == 1
    assert stats.v2_aggregator.active_count() == 0

    started = reporter(type="push", reportVersion=2,
                       address=["127.0.0.1:9091"])
    await started.v2_push.start()
    await started.v2_push.close()
    await started.v2_push.close()
    assert started.v2_push._tasks == []
    assert started.v2_push.undelivered_on_close == 0


@pytest.mark.asyncio
async def test_reporter_close_before_start_reports_push_undelivered():
    stats = reporter(type="push", reportVersion=2,
                     address=["127.0.0.1:9091"])
    stats.report(call(tool_name="search", instance_type=MCP,
                      method="tools/call", http_status=200,
                      delay_ns=1_000_000, completed_at=60.0))
    await stats.close()
    assert stats.v2_push.undelivered_on_close == 1
    assert len(stats.v2_push.queues["mcp"]) == 1


@pytest.mark.asyncio
async def test_v2_push_close_does_not_misclassify_shutdown_retries():
    async def unavailable(request):
        await request.read()
        return web.Response(status=503)

    runner = web.AppRunner(_push_app(unavailable))
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    stats = reporter(type="push", reportVersion=2,
                     address=[f"127.0.0.1:{port}"])
    stats.session = ClientSession()
    stats.v2_push._started = True
    stats.v2_push.max_retries = 1
    stats.v2_push.shutdown_budget = 0.05
    batch = V2PushBatch("mcp", 60, "unfinished", b"metrics")
    batch.attempts = 1
    stats.v2_push.queues["mcp"].append(batch)
    try:
        await stats.close()
    finally:
        await runner.cleanup()

    assert stats.v2_push.retry_exhausted == 0
    assert stats.v2_push.retries == 0
    assert stats.v2_push.undelivered_on_close == 1
    assert list(stats.v2_push.queues["mcp"]) == [batch]


def test_v2_push_seal_encoding_failure_merges_back(monkeypatch):
    stats = reporter(type="push", reportVersion=2,
                     address=["127.0.0.1:9091"])
    stats.report(call(tool_name="search", instance_type=MCP,
                      method="tools/call", http_status=200,
                      delay_ns=1_000_000, completed_at=60.0))

    def fail_encode(_groups):
        raise UnicodeEncodeError("utf-8", "bad", 0, 1, "injected")

    monkeypatch.setattr(
        "polaris.plugin.stat_reporter.v2.encode_v2_push_body", fail_encode)
    assert stats.v2_push.seal() == 0
    assert stats.v2_push.queues["mcp"] == type(stats.v2_push.queues["mcp"])()
    assert stats.v2_aggregator.active_count() == 1
    assert stats.v2_push.encode_failed_groups == 1
    assert stats.v2_push.encode_failed_calls == 1


def test_v2_push_queue_full_merges_groups_back():
    stats = reporter(type="push", reportVersion=2,
                     address=["127.0.0.1:9091"])
    stats.v2_push.queue_capacity = 1
    stats.report(call(tool_name="search", instance_type=MCP, method="tools/call",
                      http_status=200, delay_ns=1_000_000, completed_at=60.0))
    stats.report(call(tool_name="search", instance_type=MCP, method="tools/call",
                      http_status=200, delay_ns=1_000_000, completed_at=120.0))
    stats.v2_push.queues["mcp"].append(
        V2PushBatch("mcp", 0, "existing", b""))
    stats.v2_push.seal()
    assert stats.v2_push.queue_full_merges == 2
    assert stats.v2_aggregator.merge_back_dropped_groups == 0
    assert stats.v2_aggregator.merge_back_dropped_calls == 0
    assert stats.v2_aggregator.active_count() == 2
    active = stats.v2_aggregator.seal()
    assert sorted(group.total for group in active) == [1, 1]


def test_v2_merge_back_capacity_drop_is_counted_separately():
    aggregator = V2WindowAggregator(capacity=1)
    first = call(tool_name="search", instance_type=MCP, method="tools/call",
                 http_status=200, delay_ns=1_000_000, completed_at=60.0)
    second = call(tool_name="lookup", instance_type=MCP, method="tools/call",
                  http_status=200, delay_ns=2_000_000, completed_at=60.0)
    first_labels = build_v2_labels(first)
    second_labels = build_v2_labels(second)
    assert aggregator.observe(first, first_labels)
    sealed = aggregator.seal()
    assert aggregator.observe(second, second_labels)

    assert aggregator.merge_back(sealed) == (1, 1)
    assert aggregator.dropped == 0
    assert aggregator.merge_back_dropped_groups == 1
    assert aggregator.merge_back_dropped_calls == 1
    assert aggregator.active_count() == 1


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

    stats = reporter(type="push", reportVersion=2,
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
