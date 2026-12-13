"""Diagnose the local Warden stack.

Run: `uv run python scripts/doctor.py` or `./scripts/tasks.ps1 doctor`.

For every service it combines three views:
  1. Docker's view: is the container running, and is its healthcheck passing?
  2. Inside the Docker network: does the service answer when called by its Compose name?
     (one throwaway, pinned curl container on the `warden_default` network)
  3. From Windows: does it answer on its published 127.0.0.1 port?

If 2 works and 3 does not, the service is fine and the Windows side of Docker Desktop's port
forward is stale (see COMMANDS.md section 10). Reads no secrets and calls no models.
Exit code 0 only if every service is OK.

The parsing and classification functions are pure (no I/O) so tests/test_doctor.py can test
them with sample outputs and no Docker.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

import httpx

COMPOSE_NETWORK = "warden_default"
# Pinned by tag and digest; only used for in-network probes.
CURL_IMAGE = (
    "curlimages/curl:8.17.0@sha256:935d9100e9ba842cdb060de42472c7ca90cfe9a7c96e4dacb55e79e560b3ff40"
)
WINDOWS_TIMEOUT_S = 3.0
# Postgres "SSLRequest" packet (length 8, code 80877103).
# A live server replies with one byte: b"N" or b"S".
PG_SSL_REQUEST = b"\x00\x00\x00\x08\x04\xd2\x16\x2f"


class Probe(StrEnum):
    """Outcome of one connection attempt."""

    OK = "ok"
    REFUSED = "refused"  # nothing listening
    CLOSED = "closed"  # accepted, then closed or reset with no valid reply
    TIMEOUT = "timeout"
    BAD_REPLY = "bad reply"  # answered, but not with the expected status/byte
    SKIPPED = "-"  # not probed (container down, or not published)


class Verdict(StrEnum):
    OK = "OK"
    NOT_RUNNING = "NOT RUNNING"
    SERVICE_PROBLEM = "SERVICE PROBLEM"
    STALE_PORT_FORWARD = "STALE PORT FORWARD"
    PORT_RESERVED = "PORT RESERVED"
    PORT_TAKEN = "PORT TAKEN"  # another (non-Docker) Windows program owns the host port


# Windows processes that own a published port when Docker Desktop's forward is in place.
DOCKER_PORT_OWNERS = frozenset({"com.docker.backend", "wslrelay", "vpnkit", "com.docker.proxy"})


@dataclass(frozen=True)
class Service:
    name: str  # Compose service name
    internal_port: int | None = None  # None: no in-network probe
    path: str | None = None  # HTTP path; None means the Postgres protocol probe
    host_port: int | None = None  # published on 127.0.0.1; None: internal only


SERVICES: tuple[Service, ...] = (
    Service("postgres", 5432, None, 5432),
    Service("litellm", 4000, "/health/liveliness", 4000),
    Service("langfuse-web", 3000, "/api/public/health", 3001),
    Service("prometheus", 9090, "/-/healthy", 9090),
    Service("grafana", 3000, "/api/health", 3002),
    Service("gpu-exporter", 9835, "/metrics"),
    Service("langfuse-worker"),
    Service("langfuse-postgres"),
    Service("clickhouse"),
    Service("redis"),
    Service("minio"),
)


@dataclass(frozen=True)
class ContainerState:
    state: str  # "running", "exited", ... or "missing"
    health: str  # "healthy", "unhealthy", "starting" or "" (no healthcheck)


@dataclass(frozen=True)
class Row:
    service: Service
    container: ContainerState
    inside: Probe
    windows: Probe
    verdict: Verdict
    note: str


# ---------------------------------------------------------------------------------------------
# Pure functions: parsing and classification
# ---------------------------------------------------------------------------------------------


def parse_excluded_ranges(netsh_output: str) -> list[tuple[int, int]]:
    """Parse `netsh interface ipv4 show excludedportrange protocol=tcp` into (start, end) pairs."""
    ranges: list[tuple[int, int]] = []
    for line in netsh_output.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            ranges.append((int(parts[0]), int(parts[1])))
    return ranges


def reserved_range_for(port: int, ranges: list[tuple[int, int]]) -> tuple[int, int] | None:
    """Return the excluded range that contains `port`, or None."""
    return next(((lo, hi) for lo, hi in ranges if lo <= port <= hi), None)


def parse_compose_ps(output: str) -> dict[str, ContainerState]:
    """Parse `docker compose ps -a --format json`: one JSON object per line, or one JSON array."""
    text = output.strip()
    if not text:
        return {}
    if text.startswith("["):
        items = json.loads(text)
    else:
        items = [json.loads(line) for line in text.splitlines() if line.strip()]
    return {
        item["Service"]: ContainerState(item.get("State", ""), item.get("Health", ""))
        for item in items
    }


def build_inside_script(services: list[Service]) -> str:
    """Shell script for the curl container: probes all services in parallel, one line each."""
    lines = []
    for s in services:
        if s.path is None:  # Postgres: send SSLRequest, print the first reply byte
            lines.append(
                f"(r=$(printf '\\000\\000\\000\\010\\004\\322\\026\\057' "
                f'| nc -w 2 {s.name} {s.internal_port} | head -c1); echo "{s.name} pg:$r") &'
            )
        else:  # HTTP: print the status code (000 if no response)
            lines.append(
                f"(c=$(curl -s -o /dev/null -w '%{{http_code}}' --max-time 3 "
                f'http://{s.name}:{s.internal_port}{s.path}); echo "{s.name} $c") &'
            )
    lines.append("wait")
    return "\n".join(lines)


def parse_inside_output(output: str) -> dict[str, Probe]:
    """Parse the curl container's output lines: '<service> <http code>' or '<service> pg:<byte>'."""
    results: dict[str, Probe] = {}
    for line in output.splitlines():
        parts = line.split(maxsplit=1)
        if not parts:
            continue
        name, value = parts[0], (parts[1] if len(parts) > 1 else "")
        if value.startswith("pg:"):
            results[name] = Probe.OK if value[3:] in ("N", "S") else Probe.CLOSED
        elif value == "200":
            results[name] = Probe.OK
        elif value in ("", "000"):
            results[name] = Probe.CLOSED
        else:
            results[name] = Probe.BAD_REPLY
    return results


