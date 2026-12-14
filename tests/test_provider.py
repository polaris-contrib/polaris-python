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

"""Provider lifecycle tests with fake RPCs on the real SDK runtime."""

from __future__ import annotations

import asyncio
import copy
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from polarismesh_specification.api.v1.service_manage import response_pb2, service_pb2

from polaris.api.config import SDKContext
from polaris.api.consumer import ConsumerAPI
from polaris.api.provider import ProviderAPI
from polaris.pkg.config.api import Configuration
from polaris.pkg.flow.impl import Engine
from polaris.pkg.flow.register import RegisterStateManager
from polaris.pkg.flow.sync_flow import SyncEngine
from polaris.pkg.model.error import ErrorCode, SDKError, ServerCode
from polaris.pkg.model.server import (
    InstanceDeRegisterRequest,
    InstanceHeartbeatRequest,
    InstanceRegisterRequest,
    InstanceRegisterResponse,
)
from polaris.pkg.model.service import GetInstancesRequest
from polaris.plugin.server_connector.grpc_connector.connection import GrpcConnection
from polaris.plugin.server_connector.grpc_connector.grpc_client import GrpcConnector
from polaris.plugin_manager import InitContext, PluginManager


def registration(**kwargs):
    return InstanceRegisterRequest("svc", "service-token", "ns", "127.0.0.1", 8080, **kwargs)


def deregistration(instance_id="instance-id"):
    return InstanceDeRegisterRequest("svc", "service-token", "ns", "127.0.0.1", 8080, instance_id)


def heartbeat_request():
    return InstanceHeartbeatRequest("svc", "service-token", "ns", "instance-id", "127.0.0.1", 8080)


class FakeProviderStub:
    """Record protobuf calls, loop ownership and cancellation without network I/O."""

    def __init__(self):
        self.calls = []
        self.register_code = ServerCode.ExecuteSuccess
        self.register_error = None
        self.register_error_version = None
        self.instance_id = "instance-id"
        self.deregister_code = ServerCode.ExecuteSuccess
        self.heartbeat_code = ServerCode.ExecuteSuccess
        self.register_started = threading.Event()
        self.heartbeat_started = threading.Event()
        self.heartbeat_cancelled = threading.Event()
        self.heartbeat_cancel_release = None
        self.block_heartbeat = False
        self.block_register = False
        self.register_block_port = None
        self.register_release = None

    def record(self, method, request, metadata):
        self.calls.append((method, copy.deepcopy(request), dict(metadata),
                           asyncio.get_running_loop(), threading.current_thread()))

    async def RegisterInstance(self, request, timeout=None, metadata=()):
        self.record("register", request, metadata)
        self.register_started.set()
        if (self.register_error is not None
                and (self.register_error_version is None
                     or request.version.value == self.register_error_version)):
            raise self.register_error
        if self.block_register or request.port.value == self.register_block_port:
            await self.register_release.wait()
        return response_pb2.Response(code={"value": self.register_code},
                                     instance=service_pb2.Instance(id={"value": self.instance_id}))

    async def DeregisterInstance(self, request, timeout=None, metadata=()):
        self.record("deregister", request, metadata)
        return response_pb2.Response(code={"value": self.deregister_code})

    async def Heartbeat(self, request, timeout=None, metadata=()):
        self.record("heartbeat", request, metadata)
        self.heartbeat_started.set()
        if self.block_heartbeat:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.heartbeat_cancelled.set()
                if self.heartbeat_cancel_release is not None:
                    await self.heartbeat_cancel_release.wait()
                raise
        return response_pb2.Response(code={"value": self.heartbeat_code})


@pytest.fixture
def provider_runtime(monkeypatch):
    config = Configuration()
    config.set_default()
    connector = GrpcConnector(InitContext(config=config))
    stub = FakeProviderStub()

    async def fake_stub(self, address):
        return stub

    monkeypatch.setattr(GrpcConnection, "_stub", fake_stub)
    engine = Engine(config=config, connector=connector)
    ready = threading.Event()

    def run_loop():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        engine.loop = loop
        ready.set()
        try:
            loop.run_forever()
        finally:
            pending = list(asyncio.all_tasks(loop))
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.close()
            engine.loop = None

    engine.thread = threading.Thread(target=run_loop, daemon=True)
    engine.thread.start()
    assert ready.wait(2)
    provider = ProviderAPI(SDKContext(config, PluginManager(), engine))
    try:
        yield provider, engine, stub
    finally:
        provider.destroy()
        engine.thread.join(2)
        assert not engine.thread.is_alive()


def test_sync_provider_operations_use_one_runtime_loop(provider_runtime):
    provider, engine, stub = provider_runtime
    request = registration()
    assert provider.register(request).instance_id == "instance-id"
    assert request.instance_id == "instance-id"
    assert provider.heartbeat(heartbeat_request()) is None
    assert provider.deregister(deregistration()) is None
    assert [call[0] for call in stub.calls] == ["register", "heartbeat", "deregister"]
    assert all(call[3] is engine.loop and call[4] is engine.thread for call in stub.calls)
    assert "async-regis" not in stub.calls[0][2]
    assert not stub.calls[0][1].HasField("health_check")


@pytest.mark.asyncio
async def test_async_provider_operations_use_same_runtime_loop(provider_runtime):
    provider, engine, stub = provider_runtime
    assert (await provider.async_register(registration())).instance_id == "instance-id"
    assert await provider.async_heartbeat(heartbeat_request()) is None
    assert await provider.async_deregister(deregistration()) is None
    assert all(call[3] is engine.loop and call[4] is engine.thread for call in stub.calls)


@pytest.mark.parametrize("method", ["register_instance", "register"])
def test_sync_automatic_registration_uses_default_ttl_and_headers(provider_runtime, method):
    provider, engine, stub = provider_runtime
    request = registration(auto_heartbeat=method == "register")
    assert getattr(provider, method)(request).instance_id == "instance-id"
    assert request.ttl == 5
    assert request.auto_heartbeat is True
    assert "async-regis" not in stub.calls[0][2]
    assert stub.calls[0][1].health_check.heartbeat.ttl.value == 5
    assert stub.calls[0][1].health_check.type == service_pb2.HealthCheck.HEARTBEAT
    assert len(engine.register_states._states) == 1


