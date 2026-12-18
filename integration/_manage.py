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

"""Run, inspect and clean offline and real-service integration scenarios."""

import argparse
import ipaddress
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import psutil

INTEGRATION = Path(__file__).resolve().parent
REPO = INTEGRATION.parent
EXAMPLES = REPO / "examples"
SCENARIOS = INTEGRATION / "scenarios"
LOG_ROOT = INTEGRATION / ".logs"
RUNTIME_ROOT = INTEGRATION / ".runtime"
TERMINATE_GRACE_SECONDS = 10
SERVICE_EXISTED_INSTANCES_CODE = 400204
SERVICE_DELETE_RETRY_SECONDS = 60
SERVICE_DELETE_RETRY_INTERVAL = 5
SERVICE_DELETE_VERIFY_SECONDS = 60
SERVICE_DELETE_VERIFY_ROUNDS = 2
SERVICE_DELETE_SETTLE_MAX = 30
DEFAULT_INSTANCE_TTL = 5
DEFAULT_REGISTRY_PORT = 8091
SERVICE_SCENARIO_ALIASES = {
    "quickstart/provider": "quickstart",
    "quickstart/consumer": "quickstart",
    "circuitbreaker/provider": "circuitbreaker",
    "circuitbreaker/consumer": "circuitbreaker",
}

sys.path[:0] = [str(REPO / "src"), str(REPO)]
from integration._runtime import (  # noqa: E402
    DEFAULT_E2E_NAMESPACE,
    E2E_SERVICE_ROLES,
    LEGACY_E2E_NAMESPACE,
    is_e2e_service_name,
    new_run_directory,
    process_owner_directory,
    resolve_e2e_namespace,
)

VERIFIERS = {
    "quickstart": ("quickstart/verify.py", []),
    "quickstart/provider": ("quickstart/verify.py", []),
    "quickstart/consumer": ("quickstart/verify.py", []),
    "circuitbreaker": ("circuitbreaker/verify.py", []),
    "circuitbreaker/provider": ("circuitbreaker/verify.py", []),
    "circuitbreaker/consumer": ("circuitbreaker/verify.py", []),
    "sdkconfig/code": ("sdkconfig/verify.py", ["--only", "code"]),
    "sdkconfig/file": ("sdkconfig/verify.py", ["--only", "file"]),
    "cache/expiry": ("cache/expiry/verify.py", []),
    "cache/restart": ("cache/restart/verify.py", []),
    "loadbalancer/random": ("loadbalancer/random/verify.py", []),
    "loadbalancer/wr": ("loadbalancer/wr/verify.py", []),
    "servicerouter": ("servicerouter/verify.py", []),
    "multicontext": ("multicontext/verify.py", []),
    "mcp": ("mcp/verify.py", []),
    "skill": ("skill/verify.py", []),
    "a2a": ("a2a/verify.py", []),
    "agent_discovery": ("agent_discovery/verify.py", []),
    "monitoring": ("monitoring/verify.py", []),
    "events": ("events/verify.py", []),
    "lossless": ("lossless/verify.py", []),
}
GROUPS = {
    "": [
        "quickstart",
        "circuitbreaker",
        "sdkconfig/code",
        "sdkconfig/file",
        "cache/expiry",
        "cache/restart",
        "loadbalancer/random",
        "loadbalancer/wr",
        "servicerouter",
        "multicontext",
        "mcp",
        "skill",
        "a2a",
        "agent_discovery",
        "monitoring",
        "events",
        "lossless",
    ],
    "lossless": ["lossless"],
    "sdkconfig": ["sdkconfig/code", "sdkconfig/file"],
    "cache": ["cache/expiry", "cache/restart"],
    "loadbalancer": ["loadbalancer/random", "loadbalancer/wr"],
}
REAL_VERIFIERS = {
    name: ("_real_verify.py", ["--demo", name])
    for name in VERIFIERS
}
REAL_GROUPS = GROUPS


def contained(path, root):
    return path.is_relative_to(root)


def directories(scope):
    scope = Path(scope).resolve()
    if contained(scope, EXAMPLES):
        root = EXAMPLES
    elif contained(scope, INTEGRATION):
        root = SCENARIOS
    else:
        return []
    return [
        EXAMPLES / name
        for name in sorted(set(VERIFIERS) | set(GROUPS))
        if contained((root / name).resolve(), scope)
    ]


def verification_targets(name, only, groups=None):
    groups = GROUPS if groups is None else groups
    available = groups.get(name, [name])
    if not only:
        return available
    selected = []
    for item in only.split(","):
        candidate = f"{name}/{item}" if name else item
        matches = [
            value
            for value in available
            if value == item
            or value == candidate
            or value.startswith(candidate + "/")
        ]
        if not matches:
            raise ValueError(
                f"Unknown demo {item!r}; choose from {', '.join(available)}"
            )
        selected.extend(matches)
    return list(dict.fromkeys(selected))


def _demo_name(directory):
    directory = Path(directory).resolve()
    try:
        return directory.relative_to(EXAMPLES).as_posix()
    except ValueError:
        return directory.name


