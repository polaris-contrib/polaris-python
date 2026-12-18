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

"""Verify the AI Agent catalog subscription and one-shot instance query offline."""

import asyncio
import json
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve()
while not (REPO / "pyproject.toml").exists():
    REPO = REPO.parent
sys.path[:0] = [str(REPO / "src"), str(REPO)]

from polarismesh_specification.api.v1.service_manage import (
    request_pb2,
    response_pb2,
    service_pb2,
)

from integration._runtime import verification_directory
from integration._support import demo_backup_directory, demo_log_options
from polaris import AgentDiscoveryAPI, Configuration, init_context_by_config
from polaris.pkg.model.agent_discovery import (
    DiscoverAgentInstancesRequest,
    GetAgentServicesRequest,
    agent_discovery_cache_scope,
)
from polaris.pkg.model.core import EventType, ServiceEventKey
from polaris.pkg.model.error import ErrorCode, SDKError, ServerCode
from polaris.pkg.model.service import ServiceType
from polaris.plugin.server_connector.grpc_connector.connection import GrpcConnection

OFFLINE_ADDRESS = "offline:8091"
CONNECTOR_TOKEN = "connector-token"
NAMESPACE = "ns"
REFRESH_INTERVAL_MS = 200


def _copy_request(request):
    copied = request_pb2.DiscoverRequest()
    copied.CopyFrom(request)
    return copied


def _instance(instance_id, namespace, service, host="127.0.0.1", port=8080, metadata=None):
    return service_pb2.Instance(
        id={"value": instance_id},
        namespace={"value": namespace},
        service={"value": service},
        host={"value": host},
        port={"value": port},
        version={"value": "1.0.0"},
        weight={"value": 100},
        healthy={"value": True},
        metadata=metadata or {},
    )


class AgentCatalogStub:
    """Fake specification RPC boundary for the Agent catalog and one-shot instances."""

    def __init__(self):
        self.lock = threading.RLock()
        self.entries = [
            (NAMESPACE, "billing-refunds", {"ai-agent-description": "refund billing"}),
            (NAMESPACE, "order-status", {}),
            ("other", "exported-agent", {}),
        ]
        self.hidden = set()
        self.revision = 1
        self.catalog_mode = "ok"
        self.instance_mode = "ok"
        self.catalog_requests = []
        self.catalog_metadata = []
        self.instance_requests = []
        self.instance_metadata = []
        self.report_client_calls = 0

    def bump_revision(self):
        with self.lock:
            self.revision += 1

    def hide(self, name, namespace=NAMESPACE):
        with self.lock:
            self.hidden.add((namespace, name))
            self.revision += 1

    def restore(self, name, namespace=NAMESPACE):
        with self.lock:
            self.hidden.discard((namespace, name))
            self.revision += 1

    def visible_services(self, namespace):
        with self.lock:
            return [
                (ns, name, metadata)
                for ns, name, metadata in self.entries
                if (ns, name) not in self.hidden
                and ns == namespace
            ]

    async def ReportClient(self, request, timeout=None, metadata=()):
        del request, timeout, metadata
        with self.lock:
            self.report_client_calls += 1
        return response_pb2.Response(code={"value": ServerCode.ExecuteSuccess})

    def Discover(self, requests, timeout=None, metadata=()):
        del timeout

        async def responses_impl():
            async for request in requests:
                if request.type == 6:
                    for item in self._catalog_responses(request, metadata):
                        yield item
                elif request.type == 1:
                    for item in self._instance_responses(request, metadata):
                        yield item
                else:
                    raise AssertionError(f"unexpected discover type {request.type}")

        return responses_impl()

    def _catalog_responses(self, request, metadata):
        with self.lock:
            self.catalog_requests.append(_copy_request(request))
            self.catalog_metadata.append(dict(metadata))
            mode = self.catalog_mode
            revision = f"rev-{self.revision}"
            services = self.visible_services(request.service.namespace.value)
        if mode == "network":
            raise SDKError(ErrorCode.ErrCodeNetworkError, "offline catalog")
        if mode == "invalid":
            yield response_pb2.DiscoverResponse(
                code={"value": ServerCode.ExecuteSuccess},
                type=6,
                service=service_pb2.Service(
                    namespace=request.service.namespace,
                    revision={"value": revision},
                ),
                services=[service_pb2.Service(
                    namespace={"value": request.service.namespace.value},
                    name={"value": "not-an-agent"},
                    service_type=ServiceType.MICROSERVICE,
                )],
            )
            return
        if request.service.revision.value == revision:
            yield response_pb2.DiscoverResponse(
                code={"value": ServerCode.DataNotChange}, type=6,
            )
            return
        response = response_pb2.DiscoverResponse(
            code={"value": ServerCode.ExecuteSuccess},
            type=6,
            service=service_pb2.Service(
                namespace={"value": request.service.namespace.value},
                name={"value": ""},
                revision={"value": revision},
                service_type=ServiceType.AI_AGENT,
            ),
        )
        for namespace, name, item_metadata in services:
            entry = response.services.add()
            entry.namespace.value = namespace
            entry.name.value = name
            entry.service_type = ServiceType.AI_AGENT
            for key, value in item_metadata.items():
                entry.metadata[key] = value
        yield response

    def _instance_responses(self, request, metadata):
        namespace = request.service.namespace.value
        service = request.service.name.value
        with self.lock:
            self.instance_requests.append(_copy_request(request))
            self.instance_metadata.append(dict(metadata))
            mode = self.instance_mode
        if mode == "network":
            raise SDKError(ErrorCode.ErrCodeNetworkError, "offline instance")
        if mode == "not_found":
            yield response_pb2.DiscoverResponse(
                code={"value": ServerCode.NotFoundService}, type=1,
                service=request.service,
            )
            return
        response = response_pb2.DiscoverResponse(
            code={"value": ServerCode.ExecuteSuccess},
            type=1,
            service=service_pb2.Service(
                name={"value": service}, namespace={"value": namespace},
            ),
        )
        if namespace == NAMESPACE and service == "billing-refunds":
            response.instances.add().CopyFrom(_instance(
                "billing-refunds-1",
                NAMESPACE,
                service,
                metadata={"ai-agent-name": service, "ai-a2a-version": "1.0"},
            ))
        # A cross-namespace instance must be filtered out by Core before returning.
        response.instances.add().CopyFrom(_instance(
            "external-instance", "other", service,
        ))
        yield response