def test_java_compatible_empty_service_token_is_sent_to_server(provider_runtime):
    provider, engine, stub = provider_runtime
    request = InstanceRegisterRequest("svc", "", "ns", "127.0.0.1", 8080, ttl=5)
    assert provider.register_instance(request).instance_id == "instance-id"
    assert provider.deregister(InstanceDeRegisterRequest(
        "svc", "", "ns", "127.0.0.1", 8080, "instance-id"
    )) is None
    register, deregister = stub.calls[0][1], stub.calls[1][1]
    assert register.service_token.value == ""
    assert deregister.service_token.value == ""
    assert engine.register_states._states == {}


@pytest.mark.asyncio
async def test_async_automatic_heartbeat_runs_after_ttl_and_stops_on_deregister(provider_runtime):
    provider, engine, stub = provider_runtime
    request = registration(ttl=1, metadata={"original": "value"})
    await provider.async_register_instance(request)
    assert not stub.heartbeat_started.is_set()
    request.host = "mutated-host"
    request.service_token = "mutated-token"
    assert await asyncio.to_thread(stub.heartbeat_started.wait, 2)
    heartbeat = next(call[1] for call in stub.calls if call[0] == "heartbeat")
    assert heartbeat.host.value == "127.0.0.1"
    assert heartbeat.service_token.value == "service-token"
    assert heartbeat.id.value == "instance-id"
    # ID-only deregistration must stop the task even without the original address.
    await provider.async_deregister(InstanceDeRegisterRequest("", "service-token", "", "", 0, "instance-id"))
    assert engine.register_states._states == {}
    call_count = len(stub.calls)
    await asyncio.sleep(1.05)
    assert len(stub.calls) == call_count


@pytest.mark.parametrize("ttl", [0, -1, 1.5, True, "5", 2 ** 32])
def test_registration_rejects_invalid_ttl(provider_runtime, ttl):
    provider, engine, stub = provider_runtime
    with pytest.raises(SDKError) as raised:
        provider.register_instance(registration(ttl=ttl))
    assert raised.value.err_code == ErrorCode.ErrCodeAPIInvalidArgument
    assert stub.calls == []


@pytest.mark.parametrize("port", [1, 65535])
def test_instance_address_requests_accept_valid_port_boundaries(port):
    InstanceRegisterRequest("svc", "service-token", "ns", "127.0.0.1", port).validate()
    InstanceHeartbeatRequest("svc", "service-token", "ns", "", "127.0.0.1", port).validate()
    InstanceDeRegisterRequest("svc", "service-token", "ns", "127.0.0.1", port).validate()


@pytest.mark.parametrize("port", [-1, 0, 65536])
def test_instance_address_requests_reject_invalid_ports(port):
    requests = [
        InstanceRegisterRequest("svc", "service-token", "ns", "127.0.0.1", port),
        InstanceHeartbeatRequest("svc", "service-token", "ns", "", "127.0.0.1", port),
        InstanceDeRegisterRequest("svc", "service-token", "ns", "127.0.0.1", port),
    ]
    for request in requests:
        with pytest.raises(SDKError, match="port should be in range"):
            request.validate()


@pytest.mark.parametrize("port", [0, 65536])
def test_registration_rejects_invalid_port_before_rpc(provider_runtime, port):
    provider, engine, stub = provider_runtime
    request = InstanceRegisterRequest("svc", "service-token", "ns", "127.0.0.1", port)
    with pytest.raises(SDKError, match="port should be in range"):
        provider.register_instance(request)
    assert stub.calls == []


@pytest.mark.parametrize("method,request_factory", [
    ("register", registration), ("register_instance", registration),
    ("heartbeat", heartbeat_request), ("deregister", deregistration),
])
@pytest.mark.asyncio
async def test_sync_provider_rejects_active_user_loop(provider_runtime, method, request_factory):
    provider, engine, stub = provider_runtime
    with pytest.raises(SDKError, match="async_") as raised:
        getattr(provider, method)(request_factory())
    assert raised.value.err_code == ErrorCode.ErrCodeInvalidStateError
    assert stub.calls == []


@pytest.mark.asyncio
async def test_sync_consumer_rejects_active_user_loop(provider_runtime):
    provider, engine, stub = provider_runtime
    with pytest.raises(SDKError, match="async_"):
        ConsumerAPI(provider.context).get_instances(GetInstancesRequest(service="svc", namespace="ns"))


@pytest.mark.asyncio
async def test_sync_provider_rejects_owner_loop(provider_runtime):
    provider, engine, stub = provider_runtime

    async def call_sync():
        provider.register(registration())

    with pytest.raises(SDKError, match="async_"):
        await engine._run_async(call_sync())
    assert stub.calls == []


@pytest.mark.parametrize("method,request_factory", [
    ("register", registration), ("register_instance", registration),
    ("heartbeat", heartbeat_request), ("deregister", deregistration),
])
def test_sync_provider_rejects_destroyed_context(provider_runtime, method, request_factory):
    provider, engine, stub = provider_runtime
    provider.destroy()
    with pytest.raises(SDKError) as raised:
        getattr(provider, method)(request_factory())
    assert raised.value.err_code == ErrorCode.ErrCodeInvalidStateError
    assert stub.calls == []


@pytest.mark.parametrize("method,request_factory", [
    ("async_register", registration), ("async_register_instance", registration),
    ("async_heartbeat", heartbeat_request), ("async_deregister", deregistration),
])
@pytest.mark.asyncio
async def test_async_provider_rejects_destroyed_context(provider_runtime, method, request_factory):
    provider, engine, stub = provider_runtime
    provider.destroy()
    with pytest.raises(SDKError) as raised:
        await getattr(provider, method)(request_factory())
    assert raised.value.err_code == ErrorCode.ErrCodeInvalidStateError


@pytest.mark.asyncio
async def test_failed_initial_registration_never_starts_heartbeats(provider_runtime):
    provider, engine, stub = provider_runtime
    stub.register_code = 500000
    with pytest.raises(SDKError) as raised:
        await provider.async_register_instance(registration())
    assert raised.value.server_code == 500000
    assert engine.register_states._states == {}


def test_failed_deregistration_still_stops_automatic_heartbeats(provider_runtime):
    provider, engine, stub = provider_runtime
    provider.register_instance(registration())
    state = next(iter(engine.register_states._states.values()))
    stub.deregister_code = 500000
    with pytest.raises(SDKError) as raised:
        provider.deregister(deregistration())
    assert raised.value.server_code == 500000
    assert state.heartbeat_task.cancelled()
    assert next(iter(engine.register_states._states.values())).heartbeat_task is None
    stub.deregister_code = ServerCode.ExecuteSuccess
    provider.deregister(InstanceDeRegisterRequest("", "service-token", "", "", 0, "instance-id"))
    assert engine.register_states._states == {}