def run_process(directory, entry, arguments, action, timeout):
    demo = _demo_name(directory)
    run = new_run_directory(LOG_ROOT / demo, action)
    work = run / "work"
    work.mkdir()
    owner = process_owner_directory(demo)
    env = os.environ.copy()
    env.update(
        POLARIS_DEMO_RUN_DIR=str(run),
        POLARIS_DEMO_DIRECTORY=str(owner),
        POLARIS_EXAMPLE_DIRECTORY=str(Path(directory).resolve()),
        PYTHONUNBUFFERED="1",
        PYTHONDONTWRITEBYTECODE="1",
    )
    if timeout is not None:
        env["POLARIS_E2E_SCENARIO_TIMEOUT_SECONDS"] = str(timeout)
    env["PYTHONPATH"] = os.pathsep.join(
        filter(
            None,
            [str(REPO / "src"), str(REPO), env.get("PYTHONPATH", "")],
        )
    )
    print(f"{action.upper()} {demo}", flush=True)
    print(f"Run: {run}", flush=True)
    print(f"Logs: {run / 'polaris' / 'log'}", flush=True)
    print(f"Backups: {run / 'polaris' / 'backup'}", flush=True)
    command = [sys.executable, str(entry), *arguments]
    process_options = (
        {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
        if os.name == "nt"
        else {"start_new_session": True}
    )
    process = subprocess.Popen(
        command,
        cwd=work,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        **process_options,
    )
    timed_out = False
    interrupted = None
    finished = threading.Event()
    escalation = None

    def stop_tree(force=False):
        if os.name == "nt":
            try:
                root = psutil.Process(process.pid)
                try:
                    targets = root.children(recursive=True) + [root]
                except (psutil.AccessDenied, psutil.NoSuchProcess):
                    targets = [root]
                for target in targets:
                    try:
                        target.kill() if force else target.terminate()
                    except (psutil.AccessDenied, psutil.NoSuchProcess):
                        pass
            except psutil.NoSuchProcess:
                pass
            return
        try:
            os.killpg(process.pid, signal.SIGKILL if force else signal.SIGTERM)
        except ProcessLookupError:
            pass

    def force_stop():
        if not finished.is_set():
            stop_tree(force=True)

    def terminate_group():
        nonlocal escalation
        stop_tree()
        if escalation is None:
            escalation = threading.Timer(TERMINATE_GRACE_SECONDS, force_stop)
            escalation.daemon = True
            escalation.start()

    def interrupt(signum, frame):
        nonlocal interrupted
        interrupted = signum
        terminate_group()

    old_handlers = {
        value: signal.signal(value, interrupt)
        for value in (signal.SIGINT, signal.SIGTERM)
    }

    def expire():
        nonlocal timed_out
        if not finished.is_set():
            timed_out = True
            terminate_group()

    timer = threading.Timer(timeout, expire) if timeout else None
    if timer:
        timer.start()
    try:
        with (run / "console.log").open("w", encoding="utf-8") as logfile:
            for line in process.stdout:
                logfile.write(line)
                logfile.flush()
                print(line, end="", flush=True)
        code = process.wait()
    finally:
        finished.set()
        if timer:
            timer.cancel()
        if escalation:
            escalation.cancel()
        if process.poll() is None:
            stop_tree()
            try:
                process.wait(timeout=TERMINATE_GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                stop_tree(force=True)
                process.wait()
        process.stdout.close()
        for value, handler in old_handlers.items():
            signal.signal(value, handler)
    result = {
        "entry": str(Path(entry).resolve().relative_to(REPO)),
        "exit_code": code,
        "timed_out": timed_out,
        "interrupted": interrupted,
        "action": action,
        "demo": demo,
        "run_directory": str(run),
    }
    (run / "result.json").write_text(
        json.dumps(result, indent=2) + "\n",
        encoding="utf-8",
    )
    passed = code == 0 and not timed_out and not interrupted
    print(f"{'PASS' if passed else 'FAIL'} {demo}", flush=True)
    return 128 + interrupted if interrupted else 124 if timed_out else code


def log_files(scope):
    files = []
    for directory in directories(scope):
        demo = _demo_name(directory)
        for root in (LOG_ROOT / demo,):
            if root.is_symlink() or not root.exists():
                continue
            resolved = root.resolve()
            files.extend(
                path
                for path in root.rglob("*")
                if path.is_file()
                and contained(path.resolve(), resolved)
                and (
                    ".log" in path.name
                    or path.name in ("result.json", "summary.json")
                )
            )
    return sorted(set(files))


def console_address():
    configured = os.getenv("POLARIS_CONSOLE_ADDRESS")
    if configured:
        return configured.rstrip("/")
    registry = (
        os.getenv("POLARIS_SERVER_ADDRESS")
        or os.getenv("POLARIS_SERVER_ADDRESSES", "")
    ).split(",", 1)[0].strip()
    if not registry:
        raise ValueError(
            "POLARIS_CONSOLE_ADDRESS or POLARIS_SERVER_ADDRESS is required "
            "to delete services"
        )
    host = registry.rsplit(":", 1)[0] if ":" in registry else registry
    return f"http://{host}:8090"


def e2e_namespace():
    return resolve_e2e_namespace()


def cleanup_namespaces():
    """Scan legacy resources during migration unless a namespace was explicit."""
    configured = os.getenv("POLARIS_E2E_NAMESPACE")
    if configured is not None and configured.strip():
        return [resolve_e2e_namespace()]
    return [DEFAULT_E2E_NAMESPACE, LEGACY_E2E_NAMESPACE]


def console_error_detail(status, headers, payload):
    """Describe a Polaris console response that carries no JSON body."""
    parts = [f"HTTP {status}"]
    for header, label in (
        ("X-Polaris-Code", "code"),
        ("X-Polaris-Message", "message"),
    ):
        value = headers.get(header) if headers else None
        if value:
            parts.append(f"{label}={value}")
    body = payload.decode("utf-8", errors="replace").strip()
    if body:
        parts.append(f"body={body}")
    return " ".join(parts)


def console_json(request, timeout):
    """Call the Polaris console API and return its decoded JSON body.

    Polaris derives the HTTP status from its business code (``code / 1000``),
    so a refused write arrives as HTTP 4xx with a JSON body that still carries
    the per-item results.
    """
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status, headers, payload = response.status, None, response.read()
    except urllib.error.HTTPError as error:
        with error:
            status, headers, payload = error.code, error.headers, error.read()
    try:
        return json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RuntimeError(
            f"Polaris console {request.get_method()} {request.full_url} "
            f"failed: {console_error_detail(status, headers, payload)}"
        ) from error


def service_token():
    return os.getenv("POLARIS_E2E_SERVICE_TOKEN") or os.getenv(
        "POLARIS_SERVICE_TOKEN", ""
    )


def test_services(namespace=None):
    """List only services created by this repository's real-service tests."""
    address = console_address()
    namespace = namespace or e2e_namespace()
    return address, namespace, list_test_services(address, namespace)


def list_test_services(address, namespace):
    """Return the E2E service names Polaris lists in one namespace."""
    token = service_token()
    url = (
        f"{address}/naming/v1/services?"
        f"namespace={urllib.parse.quote(namespace)}"
    )
    request = urllib.request.Request(
        url,
        headers={"X-Polaris-Token": token} if token else {},
    )
    body = console_json(request, timeout=10)
    if body.get("code") != 200000:
        raise RuntimeError(f"Polaris service query failed: {body}")
    return [
        item["name"]
        for item in body.get("services", [])
        if item.get("namespace") == namespace
        and is_e2e_service_name(item.get("name", ""))
    ]


def test_services_for_cleanup():
    """Return owned services grouped by current and legacy cleanup namespaces."""
    address = console_address()
    services = {}
    for namespace in cleanup_namespaces():
        _, _, names = test_services(namespace)
        services[namespace] = names
    return address, services


def service_instances(address, namespace, name):
    """Return the instances Polaris still holds for one service."""
    token = service_token()
    url = (
        f"{address}/naming/v1/instances?"
        f"namespace={urllib.parse.quote(namespace)}"
        f"&service={urllib.parse.quote(name)}"
    )
    request = urllib.request.Request(
        url,
        headers={"X-Polaris-Token": token} if token else {},
    )
    body = console_json(request, timeout=10)
    if body.get("code") != 200000:
        raise RuntimeError(
            f"Polaris instance query failed for {namespace}/{name}: {body}"
        )
    return [item for item in body.get("instances", []) if item.get("id")]


def describe_instance(item):
    """Return one instance as ``host:port (id)`` for operator-facing messages."""
    return f"{item.get('host')}:{item.get('port')} ({item.get('id')})"


def instance_ttl(item):
    """Return the heartbeat TTL Polaris reports for one instance."""
    check = item.get("healthCheck") or item.get("health_check") or {}
    heartbeat = check.get("heartbeat") or {}
    ttl = heartbeat.get("ttl")
    return ttl if isinstance(ttl, int) and ttl > 0 else DEFAULT_INSTANCE_TTL


def is_heartbeating_instance(item):
    """Return whether a live process is expected to keep one instance alive."""
    check = item.get("healthCheck") or item.get("health_check") or {}
    enabled = item.get("enableHealthCheck", item.get("enable_health_check", True))
    return bool(item.get("healthy")) and enabled is not False and "heartbeat" in check


def settle_seconds(instances):
    """Return how long a deleted instance takes to reappear if it is still owned.

    The SDK sends one heartbeat per TTL and re-registers after two of them fail
    with ``NotFoundResource``.
    """
    ttl = max(map(instance_ttl, instances), default=DEFAULT_INSTANCE_TTL)
    return min(2 * ttl + 5, SERVICE_DELETE_SETTLE_MAX)


def registry_addresses():
    """Return the ``(host, port)`` pairs the SDK connects to."""
    configured = (
        os.getenv("POLARIS_SERVER_ADDRESS")
        or os.getenv("POLARIS_SERVER_ADDRESSES", "")
    )
    addresses = []
    for item in configured.split(","):
        host, separator, port = item.strip().rpartition(":")
        if separator and port.isdigit():
            addresses.append((host.strip("[]"), int(port)))
    if not addresses:
        console = os.getenv("POLARIS_CONSOLE_ADDRESS", "")
        host = urllib.parse.urlsplit(console).hostname if console else ""
        if host:
            addresses.append((host, DEFAULT_REGISTRY_PORT))
    return addresses


def registry_client_processes():
    """Return local processes that hold a connection to the Polaris registry.

    Returns ``None`` when the registry address or the local connections cannot
    be inspected.
    """
    targets = set()
    for host, port in registry_addresses():
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError:
            continue
        targets.update((info[4][0], info[4][1]) for info in infos)
    if not targets:
        return None
    try:
        connections = psutil.net_connections(kind="inet")
    except (psutil.Error, OSError):
        return None
    pids = {
        connection.pid
        for connection in connections
        if connection.pid
        and connection.raddr
        and (connection.raddr.ip, connection.raddr.port) in targets
    }
    processes = []
    for pid in sorted(pids):
        try:
            processes.append(psutil.Process(pid))
        except psutil.Error:
            continue
    return processes


def _ip_address(value):
    try:
        address = ipaddress.ip_address(str(value).split("%", 1)[0])
    except ValueError:
        return None
    return address.ipv4_mapped or address


def is_local_address(host):
    """Return whether one instance host is configured on this machine."""
    candidate = _ip_address(host)
    if candidate is None:
        return False
    try:
        interfaces = psutil.net_if_addrs()
    except (psutil.Error, OSError):
        return False
    for entries in interfaces.values():
        for entry in entries:
            if entry.family not in (socket.AF_INET, socket.AF_INET6):
                continue
            if _ip_address(entry.address) == candidate:
                return True
    return False


def stop_re_registering_processes(instances):
    """Stop the local processes that can re-register the given instances.

    Returns the stopped processes and notes about registry clients left alone.
    """
    hosts = sorted({str(item.get("host")) for item in instances})
    if not hosts:
        return [], ["the re-created service lists no instance yet"]
    if not any(is_local_address(host) for host in hosts):
        return [], [f"instances are registered from {', '.join(hosts)}, not this machine"]
    clients = registry_client_processes()
    if clients is None:
        return [], ["cannot inspect local connections to the Polaris registry"]
    protected = protected_pids()
    candidates, notes = [], []
    for process in clients:
        if process.pid in protected:
            continue
        try:
            command = process.cmdline()
        except (psutil.Error, OSError):
            continue
        if (
            command
            and Path(command[0]).name.lower().startswith("python")
            and any("polaris" in part for part in command)
        ):
            candidates.append(process)
        else:
            notes.append(
                f"registry client {process.pid} ({' '.join(command)}) was left running"
            )
    for process in candidates:
        print(
            "Stopping process holding registered instances: "
            f"{process.pid} ({describe_process(process)})",
            flush=True,
        )
    survivors = stop_processes([(process, None) for process in candidates])
    if survivors:
        raise RuntimeError(
            "Failed to stop processes holding registered instances: "
            + ", ".join(
                f"{process.pid} ({describe_process(process)})"
                for process in survivors
            )
        )
    return candidates, notes


def delete_service_instances(address, namespace, name, instances):
    """Delete instances of one service and return the failures Polaris reported."""
    if not instances:
        return []
    request = urllib.request.Request(
        f"{address}/naming/v1/instances/delete",
        data=json.dumps(
            [
                {"id": item["id"], "namespace": namespace, "service": name}
                for item in instances
            ]
        ).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-Polaris-Token": service_token(),
        },
        method="POST",
    )
    body = console_json(request, timeout=20)
    responses = body.get("responses")
    if not isinstance(responses, list) or not responses:
        return [] if body.get("code") == 200000 else [body]
    return [item for item in responses if item.get("code") != 200000]


def re_registration_error(namespace, names, instances, stopped, notes):
    """Return the error for instances that a live process keeps registering."""
    details = "; ".join(
        f"{name} -> {', '.join(map(describe_instance, items))}"
        for name, items in instances.items()
        if items
    )
    reason = (
        f"stopped {len(stopped)} process(es) and they came back"
        if stopped
        else "no local process could be stopped"
    )
    return RuntimeError(
        f"Polaris re-created instances of {namespace}/{', '.join(names)} "
        "after deletion"
        + (f": {details}" if details else "")
        + f"; {reason}"
        + (f"; {'; '.join(notes)}" if notes else "")
    )


def delete_services_removing_instances(address, namespace, names, deadline):
    """Delete the named services and return their leftover instances.

    Polaris refuses to delete a service that still owns instances
    (``ServiceExistedInstances``, returned as HTTP 400). The server never
    removes an instance whose process was killed -- the health check only marks
    it unhealthy -- so delete those instances explicitly. Healthy instances are
    still being heartbeated by a live process, which re-registers them after a
    deletion and would recreate the service: stop the local process holding the
    registry connection before deleting them.

    Returns the removed instances, the stopped processes and whether a live
    instance had no local owner that could be stopped.
    """
    removed, cleaned, stopped, instance_failures = [], set(), [], []
    notes, seen_notes, unresolved_live = [], set(), False
    while True:
        body = request_delete_services(address, namespace, names)
        pending = services_with_instances(body, names)
        if not pending:
            break
        blocking = {
            name: service_instances(address, namespace, name) for name in pending
        }
        if time.monotonic() >= deadline:
            details = [
                f"{name} -> {', '.join(map(describe_instance, items))}"
                for name, items in blocking.items()
                if items
            ]
            raise RuntimeError(
                f"Polaris still holds instances for "
                f"{namespace}/{', '.join(pending)} after "
                f"{SERVICE_DELETE_RETRY_SECONDS}s"
                + (f": {'; '.join(details)}" if details else "")
                + (
                    f"; instance deletion failed: {instance_failures}"
                    if instance_failures
                    else ""
                )
                + (f"; {'; '.join(notes)}" if notes else "")
                + "; stop the processes that keep registering them and retry"
            )
        reappeared = [name for name in pending if name in cleaned]
        hunt = {
            item["id"]: item
            for name, items in blocking.items()
            for item in items
            if is_heartbeating_instance(item) or name in reappeared
        }
        if hunt:
            newly_stopped, notes = stop_re_registering_processes(hunt.values())
            stopped.extend(newly_stopped)
            unresolved_live = not newly_stopped
            for note in notes:
                if note not in seen_notes:
                    seen_notes.add(note)
                    print(note, flush=True)
        cleaned.update(pending)
        removed.extend(item for items in blocking.values() for item in items)
        instance_failures = [
            failure
            for name, items in blocking.items()
            for failure in delete_service_instances(address, namespace, name, items)
        ]
        print(
            f"Polaris refused to delete {len(pending)} service(s) in {namespace} "
            f"that still own instances; deleted "
            f"{sum(len(items) for items in blocking.values())} leftover "
            f"instance(s) and retrying ...",
            flush=True,
        )
        if instance_failures:
            print(f"Instance deletion failures: {instance_failures}", flush=True)
        time.sleep(SERVICE_DELETE_RETRY_INTERVAL)
    if body.get("code") != 200000:
        raise RuntimeError(f"Polaris service deletion failed: {body}")
    failures = [
        item
        for item in body.get("responses", [])
        if item.get("code") != 200000
    ]
    if failures:
        raise RuntimeError(
            f"Polaris service deletion partially failed: {failures}"
        )
    return removed, stopped, unresolved_live


def wait_for_recreated(address, namespace, names, seconds):
    """Poll the namespace and return the named services that came back."""
    deadline = time.monotonic() + seconds
    while True:
        listed = set(list_test_services(address, namespace))
        recreated = [name for name in names if name in listed]
        if recreated or time.monotonic() >= deadline:
            return recreated
        time.sleep(SERVICE_DELETE_RETRY_INTERVAL)


def delete_test_services(address, namespace, names):
    """Delete only named services created by real-service tests.

    Deleting instances that a live process still owns only makes it re-register
    them and recreate the service. The first pass stops the local process that
    holds the registry connection; when no such process can be found, keep
    polling for a re-created service for a longer window, stop whatever came
    back and delete again.
    """
    if not names:
        return []
    recreated, instances, stopped, notes = [], {}, [], []
    for _round in range(SERVICE_DELETE_VERIFY_ROUNDS):
        deadline = time.monotonic() + SERVICE_DELETE_RETRY_SECONDS
        removed, newly_stopped, unresolved_live = delete_services_removing_instances(
            address, namespace, names, deadline
        )
        stopped.extend(newly_stopped)
        if not removed:
            return names
        window = (
            SERVICE_DELETE_VERIFY_SECONDS
            if unresolved_live
            else settle_seconds(removed)
        )
        recreated = wait_for_recreated(address, namespace, names, window)
        if not recreated:
            return names
        instances = {
            name: service_instances(address, namespace, name) for name in recreated
        }
        newly_stopped, notes = stop_re_registering_processes(
            item for items in instances.values() for item in items
        )
        stopped.extend(newly_stopped)
    raise re_registration_error(namespace, recreated, instances, stopped, notes)


def request_delete_services(address, namespace, names):
    """Send one batch delete request for the named services."""
    request = urllib.request.Request(
        f"{address}/naming/v1/services/delete",
        data=json.dumps(
            [{"namespace": namespace, "name": name} for name in names]
        ).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-Polaris-Token": service_token(),
        },
        method="POST",
    )
    return console_json(request, timeout=20)