def parse_port_owners(output: str) -> list[tuple[int, str]]:
    """Parse '<pid> <process name>' lines (from Get-NetTCPConnection) into (pid, name) pairs."""
    owners: list[tuple[int, str]] = []
    for line in output.splitlines():
        parts = line.split(maxsplit=1)
        if len(parts) != 2 or not parts[0].isdigit():
            continue
        pair = (int(parts[0]), parts[1].strip())
        if pair not in owners:  # one listener can show twice (IPv4 and IPv6)
            owners.append(pair)
    return owners


def describe_owners(owners: list[tuple[int, str]]) -> str:
    return ", ".join(f"{name} (pid {pid})" for pid, name in owners)


def classify(
    container: ContainerState,
    inside: Probe,
    windows: Probe,
    reserved: tuple[int, int] | None = None,
    owners: list[tuple[int, str]] | None = None,
) -> tuple[Verdict, str]:
    """Decide one service's verdict. Order matters: earlier causes explain later symptoms."""
    if reserved is not None:
        lo, hi = reserved
        return Verdict.PORT_RESERVED, f"host port is inside Windows excluded range {lo}-{hi}"
    if container.state != "running":
        return Verdict.NOT_RUNNING, f"container state: {container.state}"
    if container.health == "unhealthy":
        return Verdict.SERVICE_PROBLEM, "Docker healthcheck failing"
    if inside not in (Probe.OK, Probe.SKIPPED):
        note = "still starting" if container.health == "starting" else "fails inside the network"
        return Verdict.SERVICE_PROBLEM, f"{note} ({inside})"
    if windows in (Probe.OK, Probe.SKIPPED):
        if inside is Probe.SKIPPED and container.health == "starting":
            return Verdict.SERVICE_PROBLEM, "healthcheck still starting"
        return Verdict.OK, ""
    # The service works inside the network; the Windows side does not. Who owns the port?
    # owners is None when unknown (not Windows, or lookup failed), [] when nothing listens.
    foreign = [o for o in owners or [] if o[1].lower() not in DOCKER_PORT_OWNERS]
    if foreign:
        return (
            Verdict.PORT_TAKEN,
            f"Windows side {windows}; port owned by {describe_owners(foreign)}",
        )
    if windows in (Probe.CLOSED, Probe.REFUSED, Probe.TIMEOUT):
        if owners == []:
            listener = "no Windows process listens on the port"
        elif owners:
            listener = f"listener {describe_owners(owners)}"
        else:
            listener = "listener unknown"
        return Verdict.STALE_PORT_FORWARD, (
            f"works inside the network; Windows side {windows}; {listener}"
        )
    return Verdict.SERVICE_PROBLEM, f"Windows side answered oddly ({windows}); another program?"


