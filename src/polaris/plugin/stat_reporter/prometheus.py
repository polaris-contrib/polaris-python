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

"""Java-compatible period gauges and Prometheus pull / Pushgateway export."""

import asyncio
import gzip
import random
import re
import time
from threading import RLock
from urllib.parse import quote, urlsplit, urlunsplit

from aiohttp import ClientSession, ClientTimeout, web
from prometheus_client import CollectorRegistry, Gauge, generate_latest
from prometheus_client.exposition import CONTENT_TYPE_LATEST

from polaris.pkg.model.error import ErrorCode, SDKError
from polaris.pkg.config import stat_reporter as stat_reporter_config
from polaris.pkg.model.service import GetOneInstanceRequest, RetStatus
from polaris.plugin_manager import PluginType, register_plugin
from .base import BaseStatReporter
from .v2 import (
    V2_PUSH_INSTANCE_TYPES,
    V2PullExporter,
    V2PushManager,
    V2SelfMetrics,
    V2WindowAggregator,
    build_v2_labels,
    normalize_v2_instance_type,
    v2_ret_code,
    v2_ret_code_mismatch,
)

LABELS = ("callee_namespace", "callee_service", "callee_method", "callee_instance",
          "callee_instance_type", "callee_result_code", "callee_result", "caller_labels",
          "caller_namespace", "caller_service", "caller_ip", "metric_name")
METRICS = {
    "upstream_rq_total": "total of request per period",
    "upstream_rq_success": "total of success request per period",
    "upstream_rq_timeout": "total of request delay per period",
    "upstream_rq_max_timeout": "maximum request delay per period",
    "upstream_rq_min_timeout": "minimum request delay per period",
}
PULL_INTERVAL_SECONDS = 30
REVISION_LOG_INTERVAL_SECONDS = 30 * 60
PUSH_ERROR_LOG_INTERVAL_SECONDS = 30
NULL = "__NULL__"