def context_config(persist_dir, *, token=CONNECTOR_TOKEN, refresh_ms=REFRESH_INTERVAL_MS,
                   expire_ms=60000):
    config = Configuration()
    config.set_default()
    config.get_global().get_admin().port = 0
    config.get_global().get_api().bind_ip = "127.0.0.1"
    config.get_global().get_stat_reporter().enable = False
    connector = config.get_global().get_server_connector()
    connector.addresses = [OFFLINE_ADDRESS]
    connector.token = token
    cache = config.get_consumer().get_local_cache()
    cache.persist_dir = str(persist_dir)
    cache.service_refresh_interval = refresh_ms
    cache.service_expire_time = expire_ms
    return config


def make_context(persist_dir, *, token=CONNECTOR_TOKEN, refresh_ms=REFRESH_INTERVAL_MS,
                 expire_ms=60000, component="agent-discovery"):
    config = context_config(
        persist_dir, token=token, refresh_ms=refresh_ms, expire_ms=expire_ms,
    )
    return init_context_by_config(
        config, log_options=demo_log_options(__file__, component=component),
    )


def catalog_key(context):
    connector = context.config.get_global().get_server_connector()
    scope = agent_discovery_cache_scope(
        connector.get_token(), connector.get_protocol(), connector.get_addresses(),
    )
    return ServiceEventKey(NAMESPACE, scope, EventType.AgentServices)


def wait_for(predicate, *, timeout=10.0, interval=0.05, description="condition"):
    deadline = time.monotonic() + timeout
    last_error = None
    while time.monotonic() < deadline:
        try:
            value = predicate()
            if value:
                return value
        except (SDKError, AssertionError, RuntimeError, TimeoutError) as error:
            last_error = error
        time.sleep(interval)
    raise AssertionError(f"timed out waiting for {description}: {last_error}")


def run_engine(context, coroutine):
    return asyncio.run(context.engine._run_async(coroutine))


def assert_headers(stub):
    assert stub.catalog_metadata, "catalog request metadata was not recorded"
    assert all(
        metadata.get("x-polaris-token") == CONNECTOR_TOKEN
        for metadata in stub.catalog_metadata
    )
    assert all(
        list(metadata).count("x-polaris-token") == 1
        for metadata in stub.catalog_metadata
    )
    assert all(
        metadata.get("x-polaris-token") == CONNECTOR_TOKEN
        for metadata in stub.instance_metadata
    )
    assert all(
        list(metadata).count("x-polaris-token") == 1
        for metadata in stub.instance_metadata
    )


