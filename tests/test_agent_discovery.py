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

"""AI Agent catalog subscription, validation, persistence and one-shot instance discovery."""

import asyncio
import hashlib
import json
import os
import struct
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import grpc
import pytest
from polarismesh_specification.api.v1.service_manage import response_pb2, service_pb2

from polaris import AgentDiscoveryAPI, ConsumerAPI, init_context_by_config
from polaris.pkg.config.api import Configuration
from polaris.pkg.model.agent_discovery import (
    AgentServiceSummary,
    AgentServicesSnapshot,
    DiscoverAgentInstancesRequest,
    GetAgentServicesRequest,
    agent_discovery_cache_scope,
    parse_agent_services_response,
)
from polaris.pkg.model.core import EventType, ServiceEventKey
from polaris.pkg.model.error import ErrorCode, SDKError
from polaris.pkg.model.service import GetInstancesRequest, ServiceType
from polaris.plugin.server_connector.grpc_connector.connection import GrpcConnection


class AsyncIterableOnly:
    """Expose __aiter__ without __anext__, matching grpc.aio.StreamStreamCall."""

    def __init__(self, values):
        self._values = values
        self.cancelled = False

    def __aiter__(self):
        return self._values

    def cancel(self):
        self.cancelled = True


class AgentStub:
    """Answer SERVICES catalog and INSTANCE one-shot discovery queries."""

    def __init__(self):
        self.calls = []
        self.catalog_handlers = []
        self.instance_handler = None
        self.closed_streams = 0
        self.metadata = {}
        self.async_iterable_only = False
        self.empty = False
        self.last_stream = None

    def catalog(self, *handlers):
        self.catalog_handlers.extend(handlers)

    def Discover(self, requests, timeout=None, metadata=()):
        del timeout
        self.metadata = dict(metadata)

        async def responses():
            async for request in requests:
                self.calls.append((request.type, request, dict(metadata)))
                if self.empty:
                    return
                if request.type == 6:
                    if not self.catalog_handlers:
                        raise AssertionError("unexpected catalog request")
                    handler = (self.catalog_handlers.pop(0) if len(self.catalog_handlers) > 1
                               else self.catalog_handlers[0])
                    outcome = handler(request) if callable(handler) else handler
                    if isinstance(outcome, Exception):
                        raise outcome
                    if asyncio.iscoroutine(outcome):
                        outcome = await outcome
                    yield outcome
                else:
                    if self.instance_handler is None:
                        raise AssertionError("unexpected instance request")
                    outcome = self.instance_handler(request)
                    if isinstance(outcome, Exception):
                        raise outcome
                    if callable(outcome):
                        outcome = outcome()
                    if asyncio.iscoroutine(outcome):
                        outcome = await outcome
                    yield outcome

        stream = responses()
        if self.async_iterable_only:
            stream = AsyncIterableOnly(stream)
        self.last_stream = stream
        return stream

    def channel_close(self):
        pass


def catalog_response(namespace="ns", revision="rev-1", services=None, code=200000,
                     response_type=6, header_namespace=None, header_name="", service_type=None):
    response = response_pb2.DiscoverResponse(
        code={"value": code},
        type=response_type,
        service=service_pb2.Service(
            namespace={"value": namespace if header_namespace is None else header_namespace},
            name={"value": header_name},
            revision={"value": revision},
            service_type=ServiceType.AI_AGENT if service_type is None else service_type,
        ),
    )
    for item in services or []:
        service = response.services.add()
        service.namespace.value = item.get("namespace", namespace)
        service.name.value = item["name"]
        service.service_type = item.get("service_type", ServiceType.AI_AGENT)
        for key, value in item.get("metadata", {}).items():
            service.metadata[key] = value
    return response


def instance_response(namespace="ns", service="agent", instances=None, code=200000,
                      response_type=1, alias_for=None):
    response = response_pb2.DiscoverResponse(
        code={"value": code},
        type=response_type,
        service=service_pb2.Service(
            name={"value": service}, namespace={"value": namespace},
        ),
    )
    if alias_for is not None:
        response.aliasFor.name.value = alias_for[1]
        response.aliasFor.namespace.value = alias_for[0]
    for item in instances or []:
        response.instances.add().CopyFrom(item)
    return response