RECOVERY: dict[Verdict, str] = {
    Verdict.STALE_PORT_FORWARD: """\
Stale port forward: the services are fine; Windows' end of Docker Desktop's forward is broken.
Recovery ladder (COMMANDS.md section 10). Rerun doctor after each step; stop when it passes:
  1. ./scripts/tasks.ps1 down   then   ./scripts/tasks.ps1 up
  2. Docker Desktop tray icon > Restart; wait for "Engine running"; ./scripts/tasks.ps1 up
  3. Quit Docker Desktop fully, then: wsl --shutdown ; reopen Docker Desktop ;
     ./scripts/tasks.ps1 up ; wait about 60 s for Langfuse before checking port 3001""",
    Verdict.NOT_RUNNING: """\
Container not running: ./scripts/tasks.ps1 up   (then ./scripts/tasks.ps1 logs <service> if it
stops again)""",
    Verdict.SERVICE_PROBLEM: """\
Service problem (fails inside the Docker network, so not a port-forward issue):
  ./scripts/tasks.ps1 logs <service>   and check its healthcheck in ./scripts/tasks.ps1 ps.
  "still starting" usually clears in a minute (Langfuse migrations take longest).""",
    Verdict.PORT_TAKEN: """\
Port taken: another Windows program owns the host port, so Docker's forward cannot use it.
  See it: Get-NetTCPConnection -State Listen -LocalPort <port> | Select-Object OwningProcess
  Stop that program (Stop-Process -Id <pid>, if it is yours), then ./scripts/tasks.ps1 down/up;
  or change the host port in docker-compose.yml.""",
    Verdict.PORT_RESERVED: """\
Port reserved by Windows (Hyper-V/WinNAT excluded range): Docker cannot publish it.
  Check: netsh interface ipv4 show excludedportrange protocol=tcp
  Pick a free host port in docker-compose.yml, or reboot (ranges are reassigned at boot).""",
}


def render(rows: list[Row], notes: list[str]) -> str:
    """The table plus recovery steps for every verdict that occurred."""
    header = ("SERVICE", "CONTAINER", "INSIDE", "WINDOWS", "VERDICT", "NOTE")
    table = [header]
    for r in rows:
        port = f"127.0.0.1:{r.service.host_port}" if r.service.host_port else "internal"
        health = r.container.state  # a stopped container has no health status
        if r.container.state == "running":
            health += f"/{r.container.health or 'no check'}"
        table.append((f"{r.service.name} ({port})", health, r.inside, r.windows, r.verdict, r.note))
    widths = [max(len(str(row[i])) for row in table) for i in range(len(header))]
    out = [
        "  ".join(str(c).ljust(w) for c, w in zip(row, widths, strict=True)).rstrip()
        for row in table
    ]
    out += [f"note: {n}" for n in notes]
    seen = [v for v in Verdict if v is not Verdict.OK and any(r.verdict is v for r in rows)]
    for verdict in seen:
        out += ["", RECOVERY[verdict]]
    out += ["", "All OK." if not seen else "Not OK: see the steps above."]
    return "\n".join(out)


# ---------------------------------------------------------------------------------------------
# I/O: Docker, netsh and the Windows-side probes
# ---------------------------------------------------------------------------------------------


DOCKER_NOT_FOUND = (
    r"docker not found on PATH — add C:\Program Files\Docker\Docker\resources\bin "
    r"(per-user install: %LOCALAPPDATA%\Programs\DockerDesktop\resources\bin) "
    "or restart the terminal, or set DOCKER_EXE in .env"
)
ENV_FILE = Path(__file__).resolve().parent.parent / ".env"


def docker_candidates() -> list[str]:
    """Where Docker Desktop puts docker.exe: all-users install, then per-user install."""
    local = os.environ.get("LOCALAPPDATA", "")
    found = [r"C:\Program Files\Docker\Docker\resources\bin\docker.exe"]
    if local:
        found.append(str(Path(local) / "Programs/DockerDesktop/resources/bin/docker.exe"))
    return found


def docker_exe_setting(env_file: Path = ENV_FILE) -> str | None:
    """DOCKER_EXE from the process environment, else from .env. Reads only that one key."""
    if value := os.environ.get("DOCKER_EXE", "").strip():
        return value
    if not env_file.is_file():
        return None
    for line in env_file.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() == "DOCKER_EXE":
            return value.strip().strip("\"'") or None
    return None


def find_docker(
    setting: str | None,
    on_path: str | None,
    candidates: list[str],
    exists: Callable[[str], bool],
) -> str | None:
    """Pure: DOCKER_EXE setting, then PATH, then the known install folders."""
    if setting and exists(setting):
        return setting
    if on_path:
        return on_path
    return next((c for c in candidates if exists(c)), None)


def docker_exe() -> str | None:
    return find_docker(
        docker_exe_setting(), shutil.which("docker"), docker_candidates(), os.path.isfile
    )


def docker_missing() -> str | None:
    """One clear line if no docker CLI can be found (else None). Checked before any docker
    call, so callers never see a raw FileNotFoundError from subprocess."""
    return DOCKER_NOT_FOUND if docker_exe() is None else None


def run(cmd: list[str], timeout: float = 60) -> subprocess.CompletedProcess[str]:
    if cmd and cmd[0] == "docker":  # use the resolved docker.exe, even if it's not on PATH
        cmd = [docker_exe() or "docker", *cmd[1:]]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)