def services_with_instances(body, names):
    """Return the services Polaris refused because they still own instances."""
    refused = [
        item
        for item in body.get("responses", [])
        if item.get("code") == SERVICE_EXISTED_INSTANCES_CODE
    ]
    if not refused:
        if body.get("code") == SERVICE_EXISTED_INSTANCES_CODE:
            return list(names)
        return []
    matched = [response_service_name(item) for item in refused]
    if all(matched):
        return matched
    # A refusal without a name must not hide its service: deleting a service
    # that is already gone succeeds, so retry every name instead.
    return list(names)


def response_service_name(item):
    """Return the service name carried by one batch delete response item."""
    service = item.get("service")
    name = service.get("name") if isinstance(service, dict) else None
    return name if isinstance(name, str) else ""


def show_logs(scope, args):
    files = log_files(scope)
    if args.latest:
        latest = {}
        for path in files:
            demo = _log_demo(path)
            run = _log_run_root(path)
            if demo not in latest or run.stat().st_mtime > latest[demo].stat().st_mtime:
                latest[demo] = run
        files = [
            path
            for path in files
            if contained(path, latest[_log_demo(path)].resolve())
        ]
    if args.category:
        files = [
            path for path in files
            if _matches_log_category(path, args.category)
        ]
    if not files:
        print("No logs found.")
        return 0
    if args.follow:
        print("Following logs; Ctrl+C stops viewing.", flush=True)
        return subprocess.call(
            ["tail", "-n", str(args.tail or 50), "-f", *map(str, files)]
        )
    for path in files:
        print(f"{path} ({path.stat().st_size} bytes)")
        if args.tail:
            from collections import deque

            with path.open(encoding="utf-8", errors="replace") as stream:
                print("".join(deque(stream, maxlen=args.tail)), end="")
    return 0