def agent_instance(instance_id="i-1", namespace="ns", service="agent", port=8080, metadata=None):
    return service_pb2.Instance(
        id={"value": instance_id},
        namespace={"value": namespace} if namespace is not None else None,
        service={"value": service} if service is not None else None,
        host={"value": "127.0.0.1"},
        port={"value": port},
        weight={"value": 100},
        healthy={"value": True},
        metadata=metadata or {},
    )


@pytest.fixture
def agent_runtime(monkeypatch, tmp_path):
    stub = AgentStub()
    stubs = [stub]

    async def fake_stub(connection, address):
        del connection, address
        return stub

    monkeypatch.setattr(GrpcConnection, "_stub", fake_stub)

    def create(persist_enable=True, extra=None, name="cache"):
        config = Configuration.from_dict({
            "global": {
                "api": {"bindIP": "127.0.0.1", "timeout": 500},
                "serverConnector": {"addresses": ["registry:8091"], "token": "secret-token"},
            },
            "consumer": {"localCache": {
                "persistDir": str(tmp_path / name),
                "persistEnable": persist_enable,
            }},
        }, apply_env=False)
        if extra:
            config_from_dict_merge(config, extra)
        context = init_context_by_config(config)
        contexts.append(context)
        return context

    contexts = []
    try:
        yield stubs, create, tmp_path
    finally:
        for context in reversed(contexts):
            context.destroy()


def config_from_dict_merge(config, extra):
    if "service_refresh_interval" in extra:
        config.get_consumer().get_local_cache().service_refresh_interval = extra["service_refresh_interval"]
    if "service_expire_time" in extra:
        config.get_consumer().get_local_cache().service_expire_time = extra["service_expire_time"]
    if "timeout" in extra:
        config.get_global().get_api().timeout = extra["timeout"]


def scope_of(context):
    from polaris.pkg.flow.agent_discovery_flow import catalog_scope
    return catalog_scope(context.config)


def test_scope_matches_go_hash_and_ignores_token_text():
    def expected(token, protocol, addresses):
        digest = hashlib.sha256()

        def write(value):
            data = value.encode()
            digest.update(struct.pack(">Q", len(data)))
            digest.update(data)

        write(token)
        write(protocol)
        normalized = sorted(set(addresses))
        write(str(len(normalized)))
        for address in normalized:
            write(address)
        return "connector-sha256-" + digest.hexdigest()

    scope = agent_discovery_cache_scope("secret-token", "grpc", ["b:1", "a:1", "a:1"])
    assert scope == expected("secret-token", "grpc", ["a:1", "b:1"])
    assert scope == agent_discovery_cache_scope("secret-token", "grpc", ["a:1", "b:1"])
    assert "secret-token" not in scope
    assert scope.startswith("connector-sha256-")
    assert scope != agent_discovery_cache_scope("other-token", "grpc", ["a:1", "b:1"])


@pytest.mark.asyncio
async def test_get_agent_services_loads_catalog_once_and_reads_cache(agent_runtime):
    stubs, create, _ = agent_runtime
    context = create()
    stub = stubs[0]
    stub.catalog(
        catalog_response(revision="rev-1", services=[
            {"name": "billing-refunds", "metadata": {"description": "refunds"}},
            {"name": "order-status"},
            {"name": "exported", "namespace": "other"},
        ]),
    )
    api = AgentDiscoveryAPI(context)
    snapshot = await api.async_get_agent_services(GetAgentServicesRequest("ns"))
    assert snapshot.namespace == "ns"
    assert snapshot.catalog_revision == "rev-1"
    assert [item.name for item in snapshot.services] == ["billing-refunds", "order-status"]
    assert snapshot.services[0].metadata == {"description": "refunds"}
    assert snapshot.cache_loaded is False
    first_requests = [call for call in stub.calls if call[0] == 6]
    assert len(first_requests) == 1
    request = first_requests[0][1]
    assert request.type == 6
    assert request.service.namespace.value == "ns"
    assert request.service.name.value == ""
    assert request.service.service_type == ServiceType.AI_AGENT
    assert request.service.revision.value == ""
    assert stub.metadata.get("x-polaris-token") == "secret-token"
    assert stub.metadata.get("request-id", "").startswith("4")

    snapshot.services[0].metadata["description"] = "changed"
    again = await api.async_get_agent_services(GetAgentServicesRequest("ns"))
    assert again.services[0].metadata["description"] == "refunds"
    assert len([call for call in stub.calls if call[0] == 6]) == 1
    # Catalog entries never enter the public service resource list.
    assert await ConsumerAPI(context).async_get_services() == ()