@pytest.mark.asyncio
async def test_deregistration_cancels_inflight_heartbeat(provider_runtime):
    provider, engine, stub = provider_runtime
    stub.block_heartbeat = True
    await provider.async_register_instance(registration(ttl=1))
    assert await asyncio.to_thread(stub.heartbeat_started.wait, 2)
    await provider.async_deregister(deregistration())
    assert stub.heartbeat_cancelled.is_set()
    assert engine.register_states._states == {}


@pytest.mark.asyncio
async def test_destroy_cancels_inflight_heartbeat_before_closing_connector(provider_runtime):
    provider, engine, stub = provider_runtime
    stub.block_heartbeat = True
    await provider.async_register_instance(registration(ttl=1))
    assert await asyncio.to_thread(stub.heartbeat_started.wait, 2)
    provider.destroy()
    assert stub.heartbeat_cancelled.is_set()
    assert engine.register_states._states == {}
    assert engine.svc_connector.connection._closed
    assert not engine.thread.is_alive()


def test_repeated_registration_replaces_task_without_duplicates(provider_runtime):
    provider, engine, stub = provider_runtime
    provider.register_instance(registration())
    old = next(iter(engine.register_states._states.values()))
    provider.register_instance(registration(ttl=10))
    new = next(iter(engine.register_states._states.values()))
    assert len(engine.register_states._states) == 1
    assert old.heartbeat_task.cancelled()
    assert new.request.ttl == 10


def test_concurrent_registration_and_deregistration_are_serialized(provider_runtime):
    provider, engine, stub = provider_runtime

    async def setup():
        stub.register_release = asyncio.Event()

    engine._run_sync(setup())
    stub.block_register = True
    with ThreadPoolExecutor(2) as pool:
        register = pool.submit(provider.register_instance, registration())
        assert stub.register_started.wait(2)
        deregister = pool.submit(provider.deregister, deregistration(instance_id=""))
        engine.loop.call_soon_threadsafe(stub.register_release.set)
        assert register.result(2).instance_id == "instance-id"
        assert deregister.result(2) is None
    assert [call[0] for call in stub.calls] == ["register", "deregister"]
    assert engine.register_states._states == {}


def test_legacy_sync_engine_inherits_shared_provider_flows():
    assert SyncEngine.sync_register is Engine.sync_register
    assert SyncEngine.sync_deregister is Engine.sync_deregister
    assert SyncEngine.sync_heartbeat is Engine.sync_heartbeat


class FakeLifecycleRPC:
    def __init__(self):
        self.error = None
        self.register_error = None
        self.heartbeats = []
        self.registrations = []
        self.register_started = asyncio.Event()
        self.register_release = None

    async def heartbeat(self, request):
        self.heartbeats.append(copy.deepcopy(request))
        if self.error:
            raise self.error

    async def register(self, request):
        self.registrations.append(copy.deepcopy(request))
        self.register_started.set()
        if self.register_release is not None:
            await self.register_release.wait()
        if self.register_error:
            raise self.register_error
        return InstanceRegisterResponse("replacement-id")


@pytest.fixture
async def lifecycle():
    rpc = FakeLifecycleRPC()
    manager = RegisterStateManager(rpc.register, rpc.heartbeat, 30000)
    request = registration(ttl=5, auto_heartbeat=True, instance_id="original-id")
    await manager.put(request)
    state = next(iter(manager._states.values()))
    state.first_register_time -= 31
    try:
        yield manager, state, rpc
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_two_not_found_heartbeats_trigger_reregistration(lifecycle):
    manager, state, rpc = lifecycle
    rpc.error = SDKError(ErrorCode.ErrCodeServerError, "missing", ServerCode.NotFoundResource)
    await manager._heartbeat_once(state)
    assert state.re_register_task is None
    await manager._heartbeat_once(state)
    await state.re_register_task
    assert len(rpc.registrations) == 1
    assert state.request.instance_id == "replacement-id"
    assert state.heartbeat_fail_count == state.re_register_count == 0
    rpc.error = None
    await manager._heartbeat_once(state)
    assert rpc.heartbeats[-1].instance_id == "replacement-id"


@pytest.mark.asyncio
async def test_original_id_deregister_removes_recovered_instance(provider_runtime):
    provider, engine, stub = provider_runtime
    await provider.async_register_instance(registration())

    async def recover():
        state = next(iter(engine.register_states._states.values()))
        state.first_register_time -= 31
        stub.heartbeat_code = ServerCode.NotFoundResource
        stub.instance_id = "replacement-id"
        await engine.register_states._heartbeat_once(state)
        await engine.register_states._heartbeat_once(state)
        await state.re_register_task
        assert state.request.instance_id == "replacement-id"

    await engine._run_async(recover())
    await provider.async_deregister(InstanceDeRegisterRequest("", "service-token", "", "", 0, "instance-id"))
    assert engine.register_states._states == {}
    assert stub.calls[-1][0] == "deregister"
    assert stub.calls[-1][1].id.value == "replacement-id"


@pytest.mark.asyncio
async def test_removing_one_instance_keeps_other_heartbeats(lifecycle):
    manager, state, rpc = lifecycle
    other = InstanceRegisterRequest("svc", "service-token", "ns", "127.0.0.1", 8081,
                                    ttl=5, auto_heartbeat=True, instance_id="other-id")
    await manager.put(other)
    stopped = await manager.stop(deregistration(instance_id="original-id"))
    assert stopped is not None
    manager.forget(stopped)
    assert state.heartbeat_task.cancelled()
    remaining = next(iter(manager._states.values()))
    assert remaining.request.port == 8081
    assert not remaining.heartbeat_task.done()


@pytest.mark.asyncio
async def test_unknown_id_does_not_stop_instance_at_same_address(lifecycle):
    manager, state, rpc = lifecycle
    assert await manager.stop(deregistration(instance_id="unknown-id")) is None
    assert len(manager._states) == 1
    assert not state.heartbeat_task.done()


