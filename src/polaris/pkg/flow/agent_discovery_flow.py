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

"""AI Agent catalog subscription, refresh, persistence and one-shot instance discovery."""

from __future__ import annotations

import asyncio
import os
import time
from urllib.parse import unquote_plus

from polaris.api.log import get_logger
from polaris.pkg.model.agent_discovery import (
    AGENT_SERVICES_FILE_TAG,
    DISCOVER_TYPE_INSTANCE,
    DISCOVER_TYPE_SERVICES,
    AgentServicesSnapshot,
    agent_discovery_business_error,
    agent_discovery_cache_scope,
    build_agent_services_cache_response,
    parse_agent_services_response,
    validate_agent_instances_response,
)
from polaris.pkg.model.core import EventType, ServiceEventKey
from polaris.pkg.model.error import ErrorCode, SDKError, ServerCode, response_code
from polaris.pkg.model.server import InstanceDiscoverRequest
from polaris.pkg.model.service import InstancesResponse, ServiceInstances, ServiceType

logger = get_logger("cache")

CATALOG_FAILURE_THRESHOLD = 3
_RETRYABLE_CATALOG_CODES = (ErrorCode.ErrCodeNetworkError, ErrorCode.ErrCodeAPITimeoutError)
AGENT_CATALOG_BACKUP_MAX_AGE_SECONDS = 7 * 24 * 60 * 60


def is_persist_enabled(config) -> bool:
    return config.get_consumer().get_local_cache().is_persist_enable()


def catalog_scope(config) -> str:
    """Return this context's catalog cache scope built from the connector settings."""
    connector = config.get_global().get_server_connector()
    return agent_discovery_cache_scope(
        connector.get_token(), connector.get_protocol(), connector.get_addresses(),
    )


def catalog_service_key(namespace: str, scope: str) -> ServiceEventKey:
    return ServiceEventKey(namespace, scope, EventType.AgentServices)


def catalog_stream_request(namespace: str, revision: str = "") -> InstanceDiscoverRequest:
    """Request sent on the persistent catalog stream (empty service name)."""
    return InstanceDiscoverRequest(
        DISCOVER_TYPE_SERVICES, "", namespace, revision, ServiceType.AI_AGENT,
    )


def catalog_backup_request(namespace: str, scope: str, revision: str = "") -> InstanceDiscoverRequest:
    """Request identifying the persisted catalog snapshot file for one namespace and scope."""
    return InstanceDiscoverRequest(
        DISCOVER_TYPE_SERVICES, scope, namespace, revision, ServiceType.AI_AGENT,
    )


def classify_catalog_error(error: SDKError) -> SDKError:
    """Convert raw connector business errors into classified catalog errors."""
    if error.err_code == ErrorCode.ErrCodeDataNotChange:
        return error
    if error.err_code == ErrorCode.ErrCodeServerError and error.server_code is not None:
        return agent_discovery_business_error(error.server_code, error.msg)
    return error


def catalog_unavailable_error(cache_obj) -> SDKError | None:
    if getattr(cache_obj, "unavailable_error_code", None) is None:
        return None
    return SDKError(cache_obj.unavailable_error_code, cache_obj.unavailable_message)


def _mark_catalog_success(cache_obj, *, clear_cache_loaded: bool):
    cache_obj.consecutive_failures = 0
    cache_obj.unavailable_error_code = None
    cache_obj.unavailable_message = ""
    cache_obj.last_visit_time = time.monotonic()
    if clear_cache_loaded and cache_obj.value is not None and cache_obj.value.cache_loaded:
        cache_obj.set_value(AgentServicesSnapshot(
            namespace=cache_obj.value.namespace,
            catalog_revision=cache_obj.value.catalog_revision,
            services=cache_obj.value.services,
            cache_loaded=False,
        ))


def record_catalog_failure(cache_obj, error: SDKError):
    """Count one failed or invalid refresh and mark the catalog unusable after 3 in a row.

    Invalid frames and transport failures share one counter: alternating between
    them must not keep a stale snapshot readable forever.
    """
    cache_obj.consecutive_failures = getattr(cache_obj, "consecutive_failures", 0) + 1
    if cache_obj.consecutive_failures >= CATALOG_FAILURE_THRESHOLD:
        cache_obj.unavailable_error_code = error.err_code
        cache_obj.unavailable_message = error.msg