@pytest.mark.asyncio
async def test_catalog_snapshot_is_copied_on_read(agent_runtime):
    stubs, create, _ = agent_runtime
    context = create()
    stubs[0].catalog(catalog_response(services=[{"name": "agent", "metadata": {"k": "v"}}]))
    api = AgentDiscoveryAPI(context)
    first = await api.async_get_agent_services(GetAgentServicesRequest("ns"))
    first.services[0].metadata["k"] = "x"
    second = await api.async_get_agent_services(GetAgentServicesRequest("ns"))
    assert second.services[0].metadata["k"] == "v"


@pytest.mark.asyncio
async def test_catalog_validation_rejects_non_agent_and_conflicting_entries():
    with pytest.raises(SDKError) as error:
        parse_agent_services_response(
            catalog_response(services=[{"name": "microservice", "service_type": 0}]), "ns")
    assert error.value.err_code == ErrorCode.ErrCodeAgentDiscoveryUnsupported
    # A mixed frame keeps the Agent entries and drops the other resource types.
    mixed = parse_agent_services_response(catalog_response(services=[
        {"name": "agent"},
        {"name": "microservice", "service_type": 0},
    ]), "ns")
    assert [item.name for item in mixed.services] == ["agent"]
    with pytest.raises(SDKError) as error:
        parse_agent_services_response(
            catalog_response(services=[
                {"name": "agent", "metadata": {"k": "1"}},
                {"name": "agent", "metadata": {"k": "2"}},
            ]), "ns")
    assert error.value.err_code == ErrorCode.ErrCodeInvalidResponse
    with pytest.raises(SDKError):
        parse_agent_services_response(catalog_response(response_type=0), "ns")
    with pytest.raises(SDKError):
        parse_agent_services_response(catalog_response(header_namespace="other"), "ns")
    with pytest.raises(SDKError):
        parse_agent_services_response(catalog_response(revision="", services=[{"name": "agent"}]), "ns")
    with pytest.raises(SDKError):
        parse_agent_services_response(catalog_response(code=200001), "ns", allow_no_change=False)
    empty = parse_agent_services_response(catalog_response(revision="", services=[]), "ns")
    assert empty.services == ()
    # Known header type missing is accepted as long as entries are Agent services.
    response = catalog_response(services=[{"name": "agent"}])
    response.service.service_type = 0
    assert [item.name for item in parse_agent_services_response(response, "ns").services] == ["agent"]


def make_refresh(context, outcome):
    """Replace one catalog refresh call with a canned response or error."""
    async def discover(request, use_discover_cache=True):
        del request, use_discover_cache
        if isinstance(outcome, BaseException):
            raise outcome
        if callable(outcome):
            result = outcome()
            if asyncio.iscoroutine(result):
                result = await result
            return result
        return outcome
    return discover


@pytest.mark.asyncio
async def test_catalog_refresh_data_no_change_then_revision_change(agent_runtime, monkeypatch):
    stubs, create, _ = agent_runtime
    context = create()
    stub = stubs[0]
    stub.catalog(catalog_response(revision="rev-1", services=[{"name": "a"}, {"name": "b"}]))
    api = AgentDiscoveryAPI(context)
    first = await api.async_get_agent_services(GetAgentServicesRequest("ns"))
    assert [item.name for item in first.services] == ["a", "b"]
    task = context.engine.update_task_set[ServiceEventKey(
        "ns", scope_of(context), EventType.AgentServices)]
    # Second frame: DataNoChange raises from the connector and keeps the snapshot.
    monkeypatch.setattr(context.engine.svc_connector, "discover",
                        make_refresh(context, SDKError(
                            ErrorCode.ErrCodeDataNotChange, "unchanged", server_code=200001)))
    task.last_update_time = 0
    await context.engine._run_async(context.engine.process_update_task(task))
    assert task.cache_obj.value.services[0].name == "a"
    assert task.cache_obj.remote_updated is True
    assert task.cache_obj.unavailable_error_code is None
    # Third frame: new revision replaces the snapshot.
    monkeypatch.setattr(context.engine.svc_connector, "discover",
                        make_refresh(context, catalog_response(
                            revision="rev-2", services=[{"name": "a"}])))
    task.last_update_time = 0
    await context.engine._run_async(context.engine.process_update_task(task))
    snapshot = await api.async_get_agent_services(GetAgentServicesRequest("ns"))
    assert snapshot.catalog_revision == "rev-2"
    assert [item.name for item in snapshot.services] == ["a"]
    assert task.last_update_time > 0