@pytest.mark.asyncio
async def test_shutdown_on_sdk_loop_stops_tasks_without_deadlock(provider_runtime):
    provider, engine, stub = provider_runtime
    await provider.async_register_instance(registration())
    destroyed = threading.Event()

    async def close():
        provider.destroy()
        destroyed.set()

    asyncio.run_coroutine_threadsafe(close(), engine.loop)
    assert await asyncio.to_thread(destroyed.wait, 2)
    await asyncio.to_thread(engine.thread.join, 2)
    assert not engine.thread.is_alive()
    assert engine.loop is None
    assert engine.register_states._states == {}


@pytest.mark.parametrize("error", [
    SDKError(ErrorCode.ErrCodeNetworkError, "network"),
    SDKError(ErrorCode.ErrCodeServerError, "server", 500000),
    RuntimeError("unexpected failure"),
])
@pytest.mark.asyncio
async def test_other_errors_keep_heartbeats_running_without_reregistering(lifecycle, error):
    manager, state, rpc = lifecycle
    state.heartbeat_fail_count = 1
    rpc.error = error
    for _ in range(4):
        await manager._heartbeat_once(state)
    assert len(rpc.heartbeats) == 4
    assert state.heartbeat_fail_count == 0
    assert state.re_register_task is None


@pytest.mark.asyncio
async def test_success_resets_consecutive_not_found_counter(lifecycle):
    manager, state, rpc = lifecycle
    rpc.error = SDKError(ErrorCode.ErrCodeServerError, "missing", ServerCode.NotFoundResource)
    await manager._heartbeat_once(state)
    rpc.error = None
    await manager._heartbeat_once(state)
    rpc.error = SDKError(ErrorCode.ErrCodeServerError, "missing", ServerCode.NotFoundResource)
    await manager._heartbeat_once(state)
    assert state.heartbeat_fail_count == 1
    assert state.re_register_task is None


@pytest.mark.asyncio
async def test_reregister_respects_minimum_interval(lifecycle):
    manager, state, rpc = lifecycle
    state.first_register_time = asyncio.get_running_loop().time()
    rpc.error = SDKError(ErrorCode.ErrCodeServerError, "missing", ServerCode.NotFoundResource)
    for _ in range(3):
        await manager._heartbeat_once(state)
    assert state.re_register_task is None
    state.first_register_time -= 31
    await manager._heartbeat_once(state)
    await state.re_register_task
    assert len(rpc.registrations) == 1


@pytest.mark.asyncio
async def test_failed_reregister_keeps_heartbeats_and_uses_capped_backoff(lifecycle, monkeypatch):
    manager, state, rpc = lifecycle
    rpc.error = SDKError(ErrorCode.ErrCodeServerError, "missing", ServerCode.NotFoundResource)
    rpc.register_error = SDKError(ErrorCode.ErrCodeNetworkError, "register failed")
    await manager._heartbeat_once(state)
    await manager._heartbeat_once(state)
    await state.re_register_task
    assert state.re_register_count == 1
    delays = []
    reregister = manager._re_register

    async def immediate_reregister(state, delay):
        delays.append(delay)
        await reregister(state, 0)

    monkeypatch.setattr(manager, "_re_register", immediate_reregister)
    monkeypatch.setattr("polaris.pkg.flow.register.random.randrange", lambda value: 0)
    for _ in range(6):
        await manager._heartbeat_once(state)
        await state.re_register_task
    assert delays == [5, 10, 20, 40, 60, 60]
    assert len(rpc.heartbeats) == 8
    assert not state.heartbeat_task.done()


@pytest.mark.asyncio
async def test_reregister_is_not_duplicated_while_rpc_is_pending(lifecycle):
    manager, state, rpc = lifecycle
    rpc.error = SDKError(ErrorCode.ErrCodeServerError, "missing", ServerCode.NotFoundResource)
    rpc.register_release = asyncio.Event()
    await manager._heartbeat_once(state)
    await manager._heartbeat_once(state)
    await asyncio.wait_for(rpc.register_started.wait(), 1)
    for _ in range(3):
        await manager._heartbeat_once(state)
    assert len(rpc.registrations) == 1
    assert state.re_register_count == 1
    rpc.register_release.set()
    await state.re_register_task


@pytest.mark.asyncio
async def test_deregister_cancels_delayed_reregister(lifecycle):
    manager, state, rpc = lifecycle
    state.re_register_count = 2
    rpc.error = SDKError(ErrorCode.ErrCodeServerError, "missing", ServerCode.NotFoundResource)
    await manager._heartbeat_once(state)
    await manager._heartbeat_once(state)
    task = state.re_register_task
    assert await manager.stop(deregistration(instance_id="original-id")) is not None
    assert task.cancelled()
    assert state.heartbeat_task.cancelled()
    assert rpc.registrations == []


@pytest.mark.asyncio
async def test_destroy_cancels_inflight_reregister(lifecycle):
    manager, state, rpc = lifecycle
    rpc.error = SDKError(ErrorCode.ErrCodeServerError, "missing", ServerCode.NotFoundResource)
    rpc.register_release = asyncio.Event()
    await manager._heartbeat_once(state)
    await manager._heartbeat_once(state)
    await asyncio.wait_for(rpc.register_started.wait(), 1)
    task = state.re_register_task
    await manager.close()
    assert task.cancelled()
    assert manager._states == {}


@pytest.mark.asyncio
async def test_replacement_id_still_cancels_old_schedule(lifecycle):
    manager, state, rpc = lifecycle
    replacement = registration(ttl=10, auto_heartbeat=True, instance_id="replacement-id")
    await manager.put(replacement)
    assert state.heartbeat_task.cancelled()
    assert len(manager._states) == 1
    assert next(iter(manager._states.values())).request.instance_id == "replacement-id"


async def _sdk_event(engine):
    async def create():
        return asyncio.Event()

    return await engine._run_async(create())


async def _arm_background_reregister(engine, state, stub):
    async def arm():
        state.first_register_time -= 31
        stub.heartbeat_code = ServerCode.NotFoundResource
        await engine.register_states._heartbeat_once(state)
        await engine.register_states._heartbeat_once(state)

    await engine._run_async(arm())


async def _await_task(engine, task):
    """Wait for a task the SDK loop created without leaving that loop."""
    async def wait():
        await task

    return await engine._run_async(wait())


