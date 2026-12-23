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

"""Models and validation helpers for the AI Agent service catalog."""

from __future__ import annotations

import hashlib
import struct
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from polarismesh_specification.api.v1.service_manage import response_pb2, service_pb2

from polaris.api.log import get_logger
from polaris.pkg.model.error import ErrorCode, SDKError, ServerCode, response_code, response_info
from polaris.pkg.model.service import ServiceType

logger = get_logger("cache")

MAX_AGENT_CATALOG_SERVICES = 10000
CONNECTOR_SCOPE_PREFIX = "connector-sha256-"
DISCOVER_TYPE_INSTANCE = 1
DISCOVER_TYPE_SERVICES = 6
AGENT_SERVICES_FILE_TAG = "agent_services"

_AUTH_SERVER_CODES = frozenset({
    ServerCode.AuthTokenForbidden,
    ServerCode.OperationRoleForbidden,
})
_RATE_LIMIT_SERVER_CODES = frozenset({
    ServerCode.BatchSizeOverLimit,
    ServerCode.MaximumCapacityExceeded,
    ServerCode.APIRateLimit,
    ServerCode.InstanceTooManyRequests,
    ServerCode.IPRateLimit,
})


@dataclass(frozen=True)
class GetAgentServicesRequest:
    """Read the locally maintained AI Agent catalog for one namespace."""

    namespace: str

    def validate(self):
        if not isinstance(self.namespace, str) or not self.namespace.strip():
            raise SDKError(ErrorCode.ErrCodeAPIInvalidArgument, "namespace must be nonempty")


@dataclass(frozen=True)
class DiscoverAgentInstancesRequest:
    """Fetch the current instances of one selected AI Agent service."""

    namespace: str
    service: str

    def validate(self):
        if not isinstance(self.namespace, str) or not self.namespace.strip():
            raise SDKError(ErrorCode.ErrCodeAPIInvalidArgument, "namespace must be nonempty")
        if not isinstance(self.service, str) or not self.service.strip():
            raise SDKError(ErrorCode.ErrCodeAPIInvalidArgument, "service must be nonempty")


@dataclass(frozen=True)
class AgentServiceSummary:
    """One AI Agent service entry returned by the server catalog."""

    namespace: str
    name: str
    service_type: ServiceType = ServiceType.AI_AGENT
    metadata: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self):
        object.__setattr__(self, "metadata", dict(self.metadata or {}))

    def copy(self) -> "AgentServiceSummary":
        return AgentServiceSummary(
            namespace=self.namespace,
            name=self.name,
            service_type=self.service_type,
            metadata=dict(self.metadata),
        )


@dataclass(frozen=True)
class AgentServicesSnapshot:
    """Immutable local snapshot of one namespace's AI Agent catalog."""

    namespace: str
    catalog_revision: str
    services: tuple[AgentServiceSummary, ...] = ()
    cache_loaded: bool = False

    def __post_init__(self):
        object.__setattr__(self, "services", tuple(self.services))

    def copy(self) -> "AgentServicesSnapshot":
        return AgentServicesSnapshot(
            namespace=self.namespace,
            catalog_revision=self.catalog_revision,
            services=tuple(item.copy() for item in self.services),
            cache_loaded=self.cache_loaded,
        )


def agent_discovery_cache_scope(token: str, protocol: str, addresses: Sequence[str]) -> str:
    """Return a stable scope hashing the connector credential, protocol and endpoints.

    The raw token never enters the cache key, persisted file name or log output.
    """
    digest = hashlib.sha256()

    def write(value: str):
        data = value.encode("utf-8")
        digest.update(struct.pack(">Q", len(data)))
        digest.update(data)

    write(token if isinstance(token, str) else "")
    write(protocol if isinstance(protocol, str) else "")
    normalized = sorted({address for address in (addresses or ()) if isinstance(address, str)})
    write(str(len(normalized)))
    for address in normalized:
        write(address)
    return CONNECTOR_SCOPE_PREFIX + digest.hexdigest()