def _log_demo(path):
    run = _log_run_root(path)
    return run.parent.relative_to(LOG_ROOT.resolve()).as_posix()


def _log_run_root(path):
    path = Path(path).resolve()
    root = LOG_ROOT.resolve()
    for parent in path.parents:
        if parent == root:
            break
        if parent.name.startswith(("verify-", "verify-e2e-")):
            return parent
    return path.parent


def _matches_log_category(path, category):
    parts = path.relative_to(_log_run_root(path)).parts
    for index in range(len(parts) - 1):
        if parts[index:index + 2] == ("polaris", "log"):
            return category in parts[index + 2:-1]
    return False


def _process_record_roots(directory):
    demo = _demo_name(directory)
    return (RUNTIME_ROOT / demo,)


def recorded_process(record):
    """Return the recorded process and why it must not be signalled, if any."""
    try:
        data = json.loads(record.read_text(encoding="utf-8"))
        process = psutil.Process(data["pid"])
    except psutil.NoSuchProcess:
        return None, None
    except (OSError, ValueError, KeyError, TypeError, psutil.Error):
        return None, "record cannot be validated"
    try:
        if process.pid in (os.getpid(), os.getppid()):
            return process, "cleanup process"
        if process.status() == psutil.STATUS_ZOMBIE:
            return (
                process,
                f"zombie process; parent {process.ppid()} has not reaped it",
            )
        entry = Path(data["entry"])
        if not (contained(entry, EXAMPLES) or contained(entry, INTEGRATION)):
            return process, "entry outside the repository"
        if abs(process.create_time() - data["created"]) > 0.01:
            return process, "PID reused by another process"
        if process.cmdline() != data["command"]:
            return process, "command line changed"
    except psutil.NoSuchProcess:
        return None, None
    except (OSError, ValueError, KeyError, TypeError, psutil.Error):
        return process, "record cannot be validated"
    return process, None


