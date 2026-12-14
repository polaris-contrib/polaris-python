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

"""Instance heartbeat scheduling and Java-compatible re-registration."""

from __future__ import annotations

import asyncio
import copy
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from weakref import WeakValueDictionary

import polaris.api.log as logger
from polaris.pkg.model.error import SDKError, ServerCode
from polaris.pkg.model.server import (
    InstanceDeRegisterRequest,
    InstanceHeartbeatRequest,
    InstanceRegisterRequest,
    InstanceRegisterResponse,
)

InstanceKey = tuple[str, str, str, int]
base_logger = logger.get_logger("base")


def _instance_key(request: InstanceRegisterRequest | InstanceDeRegisterRequest) -> InstanceKey:
    return request.namespace, request.service, request.host, request.port


def server_answered(error: BaseException) -> bool:
    """A Polaris response code proves the server finished handling the request."""
    return isinstance(error, SDKError) and error.server_code is not None


@dataclass
class RegisterState:
    """Keep a private request snapshot and the tasks for one registered instance."""

    request: InstanceRegisterRequest
    first_register_time: float
    heartbeat_task: asyncio.Task[None] | None = None
    re_register_task: asyncio.Task[None] | None = None
    heartbeat_fail_count: int = 0
    re_register_count: int = 0
    instance_ids: set[str] = field(default_factory=set)