def _remove_stale_backup(path: str, now: float):
    """Delete a catalog backup of another credential scope once it is stale."""
    try:
        if now - os.path.getmtime(path) < AGENT_CATALOG_BACKUP_MAX_AGE_SECONDS:
            return
        os.remove(path)
    except FileNotFoundError:
        return
    except OSError as error:
        logger.warning("failed to remove stale Agent catalog backup %s: %s", path, error)
        return
    logger.info("removed stale Agent catalog backup %s", path)


def _save_snapshot(engine, namespace: str, scope: str, snapshot: AgentServicesSnapshot):
    try:
        request = catalog_backup_request(namespace, scope, snapshot.catalog_revision)
        response = build_agent_services_cache_response(namespace, scope, snapshot)
        engine.file_cache.save(request, response)
    except Exception as error:
        logger.warning("failed to persist Agent catalog %s/%s: %s", namespace, scope, error)


def _apply_catalog_response(engine, namespace: str, scope: str, cache_obj, response, *,
                            persist: bool) -> bool:
    """Validate and apply one catalog frame. Raises SDKError on an invalid response."""
    try:
        snapshot = parse_agent_services_response(
            response, namespace, allow_no_change=True,
        )
    except SDKError as error:
        record_catalog_failure(cache_obj, error)
        raise
    if snapshot is None:
        if cache_obj.value is None:
            error = SDKError(ErrorCode.ErrCodeInvalidResponse,
                             "Agent discovery returned DataNoChange without a catalog snapshot",
                             server_code=ServerCode.DataNotChange)
            record_catalog_failure(cache_obj, error)
            raise error
        cache_obj.remote_updated = True
        _mark_catalog_success(cache_obj, clear_cache_loaded=True)
        cache_obj.last_refresh_ok_at = time.time()
        logger.debug("Agent catalog unchanged namespace=%s scope=%s revision=%s",
                     namespace, scope, cache_obj.value.catalog_revision)
        return False
    cache_obj.set_value(snapshot)
    cache_obj.remote_updated = True
    _mark_catalog_success(cache_obj, clear_cache_loaded=False)
    cache_obj.last_refresh_ok_at = time.time()
    if persist:
        _save_snapshot(engine, namespace, scope, snapshot)
    logger.info(
        "Agent catalog updated namespace=%s scope=%s revision=%s services=%d",
        namespace, scope, snapshot.catalog_revision, len(snapshot.services),
    )
    return True


async def _read_disk_snapshot(engine, namespace: str, scope: str) -> AgentServicesSnapshot | None:
    request = catalog_backup_request(namespace, scope)
    try:
        response = await engine.file_cache.async_get(request, expire=None)
    except Exception as error:
        logger.warning("failed to read Agent catalog backup %s/%s: %s", namespace, scope, error)
        return None
    if response is None:
        return None
    try:
        if (response_code(response) != ServerCode.ExecuteSuccess
                or response.type != DISCOVER_TYPE_SERVICES
                or response.service.namespace.value != namespace
                or response.service.name.value != scope
                or response.service.service_type != ServiceType.AI_AGENT):
            raise SDKError(ErrorCode.ErrCodeInvalidResponse, "Agent catalog backup header is invalid")
        snapshot = parse_agent_services_response(response, namespace, allow_no_change=False)
    except SDKError as error:
        logger.warning("skip invalid Agent catalog backup %s/%s: %s", namespace, scope, error.msg)
        return None
    return AgentServicesSnapshot(
        namespace=snapshot.namespace,
        catalog_revision=snapshot.catalog_revision,
        services=snapshot.services,
        cache_loaded=True,
    )