def agent_discovery_business_error(code: int, info: str = "") -> SDKError:
    """Classify one non-success Polaris business code for Agent discovery."""
    message = info or "Agent discovery server returned an error"
    if code == ServerCode.ClientAPINotOpen:
        return SDKError(ErrorCode.ErrCodeAgentDiscoveryUnsupported,
                        "server does not enable Agent discovery", server_code=code)
    if code == ServerCode.DataNotChange:
        return SDKError(ErrorCode.ErrCodeInvalidResponse,
                        "Agent discovery returned DataNoChange without a catalog snapshot",
                        server_code=code)
    if code // 1000 == 401 or code in _AUTH_SERVER_CODES:
        return SDKError(ErrorCode.ErrCodeUnauthorized, "Agent discovery is not authorized",
                        server_code=code)
    if code in _RATE_LIMIT_SERVER_CODES:
        return SDKError(ErrorCode.ErrCodeRequestLimit,
                        "Agent discovery request exceeded the server limit", server_code=code)
    if code // 1000 == 500:
        return SDKError(ErrorCode.ErrCodeServerError, message, server_code=code)
    if code // 100000 == 4:
        return SDKError(ErrorCode.ErrCodeServerError, message, server_code=code)
    return SDKError(ErrorCode.ErrCodeInvalidResponse,
                    "Agent discovery returned an unexpected business code", server_code=code)


def parse_agent_services_response(
    response,
    namespace: str,
    *,
    allow_no_change: bool = True,
    max_services: int = MAX_AGENT_CATALOG_SERVICES,
) -> AgentServicesSnapshot | None:
    """Validate one catalog frame; return ``None`` for an accepted DataNoChange."""
    if response is None:
        raise SDKError(ErrorCode.ErrCodeInvalidResponse, "Agent discovery returned an empty response")
    code = response_code(response)
    if code == ServerCode.DataNotChange:
        if allow_no_change:
            return None
        raise SDKError(ErrorCode.ErrCodeInvalidResponse,
                       "Agent discovery returned DataNoChange without a catalog snapshot",
                       server_code=code)
    if code != ServerCode.ExecuteSuccess:
        raise agent_discovery_business_error(code, response_info(response))

    response_type = getattr(response, "type", 0)
    if response_type == 0:
        raise SDKError(ErrorCode.ErrCodeAgentDiscoveryUnsupported,
                       "server did not return an Agent discovery response type")
    if response_type != DISCOVER_TYPE_SERVICES:
        raise SDKError(ErrorCode.ErrCodeInvalidResponse,
                       "Agent discovery returned response type %s" % response_type)

    header = response.service
    if header.namespace.value != namespace:
        raise SDKError(ErrorCode.ErrCodeInvalidResponse,
                       "Agent discovery returned namespace %r for request namespace %r"
                       % (header.namespace.value, namespace))

    revision = header.revision.value
    raw_services = list(response.services)
    if len(raw_services) > max_services:
        raise SDKError(ErrorCode.ErrCodeRequestLimit,
                       "Agent catalog exceeds %d services" % max_services,
                       reason="catalog_too_large")

    # Type filtering happens on the server. An older server or a merged read can
    # still carry other resource types, so drop them like cross-namespace
    # exports and reject only a frame that carries no Agent entry at all.
    agent_services = [item for item in raw_services
                      if item.service_type == ServiceType.AI_AGENT]
    dropped = len(raw_services) - len(agent_services)
    if raw_services and not agent_services:
        raise SDKError(ErrorCode.ErrCodeAgentDiscoveryUnsupported,
                       "Agent discovery returned %d service(s) without the AI Agent type"
                       % len(raw_services))
    if agent_services and not revision:
        raise SDKError(ErrorCode.ErrCodeInvalidResponse,
                       "Agent discovery returned services without a catalog revision")
    if dropped:
        logger.info("Agent discovery dropped %d non-Agent service entries in namespace %s",
                    dropped, namespace)

    services = []
    seen: dict[tuple[str, str], dict[str, str]] = {}
    for service in agent_services:
        entry_namespace = service.namespace.value
        entry_name = service.name.value
        if not entry_namespace or not entry_name:
            raise SDKError(ErrorCode.ErrCodeInvalidResponse,
                           "Agent discovery returned a service entry without namespace or name")
        if entry_namespace != namespace:
            # Cross-namespace exports are filtered before leaving the Core SDK.
            continue
        metadata = dict(service.metadata)
        key = (entry_namespace, entry_name)
        if key in seen:
            if seen[key] != metadata:
                raise SDKError(ErrorCode.ErrCodeInvalidResponse,
                               "Agent discovery returned conflicting metadata for service %s/%s"
                               % (entry_namespace, entry_name))
            continue
        seen[key] = metadata
        services.append(AgentServiceSummary(
            namespace=entry_namespace,
            name=entry_name,
            service_type=ServiceType.AI_AGENT,
            metadata=metadata,
        ))
    return AgentServicesSnapshot(
        namespace=namespace,
        catalog_revision=revision,
        services=tuple(services),
        cache_loaded=False,
    )


