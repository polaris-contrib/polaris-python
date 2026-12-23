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

"""Low-level asynchronous gRPC connection management."""

from __future__ import annotations

import asyncio
import itertools
import logging
import time
import traceback
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass

import grpc
from google.protobuf.json_format import MessageToJson
from google.protobuf.message import Message
from polarismesh_specification.api.v1.service_manage import (
    client_pb2,
    grpcapi_pb2_grpc,
    request_pb2,
    response_pb2,
    service_pb2,
)

from polaris.pkg.model.error import ErrorCode, SDKError, response_code, ServerCode
from polaris.api.log import ContextLogger, get_logger

logger = get_logger("network")
base_logger = get_logger("base")

_REQUEST_ID_PREFIX = {
    "RegisterInstance": "1",
    "DeregisterInstance": "2",
    "Heartbeat": "3",
    "ReportClient": "3",
    "Discover": "4",
    "ReportServiceContract": "5",
    "GetServiceContract": "6",
    "GetSkill": "1",
    "GetSkillList": "1",
    "DownloadSkill": "1",
}
_REQUEST_ID_SEEDS = {prefix: itertools.count(1) for prefix in set(_REQUEST_ID_PREFIX.values())}
REPORT_CLIENT_LOG_INTERVAL_SECONDS = 30 * 60


def discover_status_error(exc: grpc.aio.AioRpcError) -> SDKError:
    """Map one gRPC status failure of a discovery call to a stable SDK error."""
    code = exc.code()
    details = exc.details() or str(exc)
    if code == grpc.StatusCode.UNIMPLEMENTED:
        return SDKError(ErrorCode.ErrCodeAgentDiscoveryUnsupported,
                        "server does not support Agent discovery")
    if code in (grpc.StatusCode.UNAUTHENTICATED, grpc.StatusCode.PERMISSION_DENIED):
        return SDKError(ErrorCode.ErrCodeUnauthorized, "Agent discovery is not authorized")
    if code == grpc.StatusCode.RESOURCE_EXHAUSTED:
        return SDKError(ErrorCode.ErrCodeRequestLimit,
                        "Agent discovery request exceeded the server limit")
    if code in (grpc.StatusCode.INVALID_ARGUMENT, grpc.StatusCode.OUT_OF_RANGE,
                grpc.StatusCode.FAILED_PRECONDITION):
        return SDKError(ErrorCode.ErrCodeAPIInvalidArgument,
                        "Agent discovery request was rejected")
    if code == grpc.StatusCode.DEADLINE_EXCEEDED:
        return SDKError(ErrorCode.ErrCodeAPITimeoutError, "Agent discovery server timed out")
    if code == grpc.StatusCode.CANCELED:
        return SDKError(ErrorCode.ErrCodeServerError, "Agent discovery was canceled by the server")
    if code == grpc.StatusCode.UNAVAILABLE:
        return SDKError(ErrorCode.ErrCodeNetworkError, "Agent discovery stream was interrupted")
    return SDKError(ErrorCode.ErrCodeServerError, f"Agent discovery failed: {details}")


def discover_stream_error(request, exc: grpc.aio.AioRpcError) -> SDKError:
    """Map a persistent discovery stream failure.

    Only Agent catalog streams (``SERVICES``) use the classified mapping. The
    shared instance stream keeps its historical ``ErrCodeNetworkError`` so the
    local cache retry behaviour does not change for existing users.
    """
    if request.type == request_pb2.DiscoverRequest.SERVICES:
        return discover_status_error(exc)
    return SDKError(ErrorCode.ErrCodeNetworkError, f"Polaris Discover failed: {exc}")


def _request_id(method: str) -> tuple[tuple[str, str], ...]:
    prefix = _REQUEST_ID_PREFIX.get(method)
    if prefix is None:
        return ()
    return (("request-id", f"{prefix}{next(_REQUEST_ID_SEEDS[prefix])}"),)


def _response_location(response) -> str:
    try:
        if response.HasField("client") and response.client.HasField("location"):
            location = response.client.location
            return f"{location.region.value}/{location.zone.value}/{location.campus.value}"
    except (AttributeError, ValueError):
        pass
    return "-"


