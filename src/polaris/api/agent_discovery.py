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

"""Read the AI Agent catalog cache and query selected Agent instances."""

from polaris.api.config import init_context_by_config, init_context_by_file
from polaris.pkg.flow import agent_discovery_flow
from polaris.pkg.model.agent_discovery import (
    DiscoverAgentInstancesRequest,
    GetAgentServicesRequest,
)
from polaris.pkg.model.core import EventType
from polaris.pkg.model.error import ErrorCode, SDKError
from polaris.pkg.model.service import InstancesResponse


class AgentDiscoveryAPI:
    """Discover AI Agents through a shared SDK context.

    The catalog is read from a local snapshot maintained by the context's
    connector; selected Agent instances are always queried once on demand.
    """

    def __init__(self, context, *, owns_context: bool = False):
        self.context = context
        self._owns_context = owns_context
        self._closed = False

    def _check(self):
        if self._closed or self.context is None or self.context.is_destroy():
            raise SDKError(ErrorCode.ErrCodeInvalidStateError,
                           "Agent discovery API or context has been destroyed")

    def _scope(self) -> str:
        engine = self.context.get_engine()
        return agent_discovery_flow.catalog_scope(engine.configuration)

    def get_agent_services(self, request: GetAgentServicesRequest):
        """Synchronously read the local AI Agent catalog snapshot."""
        self._check()
        if not isinstance(request, GetAgentServicesRequest):
            raise SDKError(ErrorCode.ErrCodeAPIInvalidArgument,
                           "request must be a GetAgentServicesRequest")
        request.validate()
        return self.context.get_engine().sync_get_agent_services(request.namespace)

    async def async_get_agent_services(self, request: GetAgentServicesRequest):
        """Asynchronously read the local AI Agent catalog snapshot."""
        self._check()
        if not isinstance(request, GetAgentServicesRequest):
            raise SDKError(ErrorCode.ErrCodeAPIInvalidArgument,
                           "request must be a GetAgentServicesRequest")
        request.validate()
        return await self.context.get_engine().async_get_agent_services(request.namespace)

    def discover_agent_instances(self, request: DiscoverAgentInstancesRequest) -> InstancesResponse:
        """Synchronously query the current instances of one selected Agent service."""
        self._check()
        if not isinstance(request, DiscoverAgentInstancesRequest):
            raise SDKError(ErrorCode.ErrCodeAPIInvalidArgument,
                           "request must be a DiscoverAgentInstancesRequest")
        request.validate()
        return self.context.get_engine().sync_discover_agent_instances(
            request.namespace, request.service,
        )

    async def async_discover_agent_instances(
        self, request: DiscoverAgentInstancesRequest,
    ) -> InstancesResponse:
        """Asynchronously query the current instances of one selected Agent service."""
        self._check()
        if not isinstance(request, DiscoverAgentInstancesRequest):
            raise SDKError(ErrorCode.ErrCodeAPIInvalidArgument,
                           "request must be a DiscoverAgentInstancesRequest")
        request.validate()
        return await self.context.get_engine().async_discover_agent_instances(
            request.namespace, request.service,
        )

    def watch_agent_services(self, namespace: str):
        """Pin this context's catalog entry so idle eviction keeps it and its stream."""
        self._check()
        if not isinstance(namespace, str) or not namespace.strip():
            raise SDKError(ErrorCode.ErrCodeAPIInvalidArgument, "namespace must be nonempty")
        scope = self._scope()
        self.context.get_engine().registry.watch_service(
            namespace, scope, EventType.AgentServices,
        )

    def unwatch_agent_services(self, namespace: str):
        """Release a catalog watch reference and restart the idle expiration window."""
        self._check()
        if not isinstance(namespace, str) or not namespace.strip():
            raise SDKError(ErrorCode.ErrCodeAPIInvalidArgument, "namespace must be nonempty")
        scope = self._scope()
        self.context.get_engine().registry.unwatch_service(
            namespace, scope, EventType.AgentServices,
        )

    def destroy(self):
        """Close this API and its context only when the factory created that context."""
        self._closed = True
        if self._owns_context and self.context is not None:
            self.context.destroy()

    def close(self):
        """Java AutoCloseable-compatible alias for destroy()."""
        self.destroy()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def create_agent_discovery_by_config(config, *, log_options=None):
    """Create an Agent discovery API owning an independently configured context."""
    return AgentDiscoveryAPI(init_context_by_config(config, log_options=log_options), owns_context=True)


def create_agent_discovery_by_file(path, *, log_options=None):
    """Create an Agent discovery API owning a context loaded from polaris.yaml."""
    return AgentDiscoveryAPI(init_context_by_file(path, log_options=log_options), owns_context=True)


def create_agent_discovery_by_context(context):
    """Create an Agent discovery API that shares a caller-owned SDK context."""
    return AgentDiscoveryAPI(context)


def create_agent_discovery_by_default_config_file(*, log_options=None):
    """Create an Agent discovery API from the default polaris.yaml or environment."""
    from polaris.api.config import init_context
    return AgentDiscoveryAPI(init_context(log_options=log_options), owns_context=True)