def owned_processes(scope):
    """Return recorded processes to stop and records that no longer match."""
    found, stale = {}, []
    for directory in directories(scope):
        for owner in _process_record_roots(directory):
            records = owner / "processes"
            if (
                records.is_symlink()
                or not records.exists()
                or not contained(records.resolve(), owner.resolve())
            ):
                continue
            for record in records.glob("*.json"):
                process, reason = recorded_process(record)
                if reason:
                    stale.append((record, reason))
                elif process is not None:
                    found[process.pid] = (process, record)
    return list(found.values()), stale


def fixture_label(path):
    """Return the scenario label that owns one integration fixture script."""
    stem = Path(path).stem
    for candidate in (stem, stem.replace("_", "/")):
        if candidate in VERIFIERS or candidate in GROUPS:
            return SERVICE_SCENARIO_ALIASES.get(candidate, candidate).replace("/", "-")
    return None


def demo_script(process, arguments, selected_directories, labels):
    """Return the selected demo script one process is running, if any."""
    fixtures = (INTEGRATION / "fixtures").resolve()
    for argument in arguments:
        if not argument.endswith(".py"):
            continue
        try:
            path = Path(argument)
            if not path.is_absolute():
                path = Path(process.cwd()) / path
            path = path.resolve()
        except (OSError, psutil.Error):
            continue
        if not path.is_file():
            continue
        if any(contained(path, directory.resolve()) for directory in selected_directories):
            return path
        if contained(path, fixtures) and fixture_label(path) in labels:
            return path
    return None