@pytest.mark.asyncio
async def test_consecutive_refresh_failures_mark_unavailable_until_recovery(agent_runtime, monkeypatch):
    stubs, create, _ = agent_runtime
    context = create()
    stub = stubs[0]
    stub.catalog(catalog_response(revision="rev-1", services=[{"name": "a"}]))
    api = AgentDiscoveryAPI(context)
    await api.async_get_agent_services(GetAgentServicesRequest("ns"))
    task = context.engine.update_task_set[ServiceEventKey(
        "ns", scope_of(context), EventType.AgentServices)]
    failing = make_refresh(context, SDKError(ErrorCode.ErrCodeNetworkError, "offline"))
    for _ in range(3):
        monkeypatch.setattr(context.engine.svc_connector, "discover", failing)
        task.last_update_time = 0
        await context.engine._run_async(context.engine.process_update_task(task))
    assert task.cache_obj.consecutive_failures == 3
    assert task.cache_obj.unavailable_error_code == ErrorCode.ErrCodeNetworkError
    with pytest.raises(SDKError) as error:
        await api.async_get_agent_services(GetAgentServicesRequest("ns"))
    assert error.value.err_code == ErrorCode.ErrCodeNetworkError

    # A successful refresh recovers the catalog.
    monkeypatch.setattr(context.engine.svc_connector, "discover",
                        make_refresh(context, catalog_response(
                            revision="rev-2", services=[{"name": "a"}])))
    task.last_update_time = 0
    await context.engine._run_async(context.engine.process_update_task(task))
    recovered = await api.async_get_agent_services(GetAgentServicesRequest("ns"))
    assert recovered.catalog_revision == "rev-2"
    assert task.cache_obj.consecutive_failures == 0
    assert task.cache_obj.unavailable_error_code is None


@pytest.mark.asyncio
async def test_consecutive_invalid_catalogs_mark_unavailable(agent_runtime, monkeypatch):
    stubs, create, _ = agent_runtime
    context = create()
    stub = stubs[0]
    stub.catalog(catalog_response(revision="rev-1", services=[{"name": "a"}]))
    api = AgentDiscoveryAPI(context)
    await api.async_get_agent_services(GetAgentServicesRequest("ns"))
    task = context.engine.update_task_set[ServiceEventKey(
        "ns", scope_of(context), EventType.AgentServices)]
    invalid = make_refresh(context, catalog_response(revision="rev-2", services=[
        {"name": "a", "service_type": 0},
    ]))
    for _ in range(3):
        monkeypatch.setattr(context.engine.svc_connector, "discover", invalid)
        task.last_update_time = 0
        await context.engine._run_async(context.engine.process_update_task(task))
    assert task.cache_obj.consecutive_failures == 3
    with pytest.raises(SDKError) as error:
        await api.async_get_agent_services(GetAgentServicesRequest("ns"))
    assert error.value.err_code == ErrorCode.ErrCodeAgentDiscoveryUnsupported


@pytest.mark.asyncio
async def test_alternating_invalid_and_failed_refreshes_mark_unavailable(agent_runtime, monkeypatch):
    stubs, create, _ = agent_runtime
    context = create()
    stub = stubs[0]
    stub.catalog(catalog_response(revision="rev-1", services=[{"name": "a"}]))
    api = AgentDiscoveryAPI(context)
    await api.async_get_agent_services(GetAgentServicesRequest("ns"))
    task = context.engine.update_task_set[ServiceEventKey(
        "ns", scope_of(context), EventType.AgentServices)]
    invalid = make_refresh(context, catalog_response(revision="rev-2", services=[
        {"name": "a", "service_type": 0},
    ]))
    failing = make_refresh(context, SDKError(ErrorCode.ErrCodeNetworkError, "offline"))
    for outcome in (invalid, failing, invalid):
        monkeypatch.setattr(context.engine.svc_connector, "discover", outcome)
        task.last_update_time = 0
        await context.engine._run_async(context.engine.process_update_task(task))
    assert task.cache_obj.consecutive_failures == 3
    with pytest.raises(SDKError):
        await api.async_get_agent_services(GetAgentServicesRequest("ns"))


