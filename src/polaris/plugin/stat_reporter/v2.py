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

"""v2 service call metrics: window aggregation, Pull snapshots and Push batches."""

import asyncio
import math
import time
from collections import deque
from threading import RLock
from urllib.parse import quote, urlsplit, urlunsplit

from aiohttp import ClientTimeout
from prometheus_client import CollectorRegistry, Gauge, generate_latest

from polaris.pkg.model.service import InstanceType, RetStatus

NULL = "__NULL__"
V2_INSTANCE_TYPE_AGENT = "agent"
V2_INSTANCE_TYPE_UNKNOWN = "unknown"

V2_METRICS = (
    "upstream_rq_total",
    "upstream_rq_success",
    "upstream_rq_4xx",
    "upstream_rq_5xx",
    "upstream_rq_timeout",
    "upstream_rq_max_timeout",
    "upstream_rq_min_timeout",
)

V2_METRIC_HELP = {
    "upstream_rq_total": "total of request per window",
    "upstream_rq_success": "total of success request per window",
    "upstream_rq_4xx": "total of request with HTTP status 400-499 per window",
    "upstream_rq_5xx": "total of request with HTTP status 500-599 per window",
    "upstream_rq_timeout": "total of request delay per window",
    "upstream_rq_max_timeout": "maximum request delay per window",
    "upstream_rq_min_timeout": "minimum request delay per window",
}

V2_BASE_LABELS = (
    "callee_namespace",
    "callee_service",
    "callee_method",
    "callee_tool",
    "callee_instance",
    "callee_instance_type",
    "callee_result_code",
    "callee_result",
    "caller_labels",
    "caller_namespace",
    "caller_service",
    "caller_ip",
)
V2_PULL_LABELS = V2_BASE_LABELS + ("metric_name",)
V2_PUSH_LABELS = tuple(
    name for name in V2_BASE_LABELS if name != "callee_instance_type"
)

# One table owns alias normalization and v2 Push routing. Unknown values stay
# explicit instead of silently becoming microservice metrics.
V2_INSTANCE_TYPE_RULES = {
    InstanceType.MICROSERVICE: (InstanceType.MICROSERVICE, False),
    InstanceType.MCP: (InstanceType.MCP, True),
    InstanceType.A2A: (V2_INSTANCE_TYPE_AGENT, True),
    InstanceType.AGENT: (V2_INSTANCE_TYPE_AGENT, True),
    InstanceType.LANGGRAPH: (InstanceType.MICROSERVICE, False),
}
V2_PUSH_INSTANCE_TYPES = tuple(dict.fromkeys(
    normalized for normalized, push in V2_INSTANCE_TYPE_RULES.values() if push
))

V2_WINDOW_CAPACITY = 1024
V2_PUSH_QUEUE_CAPACITY = 64
V2_PUSH_REQUEST_TIMEOUT_SECONDS = 5.0
V2_PUSH_INITIAL_BACKOFF_SECONDS = 1.0
V2_PUSH_MAX_BACKOFF_SECONDS = 30.0
V2_PUSH_MAX_RETRIES = 8
V2_PUSH_MAX_BACKOFF_EXPONENT = 30
V2_PUSH_SHUTDOWN_BUDGET_SECONDS = 5.0
V2_PUSH_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

V2_HEADER_VERSION = "X-Polaris-Metrics-Version"
V2_HEADER_SDK_CONTEXT_ID = "X-Polaris-Metrics-SDK-Context-ID"
V2_HEADER_BATCH_ID = "X-Polaris-Metrics-Batch-ID"
V2_HEADER_COMPLETED_MINUTE = "X-Polaris-Metrics-Completed-Minute"

PULL_WINDOW_ID_HEADER = "X-Polaris-Metrics-Window-ID"


def normalize_v2_instance_type(instance_type) -> str:
    """Map a public instance type to the v2 metric dimension."""
    value = instance_type.strip().lower() if isinstance(instance_type, str) else ""
    rule = V2_INSTANCE_TYPE_RULES.get(value)
    return rule[0] if rule is not None else V2_INSTANCE_TYPE_UNKNOWN


def v2_ret_code(result) -> int:
    """Derive the cross-repository v2 result code from status and HTTP code."""
    if result.get_ret_status() == RetStatus.RetSuccess:
        return 0
    http_status = result.http_status
    if type(http_status) is int and 400 <= http_status <= 599:
        return http_status
    return -1