def untracked_demo_processes(selected_directories, labels, tracked):
    """Return live demo processes of the selected scenarios without a record.

    A record disappears when an earlier cleanup removed the runtime directory,
    so match narrowly instead: a Python process running a script below a
    selected demo directory or one of the fixtures those scenarios own.
    """
    owned = {process.pid for process, _ in tracked}
    protected = protected_pids()
    try:
        candidates = list(psutil.process_iter())
    except (psutil.Error, OSError) as error:
        print(f"Cannot list processes to find untracked demos: {error}")
        return []
    found = []
    for process in candidates:
        if process.pid in owned or process.pid in protected:
            continue
        try:
            command = process.cmdline()
        except (psutil.Error, OSError):
            continue
        if not command or not Path(command[0]).name.lower().startswith("python"):
            continue
        script = demo_script(process, command[1:], selected_directories, labels)
        if script is not None:
            found.append((process, script))
    return found


def describe_process(process):
    """Return one process command line for operator-facing messages."""
    try:
        return " ".join(process.cmdline()) or process.name()
    except (psutil.Error, OSError):
        return str(process.pid)


def protected_pids():
    """Return the PIDs of this cleanup and the processes that started it."""
    protected = set()
    try:
        ancestor = psutil.Process()
        while ancestor is not None:
            protected.add(ancestor.pid)
            ancestor = ancestor.parent()
    except (psutil.Error, OSError):
        pass
    return protected