def test_instance_stream_keeps_legacy_status_mapping():
    from polaris.pkg.model.agent_discovery import DISCOVER_TYPE_INSTANCE, DISCOVER_TYPE_SERVICES
    from polaris.plugin.server_connector.grpc_connector import connection

    denied = grpc.aio.AioRpcError(grpc.StatusCode.PERMISSION_DENIED, (), (), "denied")
    instance = SimpleNamespace(type=DISCOVER_TYPE_INSTANCE)
    catalog = SimpleNamespace(type=DISCOVER_TYPE_SERVICES)
    assert connection.discover_stream_error(instance, denied).err_code == ErrorCode.ErrCodeNetworkError
    assert connection.discover_stream_error(catalog, denied).err_code == ErrorCode.ErrCodeUnauthorized


@pytest.mark.asyncio
async def test_initial_catalog_failure_returns_error(agent_runtime):
    stubs, create, _ = agent_runtime
    context = create()
    stub = stubs[0]

    async def discover(request, use_discover_cache=True):
        raise SDKError(ErrorCode.ErrCodeUnauthorized, "denied")

    context.engine.svc_connector.discover = discover
    api = AgentDiscoveryAPI(context)
    with pytest.raises(SDKError) as error:
        await api.async_get_agent_services(GetAgentServicesRequest("ns"))
    assert error.value.err_code == ErrorCode.ErrCodeUnauthorized


@pytest.mark.asyncio
async def test_persist_enable_true_writes_and_restores_catalog(agent_runtime):
    stubs, create, tmp_path = agent_runtime
    context = create(persist_enable=True, name="persist")
    stub = stubs[0]
    stub.catalog(catalog_response(revision="rev-1", services=[{"name": "agent", "metadata": {"k": "v"}}]))
    api = AgentDiscoveryAPI(context)
    await api.async_get_agent_services(GetAgentServicesRequest("ns"))
    await asyncio.to_thread(context.engine.file_cache.queue.join)
    scope = scope_of(context)
    path = tmp_path / "persist" / f"svc#ns#{scope}#agent_services.json"
    assert path.exists()
    assert "secret-token" not in path.name
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["type"] == "SERVICES"
    assert payload["service"]["namespace"] == "ns"
    assert payload["service"]["name"] == scope
    assert payload["service"]["service_type"] == "SERVICE_TYPE_AI_AGENT"
    assert payload["service"]["revision"] == "rev-1"
    assert payload["services"][0]["name"] == "agent"
    assert payload["services"][0]["service_type"] == "SERVICE_TYPE_AI_AGENT"

    # New context restores the snapshot from disk and marks it cache_loaded.
    restored_context = create(persist_enable=True, name="persist")
    snapshot = restored_context.engine.registry.read_agent_services("ns", scope)
    assert snapshot.cache_loaded is True
    assert snapshot.catalog_revision == "rev-1"
    assert [item.name for item in snapshot.services] == ["agent"]
    # First successful remote refresh clears cache_loaded.
    stubs[-1].catalog(catalog_response(revision="rev-1", services=[{"name": "agent"}]))
    refreshed = await AgentDiscoveryAPI(restored_context).async_get_agent_services(
        GetAgentServicesRequest("ns"))
    assert refreshed.cache_loaded is False


@pytest.mark.asyncio
async def test_persist_enable_false_skips_write_and_restore(agent_runtime):
    stubs, create, tmp_path = agent_runtime
    context = create(persist_enable=False, name="memory")
    stubs[0].catalog(catalog_response(revision="rev-1", services=[{"name": "agent"}]))
    await AgentDiscoveryAPI(context).async_get_agent_services(GetAgentServicesRequest("ns"))
    await asyncio.to_thread(context.engine.file_cache.queue.join)
    assert not list((tmp_path / "memory").glob("*agent_services*"))
    scope = scope_of(context)
    second = create(persist_enable=False, name="memory")
    assert second.engine.registry.read_agent_services("ns", scope) is None


