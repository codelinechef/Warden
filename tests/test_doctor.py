"""Unit tests for scripts/doctor.py: parsers and classifier with sample outputs (no Docker)."""

from pathlib import Path

import pytest
from doctor import (
    SERVICES,
    ContainerState,
    Probe,
    Verdict,
    build_inside_script,
    classify,
    parse_compose_ps,
    parse_excluded_ranges,
    parse_inside_output,
    parse_port_owners,
    reserved_range_for,
)

# Real output from this laptop on 2026-12-11.
NETSH_SAMPLE = """
Protocol tcp Port Exclusion Ranges

Start Port    End Port
----------    --------
     13508       13508
     50000       50059     *
     51264       51363
     51364       51463

* - Administered port exclusions.
"""

OUR_PORTS = [3001, 3002, 4000, 5432, 9090, 9835]
HEALTHY = ContainerState("running", "healthy")


# --- netsh excluded port ranges ------------------------------------------------------------


def test_parse_excluded_ranges_reads_every_range_including_administered() -> None:
    assert parse_excluded_ranges(NETSH_SAMPLE) == [
        (13508, 13508),
        (50000, 50059),
        (51264, 51363),
        (51364, 51463),
    ]


def test_parse_excluded_ranges_handles_empty_and_header_only_output() -> None:
    assert parse_excluded_ranges("") == []
    assert parse_excluded_ranges("Start Port    End Port\n----------    --------\n") == []


@pytest.mark.parametrize("port", OUR_PORTS)
def test_our_ports_are_not_reserved_on_this_laptop(port: int) -> None:
    assert reserved_range_for(port, parse_excluded_ranges(NETSH_SAMPLE)) is None


@pytest.mark.parametrize(
    ("port", "expected"),
    [(50000, (50000, 50059)), (50059, (50000, 50059)), (13508, (13508, 13508)), (50060, None)],
)
def test_reserved_range_bounds_are_inclusive(port: int, expected: tuple[int, int] | None) -> None:
    assert reserved_range_for(port, parse_excluded_ranges(NETSH_SAMPLE)) == expected


# --- docker compose ps ---------------------------------------------------------------------


def test_parse_compose_ps_json_lines() -> None:
    out = (
        '{"Service":"litellm","State":"running","Health":"healthy","Name":"warden-litellm-1"}\n'
        '{"Service":"grafana","State":"exited","Health":"","Name":"warden-grafana-1"}\n'
    )
    assert parse_compose_ps(out) == {
        "litellm": ContainerState("running", "healthy"),
        "grafana": ContainerState("exited", ""),
    }


def test_parse_compose_ps_json_array_from_older_compose() -> None:
    out = '[{"Service":"postgres","State":"running","Health":"starting"}]'
    assert parse_compose_ps(out) == {"postgres": ContainerState("running", "starting")}


def test_parse_compose_ps_empty_when_stack_is_down() -> None:
    assert parse_compose_ps("") == {}


# --- in-network probe script and its output ------------------------------------------------


def test_inside_script_probes_each_service_by_compose_name() -> None:
    probed = [s for s in SERVICES if s.internal_port is not None]
    script = build_inside_script(probed)
    assert "http://litellm:4000/health/liveliness" in script
    assert "http://grafana:3000/api/health" in script  # internal port, not the host's 3002
    assert "nc -w 2 postgres 5432" in script
    assert script.endswith("wait")


def test_parse_inside_output() -> None:
    out = "litellm 200\npostgres pg:N\ngrafana 000\nprometheus 503\nlangfuse-web\nredis pg:\n"
    assert parse_inside_output(out) == {
        "litellm": Probe.OK,
        "postgres": Probe.OK,
        "grafana": Probe.CLOSED,
        "prometheus": Probe.BAD_REPLY,
        "langfuse-web": Probe.CLOSED,
        "redis": Probe.CLOSED,
    }


# --- classifier ----------------------------------------------------------------------------


def test_ok_when_inside_and_windows_answer() -> None:
    assert classify(HEALTHY, Probe.OK, Probe.OK) == (Verdict.OK, "")


def test_internal_service_ok_without_probes() -> None:
    assert classify(HEALTHY, Probe.SKIPPED, Probe.SKIPPED)[0] is Verdict.OK


@pytest.mark.parametrize("windows", [Probe.CLOSED, Probe.REFUSED, Probe.TIMEOUT])
def test_stale_port_forward_when_only_windows_side_fails(windows: Probe) -> None:
    verdict, note = classify(HEALTHY, Probe.OK, windows)
    assert verdict is Verdict.STALE_PORT_FORWARD
    assert "works inside the network" in note


@pytest.mark.parametrize("state", ["exited", "missing", "created", "restarting"])
def test_not_running(state: str) -> None:
    assert classify(ContainerState(state, ""), Probe.SKIPPED, Probe.SKIPPED)[0] is (
        Verdict.NOT_RUNNING
    )


def test_service_problem_when_it_fails_inside_the_network() -> None:
    # Never blamed on the port forward: the Windows side failing too is a consequence.
    assert classify(HEALTHY, Probe.CLOSED, Probe.CLOSED)[0] is Verdict.SERVICE_PROBLEM


def test_service_problem_when_healthcheck_fails_even_if_probes_pass() -> None:
    assert classify(ContainerState("running", "unhealthy"), Probe.OK, Probe.OK)[0] is (
        Verdict.SERVICE_PROBLEM
    )