def stop_processes(processes):
    """Stop the given processes and their children, returning the survivors."""
    targets = [process for process, _ in processes]
    children = []
    for process in targets:
        try:
            children.extend(process.children(recursive=True))
        except (psutil.Error, OSError):
            pass
        try:
            process.terminate()
        except (psutil.Error, OSError):
            pass
    _, alive = psutil.wait_procs(targets, timeout=10)
    for process in alive + children:
        try:
            process.terminate()
        except (psutil.Error, OSError):
            pass
    _, alive = psutil.wait_procs(alive + children, timeout=2)
    for process in alive:
        try:
            process.kill()
        except (psutil.Error, OSError):
            pass
    psutil.wait_procs(alive, timeout=2)
    survivors, seen = [], set()
    for process in targets + children:
        if process.pid in seen:
            continue
        seen.add(process.pid)
        try:
            if process.is_running() and process.status() != psutil.STATUS_ZOMBIE:
                survivors.append(process)
        except (psutil.Error, OSError):
            continue
    return survivors


def cleanup(scope, args):
    scopes = [scope] if isinstance(scope, (str, Path)) else list(scope)
    processes = []
    stale_records = []
    seen_processes = set()
    seen_records = set()
    for current in scopes:
        current_processes, current_stale = owned_processes(current)
        for process, record in current_processes:
            if process.pid not in seen_processes:
                seen_processes.add(process.pid)
                processes.append((process, record))
        for record, reason in current_stale:
            if record not in seen_records:
                seen_records.add(record)
                stale_records.append((record, reason))
    keep_logs = getattr(args, "keep_logs", False)
    delete_services = getattr(args, "delete_services", False)
    target_paths = []
    runtime_paths = []
    selected_directories = []
    seen_directories = set()
    for current in scopes:
        for directory in directories(current):
            if directory not in seen_directories:
                seen_directories.add(directory)
                selected_directories.append(directory)
    labels = []
    for directory in selected_directories:
        demo = _demo_name(directory)
        labels.append(SERVICE_SCENARIO_ALIASES.get(demo, demo).replace("/", "-"))
        runtime_paths.extend(
            [
                RUNTIME_ROOT / demo,
            ]
        )
        target_paths.extend(
            [
                LOG_ROOT / demo,
                RUNTIME_ROOT / demo,
            ]
        )
    for process, _script in untracked_demo_processes(
        selected_directories, labels, processes
    ):
        processes.append((process, None))
    if delete_services:
        address, services_by_namespace = test_services_for_cleanup()
        services = {}
        for namespace, names in services_by_namespace.items():
            services[namespace] = [
                name for name in names
                if any(is_e2e_service_name(name, label) for label in labels)
            ]
    else:
        services = None
    if keep_logs:
        target_paths = runtime_paths
    targets = [path for path in target_paths if path.exists() or path.is_symlink()]
    for process, record in processes:
        if record is None:
            print(f"Process: {process.pid} (no record) {describe_process(process)}")
        else:
            print(f"Process: {process.pid} ({record})")
    for record, reason in stale_records:
        print(f"Stale record: {record} ({reason})")
    for path in targets:
        print(f"Directory: {path}")
    if services is not None:
        for namespace, names in services.items():
            print(
                f"Services: {address} "
                f"{namespace}/<scenario>-<{'|'.join(E2E_SERVICE_ROLES)}>"
                f"-<timestamp> or legacy E2E names ({len(names)})"
            )
    if args.dry_run:
        print("Dry run; nothing changed.")
        return 0
    if not targets and not processes and not delete_services:
        print("Nothing to clean.")
        return 0
    if not args.force:
        try:
            prompt = (
                "Stop these integration processes, delete listed services, "
                "and keep logs?"
                if keep_logs and delete_services
                else "Stop these integration processes and delete listed services?"
                if delete_services
                else "Stop these integration processes and keep logs?"
                if keep_logs
                else "Stop these integration processes and remove these logs/runtime files?"
            )
            response = input(prompt + " [y/N] ")
        except EOFError:
            response = ""
        if response.lower() not in ("y", "yes"):
            print("Cleanup cancelled. Use --force for noninteractive cleanup.")
            return 0
    survivors = stop_processes(processes)
    if survivors:
        raise RuntimeError(
            "Failed to stop integration processes: "
            + ", ".join(
                f"{process.pid} ({describe_process(process)})"
                for process in survivors
            )
        )
    if services is not None:
        for namespace, names in services.items():
            for name in delete_test_services(address, namespace, names):
                print(f"Deleted service: {namespace}/{name}")
    if keep_logs:
        print("Kept logs.")
    for path in targets:
        if path.is_symlink():
            path.unlink()
        elif path.exists():
            shutil.rmtree(path)
        print(f"Removed: {path}")
    return 0