@pytest.mark.asyncio
async def test_restore_ignores_other_scopes_and_removes_stale_backups(agent_runtime):
    stubs, create, tmp_path = agent_runtime
    context = create(persist_enable=True, name="persist")
    stubs[0].catalog(catalog_response(revision="rev-1", services=[{"name": "agent"}]))
    await AgentDiscoveryAPI(context).async_get_agent_services(GetAgentServicesRequest("ns"))
    await asyncio.to_thread(context.engine.file_cache.queue.join)
    persist_dir = tmp_path / "persist"
    current = persist_dir / f"svc#ns#{scope_of(context)}#agent_services.json"
    payload = current.read_text(encoding="utf-8")
    fresh = persist_dir / "svc#ns#connector-sha256-other#agent_services.json"
    stale = persist_dir / "svc#ns#connector-sha256-stale#agent_services.json"
    fresh.write_text(payload, encoding="utf-8")
    stale.write_text(payload, encoding="utf-8")
    old = time.time() - 30 * 24 * 60 * 60
    os.utime(stale, (old, old))

    restored = create(persist_enable=True, name="persist")
    registry = restored.engine.registry
    assert registry.read_agent_services("ns", scope_of(restored)).catalog_revision == "rev-1"
    assert registry.read_agent_services("ns", "connector-sha256-other") is None
    assert registry.read_agent_services("ns", "connector-sha256-stale") is None
    assert fresh.exists()
    assert not stale.exists()


@pytest.mark.asyncio
async def test_catalog_expires_and_watch_prevents_eviction(agent_runtime):
    stubs, create, _ = agent_runtime
    context = create(extra={"service_expire_time": 5000})
    stubs[0].catalog(catalog_response(revision="rev-1", services=[{"name": "agent"}]))
    api = AgentDiscoveryAPI(context)
    await api.async_get_agent_services(GetAgentServicesRequest("ns"))
    key = ServiceEventKey("ns", scope_of(context), EventType.AgentServices)
    cache = context.engine.registry
    cache.service_map[key].last_visit_time -= 10
    api.watch_agent_services("ns")
    assert await context.engine._run_async(cache.expire_services()) == []
    api.unwatch_agent_services("ns")
    cache.service_map[key].last_visit_time -= 10
    assert await context.engine._run_async(cache.expire_services()) == [key]
    assert key not in cache.service_map
    assert key not in context.engine.update_task_set


@pytest.mark.asyncio
async def test_discover_agent_instances_sends_one_shot_request(agent_runtime):
    stubs, create, _ = agent_runtime
    context = create()
    stub = stubs[0]
    stub.instance_handler = lambda request: instance_response(instances=[
        agent_instance("i-1"),
        agent_instance("external", namespace="other"),
        agent_instance("external-svc", service="other"),
    ])
    api = AgentDiscoveryAPI(context)
    response = await api.async_discover_agent_instances(
        DiscoverAgentInstancesRequest("ns", "agent"))
    instance_calls = [call for call in stub.calls if call[0] == 1]
    assert len(instance_calls) == 1
    request = instance_calls[0][1]
    assert request.service.name.value == "agent"
    assert request.service.namespace.value == "ns"
    assert request.service.revision.value == ""
    assert request.service.service_type == 0
    assert stub.metadata.get("x-polaris-token") == "secret-token"
    assert [node.get_id() for node in response.instances] == ["i-1"]
    # One-shot queries never create persistent streams or shared instance cache entries.
    assert context.engine.svc_connector._streams == {}
    assert context.engine.registry.service_map == {}


@pytest.mark.asyncio
async def test_discover_agent_instances_accepts_async_iterable_only_stream(agent_runtime):
    stubs, create, _ = agent_runtime
    context = create()
    stub = stubs[0]
    stub.async_iterable_only = True
    stub.instance_handler = lambda request: instance_response(instances=[agent_instance()])
    api = AgentDiscoveryAPI(context)

    response = await api.async_discover_agent_instances(
        DiscoverAgentInstancesRequest("ns", "agent"),
    )

    assert [node.get_id() for node in response.instances] == ["i-1"]
    assert stub.last_stream.cancelled is True
    assert context.engine.svc_connector._streams == {}