@register_plugin(PluginType.STAT_REPORTER, "prometheus")
class PrometheusReporter(BaseStatReporter):
    """Own independent metrics, HTTP listener and push task for one context."""

    def __init__(self, init_ctx):
        self.global_config = init_ctx.config.get_global()
        self.config = self.global_config.get_stat_reporter().get_prometheus()
        self.enabled = self.global_config.get_stat_reporter().is_enable()
        self.client_id = init_ctx.value_ctx.get_client_id()
        from polaris.api.log import get_logger
        self.logger = init_ctx.logger.get_logger("statReport") if init_ctx.logger else get_logger("statReport")
        self.registry = CollectorRegistry()
        self.gauges = {name: Gauge(name, description, LABELS, registry=self.registry)
                       for name, description in METRICS.items()}
        self.lock = RLock()
        self.period = 0
        self.values = {}
        self.task = None
        self.runner = None
        self._admin_server = None
        self.session = None
        self.push_count = 0
        self._port = None
        self._reported_port = None
        self.engine = None
        self.closed = False
        self.started = False
        self.random = random.Random()
        self.push_lock = asyncio.Lock()
        self.pushing = False
        self._last_pull_revision_log = None
        self._last_push_revision_log = None
        self._last_push_error = ""
        self._last_push_error_log = 0.0
        self.report_version = self.config.report_version
        self.v2_aggregator = None
        self.v2_pull = None
        self.v2_push = None
        self.v2_self = None
        self.v2_invalid_results = 0
        self.v2_ret_code_mismatches = 0
        self._v2_last_drop_log = {}
        self._v2_last_ret_code_log = 0.0
        if self.report_version == 2:
            self.v2_aggregator = V2WindowAggregator(
                capacity=self.config.window_capacity,
                partition_by_minute=self.config.type == "push")
            if self.config.type == "pull":
                self.v2_pull = V2PullExporter()
            else:
                self.v2_push = V2PushManager(
                    self,
                    self.v2_aggregator,
                    client_id=self.client_id,
                    interval_ms=self.config.interval,
                    queue_capacity=self.config.push_queue_capacity,
                    request_timeout=self.config.push_request_timeout / 1000,
                    initial_backoff=self.config.push_initial_backoff / 1000,
                    max_backoff=self.config.push_max_backoff / 1000,
                    max_retries=self.config.push_max_retries,
                    shutdown_budget=self.config.push_shutdown_budget / 1000,
                    address_provider=self._address,
                    target_builder=self._v2_target_url,
                    session_provider=lambda: self.session,
                    logger=self.logger,
                )
            self.v2_self = V2SelfMetrics(
                push_enabled=self.v2_push is not None,
            )

    @property
    def port(self):
        """Return the shared admin port when mounted, otherwise the private one."""
        return self._admin_server.port if self._admin_server is not None else self._port

    def _is_v2_result(self, result):
        if self.config.type == "pull":
            return True
        return normalize_v2_instance_type(result.instance_type) in V2_PUSH_INSTANCE_TYPES

    def _report_v2(self, result):
        try:
            result.validate()
        except (SDKError, ValueError, OverflowError) as error:
            self.v2_invalid_results += 1
            self._log_v2_drop(f"invalid result: {error}", key="invalid-result")
            return
        if v2_ret_code_mismatch(result):
            self.v2_ret_code_mismatches += 1
            now = time.monotonic()
            if now - self._v2_last_ret_code_log >= 30.0:
                self._v2_last_ret_code_log = now
                self.logger.warning(
                    "[metrics][v2] normalized retCode raw=%s derived=%s service=%s",
                    result.get_ret_code(), v2_ret_code(result), result.get_service(),
                )
        labels = build_v2_labels(result, self.global_config.get_api().get_bind_ip())
        if labels is None:
            self.v2_invalid_results += 1
            self._log_v2_drop("invalid utf-8 labels", key="invalid-labels")
            return
        try:
            observed = self.v2_aggregator.observe(result, labels)
        except (ValueError, OverflowError) as error:
            self.v2_invalid_results += 1
            self._log_v2_drop(f"invalid result: {error}", key="invalid-result")
            return
        if not observed:
            self._log_v2_drop(
                "active group capacity reached",
                key="capacity",
                instance_type=labels["callee_instance_type"],
            )

    def _log_v2_drop(self, reason, key=None, instance_type=None):
        now = time.monotonic()
        log_key = key or reason
        if now - self._v2_last_drop_log.get(log_key, 0.0) >= 30.0:
            self._v2_last_drop_log[log_key] = now
            active_by_type = self.v2_aggregator.active_counts()
            self.logger.warning(
                "[metrics][v2] dropped observation reason=%s instanceType=%s "
                "activeGroups=%s dropped=%d "
                "mergeBackDroppedGroups=%d mergeBackDroppedCalls=%d invalidResults=%d",
                reason, instance_type or "", active_by_type, self.v2_aggregator.dropped,
                self.v2_aggregator.merge_back_dropped_groups,
                self.v2_aggregator.merge_back_dropped_calls,
                self.v2_invalid_results,
            )

    def report(self, result):
        """Record Java label values and period count / delay aggregations."""
        if not self.enabled or self.closed:
            return
        if self.v2_aggregator is not None and self._is_v2_result(result):
            self._report_v2(result)
            return
        method = result.method
        if method:
            for pattern in self.config.path_regex_list:
                if re.fullmatch(pattern, method):
                    method = pattern
                    break
        caller = result.caller_service
        ip = result.caller_ip
        if ip is None:
            ip = self.global_config.get_api().get_bind_ip()
        labels = (result.get_namespace(), result.get_service(), method,
                  f"{result.get_host()}:{result.get_port()}", result.instance_type,
                  result.ret_code, RetStatus.descriptions[result.ret_status], result.labels,
                  caller.get_namespace() if caller else None,
                  caller.get_service() if caller else None, ip)
        key = tuple(NULL if item is None else str(item) for item in labels)
        delay = result.delay or 0
        success = int(result.ret_status == RetStatus.RetSuccess)
        with self.lock:
            period = self.period + int(self.pushing)
            existing = self.values.get(key)
            if existing is None or existing[0] != period:
                self.values[key] = (period, [1, success, delay, delay, delay])
            else:
                values = existing[1]
                values[0] += 1
                values[1] += success
                if result.delay is not None:
                    values[2] += delay
                    values[3] = max(values[3], delay)
                    values[4] = min(values[4], delay)

    def aggregate(self, advance=True):
        """Publish this period, zero stale series, remove after two idle revisions."""
        with self.lock:
            active_series = sum(
                1 for revision, values in self.values.values()
                if revision == self.period and values[0] > 0
            )
            request_count = sum(
                values[0] for revision, values in self.values.values() if revision == self.period
            )
            for key, (revision, values) in list(self.values.items()):
                for name, value in zip(METRICS, values):
                    labels = (*key, NULL)
                    if revision < self.period - 2:
                        self.gauges[name].remove(*labels)
                    else:
                        self.gauges[name].labels(*labels).set(value if revision == self.period else 0)
                if revision < self.period - 2:
                    del self.values[key]
            if advance:
                self.period += 1
            if not advance:
                return
            self.logger.debug(
                "[metrics][%s] aggregate completed period=%d activeSeries=%d requests=%d retainedSeries=%d",
                self.config.type, self.period, active_series, request_count, len(self.values),
            )
            now = time.monotonic()
            if (self._last_pull_revision_log is None
                    or now - self._last_pull_revision_log >= REVISION_LOG_INTERVAL_SECONDS):
                self.logger.info(
                    "[metrics][pull] revision collector inc current revision to %d", self.period,
                )
                self._last_pull_revision_log = now

    def aggregate_v2(self):
        """Seal the current v2 window and publish its Pull snapshot."""
        groups = self.v2_aggregator.seal()
        skipped = self.v2_pull.apply(groups) if self.v2_pull is not None else 0
        if skipped:
            self._log_v2_drop(
                f"pull snapshot skipped {skipped} groups; prior snapshot preserved",
                key="apply-skip",
            )
        self.logger.debug(
            "[metrics][pull-v2] aggregate completed groups=%d skipped=%d dropped=%d "
            "mergeBackDroppedGroups=%d mergeBackDroppedCalls=%d",
            len(groups), skipped, self.v2_aggregator.dropped,
            self.v2_aggregator.merge_back_dropped_groups,
            self.v2_aggregator.merge_back_dropped_calls,
        )
        return len(groups), skipped

    def _update_v2_self_metrics(self):
        if self.v2_self is None:
            return
        self.v2_self.update(
            aggregator=self.v2_aggregator,
            push=self.v2_push,
            invalid_results=self.v2_invalid_results,
            ret_code_mismatches=self.v2_ret_code_mismatches,
            config=self.config,
        )

    def render(self):
        """Return the current exported Prometheus text without advancing the period."""
        self._update_v2_self_metrics()
        if self.v2_pull is not None:
            data = self.v2_self.render() + self.v2_pull.render()
            self.logger.debug(
                "[metrics][pull] render completed v2 generation=%d groups=%d bytes=%d",
                self.v2_pull.generation, self.v2_aggregator.active_count(), len(data),
            )
            return data
        with self.lock:
            data = generate_latest(self.registry)
            self.logger.debug(
                "[metrics][%s] render completed period=%d series=%d bytes=%d",
                self.config.type, self.period, len(self.values), len(data),
            )
            return data

    def render_v2_self_metrics(self) -> bytes:
        """Return self-observability metrics from their isolated registry."""
        self._update_v2_self_metrics()
        return self.v2_self.render() if self.v2_self is not None else b""

    def meta_info(self):
        """Advertise the pull endpoint in the SDK client report, never in push mode."""
        if not self.enabled or self.closed or self.port is None or self.config.type != "pull":
            return None
        port = self.port
        if port != self._reported_port:
            self._reported_port = port
            self.logger.info(
                "[metrics][pull] endpoint ready port=%s path=%s", port, self.config.path,
            )
        return {"target": "prometheus", "port": port, "path": self.config.path, "protocol": "http"}

    async def start(self, engine):
        """Start pull or push resources after the SDK address is resolved."""
        self.engine = engine
        if not self.enabled:
            self.logger.info("[metrics] reporter disabled by configuration")
            return
        if self.report_version == 2 and self.config.type == "pull":
            self.logger.warning(
                "[metrics][pull-v2] reportVersion=2 replaces every v1 pull series; "
                "scrape interval must not exceed v2 interval=%dms or sealed windows are missed",
                self.config.interval,
            )
        admin = self.global_config.get_admin()
        if self.config.type == "pull":
            if admin.port < 0:
                self.logger.warning(
                    "[metrics][pull] reporter disabled because global.admin.port < 0")
                self.enabled = False
                return
            shared = getattr(engine, "admin_server", None) if engine is not None else None
            if shared is not None:
                shared.add_route("GET", self.config.path, self._metrics)
                if self.config.path != "/-/healthy":
                    shared.add_route("GET", "/-/healthy", self._metrics)
                self._admin_server = shared
            else:
                app = web.Application()
                app.router.add_get(self.config.path, self._metrics)
                if self.config.path != "/-/healthy":
                    app.router.add_get("/-/healthy", self._metrics)
                self.runner = web.AppRunner(app, access_log=None)
                await self.runner.setup()
                listen_port = (admin.port if admin.port is not None
                               else stat_reporter_config.DEFAULT_ADMIN_PORT)
                site = web.TCPSite(self.runner, admin.host, listen_port)
                try:
                    await site.start()
                except OSError as error:
                    await self.runner.cleanup()
                    self.runner = None
                    raise SDKError(ErrorCode.ErrCodeAPIInvalidConfig,
                                   f"Cannot bind metrics listener {admin.host}:{admin.port}: {error}") from error
                self._port = site._server.sockets[0].getsockname()[1]
        else:
            self.session = ClientSession(timeout=ClientTimeout(total=self.global_config.get_api().timeout / 1000))
        self.task = asyncio.create_task(self._run(), name="polaris-prometheus")
        if self.v2_push is not None:
            await self.v2_push.start()
        self.started = True
        if self.config.type == "push":
            interval = self.config.push_interval / 1000
        elif self.v2_pull is not None:
            interval = self.config.interval / 1000
        else:
            interval = PULL_INTERVAL_SECONDS
        port = self.port if self.port is not None else admin.port
        if self.v2_push is not None:
            self.logger.info(
                "[metrics][push] reporter started path=%s v1Interval=%.3fs "
                "v2Interval=%.3fs admin=%s:%s",
                self.config.path, interval, self.config.interval / 1000,
                admin.host, port,
            )
            return
        self.logger.info(
            "[metrics][%s] reporter started path=%s interval=%.3fs admin=%s:%s",
            self.config.type, self.config.path, interval, admin.host, port,
        )

    async def _metrics(self, request):
        if self.v2_pull is not None:
            self._update_v2_self_metrics()
            self_body = self.v2_self.render()
            call_body, window_id = self.v2_pull.snapshot()
            data = self_body + call_body
        else:
            data = self.render()
            window_id = ""
        self.logger.debug(
            "[metrics][pull] served path=%s port=%s series=%d bytes=%d",
            request.path, self.port, len(self.values), len(data),
        )
        headers = {"Content-Type": CONTENT_TYPE_LATEST}
        if window_id:
            headers["X-Polaris-Metrics-Window-ID"] = window_id
        return web.Response(body=data, headers=headers)

    async def _address(self):
        if self.config.address:
            return self.random.choice(self.config.address)
        if self.config.namespace and self.config.service:
            namespace = self.config.namespace
            service = self.config.service
        else:
            monitor = self.global_config.get_system().get_monitor_cluster()
            if not monitor.get_namespace() or not monitor.get_service():
                raise SDKError(
                    ErrorCode.ErrCodeAPIInvalidConfig,
                    "Prometheus push requires address or namespace/service from "
                    "plugin.prometheus or global.system.monitorCluster",
                )
            namespace = monitor.get_namespace()
            service = monitor.get_service()
        node = await self.engine._async_get_one_instance(GetOneInstanceRequest(
            namespace=namespace, service=service))
        if node is None:
            raise SDKError(ErrorCode.ErrCodeAPIInstanceNotFound, "No Pushgateway instance available")
        host = node.get_host()
        return f"[{host}]:{node.get_port()}" if ":" in host else f"{host}:{node.get_port()}"

    def _target_base(self, address):
        url = urlsplit(address if "://" in address else f"http://{address}")
        if self.config.override_host:
            host = self.config.override_host
            netloc = f"[{host}]" if ":" in host else host
            if url.port:
                netloc += f":{url.port}"
            url = url._replace(netloc=netloc)
        return url

    def _v1_target_url(self, address) -> str:
        url = self._target_base(address)
        path = url.path.rstrip("/") + (
            "/metrics/job/polaris-client/instance/" + quote(self.client_id, safe="")
        )
        return urlunsplit(url._replace(path=path, query=""))

    def _v2_target_url(self, address, instance_type) -> str:
        url = self._target_base(address)
        path = url.path.rstrip("/") + (
            "/metrics/job/polaris-client/callee_instance_type/"
            + quote(instance_type, safe="")
        )
        return urlunsplit(url._replace(path=path, query=""))

    async def push(self):
        """POST gauges using Java job / grouping keys; failures retain the current period."""
        async with self.push_lock:
            await self._push()

    async def _push(self):
        address = await self._address()
        target = self._v1_target_url(address)
        with self.lock:
            self.aggregate(advance=False)
            data = self.render()
            snapshot = {key: (revision, list(values)) for key, (revision, values) in self.values.items()}
            self.pushing = True
        headers = {"Content-Type": CONTENT_TYPE_LATEST}
        if self.config.open_gzip:
            data = gzip.compress(data)
            headers["Content-Encoding"] = "gzip"
        try:
            async with self.session.post(target, data=data, headers=headers) as response:
                await response.read()
                if not 200 <= response.status < 300:
                    raise SDKError(ErrorCode.ErrCodeNetworkError, f"Pushgateway returned HTTP {response.status}")
                self.push_count += 1
        except BaseException:
            with self.lock:
                for key, (revision, values) in list(self.values.items()):
                    if revision != self.period + 1:
                        continue
                    previous = snapshot.get(key)
                    if previous is not None and previous[0] == self.period:
                        old = previous[1]
                        values = [old[0] + values[0], old[1] + values[1], old[2] + values[2],
                                  max(old[3], values[3]), min(old[4], values[4])]
                    self.values[key] = (self.period, values)
            raise
        else:
            with self.lock:
                self.period += 1
            if self._last_push_error:
                self.logger.info(
                    "[metrics][push] push metrics to pushgateway recovered (was failing: %s)",
                    self._last_push_error,
                )
                self._last_push_error = ""
            self.logger.debug("[metrics][push] exported period=%d series=%d target=%s",
                              self.period, len(snapshot), target)
            now = time.monotonic()
            if (self._last_push_revision_log is None
                    or now - self._last_push_revision_log >= REVISION_LOG_INTERVAL_SECONDS):
                self.logger.info(
                    "[metrics][push] revision collector inc current revision to %d", self.period,
                )
                self._last_push_revision_log = now
        finally:
            with self.lock:
                self.pushing = False

    async def _run(self):
        if self.v2_pull is not None:
            interval = self.config.interval / 1000
            while True:
                await asyncio.sleep(interval)
                try:
                    self.aggregate_v2()
                except Exception as error:
                    self.logger.warning("Metrics export failed; retaining current period: %s", error)
            return
        interval = self.config.push_interval / 1000 if self.config.type == "push" else PULL_INTERVAL_SECONDS
        while True:
            await asyncio.sleep(interval)
            try:
                if self.config.type == "push":
                    await self.push()
                else:
                    self.aggregate()
            except Exception as error:
                if self.config.type == "push":
                    self._log_push_error(error)
                else:
                    self.logger.warning("Metrics export failed; retaining current period: %s", error)

    def _log_push_error(self, error):
        error_text = str(error)
        now = time.monotonic()
        if (error_text != self._last_push_error
                or now - self._last_push_error_log >= PUSH_ERROR_LOG_INTERVAL_SECONDS):
            if not self._last_push_error:
                self.logger.error("push metrics to pushgateway fail: %s", error_text)
            else:
                self.logger.warning(
                    "push metrics to pushgateway still failing (last error unchanged for %.0fs): %s",
                    now - self._last_push_error_log, error_text,
                )
            self._last_push_error_log = now
        self._last_push_error = error_text

    async def close(self):
        """Cancel the task before closing its listener and outgoing HTTP session."""
        self.closed = True
        self._reported_port = None
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        if self.v2_pull is not None and self.v2_aggregator.active_count() > 0:
            try:
                groups, skipped = self.aggregate_v2()
                self.logger.info(
                    "[metrics][pull-v2] close published final window groups=%d skipped=%d",
                    groups, skipped,
                )
            except Exception as error:
                self.logger.warning(
                    "[metrics][pull-v2] final close aggregate failed: %s", error)
        if self.v2_push is not None:
            try:
                await self.v2_push.close()
            except Exception as error:
                self.logger.warning("v2 push shutdown failed: %s", error)
        if self.runner is not None:
            await self.runner.cleanup()
            self.runner = None
        if self.session is not None:
            await self.session.close()
            self.session = None
        if self.started:
            self.started = False
            self.logger.info("[metrics][%s] reporter stopped", self.config.type)