@pytest.mark.asyncio
async def test_explicit_overwrite_wins_over_queued_background_reregistration(provider_runtime):
    provider, engine, stub = provider_runtime
    await provider.async_register_instance(registration(ttl=5, version="v1", metadata={"release": "v1"}))
    state = next(iter(engine.register_states._states.values()))
    release = await _sdk_event(engine)
    stub.block_register = True
    stub.register_release = release
    stub.register_started.clear()
    update = registration(ttl=5, version="v2", metadata={"release": "v2"})
    update.auto_heartbeat = True
    update_task = asyncio.create_task(provider.async_register(update))
    assert await asyncio.to_thread(stub.register_started.wait, 2)

    await _arm_background_reregister(engine, state, stub)
    assert state.re_register_task is not None
    await asyncio.sleep(0.2)
    register_calls = [call[1] for call in stub.calls if call[0] == "register"]
    assert len(register_calls) == 2
    assert register_calls[-1].version.value == "v2"

    engine.loop.call_soon_threadsafe(release.set)
    assert (await update_task).instance_id == "instance-id"
    assert state.re_register_task.cancelled()
    assert state.heartbeat_task.cancelled()
    assert len(engine.register_states._states) == 1
    current = next(iter(engine.register_states._states.values()))
    assert current.request.version == "v2"
    assert current.request.metadata == {"release": "v2"}
    assert [call[1].version.value for call in stub.calls if call[0] == "register"] == ["v1", "v2"]

    stub.block_register = False
    await _arm_background_reregister(engine, current, stub)
    await _await_task(engine, current.re_register_task)
    last = [call[1] for call in stub.calls if call[0] == "register"][-1]
    assert last.version.value == "v2"
    assert dict(last.metadata) == {"release": "v2"}


@pytest.mark.asyncio
async def test_background_reregistration_finishes_before_explicit_overwrite(provider_runtime):
    provider, engine, stub = provider_runtime
    await provider.async_register_instance(registration(ttl=5, version="v1", metadata={"release": "v1"}))
    state = next(iter(engine.register_states._states.values()))
    release = await _sdk_event(engine)
    stub.block_register = True
    stub.register_release = release
    stub.register_started.clear()

    await _arm_background_reregister(engine, state, stub)
    assert await asyncio.to_thread(stub.register_started.wait, 2)
    register_calls = [call[1] for call in stub.calls if call[0] == "register"]
    assert len(register_calls) == 2
    assert register_calls[-1].version.value == "v1"

    update = registration(ttl=5, version="v2", metadata={"release": "v2"})
    update.auto_heartbeat = True
    update_task = asyncio.create_task(provider.async_register(update))
    await asyncio.sleep(0.2)
    assert len([call for call in stub.calls if call[0] == "register"]) == 2

    engine.loop.call_soon_threadsafe(release.set)
    assert (await update_task).instance_id == "instance-id"
    assert len(engine.register_states._states) == 1
    current = next(iter(engine.register_states._states.values()))
    assert current.request.version == "v2"
    assert current.request.metadata == {"release": "v2"}
    assert [call[1].version.value for call in stub.calls if call[0] == "register"] == ["v1", "v1", "v2"]


@pytest.mark.asyncio
async def test_deregister_waits_for_inflight_background_reregistration(provider_runtime):
    provider, engine, stub = provider_runtime
    await provider.async_register_instance(registration(ttl=5, version="v1"))
    state = next(iter(engine.register_states._states.values()))
    release = await _sdk_event(engine)
    stub.block_register = True
    stub.register_release = release
    stub.register_started.clear()

    await _arm_background_reregister(engine, state, stub)
    assert await asyncio.to_thread(stub.register_started.wait, 2)
    deregister_task = asyncio.create_task(provider.async_deregister(deregistration(instance_id="")))
    await asyncio.sleep(0.2)
    assert engine.register_states._states

    engine.loop.call_soon_threadsafe(release.set)
    await deregister_task
    assert engine.register_states._states == {}
    assert stub.calls[-1][0] == "deregister"
    assert stub.calls[-1][1].id.value == "instance-id"


@pytest.mark.asyncio
async def test_failed_overwrite_keeps_registered_state_and_background_reregistration(provider_runtime):
    provider, engine, stub = provider_runtime
    await provider.async_register_instance(registration(ttl=5, version="v1", metadata={"release": "v1"}))
    state = next(iter(engine.register_states._states.values()))
    stub.register_error = SDKError(ErrorCode.ErrCodeServerError, "overwrite rejected", 500000)
    stub.register_error_version = "v2"

    with pytest.raises(SDKError) as raised:
        await provider.async_register_instance(registration(ttl=5, version="v2", metadata={"release": "v2"}))
    assert raised.value.server_code == 500000
    assert next(iter(engine.register_states._states.values())) is state
    assert not state.heartbeat_task.done()

    await _arm_background_reregister(engine, state, stub)
    await _await_task(engine, state.re_register_task)
    assert state.request.version == "v1"
    assert state.request.metadata == {"release": "v1"}
    assert [call[1].version.value for call in stub.calls if call[0] == "register"] == ["v1", "v2", "v1"]


@pytest.mark.asyncio
async def test_destroy_cancels_queued_background_reregistration_without_deadlock(provider_runtime):
    provider, engine, stub = provider_runtime
    await provider.async_register_instance(registration(ttl=5, version="v1"))
    state = next(iter(engine.register_states._states.values()))
    release = await _sdk_event(engine)
    stub.block_register = True
    stub.register_release = release
    stub.register_started.clear()
    update = registration(ttl=5, version="v2")
    update.auto_heartbeat = True
    update_task = asyncio.create_task(provider.async_register(update))
    assert await asyncio.to_thread(stub.register_started.wait, 2)

    await _arm_background_reregister(engine, state, stub)
    assert state.re_register_task is not None
    await asyncio.to_thread(provider.destroy)
    with pytest.raises(asyncio.CancelledError):
        await update_task
    assert engine.register_states._states == {}
    assert not engine.thread.is_alive()


@pytest.mark.asyncio
async def test_registration_locks_are_per_instance_address(provider_runtime):
    provider, engine, stub = provider_runtime
    release = await _sdk_event(engine)
    stub.register_release = release
    stub.register_block_port = 8080
    stub.register_started.clear()
    blocked = asyncio.create_task(provider.async_register_instance(registration(ttl=5)))
    assert await asyncio.to_thread(stub.register_started.wait, 2)

    other = await provider.async_register_instance(InstanceRegisterRequest(
        "svc", "service-token", "ns", "127.0.0.1", 8081, ttl=5,
    ))
    assert other.instance_id == "instance-id"
    engine.loop.call_soon_threadsafe(release.set)
    assert (await blocked).instance_id == "instance-id"
    assert len(engine.register_states._states) == 2