class RegisterStateManager:
    """Own registration tasks on the SDK loop and cancel them before deregistration."""

    def __init__(
        self,
        register: Callable[[InstanceRegisterRequest], Awaitable[InstanceRegisterResponse]],
        heartbeat: Callable[[InstanceHeartbeatRequest], Awaitable[None]],
        min_register_interval: int,
    ) -> None:
        self._register = register
        self._heartbeat = heartbeat
        self._min_register_interval = min_register_interval / 1000
        self._states: dict[InstanceKey, RegisterState] = {}
        self._locks: WeakValueDictionary[InstanceKey, asyncio.Lock] = WeakValueDictionary()
        self._unsettled: set[InstanceKey] = set()
        self._unsettled_ids: set[str] = set()
        self._closed = False

    def _key_for(self, request: InstanceRegisterRequest | InstanceDeRegisterRequest) -> InstanceKey:
        if isinstance(request, InstanceRegisterRequest):
            # A stale instance ID from a reused request must not move the lock to
            # the old address; registration always targets the request address.
            return _instance_key(request)
        if request.instance_id:
            for key, state in self._states.items():
                if request.instance_id in state.instance_ids:
                    return key
        return _instance_key(request)

    def operation_lock(self, request: InstanceRegisterRequest | InstanceDeRegisterRequest) -> asyncio.Lock:
        """Serialize explicit registration and deregistration for the same instance."""
        key = self._key_for(request)
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    def mark_unsettled(self, request: InstanceRegisterRequest | InstanceDeRegisterRequest) -> None:
        """Remember that a write for this instance may still commit on the server.

        Nothing settles it later: the server batches writes to arbitrary workers and
        keeps registrations and deletions in separate queues, so no later response
        proves an earlier write has landed.
        """
        if self._closed:
            return
        key = _instance_key(request)
        if key[2] and key[3]:
            self._unsettled.add(key)
        if request.instance_id:
            self._unsettled_ids.add(request.instance_id)
        state = self._states.get(key)
        if state is not None:
            self._unsettled_ids.update(state.instance_ids)

    def is_unsettled(self, request: InstanceRegisterRequest | InstanceDeRegisterRequest) -> bool:
        """Report whether an earlier write for this instance may still commit."""
        key = _instance_key(request)
        if isinstance(request, InstanceRegisterRequest):
            return key in self._unsettled
        if not request.instance_id:
            return key in self._unsettled
        # An explicit ID wins unless it is known to belong to this address.
        if request.instance_id in self._unsettled_ids:
            return True
        state = self._states.get(key)
        return state is not None and request.instance_id in state.instance_ids and key in self._unsettled

    async def put(self, request: InstanceRegisterRequest) -> None:
        """Replace a managed instance's snapshot and resume heartbeats if requested."""
        key = _instance_key(request)
        if self._closed:
            return
        previous = self._states.get(key)
        state = RegisterState(copy.deepcopy(request), asyncio.get_running_loop().time())
        if previous is not None:
            state.instance_ids.update(previous.instance_ids)
        if request.instance_id:
            state.instance_ids.add(request.instance_id)
        # ID-only deregistration must find the address lock even when no heartbeat
        # task exists, so every committed registration keeps its snapshot and IDs.
        self._states[key] = state
        if key in self._unsettled:
            # Keep the IDs of an unsettled address unsettled after its state is forgotten.
            self._unsettled_ids.update(state.instance_ids)
        try:
            if previous is not None:
                await self._cancel([previous])
        finally:
            if request.auto_heartbeat and self._active(state):
                state.heartbeat_task = asyncio.create_task(self._run_heartbeat(state))
                base_logger.info(
                    "instance heartbeat task started namespace=%s service=%s host=%s port=%s ttl=%ss",
                    request.namespace, request.service, request.host, request.port, request.ttl,
                )

    async def stop(self, request: InstanceDeRegisterRequest) -> RegisterState | None:
        """Stop background tasks and keep known IDs available for a deregistration retry."""
        key = self._key_for(request)
        state = self._states.get(key)
        if state is None:
            return
        # An explicit ID takes precedence over possibly stale address fields.
        if request.instance_id and request.instance_id not in state.instance_ids:
            return
        stopped = RegisterState(state.request, state.first_register_time, instance_ids=state.instance_ids)
        self._states[key] = stopped
        await self._cancel([state])
        return stopped

    def forget(self, state: RegisterState) -> None:
        """Remove the local registration after the server acknowledges deregistration."""
        key = _instance_key(state.request)
        if self._states.get(key) is state:
            del self._states[key]

    async def close(self) -> None:
        """Stop and await all tasks before the SDK closes its connector."""
        self._closed = True
        states = list(self._states.values())
        self._states.clear()
        self._unsettled.clear()
        self._unsettled_ids.clear()
        await self._cancel(states)

    @staticmethod
    async def _cancel(states: list[RegisterState]) -> None:
        tasks = [task for state in states for task in (state.heartbeat_task, state.re_register_task)
                 if task is not None]
        for state in states:
            if state.heartbeat_task is None:
                continue
            request = state.request
            base_logger.info(
                "instance heartbeat task stopped namespace=%s service=%s host=%s port=%s",
                request.namespace, request.service, request.host, request.port,
            )
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _active(self, state: RegisterState) -> bool:
        return not self._closed and self._states.get(_instance_key(state.request)) is state

    async def _run_heartbeat(self, state: RegisterState) -> None:
        loop = asyncio.get_running_loop()
        interval = state.request.ttl
        next_tick = loop.time() + interval
        while self._active(state):
            await asyncio.sleep(max(0, next_tick - loop.time()))
            if not self._active(state):
                return
            await self._heartbeat_once(state)
            next_tick += interval
            # Skip missed ticks; do not overlap RPCs or burst after a slow request.
            if next_tick < loop.time():
                next_tick = loop.time() + interval

    async def _heartbeat_once(self, state: RegisterState) -> None:
        request = state.request
        heartbeat = InstanceHeartbeatRequest(
            request.service, request.service_token, request.namespace, request.instance_id,
            request.host, request.port,
        )
        try:
            await self._heartbeat(heartbeat)
            state.heartbeat_fail_count = 0
            base_logger.debug(
                "instance heartbeat success namespace=%s service=%s host=%s port=%s",
                request.namespace, request.service, request.host, request.port,
            )
        except Exception as error:
            if isinstance(error, SDKError) and error.server_code == ServerCode.NotFoundResource:
                state.heartbeat_fail_count += 1
            else:
                state.heartbeat_fail_count = 0
            logger.error("instance heartbeat failed for %s: %s", _instance_key(request), error)

        if (not self._active(state) or state.heartbeat_fail_count < 2
                or asyncio.get_running_loop().time() - state.first_register_time < self._min_register_interval):
            return
        if state.re_register_task is not None and not state.re_register_task.done():
            return
        attempt = state.re_register_count
        delay = 0 if attempt == 0 else min(
            request.ttl * 2 ** min(attempt - 1, 6) + random.randrange(request.ttl), 60,
        )
        state.re_register_count += 1
        state.re_register_task = asyncio.create_task(self._re_register(state, delay))

    async def _re_register(self, state: RegisterState, delay: float) -> None:
        if delay:
            await asyncio.sleep(delay)
        if not self._active(state):
            return
        # Explicit registration and deregistration use the same lock, so a
        # stale snapshot cannot overtake an in-flight overwrite.
        async with self.operation_lock(state.request):
            if not self._active(state):
                return
            try:
                response = await self._register(state.request)
            except Exception as error:
                if not server_answered(error):
                    self.mark_unsettled(state.request)
                logger.warning("instance re-registration failed for %s: %s",
                               _instance_key(state.request), error)
                return
            state.request.instance_id = response.instance_id
            state.instance_ids.add(response.instance_id)
            if _instance_key(state.request) in self._unsettled:
                self._unsettled_ids.add(response.instance_id)
            state.heartbeat_fail_count = 0
            state.re_register_count = 0
            base_logger.info(
                "instance re-registered namespace=%s service=%s host=%s port=%s instanceId=%s",
                state.request.namespace, state.request.service,
                state.request.host, state.request.port, response.instance_id,
            )