def v2_ret_code_mismatch(result) -> bool:
    """Whether an explicitly supplied result code disagrees with the v2 rule."""
    raw = result.get_ret_code()
    return raw is not None and raw != v2_ret_code(result)


def _stringify(value) -> str:
    if value is None:
        return NULL
    if isinstance(value, str):
        return value
    return str(value)


def build_v2_labels(result, default_ip=None):
    """Return the v2 label map for a call result, or None for invalid UTF-8."""
    caller = result.caller_service
    ip = result.caller_ip if result.caller_ip is not None else default_ip
    raw = {
        "callee_namespace": result.get_namespace(),
        "callee_service": result.get_service(),
        "callee_method": result.get_method() or "",
        "callee_tool": result.get_tool_name() or "",
        "callee_instance": f"{result.get_host()}:{result.get_port()}",
        "callee_instance_type": normalize_v2_instance_type(result.instance_type),
        "callee_result_code": v2_ret_code(result),
        "callee_result": RetStatus.descriptions.get(result.get_ret_status(), "unknown"),
        "caller_labels": result.labels,
        "caller_namespace": caller.get_namespace() if caller else None,
        "caller_service": caller.get_service() if caller else None,
        "caller_ip": ip,
    }
    labels = {}
    for key, value in raw.items():
        text = _stringify(value)
        try:
            text.encode("utf-8")
        except UnicodeEncodeError:
            return None
        labels[key] = text
    return labels


def _valid_unix_seconds(value) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
        and value >= 0
    )