def _scope_name(directory):
    directory = Path(directory).resolve()
    if contained(directory, EXAMPLES):
        name = directory.relative_to(EXAMPLES).as_posix()
        return "" if name == "." else name
    if directory == INTEGRATION:
        return ""
    if contained(directory, SCENARIOS):
        relative = directory.relative_to(SCENARIOS)
        return "" if relative == Path(".") else relative.as_posix()
    return None


def _write_summary(action, results):
    passed = sum(1 for result in results if result["code"] == 0)
    summary = {
        "action": action,
        "passed": passed,
        "failed": len(results) - passed,
        "results": results,
    }
    path = new_run_directory(LOG_ROOT, f"{action}-summary") / "summary.json"
    path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(f"Summary: {path}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, default=INTEGRATION)
    commands = parser.add_subparsers(dest="action", required=True)
    verify = commands.add_parser("verify", help="run offline verification")
    verify.add_argument("--only", help="comma-separated scenarios")
    verify.add_argument("--timeout", type=float, default=180)
    verify_e2e = commands.add_parser(
        "verify-e2e",
        help="run verification against a real Polaris service",
    )
    verify_e2e.add_argument("--only", help="comma-separated scenarios")
    verify_e2e.add_argument("--timeout", type=float, default=600)
    logs = commands.add_parser("logs", help="list retained integration logs")
    logs.add_argument("--tail", type=int, default=0)
    logs.add_argument("--follow", "-f", action="store_true")
    logs.add_argument("--latest", action="store_true")
    logs.add_argument("--category")
    clean = commands.add_parser(
        "cleanup",
        help="stop owned processes and remove selected integration artifacts",
    )
    clean.add_argument("--force", "-f", action="store_true")
    clean.add_argument("--dry-run", action="store_true")
    clean.add_argument(
        "--keep-logs",
        "--processes-only",
        dest="keep_logs",
        action="store_true",
    )
    clean.add_argument(
        "--delete-services",
        "--remote",
        dest="delete_services",
        action="store_true",
    )
    clean.add_argument("--only")
    args = parser.parse_args()

    directory = Path(args.directory).resolve()
    if not contained(directory, EXAMPLES) and not contained(directory, INTEGRATION):
        parser.error("directory must be inside examples or integration")
    name = _scope_name(directory)
    if name is None:
        parser.error("unknown integration directory")
    if name not in VERIFIERS and name not in GROUPS:
        parser.error("unknown example directory")

    if args.action == "cleanup" and getattr(args, "only", None):
        selected = verification_targets(name, args.only, groups=REAL_GROUPS)
        scopes = [EXAMPLES / target for target in selected]
    else:
        scopes = [directory]
    try:
        if args.action == "logs":
            if args.tail < 0:
                parser.error("--tail must not be negative")
            return show_logs(directory, args)
        if args.action == "cleanup":
            return cleanup(scopes, args)
        if not 0 < args.timeout <= 3600:
            parser.error("--timeout must be between 0 and 3600 seconds")
        real = args.action == "verify-e2e"
        groups = REAL_GROUPS if real else GROUPS
        targets = verification_targets(name, args.only, groups=groups)
        failed = []
        results = []
        for target in targets:
            script, arguments = (
                REAL_VERIFIERS[target] if real else VERIFIERS[target]
            )
            entry = (INTEGRATION if real else SCENARIOS) / script
            code = run_process(
                EXAMPLES / target,
                entry,
                arguments,
                "verify-e2e" if real else "verify",
                args.timeout,
            )
            results.append(
                {
                    "scenario": target,
                    "code": code,
                    "entry": str(entry),
                }
            )
            if code:
                failed.append(target)
            if code in (128 + signal.SIGINT, 128 + signal.SIGTERM):
                print(
                    "Verification interrupted; remaining demos were not started."
                )
                return code
        _write_summary(args.action, results)
        if real:
            print(
                f"Real-service verification: "
                f"{len(targets) - len(failed)} passed, {len(failed)} failed."
            )
        else:
            print(
                f"Verification: "
                f"{len(targets) - len(failed)} passed, {len(failed)} failed."
            )
        return bool(failed)
    except (OSError, ValueError, RuntimeError, psutil.Error) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