@pytest.mark.asyncio
async def test_operation_locks_are_not_shared_between_managers():
    first = RegisterStateManager(None, None, 30000)
    second = RegisterStateManager(None, None, 30000)
    try:
        assert first.operation_lock(registration()) is not second.operation_lock(registration())
    finally:
        await first.close()
        await second.close()


@pytest.mark.parametrize("follow_up", ["overwrite", "deregister"])
@pytest.mark.asyncio
async def test_first_registration_commits_before_follow_up(provider_runtime, monkeypatch, follow_up):
    provider, engine, stub = provider_runtime
    original_register = stub.RegisterInstance

    async def run():
        first_queued = asyncio.Event()
        release_first = asyncio.Event()
        follow_up_entered = asyncio.Event()
        store = {}
        pending = []

        async def register(request, timeout=None, metadata=()):
            version = request.version.value
            if version == "v1":
                async def commit():
                    first_queued.set()
                    await release_first.wait()
                    store[stub.instance_id] = (version, dict(request.metadata))

                pending.append(asyncio.create_task(commit()))
                if "async-regis" not in dict(metadata):
                    await pending[0]
            else:
                store[stub.instance_id] = (version, dict(request.metadata))
                follow_up_entered.set()
            return await original_register(request, timeout, metadata)

        async def deregister(request, timeout=None, metadata=()):
            removed = store.pop(request.id.value, None)
            follow_up_entered.set()
            code = ServerCode.ExecuteSuccess if removed is not None else ServerCode.NotFoundResource
            return response_pb2.Response(code={"value": code})

        async def register_then_follow_up():
            first = await provider.async_register_instance(registration(version="v1", metadata={"release": "v1"}))
            if follow_up == "overwrite":
                await provider.async_register_instance(registration(version="v2", metadata={"release": "v2"}))
            else:
                await provider.async_deregister(InstanceDeRegisterRequest("", "service-token", "", "", 0,
                                                                          first.instance_id))

        monkeypatch.setattr(stub, "RegisterInstance", register)
        monkeypatch.setattr(stub, "DeregisterInstance", deregister)
        workflow = asyncio.create_task(register_then_follow_up())
        try:
            await asyncio.wait_for(first_queued.wait(), 1)
            if stub.register_started.is_set():
                await asyncio.wait_for(follow_up_entered.wait(), 1)
        finally:
            release_first.set()
            await asyncio.gather(workflow, *pending)
        expected = {stub.instance_id: ("v2", {"release": "v2"})} if follow_up == "overwrite" else {}
        assert store == expected
        assert all("async-regis" not in call[2] for call in stub.calls if call[0] == "register")

    await engine._run_async(run())


@pytest.mark.asyncio
async def test_id_only_deregister_waits_for_snapshot_replacement(provider_runtime):
    provider, engine, stub = provider_runtime
    stub.block_heartbeat = True
    first = await provider.async_register_instance(registration(ttl=1, version="v1"))
    previous = next(iter(engine.register_states._states.values()))
    assert await asyncio.to_thread(stub.heartbeat_started.wait, 2)

    async def replace_then_deregister():
        stub.heartbeat_cancel_release = asyncio.Event()
        stub.instance_id = "current-id"
        update = asyncio.create_task(provider.async_register_instance(registration(ttl=5, version="v2")))
        deregister = None
        try:
            assert await asyncio.to_thread(stub.heartbeat_cancelled.wait, 2)
            deregister = asyncio.create_task(provider.async_deregister(
                InstanceDeRegisterRequest("", "service-token", "", "", 0, first.instance_id),
            ))
            await asyncio.sleep(0)
            assert not deregister.done()
            assert all(call[0] != "deregister" for call in stub.calls)
        finally:
            stub.heartbeat_cancel_release.set()
            await update
            if deregister is not None:
                await deregister

    await engine._run_async(replace_then_deregister())
    assert previous.heartbeat_task.cancelled()
    assert engine.register_states._states == {}
    assert stub.calls[-1][0] == "deregister"
    assert stub.calls[-1][1].id.value == "current-id"


@pytest.mark.asyncio
async def test_legacy_connector_register_signature_supports_background_recovery(provider_runtime, monkeypatch):
    provider, engine, stub = provider_runtime
    register = engine.svc_connector.register_instance

    async def legacy_register(request):
        return await register(request)

    monkeypatch.setattr(engine.svc_connector, "register_instance", legacy_register)
    await provider.async_register_instance(registration())
    state = next(iter(engine.register_states._states.values()))
    await _arm_background_reregister(engine, state, stub)
    await _await_task(engine, state.re_register_task)

    assert [call[0] for call in stub.calls].count("register") == 2


@pytest.mark.asyncio
async def test_background_reregistration_waits_for_server_write(provider_runtime):
    provider, engine, stub = provider_runtime
    await provider.async_register_instance(registration(ttl=5, version="v1"))
    state = next(iter(engine.register_states._states.values()))
    await _arm_background_reregister(engine, state, stub)
    await _await_task(engine, state.re_register_task)
    last = [call for call in stub.calls if call[0] == "register"][-1]
    assert "async-regis" not in last[2]


@pytest.mark.asyncio
async def test_non_heartbeat_overwrite_stops_previous_schedule(provider_runtime):
    provider, engine, stub = provider_runtime
    await provider.async_register_instance(registration(ttl=5, version="v1"))
    state = next(iter(engine.register_states._states.values()))

    assert (await provider.async_register(registration(ttl=5, version="v2"))).instance_id == "instance-id"

    assert state.heartbeat_task.cancelled()
    current = next(iter(engine.register_states._states.values()))
    assert current.request.version == "v2"
    assert current.heartbeat_task is None and current.re_register_task is None
    last = [call for call in stub.calls if call[0] == "register"][-1]
    assert "async-regis" not in last[2]


@pytest.mark.asyncio
async def test_register_lock_uses_address_not_stale_instance_id():
    manager = RegisterStateManager(None, None, 30000)
    try:
        await manager.put(registration(ttl=5, auto_heartbeat=True, instance_id="stale-id"))
        moved = registration(ttl=5, instance_id="stale-id")
        moved.port = 8081
        assert manager.operation_lock(moved) is manager.operation_lock(
            InstanceRegisterRequest("svc", "service-token", "ns", "127.0.0.1", 8081),
        )
        assert manager.operation_lock(moved) is not manager.operation_lock(registration())
    finally:
        await manager.close()