async def load_catalog(registry, engine, config, service_key: ServiceEventKey, cache_obj,
                       timeout=None):
    """Initial catalog load: disk fallback as revision base, then wait for the first frame."""
    namespace, scope = service_key.namespace, service_key.service
    persist = is_persist_enabled(config)
    old_value = cache_obj.value
    if old_value is None and persist:
        disk = await _read_disk_snapshot(engine, namespace, scope)
        if disk is not None:
            cache_obj.set_value(disk)
            old_value = disk
            logger.info("Agent catalog restored from disk namespace=%s scope=%s revision=%s services=%d",
                        namespace, scope, disk.catalog_revision, len(disk.services))
    request = catalog_stream_request(
        namespace, old_value.catalog_revision if old_value is not None else "",
    )
    api_config = config.get_global().get_api()
    client = engine.svc_connector
    ret = None
    err = None
    success_loaded = False
    try:
        async with asyncio.timeout((timeout or api_config.get_timeout()) / 1000):
            for attempt in range(api_config.get_max_retry_times() + 1):
                try:
                    ret = await client.discover(request)
                except SDKError as error:
                    error = classify_catalog_error(error)
                    err = error
                    if error.err_code == ErrorCode.ErrCodeDataNotChange:
                        break
                    if error.err_code not in _RETRYABLE_CATALOG_CODES:
                        break
                    if attempt < api_config.get_max_retry_times():
                        await asyncio.sleep(api_config.get_retry_interval() / 1000)
                        continue
                    break
                else:
                    success_loaded = True
                    break
    except TimeoutError:
        if err is None:
            err = SDKError(ErrorCode.ErrCodeAPITimeoutError,
                           "Timed out loading Agent catalog %s/%s" % (namespace, scope))

    if not success_loaded:
        if err is None:
            err = SDKError(ErrorCode.ErrCodeAPITimeoutError,
                           "Timed out loading Agent catalog %s/%s" % (namespace, scope))
        if err.err_code == ErrorCode.ErrCodeDataNotChange:
            if cache_obj.value is not None:
                cache_obj.remote_updated = True
                _mark_catalog_success(cache_obj, clear_cache_loaded=True)
                cache_obj.last_refresh_ok_at = time.time()
                return
            err = SDKError(ErrorCode.ErrCodeInvalidResponse,
                           "Agent discovery returned DataNoChange without a catalog snapshot",
                           server_code=ServerCode.DataNotChange)
        record_catalog_failure(cache_obj, err)
        if cache_obj.value is not None:
            logger.warning("Agent catalog refresh failed; using local snapshot namespace=%s scope=%s: %s",
                           namespace, scope, err.msg)
            return
        raise err

    try:
        _apply_catalog_response(engine, namespace, scope, cache_obj, ret, persist=persist)
    except SDKError as error:
        if cache_obj.value is not None:
            logger.warning("Agent catalog response invalid; keeping local snapshot namespace=%s scope=%s: %s",
                           namespace, scope, error.msg)
            return
        raise


async def refresh_catalog(registry, engine, config, task):
    """Refresh one catalog entry with the next frame from its persistent stream."""
    service_key = task.service_key
    namespace, scope = service_key.namespace, service_key.service
    snapshot = task.cache_obj.value
    revision = snapshot.catalog_revision if snapshot is not None else ""
    request = catalog_stream_request(namespace, revision)
    persist = is_persist_enabled(config)
    try:
        response = await engine.svc_connector.discover(request)
    except SDKError as error:
        error = classify_catalog_error(error)
        if error.err_code == ErrorCode.ErrCodeDataNotChange:
            if snapshot is not None:
                task.cache_obj.remote_updated = True
                _mark_catalog_success(task.cache_obj, clear_cache_loaded=True)
                task.cache_obj.last_refresh_ok_at = time.time()
                task.last_update_time = int(time.time() * 1000)
                logger.debug("Agent catalog unchanged namespace=%s scope=%s", namespace, scope)
                return
            error = SDKError(ErrorCode.ErrCodeInvalidResponse,
                             "Agent discovery returned DataNoChange without a catalog snapshot",
                             server_code=ServerCode.DataNotChange)
        record_catalog_failure(task.cache_obj, error)
        logger.warning("Failed to refresh Agent catalog %s/%s: %s", namespace, scope, error.msg)
        task.last_update_time = int(time.time() * 1000)
        return
    try:
        _apply_catalog_response(engine, namespace, scope, task.cache_obj, response, persist=persist)
    except SDKError as error:
        logger.warning("Agent catalog refresh response invalid %s/%s: %s", namespace, scope, error.msg)
    task.last_update_time = int(time.time() * 1000)