def build_agent_services_cache_response(namespace: str, scope: str,
                                       snapshot: AgentServicesSnapshot) -> response_pb2.DiscoverResponse:
    """Build the persisted DiscoverResponse representation of one catalog snapshot."""
    response = response_pb2.DiscoverResponse()
    response.code.value = ServerCode.ExecuteSuccess
    response.info.value = "execute success"
    response.type = DISCOVER_TYPE_SERVICES
    response.service.namespace.value = namespace
    response.service.name.value = scope
    response.service.service_type = ServiceType.AI_AGENT
    response.service.revision.value = snapshot.catalog_revision
    for item in snapshot.services:
        entry = response.services.add()
        entry.namespace.value = item.namespace
        entry.name.value = item.name
        entry.service_type = ServiceType.AI_AGENT
        for key, value in item.metadata.items():
            entry.metadata[key] = value
    return response


def validate_agent_instances_response(response, namespace: str, service: str):
    """Validate one one-shot instance response and keep only matching instances."""
    if response is None:
        raise SDKError(ErrorCode.ErrCodeInvalidResponse, "Agent instance discovery returned an empty response")
    code = response_code(response)
    if code != ServerCode.ExecuteSuccess:
        raise agent_discovery_business_error(code, response_info(response))
    response_type = getattr(response, "type", 0)
    if response_type not in (0, DISCOVER_TYPE_INSTANCE):
        raise SDKError(ErrorCode.ErrCodeInvalidResponse,
                       "Agent instance discovery returned response type %s" % response_type)
    if response.instances and response_type != DISCOVER_TYPE_INSTANCE:
        raise SDKError(ErrorCode.ErrCodeInvalidResponse,
                       "Agent instance discovery returned instances without an instance response type")
    header = response.service
    if header.namespace.value != namespace or header.name.value != service:
        raise SDKError(ErrorCode.ErrCodeInvalidResponse,
                       "Agent instance discovery returned %s/%s for request %s/%s"
                       % (header.namespace.value, header.name.value, namespace, service))
    if response.HasField("aliasFor"):
        alias = response.aliasFor
        if not alias.namespace.value or not alias.name.value:
            raise SDKError(ErrorCode.ErrCodeInvalidResponse,
                           "Agent instance discovery returned an alias without its real service")
        if alias.namespace.value != namespace or alias.name.value != service:
            raise SDKError(ErrorCode.ErrCodeInvalidResponse,
                           "Agent instance discovery alias points to another service %s/%s"
                           % (alias.namespace.value, alias.name.value))

    cleaned = response_pb2.DiscoverResponse()
    cleaned.CopyFrom(response)
    del cleaned.instances[:]
    for instance in response.instances:
        instance_namespace = instance.namespace.value
        instance_service = instance.service.value
        if not instance_namespace or not instance_service:
            raise SDKError(ErrorCode.ErrCodeInvalidResponse,
                           "Agent instance is missing its real service identity")
        if instance_namespace != namespace or instance_service != service:
            continue
        cleaned.instances.add().CopyFrom(instance)
    cleaned.service.namespace.value = namespace
    cleaned.service.name.value = service
    return cleaned