@pytest.mark.parametrize("auto_heartbeat", [True, False])
@pytest.mark.asyncio
async def test_overwrite_after_recovery_keeps_original_id_deregistration(provider_runtime, auto_heartbeat):
    provider, engine, stub = provider_runtime
    await provider.async_register_instance(registration())
    state = next(iter(engine.register_states._states.values()))

    async def recover():
        state.first_register_time -= 31
        stub.heartbeat_code = ServerCode.NotFoundResource
        stub.instance_id = "replacement-id"
        await engine.register_states._heartbeat_once(state)
        await engine.register_states._heartbeat_once(state)
        await state.re_register_task

    await engine._run_async(recover())
    stub.heartbeat_code = ServerCode.ExecuteSuccess
    stub.instance_id = "explicit-id"
    await provider.async_register(registration(version="v2", auto_heartbeat=auto_heartbeat))
    current = next(iter(engine.register_states._states.values()))
    assert current.request.instance_id == "explicit-id"
    assert {"instance-id", "replacement-id", "explicit-id"} <= current.instance_ids
    assert (current.heartbeat_task is not None) == auto_heartbeat

    await provider.async_deregister(
        InstanceDeRegisterRequest("", "service-token", "", "", 0, "instance-id"),
    )
    assert engine.register_states._states == {}
    assert stub.calls[-1][0] == "deregister"
    assert stub.calls[-1][1].id.value == "explicit-id"


@pytest.mark.asyncio
async def test_id_only_deregister_waits_for_non_heartbeat_overwrite(provider_runtime):
    provider, engine, stub = provider_runtime
    first = await provider.async_register(registration(version="v1"))
    release = await _sdk_event(engine)
    stub.register_release = release
    stub.register_block_port = 8080
    stub.register_started.clear()
    update = asyncio.create_task(provider.async_register(registration(version="v2")))
    assert await asyncio.to_thread(stub.register_started.wait, 2)

    deregister = asyncio.create_task(provider.async_deregister(
        InstanceDeRegisterRequest("", "service-token", "", "", 0, first.instance_id),
    ))
    await asyncio.sleep(0.2)
    assert not deregister.done()
    assert all(call[0] != "deregister" for call in stub.calls)

    engine.loop.call_soon_threadsafe(release.set)
    assert (await update).instance_id == "instance-id"
    await deregister
    assert [call[1].version.value for call in stub.calls if call[0] == "register"] == ["v1", "v2"]
    assert stub.calls[-1][0] == "deregister"
    assert engine.register_states._states == {}


@pytest.mark.asyncio
async def test_cancelled_registration_keeps_lock_until_server_commits(provider_runtime, monkeypatch):
    provider, engine, stub = provider_runtime
    original_register = stub.RegisterInstance
    store = {}
    pending = []
    queued = threading.Event()
    commit_release = await _sdk_event(engine)

    async def register(request, timeout=None, metadata=()):
        queued.set()

        async def commit():
            await commit_release.wait()
            store[stub.instance_id] = request.version.value

        # The server commits the write on its own, even when the client gives up.
        pending.append(asyncio.create_task(commit()))
        if "async-regis" not in dict(metadata):
            await pending[-1]
        return await original_register(request, timeout, metadata)

    async def deregister(request, timeout=None, metadata=()):
        stub.record("deregister", request, metadata)
        removed = store.pop(request.id.value, None)
        code = ServerCode.ExecuteSuccess if removed is not None else ServerCode.NotFoundResource
        return response_pb2.Response(code={"value": code})

    monkeypatch.setattr(stub, "RegisterInstance", register)
    monkeypatch.setattr(stub, "DeregisterInstance", deregister)

    register_task = asyncio.create_task(provider.async_register_instance(registration(version="v1")))
    assert await asyncio.to_thread(queued.wait, 2)
    register_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await register_task

    deregister_task = asyncio.create_task(provider.async_deregister(deregistration(instance_id="")))
    await asyncio.sleep(0.2)
    assert not deregister_task.done()
    assert all(call[0] != "deregister" for call in stub.calls)

    engine.loop.call_soon_threadsafe(commit_release.set)
    await deregister_task
    assert store == {}
    assert [call[0] for call in stub.calls] == ["register", "deregister"]
    assert engine.register_states._states == {}


@pytest.mark.asyncio
async def test_cancelled_deregistration_keeps_lock_until_server_answers(provider_runtime, monkeypatch):
    provider, engine, stub = provider_runtime
    await provider.async_register_instance(registration(version="v1"))
    release = await _sdk_event(engine)
    started = threading.Event()

    async def deregister(request, timeout=None, metadata=()):
        stub.record("deregister", request, metadata)
        started.set()
        await release.wait()
        return response_pb2.Response(code={"value": ServerCode.ExecuteSuccess})

    monkeypatch.setattr(stub, "DeregisterInstance", deregister)
    deregister_task = asyncio.create_task(provider.async_deregister(deregistration(instance_id="")))
    assert await asyncio.to_thread(started.wait, 2)
    deregister_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await deregister_task

    update = asyncio.create_task(provider.async_register(registration(version="v2")))
    await asyncio.sleep(0.2)
    assert not update.done()
    assert [call[1].version.value for call in stub.calls if call[0] == "register"] == ["v1"]

    engine.loop.call_soon_threadsafe(release.set)
    assert (await update).instance_id == "instance-id"
    assert [call[0] for call in stub.calls] == ["register", "deregister", "register"]