@pytest.mark.asyncio
async def test_discover_agent_instances_rejects_empty_async_iterable_stream(agent_runtime):
    stubs, create, _ = agent_runtime
    context = create()
    stub = stubs[0]
    stub.async_iterable_only = True
    stub.empty = True
    api = AgentDiscoveryAPI(context)

    with pytest.raises(SDKError) as error:
        await api.async_discover_agent_instances(
            DiscoverAgentInstancesRequest("ns", "agent"),
        )

    assert error.value.err_code == ErrorCode.ErrCodeInvalidResponse
    assert stub.last_stream.cancelled is True


@pytest.mark.asyncio
async def test_discover_agent_instances_validation_and_business_errors(agent_runtime):
    stubs, create, _ = agent_runtime
    context = create()
    stub = stubs[0]
    api = AgentDiscoveryAPI(context)

    stub.instance_handler = lambda request: response_pb2.DiscoverResponse(code={"value": 200001}, type=1)
    with pytest.raises(SDKError) as error:
        await api.async_discover_agent_instances(DiscoverAgentInstancesRequest("ns", "agent"))
    assert error.value.err_code == ErrorCode.ErrCodeInvalidResponse

    stub.instance_handler = lambda request: instance_response(instances=[agent_instance()], alias_for=("ns", "other"))
    with pytest.raises(SDKError) as error:
        await api.async_discover_agent_instances(DiscoverAgentInstancesRequest("ns", "agent"))
    assert error.value.err_code == ErrorCode.ErrCodeInvalidResponse

    stub.instance_handler = lambda request: instance_response(instances=[agent_instance(namespace=None)])
    with pytest.raises(SDKError):
        await api.async_discover_agent_instances(DiscoverAgentInstancesRequest("ns", "agent"))

    stub.instance_handler = lambda request: response_pb2.DiscoverResponse(code={"value": 403001}, type=1)
    with pytest.raises(SDKError) as error:
        await api.async_discover_agent_instances(DiscoverAgentInstancesRequest("ns", "agent"))
    assert error.value.err_code == ErrorCode.ErrCodeUnauthorized

    stub.instance_handler = lambda request: response_pb2.DiscoverResponse(code={"value": 400301}, type=1)
    with pytest.raises(SDKError) as error:
        await api.async_discover_agent_instances(DiscoverAgentInstancesRequest("ns", "agent"))
    assert error.value.server_code == 400301

    stub.instance_handler = lambda request: instance_response(instances=[agent_instance()], response_type=3)
    with pytest.raises(SDKError) as error:
        await api.async_discover_agent_instances(DiscoverAgentInstancesRequest("ns", "agent"))
    assert error.value.err_code == ErrorCode.ErrCodeInvalidResponse


@pytest.mark.asyncio
async def test_discover_agent_instances_timeout_cancels_request(agent_runtime):
    stubs, create, _ = agent_runtime
    context = create(extra={"timeout": 100})
    context.config.get_global().get_api().timeout = 100
    stub = stubs[0]
    cancelled = threading.Event()

    def slow(request):
        async def wait():
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled.set()
                raise
            return instance_response()
        return wait

    stub.instance_handler = slow
    api = AgentDiscoveryAPI(context)
    with pytest.raises(SDKError) as error:
        await api.async_discover_agent_instances(DiscoverAgentInstancesRequest("ns", "agent"))
    assert error.value.err_code == ErrorCode.ErrCodeAPITimeoutError


def test_agent_discovery_sync_api_and_context_borrowing(agent_runtime):
    stubs, create, _ = agent_runtime
    context = create()
    stubs[0].catalog(catalog_response(services=[{"name": "agent"}]))
    stub = stubs[0]
    stub.instance_handler = lambda request: instance_response(instances=[agent_instance()])
    api = AgentDiscoveryAPI(context)
    snapshot = api.get_agent_services(GetAgentServicesRequest("ns"))
    assert snapshot.catalog_revision == "rev-1"
    response = api.discover_agent_instances(DiscoverAgentInstancesRequest("ns", "agent"))
    assert [node.get_id() for node in response.instances] == ["i-1"]
    api.destroy()
    assert not context.is_destroy()
    with pytest.raises(SDKError) as error:
        api.get_agent_services(GetAgentServicesRequest("ns"))
    assert error.value.err_code == ErrorCode.ErrCodeInvalidStateError