def _report_client_request_summary(request) -> str:
    try:
        client_type = client_pb2.Client.ClientType.Name(request.type)
    except ValueError:
        client_type = str(request.type)
    config_metadata = request.config_metadata.value if request.HasField("config_metadata") else ""
    config_enabled = request.config_enabled.value if request.HasField("config_enabled") else False
    stats = [
        (
            f"{stat.protocol.value or '-'}://{stat.target.value or '-'}:"
            f"{stat.port.value}{stat.path.value or '/'}"
        )
        for stat in request.stat
    ]
    return (
        f"clientId={request.id.value} host={request.host.value} "
        f"clientType={client_type} clientVersion={request.version.value} "
        f"configEnabled={config_enabled} configMetadataLen={len(config_metadata)} "
        f"stats={','.join(stats) or '-'}"
    )


def _compact_message_json(message: Message) -> str:
    return MessageToJson(message, preserving_proto_field_name=True, indent=None)


@dataclass(frozen=True, slots=True)
class GrpcSettings:
    """Values required by the gRPC transport."""

    addresses: Sequence[str]
    timeout_seconds: float
    token: str = ""
    retry_attempts: int = 2
    retry_backoff_seconds: float = 0.1
    refresh_interval_seconds: float = 2.0
    switch_interval_seconds: float | None = None
    idle_timeout_seconds: float | None = None
    credentials: grpc.ChannelCredentials | None = None