@pytest.mark.asyncio
async def test_unknown_registration_keeps_later_writes_unknown_when_it_commits_last(provider_runtime, monkeypatch):
    provider, engine, stub = provider_runtime
    original_register = stub.RegisterInstance
    store = {}
    pending = []
    attempts = 0
    commit_release = await _sdk_event(engine)

    async def register(request, timeout=None, metadata=()):
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            stub.record("register", request, metadata)

            async def commit():
                await commit_release.wait()
                store[stub.instance_id] = request.version.value

            # The server took the write, but the client deadline expires first.
            pending.append(asyncio.create_task(commit()))
            raise SDKError(ErrorCode.ErrCodeNetworkError, "Polaris RegisterInstance failed: deadline exceeded")
        return await original_register(request, timeout, metadata)

    async def deregister(request, timeout=None, metadata=()):
        stub.record("deregister", request, metadata)
        store.pop(request.id.value, None)
        return response_pb2.Response(code={"value": ServerCode.ExecuteSuccess})

    monkeypatch.setattr(stub, "RegisterInstance", register)
    monkeypatch.setattr(stub, "DeregisterInstance", deregister)

    first = await provider.async_register(registration(version="v1"))
    with pytest.raises(SDKError) as raised:
        await provider.async_register(registration(version="v2"))
    assert raised.value.err_code == ErrorCode.ErrCodeNetworkError
    assert raised.value.result_unknown is True
    assert "outcome unknown" in raised.value.msg

    # The server answers the deregistration, but the earlier registration may still land.
    with pytest.raises(SDKError) as raised:
        await provider.async_deregister(
            InstanceDeRegisterRequest("", "service-token", "", "", 0, first.instance_id))
    assert raised.value.err_code == ErrorCode.ErrCodeUnknownResult
    assert raised.value.result_unknown is True

    engine.loop.call_soon_threadsafe(commit_release.set)
    for commit in pending:
        await _await_task(engine, commit)
    # The stale registration committed last, so the instance is back.
    assert store == {stub.instance_id: "v2"}

    # A later overwrite is answered as well, but its final state stays unknown.
    with pytest.raises(SDKError) as raised:
        await provider.async_register(registration(version="v3"))
    assert raised.value.result_unknown is True
    assert next(iter(engine.register_states._states.values())).request.version == "v3"

    # Every ID an unsettled address reports stays unknown, with or without its state.
    stub.instance_id = "v3-id"
    with pytest.raises(SDKError) as raised:
        await provider.async_register(registration(version="v4"))
    assert raised.value.result_unknown is True
    with pytest.raises(SDKError) as raised:
        await provider.async_deregister(InstanceDeRegisterRequest("", "service-token", "", "", 0, "v3-id"))
    assert raised.value.result_unknown is True
    with pytest.raises(SDKError) as raised:
        await provider.async_deregister(deregistration(instance_id=""))
    assert raised.value.result_unknown is True
    with pytest.raises(SDKError) as raised:
        await provider.async_deregister(InstanceDeRegisterRequest("", "service-token", "", "", 0, "v3-id"))
    assert raised.value.result_unknown is True


@pytest.mark.asyncio
async def test_unknown_deregistration_keeps_later_registration_unknown_when_it_commits_last(
    provider_runtime, monkeypatch,
):
    provider, engine, stub = provider_runtime
    original_register = stub.RegisterInstance
    store = {}
    pending = []
    commit_release = await _sdk_event(engine)

    async def register(request, timeout=None, metadata=()):
        store[stub.instance_id] = request.version.value
        return await original_register(request, timeout, metadata)

    async def deregister(request, timeout=None, metadata=()):
        stub.record("deregister", request, metadata)
        if not pending:
            async def commit():
                await commit_release.wait()
                store.pop(request.id.value, None)

            # The server queued the delete, but the client deadline expires first.
            pending.append(asyncio.create_task(commit()))
            raise SDKError(ErrorCode.ErrCodeNetworkError, "Polaris DeregisterInstance failed: deadline exceeded")
        return response_pb2.Response(code={"value": ServerCode.ExecuteSuccess})

    monkeypatch.setattr(stub, "RegisterInstance", register)
    monkeypatch.setattr(stub, "DeregisterInstance", deregister)

    await provider.async_register(registration(version="v1"))
    with pytest.raises(SDKError) as raised:
        await provider.async_deregister(deregistration())
    assert raised.value.err_code == ErrorCode.ErrCodeNetworkError
    assert raised.value.result_unknown is True

    with pytest.raises(SDKError) as raised:
        await provider.async_register(registration(version="v2"))
    assert raised.value.err_code == ErrorCode.ErrCodeUnknownResult
    assert raised.value.result_unknown is True

    engine.loop.call_soon_threadsafe(commit_release.set)
    for commit in pending:
        await _await_task(engine, commit)
    # The stale delete committed last and removed the re-registered instance.
    assert store == {}


@pytest.mark.asyncio
async def test_explicit_unknown_id_deregistration_is_not_redirected_to_address_instance(provider_runtime, monkeypatch):
    provider, engine, stub = provider_runtime
    await provider.async_register(registration(version="v1"))
    stub.register_error = SDKError(ErrorCode.ErrCodeNetworkError, "Polaris RegisterInstance failed: deadline exceeded")
    stub.register_error_version = "v2"
    with pytest.raises(SDKError) as raised:
        await provider.async_register(registration(version="v2"))
    assert raised.value.result_unknown is True

    # An explicit ID that does not belong to this address stays the delete target.
    await provider.async_deregister(InstanceDeRegisterRequest(
        "svc", "service-token", "ns", "127.0.0.1", 8080, "unknown-id"))
    assert stub.calls[-1][0] == "deregister"
    assert stub.calls[-1][1].id.value == "unknown-id"


@pytest.mark.asyncio
async def test_deregister_task_uses_request_snapshot(provider_runtime):
    provider, engine, stub = provider_runtime
    stub.instance_id = "a-id"
    await provider.async_register(registration(version="v1"))
    stub.instance_id = "b-id"
    await provider.async_register(InstanceRegisterRequest(
        "svc", "service-token", "ns", "127.0.0.1", 8081, version="v1"))

    release = await _sdk_event(engine)
    stub.register_release = release
    stub.register_block_port = 8080
    stub.register_started.clear()
    stub.instance_id = "a2-id"
    update = asyncio.create_task(provider.async_register(registration(version="v2")))
    assert await asyncio.to_thread(stub.register_started.wait, 2)

    request = InstanceDeRegisterRequest("", "service-token", "", "", 0, "a-id")
    deregister_task = asyncio.create_task(provider.async_deregister(request))
    await asyncio.sleep(0.2)
    deregister_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await deregister_task
    # The caller reuses the request object while the task is queued on the lock.
    request.instance_id = "b-id"
    engine.loop.call_soon_threadsafe(release.set)
    await update
    deadline = time.monotonic() + 2
    while not any(call[0] == "deregister" for call in stub.calls):
        assert time.monotonic() < deadline
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.1)
    deregisters = [call[1] for call in stub.calls if call[0] == "deregister"]
    assert len(deregisters) == 1
    assert deregisters[0].id.value == "a2-id"