def main():
    stub = AgentCatalogStub()

    async def fake_stub(connection, address):
        del connection, address
        return stub

    with verification_directory(__file__), patch.object(
        GrpcConnection, "_stub", fake_stub,
    ), patch.dict("os.environ", {"POLARIS_E2E": "1"}):
        root = demo_backup_directory(__file__)
        persist_dir = root / "agent-discovery"
        context = make_context(persist_dir, component="agent-discovery-main")
        second_context = None
        expire_context = None
        try:
            api = AgentDiscoveryAPI(context)
            snapshot = api.get_agent_services(GetAgentServicesRequest(NAMESPACE))
            assert snapshot.namespace == NAMESPACE
            assert snapshot.catalog_revision == "rev-1"
            assert [item.name for item in snapshot.services] == [
                "billing-refunds", "order-status",
            ]
            assert snapshot.services[0].service_type == ServiceType.AI_AGENT
            assert snapshot.services[0].metadata == {"ai-agent-description": "refund billing"}
            assert snapshot.cache_loaded is False
            first = stub.catalog_requests[0]
            assert first.type == 6
            assert first.service.namespace.value == NAMESPACE
            assert first.service.name.value == ""
            assert first.service.service_type == ServiceType.AI_AGENT
            assert first.service.revision.value == ""
            assert len(stub.catalog_requests) == 1

            # Local reads return a copy and do not trigger a list RPC.
            snapshot.services[0].metadata["ai-agent-description"] = "mutated"
            cached = api.get_agent_services(GetAgentServicesRequest(NAMESPACE))
            assert cached.services[0].metadata["ai-agent-description"] == "refund billing"
            assert len(stub.catalog_requests) == 1

            # Hiding an Agent changes the catalog revision on the next refresh.
            stub.hide("order-status")
            refreshed = wait_for(
                lambda: _snapshot_names(api) == ["billing-refunds"],
                description="catalog refresh after hide",
            )
            assert refreshed
            assert all(request.type == 6 for request in stub.catalog_requests)
            revisions = [request.service.revision.value for request in stub.catalog_requests]
            assert "rev-1" in revisions
            assert all(
                request.service.service_type == ServiceType.AI_AGENT
                for request in stub.catalog_requests
            )

            # The next refresh without changes receives DataNoChange and keeps the snapshot.
            before = len(stub.catalog_requests)
            wait_for(
                lambda: len(stub.catalog_requests) > before + 1,
                description="background DataNoChange refresh",
            )
            assert _snapshot_names(api) == ["billing-refunds"]

            # Restoring the Agent makes it visible again.
            stub.restore("order-status")
            assert wait_for(
                lambda: _snapshot_names(api) == ["billing-refunds", "order-status"],
                description="catalog refresh after restore",
            )

            # Selected service instance query is one-shot and filters foreign instances.
            response = api.discover_agent_instances(
                DiscoverAgentInstancesRequest(NAMESPACE, "billing-refunds"),
            )
            assert [node.get_id() for node in response.instances] == ["billing-refunds-1"]
            assert len(stub.instance_requests) == 1
            instance_request = stub.instance_requests[0]
            assert instance_request.type == 1
            assert instance_request.service.namespace.value == NAMESPACE
            assert instance_request.service.name.value == "billing-refunds"
            assert instance_request.service.revision.value == ""
            assert instance_request.service.service_type == 0
            assert response.get_namespace() == NAMESPACE
            assert response.get_service() == "billing-refunds"
            stream_keys = list(context.engine.svc_connector._streams)
            assert len(stream_keys) == 1 and stream_keys[0].endswith("6")
            assert list(context.engine.registry.service_map) == [catalog_key(context)]

            stub.instance_mode = "not_found"
            try:
                api.discover_agent_instances(
                    DiscoverAgentInstancesRequest(NAMESPACE, "billing-refunds"),
                )
            except SDKError as error:
                assert error.server_code == ServerCode.NotFoundService
            else:
                raise AssertionError("missing service must fail instance discovery")
            stub.instance_mode = "ok"

            assert_headers(stub)

            # Consecutive refresh failures mark the catalog unavailable until recovery.
            stub.catalog_mode = "network"
            unavailable = wait_for(
                lambda: _catalog_unavailable(api),
                description="catalog marked unavailable after failures",
            )
            assert unavailable.err_code == ErrorCode.ErrCodeNetworkError
            stub.catalog_mode = "ok"
            stub.bump_revision()
            assert wait_for(
                lambda: _snapshot_names(api) == ["billing-refunds", "order-status"],
                description="catalog recovery after refresh success",
            )

            # Successful refresh persisted a validated catalog snapshot.
            context.engine.file_cache.queue.join()
            backups = list(
                persist_dir.glob(f"svc#{NAMESPACE}#*#agent_services.json")
            )
            assert len(backups) == 1, backups
            assert CONNECTOR_TOKEN not in backups[0].name
            payload = json.loads(backups[0].read_text(encoding="utf-8"))
            assert payload["service"]["namespace"] == NAMESPACE
            assert payload["service"]["service_type"] == "SERVICE_TYPE_AI_AGENT"
            assert payload["services"]
            assert all(
                item["service_type"] == "SERVICE_TYPE_AI_AGENT"
                for item in payload["services"]
            )

            # A new context restores the disk snapshot when the remote catalog is unavailable.
            stub.catalog_mode = "network"
            second_context = make_context(persist_dir, component="agent-discovery-restart")
            second_api = AgentDiscoveryAPI(second_context)
            restored = second_api.get_agent_services(GetAgentServicesRequest(NAMESPACE))
            assert restored.cache_loaded is True
            assert restored.catalog_revision == payload["service"]["revision"]
            assert [item.name for item in restored.services] == [
                "billing-refunds", "order-status",
            ]
            stub.catalog_mode = "ok"
            stub.bump_revision()
            assert wait_for(
                lambda: second_api.get_agent_services(
                    GetAgentServicesRequest(NAMESPACE),
                ).cache_loaded is False,
                description="remote refresh clears cache_loaded",
            )

            # Watch keeps the catalog alive during idle expiration.
            expire_context = make_context(
                root / "agent-discovery-expire", refresh_ms=600000,
                expire_ms=5000, component="agent-discovery-expire",
            )
            expire_api = AgentDiscoveryAPI(expire_context)
            expire_api.get_agent_services(GetAgentServicesRequest(NAMESPACE))
            key = catalog_key(expire_context)
            cache_obj = expire_context.engine.registry.service_map[key]
            expire_api.watch_agent_services(NAMESPACE)
            cache_obj.last_visit_time -= 10
            assert run_engine(
                expire_context, expire_context.engine.registry.expire_services(),
            ) == []
            expire_api.unwatch_agent_services(NAMESPACE)
            cache_obj.last_visit_time -= 10
            assert run_engine(
                expire_context, expire_context.engine.registry.expire_services(),
            ) == [key]
            assert key not in expire_context.engine.registry.service_map
            assert key not in expire_context.engine.update_task_set
            assert not list(
                (root / "agent-discovery-expire").glob(
                    f"svc#{NAMESPACE}#*#agent_services.json"
                )
            )
        finally:
            expire_thread = (
                expire_context.engine.thread if expire_context is not None else None
            )
            expire_writer = (
                expire_context.engine.file_cache.write_thread
                if expire_context is not None else None
            )
            second_thread = (
                second_context.engine.thread if second_context is not None else None
            )
            second_writer = (
                second_context.engine.file_cache.write_thread
                if second_context is not None else None
            )
            if expire_context is not None:
                expire_context.destroy()
            if second_context is not None:
                second_context.destroy()
            context.destroy()
            for thread in (expire_thread, second_thread, context.engine.thread):
                assert thread is None or not thread.is_alive()
            for writer in (expire_writer, second_writer):
                assert writer is None or not writer.is_alive()
        print(json.dumps({
            "agent_discovery": "passed",
            "namespace": NAMESPACE,
            "catalog_requests": len(stub.catalog_requests),
            "instance_requests": len(stub.instance_requests),
            "persisted_backup": backups[0].name if backups else "",
            "watch_eviction": True,
        }))
    return 0


def _snapshot_names(api):
    snapshot = api.get_agent_services(GetAgentServicesRequest(NAMESPACE))
    return [item.name for item in snapshot.services]


def _catalog_unavailable(api):
    try:
        api.get_agent_services(GetAgentServicesRequest(NAMESPACE))
    except SDKError as error:
        return error
    return None


if __name__ == "__main__":
    raise SystemExit(main())