def restore_persisted_agent_services(engine, registry, config):
    """Startup scan of persisted catalog snapshots when persist_enable is true."""
    if not is_persist_enabled(config):
        return
    base_dir = getattr(getattr(engine, "file_cache", None), "base_dir", "")
    if not base_dir or not os.path.isdir(base_dir):
        return
    suffix = "#%s.json" % AGENT_SERVICES_FILE_TAG
    current_scope = catalog_scope(config)
    now = time.time()
    for name in list(os.listdir(base_dir)):
        if not name.startswith("svc#") or not name.endswith(suffix):
            continue
        parts = name.split("#")
        if len(parts) != 4 or parts[0] != "svc":
            continue
        namespace = unquote_plus(parts[1])
        scope = unquote_plus(parts[2])
        if not namespace or not scope:
            continue
        if scope != current_scope:
            # Another credential scope cannot be read by this context; only age
            # it out so rotated tokens do not grow the persist directory.
            _remove_stale_backup(os.path.join(base_dir, name), now)
            continue
        request = catalog_backup_request(namespace, scope)
        try:
            response = engine.file_cache.get(request, expire=None)
        except Exception as error:
            logger.warning("skip unreadable Agent catalog backup %s: %s", name, error)
            continue
        if response is None:
            continue
        try:
            if (response_code(response) != ServerCode.ExecuteSuccess
                    or response.type != DISCOVER_TYPE_SERVICES
                    or response.service.namespace.value != namespace
                    or response.service.name.value != scope
                    or response.service.service_type != ServiceType.AI_AGENT):
                raise SDKError(ErrorCode.ErrCodeInvalidResponse, "invalid Agent catalog backup header")
            snapshot = parse_agent_services_response(response, namespace, allow_no_change=False)
        except SDKError as error:
            logger.warning("skip invalid Agent catalog backup %s: %s", name, error.msg)
            continue
        key = catalog_service_key(namespace, scope)
        cache_obj = registry.service_map.get(key)
        if cache_obj is None:
            from polaris.plugin.local_registry.local_cache import CacheObject
            cache_obj = CacheObject()
            registry.service_map[key] = cache_obj
        cache_obj.set_value(AgentServicesSnapshot(
            namespace=snapshot.namespace,
            catalog_revision=snapshot.catalog_revision,
            services=snapshot.services,
            cache_loaded=True,
        ))
        cache_obj.last_visit_time = time.monotonic()
        logger.info("restored Agent catalog backup namespace=%s scope=%s services=%d",
                    namespace, scope, len(snapshot.services))


async def get_agent_services(registry, config, namespace: str) -> AgentServicesSnapshot:
    """Read the local catalog snapshot; load once when it is not yet available."""
    scope = catalog_scope(config)
    snapshot = registry.read_agent_services(namespace, scope)
    if snapshot is not None and registry.is_agent_services_remotely_updated(namespace, scope):
        return snapshot
    await registry.load_agent_services(namespace, scope)
    snapshot = registry.read_agent_services(namespace, scope)
    if snapshot is None:
        raise SDKError(ErrorCode.ErrCodeNetworkError,
                       "Agent catalog snapshot is unavailable", reason="discovery_unavailable")
    return snapshot


async def discover_agent_instances(engine, namespace: str, service: str) -> InstancesResponse:
    """One-shot INSTANCE discovery for the selected Agent service."""
    api_config = engine.configuration.get_global().get_api()
    timeout_seconds = max(api_config.get_timeout(), 1) / 1000
    request = InstanceDiscoverRequest(DISCOVER_TYPE_INSTANCE, service, namespace)
    response = await engine.svc_connector.discover_once(request, timeout_seconds=timeout_seconds)
    cleaned = validate_agent_instances_response(response, namespace, service)
    snapshot = ServiceInstances.new_from_discover_rsp(cleaned)
    return InstancesResponse(snapshot)