def v2_completed_minute(completed_at, now=None):
    """Return the UTC minute start in Unix seconds for a completion time."""
    value = completed_at
    if value is None:
        value = time.time() if now is None else now
    if not _valid_unix_seconds(value):
        raise ValueError("completed_at must be nonnegative finite Unix seconds")
    return int(value // 60) * 60


def v2_duration_ns(result):
    """Return a valid duration sample in nanoseconds, or None when missing."""
    delay_ns = result.delay_ns
    if delay_ns is not None:
        if type(delay_ns) is int and delay_ns >= 0:
            return delay_ns
        raise ValueError("delay_ns must be nonnegative integer nanoseconds")
    delay = result.delay
    if delay is not None:
        if type(delay) is int and delay >= 0:
            return delay * 1_000_000
        raise ValueError("delay must be nonnegative integer milliseconds")
    return None


class V2Group:
    """One label group's counts and duration aggregates for the current window."""

    __slots__ = ("labels", "instance_type", "minute", "total", "success",
                 "status_4xx", "status_5xx", "duration_count", "sum_ns",
                 "max_ns", "min_ns")

    def __init__(self, labels, minute=0):
        self.labels = dict(labels)
        self.instance_type = labels["callee_instance_type"]
        self.minute = minute
        self.total = 0
        self.success = 0
        self.status_4xx = 0
        self.status_5xx = 0
        self.duration_count = 0
        self.sum_ns = 0
        self.max_ns = 0
        self.min_ns = 0

    def values(self):
        values = {
            "upstream_rq_total": self.total,
            "upstream_rq_success": self.success,
            "upstream_rq_4xx": self.status_4xx,
            "upstream_rq_5xx": self.status_5xx,
            "upstream_rq_timeout": self.sum_ns / 1_000_000,
        }
        if self.duration_count > 0:
            values["upstream_rq_max_timeout"] = self.max_ns / 1_000_000
            values["upstream_rq_min_timeout"] = self.min_ns / 1_000_000
        return values

    def add(self, other):
        self.total += other.total
        self.success += other.success
        self.status_4xx += other.status_4xx
        self.status_5xx += other.status_5xx
        if other.duration_count <= 0:
            return
        if self.duration_count <= 0:
            self.max_ns = other.max_ns
            self.min_ns = other.min_ns
        else:
            self.max_ns = max(self.max_ns, other.max_ns)
            self.min_ns = min(self.min_ns, other.min_ns)
        self.duration_count += other.duration_count
        self.sum_ns += other.sum_ns


class V2WindowAggregator:
    """Aggregate v2 metrics by normalized instance type and label group."""

    def __init__(self, capacity=V2_WINDOW_CAPACITY, partition_by_minute=False):
        if type(capacity) is not int or capacity <= 0:
            raise ValueError("capacity must be a positive integer")
        self.capacity = capacity
        self.partition_by_minute = bool(partition_by_minute)
        self.lock = RLock()
        self.windows = {}
        self.counts = {}
        self.dropped = 0
        self.merge_back_dropped_groups = 0
        self.merge_back_dropped_calls = 0

    def _key(self, instance_type, minute, labels):
        return (instance_type, minute,
                tuple(labels[name] for name in V2_BASE_LABELS))

    def observe(self, result, labels, now=None) -> bool:
        """Record one logical call. Returns False when the group was dropped."""
        instance_type = labels["callee_instance_type"]
        minute = (v2_completed_minute(result.completed_at, now)
                  if self.partition_by_minute else 0)
        key = self._key(instance_type, minute, labels)
        duration_ns = v2_duration_ns(result)
        http_status = result.http_status if type(result.http_status) is int else 0
        with self.lock:
            group = self.windows.get(key)
            if group is None:
                if self.counts.get(instance_type, 0) >= self.capacity:
                    self.dropped += 1
                    return False
                group = V2Group(labels, minute)
                self.windows[key] = group
                self.counts[instance_type] = self.counts.get(instance_type, 0) + 1
            group.total += 1
            if result.get_ret_status() == RetStatus.RetSuccess:
                group.success += 1
            if 400 <= http_status <= 499:
                group.status_4xx += 1
            elif 500 <= http_status <= 599:
                group.status_5xx += 1
            if duration_ns is not None:
                group.duration_count += 1
                group.sum_ns += duration_ns
                if group.duration_count == 1:
                    group.max_ns = duration_ns
                    group.min_ns = duration_ns
                else:
                    if duration_ns > group.max_ns:
                        group.max_ns = duration_ns
                    if duration_ns < group.min_ns:
                        group.min_ns = duration_ns
        return True

    def seal(self):
        """Take the sealed snapshot and start a fresh window."""
        with self.lock:
            groups = list(self.windows.values())
            self.windows = {}
            self.counts = {}
        return groups

    def merge_back(self, groups) -> tuple[int, int]:
        """Return sealed groups to the active window when a Push queue is full."""
        dropped_groups = 0
        dropped_calls = 0
        for group in groups:
            key = self._key(group.instance_type, group.minute, group.labels)
            with self.lock:
                existing = self.windows.get(key)
                if existing is None:
                    if self.counts.get(group.instance_type, 0) >= self.capacity:
                        dropped_groups += 1
                        dropped_calls += group.total
                        self.merge_back_dropped_groups += 1
                        self.merge_back_dropped_calls += group.total
                        continue
                    existing = V2Group(group.labels, group.minute)
                    self.windows[key] = existing
                    self.counts[group.instance_type] = \
                        self.counts.get(group.instance_type, 0) + 1
                existing.add(group)
        return dropped_groups, dropped_calls

    def active_count(self) -> int:
        with self.lock:
            return len(self.windows)

    def stats(self) -> dict:
        with self.lock:
            return {
                "active_groups": len(self.windows),
                "dropped_observations": self.dropped,
                "merge_back_dropped_groups": self.merge_back_dropped_groups,
                "merge_back_dropped_calls": self.merge_back_dropped_calls,
            }


class V2PullExporter:
    """Publish sealed v2 windows as seven Gauge families for Pull scraping."""

    def __init__(self):
        self.lock = RLock()
        self.registry = CollectorRegistry()
        self.gauges = {
            name: Gauge(name, V2_METRIC_HELP[name], V2_PULL_LABELS,
                        registry=self.registry)
            for name in V2_METRICS
        }
        self.exported = {}
        self.started_at_ns = time.time_ns()
        self.generation = 0

    def apply(self, groups) -> int:
        skipped = 0
        with self.lock:
            self.generation += 1
            current = {}
            for group in groups:
                label_values = tuple(group.labels[name]
                                     for name in V2_BASE_LABELS)
                for name, value in group.values().items():
                    values_with_name = label_values + (name,)
                    try:
                        self.gauges[name].labels(*values_with_name).set(value)
                    except Exception:
                        skipped += 1
                        continue
                    current[(name, values_with_name)] = values_with_name
            for key, values_with_name in list(self.exported.items()):
                if key in current:
                    continue
                self.gauges[key[0]].remove(*values_with_name)
            self.exported = current
        return skipped

    def render(self):
        with self.lock:
            return generate_latest(self.registry)

    def window_id(self) -> str:
        with self.lock:
            return f"{self.started_at_ns}-{self.generation}"

    def snapshot(self) -> tuple[bytes, str]:
        """Return one body and its matching window ID under a single lock."""
        with self.lock:
            return generate_latest(self.registry), f"{self.started_at_ns}-{self.generation}"


def encode_v2_push_body(groups) -> bytes:
    """Serialize one sealed partition into Prometheus 0.0.4 Gauge text."""
    registry = CollectorRegistry()
    gauges = {
        name: Gauge(name, V2_METRIC_HELP[name], V2_PUSH_LABELS,
                    registry=registry)
        for name in V2_METRICS
    }
    for group in groups:
        label_values = tuple(group.labels[name] for name in V2_PUSH_LABELS)
        for name, value in group.values().items():
            gauges[name].labels(*label_values).set(value)
    return generate_latest(registry)


V2_SELF_METRIC_HELP = {
    "polaris_stat_reporter_v2_active_groups": "active v2 metric groups",
    "polaris_stat_reporter_v2_dropped_observations": "observations dropped at window capacity",
    "polaris_stat_reporter_v2_merge_back_dropped_groups": "sealed groups dropped while merging back",
    "polaris_stat_reporter_v2_merge_back_dropped_calls": "calls in sealed groups dropped while merging back",
    "polaris_stat_reporter_v2_invalid_results": "results rejected by v2 validation",
    "polaris_stat_reporter_v2_ret_code_mismatches": "supplied result codes replaced by the v2 rule",
    "polaris_stat_reporter_v2_push_delivered_batches": "v2 Push batches accepted by the gateway",
    "polaris_stat_reporter_v2_push_rejected_batches": "v2 Push batches rejected without retry",
    "polaris_stat_reporter_v2_push_retry_exhausted_batches": "v2 Push batches dropped after retry exhaustion",
    "polaris_stat_reporter_v2_push_retries": "v2 Push retry attempts scheduled",
    "polaris_stat_reporter_v2_push_queue_full_merges": "partitions merged back because a Push queue was full",
    "polaris_stat_reporter_v2_push_undelivered_batches": "v2 Push batches left after shutdown",
    "polaris_stat_reporter_v2_window_capacity": "configured active-group capacity",
    "polaris_stat_reporter_v2_interval_seconds": "configured v2 window interval",
    "polaris_stat_reporter_v2_push_queue_capacity": "configured Push queue capacity",
    "polaris_stat_reporter_v2_push_request_timeout_seconds": "configured Push request timeout",
    "polaris_stat_reporter_v2_push_initial_backoff_seconds": "configured initial Push backoff",
    "polaris_stat_reporter_v2_push_max_backoff_seconds": "configured maximum Push backoff",
    "polaris_stat_reporter_v2_push_max_retries": "configured retries after the initial Push attempt",
    "polaris_stat_reporter_v2_push_shutdown_budget_seconds": "configured shutdown flush budget",
}


class V2SelfMetrics:
    """Expose v2 reporter health without changing the call-metric contract."""

    def __init__(self, registry):
        self.gauges = {
            name: Gauge(name, description, registry=registry)
            for name, description in V2_SELF_METRIC_HELP.items()
        }
        self.queue_depth = Gauge(
            "polaris_stat_reporter_v2_push_queue_depth",
            "queued v2 Push batches by instance type",
            ("instance_type",),
            registry=registry,
        )

    def update(self, *, aggregator, push, invalid_results, ret_code_mismatches, config):
        values = {
            "polaris_stat_reporter_v2_active_groups": aggregator.active_count(),
            "polaris_stat_reporter_v2_dropped_observations": aggregator.dropped,
            "polaris_stat_reporter_v2_merge_back_dropped_groups":
                aggregator.merge_back_dropped_groups,
            "polaris_stat_reporter_v2_merge_back_dropped_calls":
                aggregator.merge_back_dropped_calls,
            "polaris_stat_reporter_v2_invalid_results": invalid_results,
            "polaris_stat_reporter_v2_ret_code_mismatches": ret_code_mismatches,
            "polaris_stat_reporter_v2_push_delivered_batches":
                push.delivered if push is not None else 0,
            "polaris_stat_reporter_v2_push_rejected_batches":
                push.rejected if push is not None else 0,
            "polaris_stat_reporter_v2_push_retry_exhausted_batches":
                push.retry_exhausted if push is not None else 0,
            "polaris_stat_reporter_v2_push_retries":
                push.retries if push is not None else 0,
            "polaris_stat_reporter_v2_push_queue_full_merges":
                push.queue_full_merges if push is not None else 0,
            "polaris_stat_reporter_v2_push_undelivered_batches":
                push.undelivered_on_close if push is not None else 0,
            "polaris_stat_reporter_v2_window_capacity": config.window_capacity,
            "polaris_stat_reporter_v2_interval_seconds": config.interval / 1000,
            "polaris_stat_reporter_v2_push_queue_capacity": config.push_queue_capacity,
            "polaris_stat_reporter_v2_push_request_timeout_seconds":
                config.push_request_timeout / 1000,
            "polaris_stat_reporter_v2_push_initial_backoff_seconds":
                config.push_initial_backoff / 1000,
            "polaris_stat_reporter_v2_push_max_backoff_seconds":
                config.push_max_backoff / 1000,
            "polaris_stat_reporter_v2_push_max_retries": config.push_max_retries,
            "polaris_stat_reporter_v2_push_shutdown_budget_seconds":
                config.push_shutdown_budget / 1000,
        }
        for name, value in values.items():
            self.gauges[name].set(value)
        for instance_type in V2_PUSH_INSTANCE_TYPES:
            queue = push.queues.get(instance_type) if push is not None else None
            self.queue_depth.labels(instance_type).set(len(queue) if queue else 0)


class V2PushBatch:
    __slots__ = ("instance_type", "minute", "batch_id", "body", "attempts")

    def __init__(self, instance_type, minute, batch_id, body):
        self.instance_type = instance_type
        self.minute = minute
        self.batch_id = batch_id
        self.body = body
        self.attempts = 0


class V2PushManager:
    """Seal v2 windows into immutable batches and deliver them per type."""

    def __init__(self, reporter, aggregator, *, client_id, interval_ms,
                 queue_capacity=V2_PUSH_QUEUE_CAPACITY,
                 request_timeout=V2_PUSH_REQUEST_TIMEOUT_SECONDS,
                 initial_backoff=V2_PUSH_INITIAL_BACKOFF_SECONDS,
                 max_backoff=V2_PUSH_MAX_BACKOFF_SECONDS,
                 max_retries=V2_PUSH_MAX_RETRIES,
                 shutdown_budget=V2_PUSH_SHUTDOWN_BUDGET_SECONDS,
                 address_provider=None, target_builder=None,
                 session_provider=None, logger=None):
        self.reporter = reporter
        self.aggregator = aggregator
        self.client_id = client_id
        self.interval = max(0.001, interval_ms / 1000.0)
        self.queue_capacity = queue_capacity
        self.request_timeout = request_timeout
        self.initial_backoff = initial_backoff
        self.max_backoff = max_backoff
        self.max_retries = max_retries
        self.shutdown_budget = shutdown_budget
        self.queues = {name: deque() for name in V2_PUSH_INSTANCE_TYPES}
        self.wake = {name: asyncio.Event() for name in V2_PUSH_INSTANCE_TYPES}
        self._tasks = []
        self._started = False
        self._closed = False
        self._sequence = 0
        self._last_warn = {}
        self.logger = logger or reporter.logger
        self._address_provider = address_provider or reporter._address
        self._target_builder = target_builder or self._default_target_url
        self._session_provider = session_provider or (lambda: reporter.session)
        self.started_at_ns = time.time_ns()
        self.delivered = 0
        self.rejected = 0
        self.retries = 0
        self.retry_exhausted = 0
        self.queue_full_merges = 0
        self.undelivered_on_close = 0

    @property
    def started(self) -> bool:
        return self._started

    def _log_throttled(self, key, message, *args):
        now = time.monotonic()
        if now - self._last_warn.get(key, 0.0) >= 30.0:
            self._last_warn[key] = now
            self.logger.warning(message, *args)

    def _retry_delay(self, failed_attempts) -> float:
        exponent = min(max(failed_attempts - 1, 0), V2_PUSH_MAX_BACKOFF_EXPONENT)
        return min(self.max_backoff, self.initial_backoff * (2 ** exponent))

    def _record_retry(self, batch, instance_type) -> bool:
        """Count one failed attempt and report whether another retry is allowed."""
        batch.attempts += 1
        if batch.attempts > self.max_retries:
            self.retry_exhausted += 1
            self._log_throttled(
                ("retry-exhausted", instance_type),
                "[metrics][push-v2] dropped batch=%s type=%s after %d failed attempts",
                batch.batch_id, instance_type, batch.attempts,
            )
            return False
        self.retries += 1
        return True

    def stats(self) -> dict:
        return {
            "delivered": self.delivered,
            "rejected": self.rejected,
            "retries": self.retries,
            "retry_exhausted": self.retry_exhausted,
            "queue_full_merges": self.queue_full_merges,
            "undelivered_on_close": self.undelivered_on_close,
            "queue_depth": {
                name: len(queue) for name, queue in self.queues.items()
            },
        }

    async def start(self):
        if self._started or self._closed:
            return
        self._started = True
        self._tasks = [asyncio.create_task(self._seal_loop(),
                                           name="polaris-v2-seal")]
        for instance_type in V2_PUSH_INSTANCE_TYPES:
            self._tasks.append(asyncio.create_task(
                self._send_loop(instance_type),
                name=f"polaris-v2-push-{instance_type}"))

    async def _seal_loop(self):
        while not self._closed:
            await asyncio.sleep(self.interval)
            try:
                self.seal()
            except Exception as error:
                self.logger.warning(
                    "[metrics][push-v2] seal failed: %s", error)

    def seal(self, force=False) -> int:
        """Seal the active window and enqueue one batch per (type, minute)."""
        groups = self.aggregator.seal()
        if not groups:
            return 0
        partitions = {}
        for group in groups:
            partitions.setdefault((group.instance_type, group.minute), []).append(group)
        enqueued = 0
        for (instance_type, minute), members in partitions.items():
            queue = self.queues.get(instance_type)
            if queue is None:
                dropped_groups, dropped_calls = self.aggregator.merge_back(members)
                self._log_throttled(
                    ("missing-queue", instance_type),
                    "[metrics][push-v2] no queue for type=%s; merged=%d droppedGroups=%d droppedCalls=%d",
                    instance_type, len(members) - dropped_groups,
                    dropped_groups, dropped_calls,
                )
                continue
            if not force and len(queue) >= self.queue_capacity:
                self.queue_full_merges += 1
                dropped_groups, dropped_calls = self.aggregator.merge_back(members)
                self._log_throttled(
                    ("queue-full", instance_type),
                    "[metrics][push-v2] queue full; merging %d groups back type=%s capacity=%d",
                    len(members), instance_type, self.queue_capacity,
                )
                if dropped_groups:
                    self._log_throttled(
                        ("merge-back-drop", instance_type),
                        "[metrics][push-v2] merge-back lost groups=%d calls=%d type=%s",
                        dropped_groups, dropped_calls, instance_type,
                    )
                continue
            self._sequence += 1
            batch = V2PushBatch(
                instance_type, minute,
                f"{self.started_at_ns}-{self._sequence}",
                encode_v2_push_body(members),
            )
            queue.append(batch)
            self.wake[instance_type].set()
            enqueued += 1
        return enqueued

    async def _send_loop(self, instance_type):
        queue = self.queues[instance_type]
        wake = self.wake[instance_type]
        while not self._closed:
            if not queue:
                wake.clear()
                try:
                    await asyncio.wait_for(wake.wait(), timeout=0.5)
                except asyncio.TimeoutError:
                    pass
                continue
            batch = queue[0]
            outcome = await self._send_batch(batch)
            if outcome == "ok":
                queue.popleft()
                self.delivered += 1
                self.logger.debug(
                    "[metrics][push-v2] delivered batch=%s type=%s minute=%d",
                    batch.batch_id, instance_type, batch.minute,
                )
            elif outcome == "drop":
                queue.popleft()
                self.rejected += 1
            else:
                if not self._record_retry(batch, instance_type):
                    queue.popleft()
                    continue
                await asyncio.sleep(self._retry_delay(batch.attempts))

    def _default_target_url(self, address, instance_type) -> str:
        url = urlsplit(address if "://" in address else f"http://{address}")
        override_host = self.reporter.config.override_host
        if override_host:
            host = override_host
            netloc = f"[{host}]" if ":" in host else host
            if url.port:
                netloc += f":{url.port}"
            url = url._replace(netloc=netloc)
        path = url.path.rstrip("/") + (
            "/metrics/job/polaris-client/callee_instance_type/"
            + quote(instance_type, safe="")
        )
        return urlunsplit(url._replace(path=path, query=""))

    async def _send_batch(self, batch, timeout=None) -> str:
        try:
            # Resolve for every attempt so explicit address lists and
            # discovery both retain v1's load-balancing and failover behavior.
            address = await self._address_provider()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self._log_throttled(
                ("address", batch.instance_type),
                "[metrics][push-v2] pushgateway address unavailable type=%s: %s",
                batch.instance_type, error,
            )
            return "retry"
        try:
            target = self._target_builder(address, batch.instance_type)
        except Exception as error:
            self._log_throttled(
                ("target", batch.instance_type),
                "[metrics][push-v2] target build failed type=%s: %s",
                batch.instance_type, error,
            )
            return "retry"
        headers = {
            "Content-Type": V2_PUSH_CONTENT_TYPE,
            V2_HEADER_VERSION: "2",
            V2_HEADER_SDK_CONTEXT_ID: self.client_id,
            V2_HEADER_BATCH_ID: batch.batch_id,
            V2_HEADER_COMPLETED_MINUTE: str(batch.minute),
        }
        request_timeout = self.request_timeout if timeout is None else max(
            0.05, min(self.request_timeout, timeout))
        try:
            session = self._session_provider()
        except Exception as error:
            self._log_throttled(
                ("session", batch.instance_type),
                "[metrics][push-v2] HTTP session unavailable type=%s batch=%s: %s",
                batch.instance_type, batch.batch_id, error,
            )
            return "retry"
        if session is None:
            self._log_throttled(
                ("session", batch.instance_type),
                "[metrics][push-v2] HTTP session unavailable type=%s batch=%s",
                batch.instance_type, batch.batch_id,
            )
            return "retry"
        try:
            async with session.put(
                target, data=batch.body, headers=headers,
                timeout=ClientTimeout(total=request_timeout),
                allow_redirects=False,
            ) as response:
                await response.read()
                status = response.status
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self._log_throttled(
                ("transport", batch.instance_type),
                "[metrics][push-v2] transport error type=%s batch=%s: %s",
                batch.instance_type, batch.batch_id, error,
            )
            return "retry"
        if status in (200, 202):
            return "ok"
        if 300 <= status < 400:
            self._log_throttled(
                ("redirect", batch.instance_type),
                "[metrics][push-v2] redirect not followed type=%s status=%d",
                batch.instance_type, status,
            )
            return "retry"
        if status in (408, 425, 429) or 500 <= status <= 599:
            self._log_throttled(
                ("status", batch.instance_type, status),
                "[metrics][push-v2] retryable status type=%s status=%d batch=%s",
                batch.instance_type, status, batch.batch_id,
            )
            return "retry"
        if 400 <= status < 500:
            self._log_throttled(
                ("reject", batch.instance_type, status),
                "[metrics][push-v2] rejected batch=%s type=%s status=%d",
                batch.batch_id, batch.instance_type, status,
            )
            return "drop"
        return "retry"

    def _finish_close(self):
        undelivered = sum(len(queue) for queue in self.queues.values())
        self.undelivered_on_close = undelivered
        active = self.aggregator.active_count()
        if undelivered or active:
            self.logger.warning(
                "[metrics][push-v2] shutdown incomplete batches=%d activeGroups=%d",
                undelivered, active,
            )
        else:
            self.logger.debug("[metrics][push-v2] shutdown complete")

    async def close(self):
        """Stop workers, seal remaining groups and attempt a bounded flush."""
        if self._closed:
            return
        self._closed = True
        tasks, self._tasks = self._tasks, []
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        try:
            self.seal(force=True)
        except Exception as error:
            self.logger.warning(
                "[metrics][push-v2] shutdown seal failed: %s", error)
        if not self._started:
            # No worker or HTTP session was started, so retain sealed batches
            # for inspection instead of spinning through the shutdown budget.
            self._finish_close()
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.shutdown_budget
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            pending = False
            for instance_type in V2_PUSH_INSTANCE_TYPES:
                queue = self.queues[instance_type]
                if not queue:
                    continue
                batch = queue[0]
                outcome = await self._send_batch(batch, timeout=remaining)
                if outcome == "ok":
                    queue.popleft()
                    self.delivered += 1
                elif outcome == "drop":
                    queue.popleft()
                    self.rejected += 1
                else:
                    if self._record_retry(batch, instance_type):
                        pending = True
                    else:
                        queue.popleft()
            if not pending:
                break
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            await asyncio.sleep(min(0.2, remaining))
        self._finish_close()