def docker_engine_ok() -> bool:
    try:
        return run(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def container_states() -> dict[str, ContainerState]:
    return parse_compose_ps(run(["docker", "compose", "ps", "-a", "--format", "json"]).stdout)


def excluded_ranges() -> list[tuple[int, int]] | None:
    """Windows only; None elsewhere."""
    if sys.platform != "win32":
        return None
    out = run(["netsh", "interface", "ipv4", "show", "excludedportrange", "protocol=tcp"]).stdout
    return parse_excluded_ranges(out)


def probe_inside(services: list[Service]) -> dict[str, Probe]:
    """Probe services by Compose name from a throwaway curl container on the Compose network."""
    if not services:
        return {}
    cmd = [
        "docker",
        "run",
        "--rm",
        "--network",
        COMPOSE_NETWORK,
        "--entrypoint",
        "sh",
        CURL_IMAGE,
        "-c",
        build_inside_script(services),
    ]
    try:
        result = run(cmd, timeout=120)  # first run may pull the image
    except subprocess.TimeoutExpired:
        return {s.name: Probe.TIMEOUT for s in services}
    parsed = parse_inside_output(result.stdout)
    return {s.name: parsed.get(s.name, Probe.CLOSED) for s in services}


def port_owners(port: int) -> list[tuple[int, str]] | None:
    """Windows processes listening on `port` ([] if none). None when not Windows or on error."""
    if sys.platform != "win32":
        return None
    script = (
        f"Get-NetTCPConnection -State Listen -LocalPort {port} -ErrorAction SilentlyContinue | "
        'ForEach-Object { "$($_.OwningProcess) $((Get-Process -Id $_.OwningProcess '
        '-ErrorAction SilentlyContinue).ProcessName)" }'
    )
    try:
        result = run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], 30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return parse_port_owners(result.stdout)


def probe_windows_http(port: int, path: str) -> Probe:
    try:
        r = httpx.get(f"http://127.0.0.1:{port}{path}", timeout=WINDOWS_TIMEOUT_S)
    except httpx.ConnectError as e:
        return Probe.CLOSED if "reset" in str(e).lower() else Probe.REFUSED
    except httpx.TimeoutException:
        return Probe.TIMEOUT
    except (httpx.RemoteProtocolError, httpx.ReadError):
        return Probe.CLOSED  # "Server disconnected without sending a response", resets
    return Probe.OK if r.status_code == 200 else Probe.BAD_REPLY


def probe_windows_postgres(port: int) -> Probe:
    # A bare TCP connect is not enough: a stale forward ACCEPTS, then closes.
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=WINDOWS_TIMEOUT_S) as sock:
            sock.sendall(PG_SSL_REQUEST)
            reply = sock.recv(1)
    except ConnectionRefusedError:
        return Probe.REFUSED
    except TimeoutError:
        return Probe.TIMEOUT
    except OSError:
        return Probe.CLOSED  # reset / aborted
    if reply in (b"N", b"S"):
        return Probe.OK
    return Probe.CLOSED if reply == b"" else Probe.BAD_REPLY


def probe_windows(service: Service) -> Probe:
    if service.host_port is None:
        return Probe.SKIPPED
    if service.path is None:
        return probe_windows_postgres(service.host_port)
    return probe_windows_http(service.host_port, service.path)


def diagnose() -> tuple[list[Row], list[str]]:
    notes: list[str] = []
    states = container_states()
    ranges = excluded_ranges()
    if ranges is None:
        notes.append("not Windows: excluded port ranges not checked")

    missing = ContainerState("missing", "")
    running = [s for s in SERVICES if states.get(s.name, missing).state == "running"]
    inside = probe_inside([s for s in running if s.internal_port is not None])

    rows = []
    for s in SERVICES:
        c = states.get(s.name, missing)
        is_running = c.state == "running"
        ins = inside.get(s.name, Probe.SKIPPED) if is_running else Probe.SKIPPED
        win = probe_windows(s) if is_running else Probe.SKIPPED
        reserved = reserved_range_for(s.host_port, ranges) if s.host_port and ranges else None
        failed = win not in (Probe.OK, Probe.SKIPPED)
        owners = port_owners(s.host_port) if failed and s.host_port else None
        verdict, note = classify(c, ins, win, reserved, owners)
        rows.append(Row(s, c, ins, win, verdict, note))
    return rows, notes


def main() -> int:
    if missing := docker_missing():
        print(missing)
        return 1
    if not docker_engine_ok():
        print("Docker engine is not answering (docker info failed). Start Docker Desktop and")
        print("wait for 'Engine running', then: ./scripts/tasks.ps1 up")
        return 1
    rows, notes = diagnose()
    print(render(rows, notes))
    return 0 if all(r.verdict is Verdict.OK for r in rows) else 1


if __name__ == "__main__":
    sys.exit(main())