def test_starting_service_says_so() -> None:
    verdict, note = classify(ContainerState("running", "starting"), Probe.CLOSED, Probe.CLOSED)
    assert verdict is Verdict.SERVICE_PROBLEM
    assert "still starting" in note


def test_odd_windows_reply_is_not_called_a_stale_forward() -> None:
    assert classify(HEALTHY, Probe.OK, Probe.BAD_REPLY)[0] is Verdict.SERVICE_PROBLEM


def test_port_reserved_wins_over_everything() -> None:
    exited = ContainerState("exited", "")
    verdict, note = classify(exited, Probe.SKIPPED, Probe.SKIPPED, reserved=(50000, 50059))
    assert verdict is Verdict.PORT_RESERVED
    assert "50000-50059" in note


# --- port owners (Windows side refused/closed: stale forward or another program?) ----------

DOCKER_OWNER = [(27780, "com.docker.backend")]  # real owner of our ports on this laptop


def test_parse_port_owners_dedupes_ipv4_and_ipv6_listeners() -> None:
    out = "27780 com.docker.backend\n27780 com.docker.backend\n\n4242 python\n"
    assert parse_port_owners(out) == [(27780, "com.docker.backend"), (4242, "python")]


def test_parse_port_owners_empty_when_nothing_listens() -> None:
    assert parse_port_owners("") == []


@pytest.mark.parametrize("windows", [Probe.REFUSED, Probe.CLOSED])
def test_docker_owned_port_failing_is_a_stale_forward(windows: Probe) -> None:
    verdict, note = classify(HEALTHY, Probe.OK, windows, owners=DOCKER_OWNER)
    assert verdict is Verdict.STALE_PORT_FORWARD
    assert "com.docker.backend (pid 27780)" in note


def test_refused_with_no_listener_is_a_stale_forward() -> None:
    verdict, note = classify(HEALTHY, Probe.OK, Probe.REFUSED, owners=[])
    assert verdict is Verdict.STALE_PORT_FORWARD
    assert "no Windows process listens" in note


@pytest.mark.parametrize("windows", [Probe.REFUSED, Probe.CLOSED, Probe.BAD_REPLY])
def test_another_program_owning_the_port_is_port_taken(windows: Probe) -> None:
    verdict, note = classify(HEALTHY, Probe.OK, windows, owners=[(4242, "python")])
    assert verdict is Verdict.PORT_TAKEN
    assert "python (pid 4242)" in note


def test_owner_lookup_unknown_still_reports_stale_forward() -> None:
    verdict, note = classify(HEALTHY, Probe.OK, Probe.CLOSED, owners=None)
    assert verdict is Verdict.STALE_PORT_FORWARD
    assert "listener unknown" in note


# --- finding the docker CLI ---------------------------------------------------------------

PER_USER = r"C:\Users\me\AppData\Local\Programs\DockerDesktop\resources\bin\docker.exe"
ALL_USERS = r"C:\Program Files\Docker\Docker\resources\bin\docker.exe"


def test_find_docker_prefers_setting_then_path_then_install_folders() -> None:
    from doctor import find_docker

    present = {PER_USER, r"D:\tools\docker.exe"}.__contains__
    assert find_docker(r"D:\tools\docker.exe", "on-path", [ALL_USERS], present) == (
        r"D:\tools\docker.exe"
    )
    assert find_docker(None, r"C:\on\path\docker.exe", [PER_USER], present) == (
        r"C:\on\path\docker.exe"
    )
    # Not on PATH (terminal started before Docker was installed): per-user install still found.
    assert find_docker(None, None, [ALL_USERS, PER_USER], present) == PER_USER


def test_find_docker_ignores_a_setting_that_points_nowhere() -> None:
    from doctor import find_docker

    assert find_docker(r"X:\missing.exe", None, [PER_USER], {PER_USER}.__contains__) == PER_USER
    assert find_docker(r"X:\missing.exe", None, [ALL_USERS], lambda p: False) is None


def test_docker_exe_setting_reads_only_that_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from doctor import docker_exe_setting

    monkeypatch.delenv("DOCKER_EXE", raising=False)
    env = tmp_path / ".env"
    env.write_text('LITELLM_MASTER_KEY=x\nDOCKER_EXE="D:\\tools\\docker.exe"\n', encoding="utf-8")
    assert docker_exe_setting(env) == r"D:\tools\docker.exe"
    assert docker_exe_setting(tmp_path / "absent.env") is None
    monkeypatch.setenv("DOCKER_EXE", r"E:\docker.exe")
    assert docker_exe_setting(env) == r"E:\docker.exe"


def test_docker_missing_fails_with_one_clear_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import doctor

    def no_docker_call(*args: object, **kwargs: object) -> None:
        raise AssertionError("no docker command may run when docker cannot be found")

    monkeypatch.setattr(doctor, "docker_exe", lambda: None)
    monkeypatch.setattr(doctor, "run", no_docker_call)

    assert doctor.main() == 1
    out = capsys.readouterr().out
    assert out.count("\n") == 1
    assert out.startswith("docker not found on PATH — add C:\\Program Files\\Docker\\Docker")
    assert "DOCKER_EXE" in out


def test_docker_present_is_not_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    import doctor

    monkeypatch.setattr(doctor, "docker_exe", lambda: r"C:\fake\docker.exe")
    assert doctor.docker_missing() is None