class GrpcConnection:
    """Manage channels, endpoint rotation, retries and discovery streams."""

    _RETRYABLE_STATUS = {
        grpc.StatusCode.UNAVAILABLE,
        grpc.StatusCode.DEADLINE_EXCEEDED,
        grpc.StatusCode.RESOURCE_EXHAUSTED,
    }

    def __init__(self, settings: GrpcSettings, context_logger=None, stub_factory=None) -> None:
        self.settings = settings
        self.logger = (context_logger.get_logger("network") if isinstance(context_logger, ContextLogger)
                       else context_logger if context_logger is not None else logger)
        self.base_logger = (context_logger.get_logger("base") if isinstance(context_logger, ContextLogger)
                            else base_logger)
        self._addresses = [address.strip() for address in settings.addresses if address.strip()]
        self._channels: dict[str, grpc.aio.Channel] = {}
        self._stubs: dict[str, grpcapi_pb2_grpc.PolarisGRPCStub] = {}
        self._stub_factory = stub_factory or grpcapi_pb2_grpc.PolarisGRPCStub
        self._contract_stubs = {}
        self._address_index = 0
        self._lock = asyncio.Lock()
        self._closed = False
        self.stat_reporter = None
        self.target_service = ("Polaris", "polaris.discover")
        self.address_resolver = None
        self.on_switch = None
        self._switch_task = None
        self._last_report_client_log = None
        self._last_report_client_log_at = None

    def _should_log_report_client(self, request) -> bool:
        content = request.SerializeToString(deterministic=True)
        now = time.monotonic()
        if (
            content == self._last_report_client_log
            and self._last_report_client_log_at is not None
            and now - self._last_report_client_log_at < REPORT_CLIENT_LOG_INTERVAL_SECONDS
        ):
            return False
        self._last_report_client_log = content
        self._last_report_client_log_at = now
        return True

    def _reset_report_client_log(self) -> None:
        self._last_report_client_log = None
        self._last_report_client_log_at = None

    def _metadata(self) -> tuple[tuple[str, str], ...]:
        if not self.settings.token:
            return ()
        return (("x-polaris-token", self.settings.token),)

    async def _stub(self, address: str) -> grpcapi_pb2_grpc.PolarisGRPCStub:
        async with self._lock:
            if self._closed:
                raise SDKError(ErrorCode.ErrCodeInvalidStateError, "gRPC connector has been closed")
            if address not in self._stubs:
                secure = self.settings.credentials is not None
                channel = (grpc.aio.secure_channel(address, self.settings.credentials)
                           if self.settings.credentials is not None else grpc.aio.insecure_channel(address))
                self._channels[address] = channel
                self._stubs[address] = self._stub_factory(channel)
                self.logger.info(
                    "grpc channel opened address=%s security=%s",
                    address, "mtls" if secure else "plaintext",
                )
            return self._stubs[address]

    async def _rpc_stub(self, method, address):
        stub = await self._stub(address)
        if method not in ("ReportServiceContract", "GetServiceContract") or hasattr(stub, method):
            return stub
        if address not in self._contract_stubs:
            self._contract_stubs[address] = grpcapi_pb2_grpc.PolarisServiceContractGRPCStub(self._channels[address])
        return self._contract_stubs[address]

    async def _unary(
        self,
        method: str,
        request: Message,
        extra_metadata: tuple[tuple[str, str], ...] = (),
        timeout_seconds: float | None = None,
    ) -> response_pb2.Response:
        if not self._addresses:
            raise SDKError(ErrorCode.ErrCodeAPIInvalidConfig, "no Polaris server address configured")
        last_error: Exception | None = None
        attempts = self.settings.retry_attempts + 1
        for attempt in range(attempts):
            address = self._addresses[self._address_index % len(self._addresses)]
            started = time.monotonic()
            response = None
            request_metadata = _request_id(method) + extra_metadata + self._metadata()
            request_id = next(
                (value for key, value in request_metadata if key == "request-id"),
                "-",
            )
            try:
                if method == "ReportClient" and self.base_logger.isEnabledFor(logging.DEBUG):
                    self.base_logger.debug(
                        "reportClient request address=%s requestId=%s request=%s",
                        address,
                        request_id,
                        _compact_message_json(request),
                    )
                stub = await self._rpc_stub(method, address)
                rpc: Callable[..., Awaitable[response_pb2.Response]] = getattr(stub, method)
                response = await rpc(
                    request,
                    timeout=self.settings.timeout_seconds if timeout_seconds is None else timeout_seconds,
                    metadata=request_metadata,
                )
                code = response_code(response)
                cost = (time.monotonic() - started) * 1000
                if method == "ReportClient":
                    summary = _report_client_request_summary(request)
                    if code == ServerCode.ExecuteSuccess:
                        if self._should_log_report_client(request):
                            self.base_logger.info(
                                "reportClient success address=%s serverCode=%s cost=%.3fms "
                                "location=%s requestId=%s %s",
                                address,
                                code,
                                cost,
                                _response_location(response),
                                request_id,
                                summary,
                            )
                    else:
                        self._reset_report_client_log()
                        self.base_logger.warning(
                            "reportClient failed address=%s serverCode=%s cost=%.3fms "
                            "location=%s requestId=%s %s",
                            address,
                            code,
                            cost,
                            _response_location(response),
                            request_id,
                            summary,
                        )
                    if self.base_logger.isEnabledFor(logging.DEBUG):
                        self.base_logger.debug(
                            "reportClient response address=%s requestId=%s response=%s",
                            address,
                            request_id,
                            _compact_message_json(response),
                        )
                    self.logger.debug(
                        "Polaris ReportClient success address=%s code=%s requestId=%s %s",
                        address,
                        code,
                        request_id,
                        summary,
                    )
                else:
                    # Heartbeats repeat on every TTL; keep them out of the INFO stream like polaris-go.
                    quiet_methods = {"Heartbeat", "GetServiceContract"}
                    log_success = self.logger.debug if method in quiet_methods else self.logger.info
                    log_success(
                        "Polaris %s success address=%s code=%s cost=%.3fms",
                        method, address, code, cost,
                    )
                return response
            except grpc.aio.AioRpcError as exc:
                last_error = exc
                cost = (time.monotonic() - started) * 1000
                if method == "ReportClient":
                    summary = _report_client_request_summary(request)
                    self._reset_report_client_log()
                    self.base_logger.warning(
                        "reportClient failed address=%s code=%s cost=%.3fms "
                        "requestId=%s %s: %s",
                        address,
                        exc.code().name,
                        cost,
                        request_id,
                        summary,
                        exc.details(),
                    )
                    self.logger.debug(
                        "Polaris ReportClient failed address=%s code=%s cost=%.3fms "
                        "requestId=%s %s: %s",
                        address,
                        exc.code().name,
                        cost,
                        request_id,
                        summary,
                        exc.details(),
                    )
                else:
                    self.logger.error(
                        "Polaris %s failed address=%s code=%s cost=%.3fms: %s",
                        method, address, exc.code().name, cost, exc.details(),
                    )
                if exc.code() not in self._RETRYABLE_STATUS or attempt + 1 >= attempts:
                    break
                self._address_index = (self._address_index + 1) % len(self._addresses)
                self.logger.warning(
                    "Polaris %s on %s failed with %s; retrying on %s",
                    method,
                    address,
                    exc.code().name,
                    self._addresses[self._address_index],
                )
                await asyncio.sleep(self.settings.retry_backoff_seconds * (2**attempt))
            finally:
                if method in {"RegisterInstance", "DeregisterInstance", "Heartbeat",
                              "ReportServiceContract", "GetServiceContract"}:
                    self._report_call(method, address, started, response)
        raise SDKError(ErrorCode.ErrCodeNetworkError, f"Polaris {method} failed: {last_error}") from last_error

    async def switch_address(self):
        """Move subsequent calls and streams to the next configured endpoint."""
        if len(self._addresses) < 2:
            return
        previous = self._addresses[self._address_index % len(self._addresses)]
        self._address_index = (self._address_index + 1) % len(self._addresses)
        current = self._addresses[self._address_index]
        self.logger.info("server connection switched from %s to %s", previous, current)
        if self.on_switch is not None:
            try:
                await self.on_switch()
            except Exception:
                self.logger.warning("server switch callback failed: %s", traceback.format_exc())

    def start_switching(self, loop=None):
        """Start periodic endpoint rotation on the context's event loop."""
        if (self._closed or self._switch_task is not None
                or self.settings.switch_interval_seconds is None or len(self._addresses) < 2):
            return
        loop = loop or asyncio.get_running_loop()
        self._switch_task = loop.create_task(self._switch_loop(), name="polaris-server-switch")

    async def _switch_loop(self):
        interval = self.settings.switch_interval_seconds
        while not self._closed:
            await asyncio.sleep(interval)
            if self._closed:
                return
            await self.switch_address()

    async def stop_switching(self):
        """Stop endpoint rotation before the connection closes."""
        if self._switch_task is not None:
            self._switch_task.cancel()
            await asyncio.gather(self._switch_task, return_exceptions=True)
            self._switch_task = None

    def _report_call(self, method, address, started, response):
        if self.stat_reporter is None:
            return
        from polaris.pkg.model.service import ServiceCallResult, RetStatus
        from polaris.pkg.model.util import get_ip_from_int_with_port
        host, port = get_ip_from_int_with_port(address)
        code = response_code(response) if response is not None else ErrorCode.ErrCodeNetworkError
        accepted = {ServerCode.ExecuteSuccess}
        if method == "RegisterInstance":
            accepted.add(ServerCode.ExistedResource)
        if method == "DeregisterInstance":
            accepted.add(ServerCode.NotFoundResource)
        success = code in accepted
        names = {"RegisterInstance": "register", "DeregisterInstance": "deRegister", "Heartbeat": "heartbeat",
                 "ReportServiceContract": "reportServiceContract", "GetServiceContract": "getServiceContract"}
        self.stat_reporter.report(ServiceCallResult(
            namespace=self.target_service[0], service=self.target_service[1], host=host, port=port,
            method=names[method], ret_code=0 if success else ErrorCode.ErrCodeServerError if response is not None else code,
            ret_status=RetStatus.RetSuccess if success else RetStatus.RetFail,
            delay=int((time.monotonic() - started) * 1000),
        ))

    async def register_instance(self, instance: service_pb2.Instance,
                                auto_heartbeat: bool = False) -> response_pb2.Response:
        """Register an instance, allowing an early batch reply only when requested."""
        metadata = (("async-regis", "true"),) if auto_heartbeat else ()
        return await self._unary("RegisterInstance", instance, metadata)

    async def deregister_instance(self, instance: service_pb2.Instance) -> response_pb2.Response:
        """Deregister an instance."""
        return await self._unary("DeregisterInstance", instance)

    async def heartbeat(self, instance: service_pb2.Instance) -> response_pb2.Response:
        """Report an instance heartbeat."""
        return await self._unary("Heartbeat", instance)

    async def report_client(self, client: client_pb2.Client) -> response_pb2.Response:
        """Report this SDK client."""
        return await self._unary("ReportClient", client)

    async def _request_once(
        self,
        address: str,
        request: request_pb2.DiscoverRequest,
    ) -> AsyncIterator[response_pb2.DiscoverResponse]:
        stub = await self._stub(address)
        pending = request_pb2.DiscoverRequest()
        pending.CopyFrom(request)
        request_reader = None

        async def requests() -> AsyncIterator[request_pb2.DiscoverRequest]:
            nonlocal request_reader
            request_reader = asyncio.current_task()
            while not self._closed:
                outgoing = request_pb2.DiscoverRequest()
                outgoing.CopyFrom(pending)
                yield outgoing
                await asyncio.sleep(self.settings.refresh_interval_seconds)

        request_stream = requests()
        stream = stub.Discover(request_stream, timeout=None, metadata=_request_id("Discover") + self._metadata())
        try:
            async for response in stream:
                revision = response.service.revision.value
                if revision:
                    pending.service.revision.value = revision
                yield response
        finally:
            cancel = getattr(stream, "cancel", None)
            if cancel is not None:
                cancel()
            else:
                close = getattr(stream, "aclose", None)
                if close is not None:
                    await close()
            # gRPC consumes requests on its own task; wait for cancellation before closing the generator.
            if request_reader is not None and request_reader is not asyncio.current_task():
                if not request_reader.done():
                    request_reader.cancel()
                await asyncio.gather(request_reader, return_exceptions=True)
            await request_stream.aclose()

    async def discover(
        self,
        request: request_pb2.DiscoverRequest,
    ) -> AsyncIterator[response_pb2.DiscoverResponse]:
        """Open a reconnecting discovery stream."""
        if not self._addresses:
            raise SDKError(ErrorCode.ErrCodeAPIInvalidConfig, "no Polaris server address configured")
        service = request.service
        self.logger.debug(
            "Discover stream starting namespace=%s service=%s type=%s revision=%s",
            service.namespace.value, service.name.value, request.type, service.revision.value,
        )
        failing = False
        while not self._closed:
            if self.address_resolver is not None:
                await self.address_resolver()
            address = self._addresses[self._address_index % len(self._addresses)]
            try:
                session = self._request_once(address, request)
                try:
                    async for response in session:
                        if failing:
                            self.logger.info("Discover reconnected to %s", address)
                            failing = False
                        yield response
                finally:
                    await session.aclose()
                if not self._closed:
                    self.logger.warning(
                        "Discover stream ended namespace=%s service=%s type=%s; reconnecting",
                        service.namespace.value, service.name.value, request.type,
                    )
                    await asyncio.sleep(self.settings.retry_backoff_seconds)
            except grpc.aio.AioRpcError as exc:
                if exc.code() not in self._RETRYABLE_STATUS:
                    raise discover_stream_error(request, exc) from exc
                if not failing:
                    self.logger.warning("Discover on %s failed with %s; reconnecting", address, exc.code().name)
                    failing = True
                self._address_index = (self._address_index + 1) % len(self._addresses)
                await asyncio.sleep(self.settings.retry_backoff_seconds)

    async def _discover_once_on(
        self,
        address: str,
        request: request_pb2.DiscoverRequest,
        timeout_seconds: float | None,
        extra_metadata: tuple[tuple[str, str], ...] = (),
    ) -> response_pb2.DiscoverResponse:
        stub = await self._stub(address)
        pending = request_pb2.DiscoverRequest()
        pending.CopyFrom(request)
        request_reader = None

        async def requests() -> AsyncIterator[request_pb2.DiscoverRequest]:
            nonlocal request_reader
            request_reader = asyncio.current_task()
            outgoing = request_pb2.DiscoverRequest()
            outgoing.CopyFrom(pending)
            yield outgoing

        request_stream = requests()
        stream = stub.Discover(
            request_stream,
            timeout=timeout_seconds,
            metadata=_request_id("Discover") + tuple(extra_metadata) + self._metadata(),
        )
        response_iterator = None
        try:
            response_iterator = aiter(stream)
            response = await anext(response_iterator)
            return response
        finally:
            cancel = getattr(stream, "cancel", None)
            if cancel is not None:
                cancel()
            else:
                close = getattr(stream, "aclose", None)
                if close is not None:
                    await close()
            if request_reader is not None and request_reader is not asyncio.current_task():
                if not request_reader.done():
                    request_reader.cancel()
                await asyncio.gather(request_reader, return_exceptions=True)
            await request_stream.aclose()
            if response_iterator is not None:
                close_iterator = getattr(response_iterator, "aclose", None)
                if close_iterator is not None:
                    await close_iterator()

    async def discover_once(
        self,
        request: request_pb2.DiscoverRequest,
        timeout_seconds: float | None = None,
        extra_metadata: tuple[tuple[str, str], ...] = (),
    ) -> response_pb2.DiscoverResponse:
        """Send one discovery request on an independent stream and read one response.

        Only a connection failure before any response rotates to the next address;
        a received business response is never re-sent.
        """
        if not self._addresses:
            raise SDKError(ErrorCode.ErrCodeAPIInvalidConfig, "no Polaris server address configured")
        if timeout_seconds is None:
            timeout_seconds = self.settings.timeout_seconds
        deadline = time.monotonic() + max(0.0, timeout_seconds)
        attempts = self.settings.retry_attempts + 1
        last_error = None
        for attempt in range(attempts):
            if self._closed:
                raise SDKError(ErrorCode.ErrCodeInvalidStateError, "gRPC connector has been closed")
            address = self._addresses[self._address_index % len(self._addresses)]
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SDKError(ErrorCode.ErrCodeAPITimeoutError,
                               "Agent instance discovery timed out")
            try:
                async with asyncio.timeout(remaining):
                    return await self._discover_once_on(
                        address, request, remaining, extra_metadata,
                    )
            except StopAsyncIteration as exc:
                raise SDKError(ErrorCode.ErrCodeInvalidResponse,
                               "Agent instance discovery stream closed before returning a response") from exc
            except TimeoutError as exc:
                raise SDKError(ErrorCode.ErrCodeAPITimeoutError,
                               "Agent instance discovery timed out") from exc
            except grpc.aio.AioRpcError as exc:
                last_error = exc
                status_code = exc.code()
                if status_code == grpc.StatusCode.DEADLINE_EXCEEDED:
                    raise SDKError(ErrorCode.ErrCodeAPITimeoutError,
                                   "Agent instance discovery server timed out") from exc
                if (status_code == grpc.StatusCode.UNAVAILABLE and attempt + 1 < attempts
                        and time.monotonic() < deadline):
                    self._address_index = (self._address_index + 1) % len(self._addresses)
                    continue
                raise discover_status_error(exc) from exc
        if last_error is not None:
            raise discover_status_error(last_error) from last_error
        raise SDKError(ErrorCode.ErrCodeNetworkError, "Agent instance discovery failed")

    async def close(self) -> None:
        """Close every channel owned by this connection."""
        self._closed = True
        if self._switch_task is not None:
            self._switch_task.cancel()
            switch_task = self._switch_task
            self._switch_task = None
            await asyncio.gather(switch_task, return_exceptions=True)
        channels = list(self._channels.values())
        self._channels.clear()
        self._stubs.clear()
        self._contract_stubs.clear()
        for channel in channels:
            await channel.close()
