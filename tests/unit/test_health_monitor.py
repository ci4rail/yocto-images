"""The Health monitor (#160): its probe-and-escalation decision, its probes and its health state.

The escalation is tested on the host with probe results fed in directly (spec #157, Seam 2).
"""
import contextlib
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
FILES = ROOT / "cpu01-standard-image/src/meta-ci4rail-bsp/recipes-core/health-monitor/files"


def load(name):
    spec = importlib.util.spec_from_file_location(name, FILES / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


escalation = load("health_escalation")
ProbeResult = escalation.ProbeResult

# The Critical services as the security baseline expects them on the device.
SERVICES = yaml.safe_load((ROOT / "tests/config/security_baseline.yaml").read_text())[
    "security_baseline"]["watchdog"]["critical_services"]
GRACE = 300
INTERVAL = 60


def ok():
    return ProbeResult.ok()


def failed(detail="exit status 1"):
    return ProbeResult.failed(detail)


def timeout():
    return ProbeResult.timeout(20)


def round_results(**overrides):
    """Every Critical service healthy except the ones named (unit name with '_' for '-' and no suffix)."""
    results = {service: ok() for service in SERVICES}
    for key, result in overrides.items():
        results[key.replace("_", "-") + ".service"] = result
    return results


@pytest.fixture
def policy():
    return escalation.Escalation(SERVICES)


def after_grace(n):
    """Uptime of the n-th probe round after the grace period (n = 0 is the first one)."""
    return GRACE + n * INTERVAL


def test_three_failed_probes_in_a_row_reboot_naming_the_service(policy):
    verdicts = [policy.observe(after_grace(n), round_results(docker=failed())) for n in range(3)]
    assert [v.reboot for v in verdicts] == [None, None, "docker.service"]


def test_a_healthy_probe_in_between_restarts_the_count(policy):
    pattern = [failed(), failed(), ok(), failed(), failed()]
    verdicts = [policy.observe(after_grace(n), round_results(docker=r)) for n, r in enumerate(pattern)]
    assert all(v.reboot is None for v in verdicts)
    assert policy.observe(after_grace(5), round_results(docker=failed())).reboot == "docker.service"


def test_failures_of_different_services_do_not_add_up(policy):
    rounds = [round_results(docker=failed()), round_results(containerd=failed()),
              round_results(NetworkManager=failed()), round_results(docker=failed())]
    assert all(policy.observe(after_grace(n), r).reboot is None for n, r in enumerate(rounds))


def test_no_reboot_during_the_grace_period(policy):
    uptimes = range(0, GRACE, INTERVAL)
    assert all(policy.observe(t, round_results(docker=failed())).reboot is None for t in uptimes)


def test_failures_during_the_grace_period_do_not_count(policy):
    """A service that starts slowly gets the full grace period plus three probes after it."""
    for t in range(0, GRACE, INTERVAL):
        policy.observe(t, round_results(docker=failed()))
    verdicts = [policy.observe(after_grace(n), round_results(docker=failed())) for n in range(3)]
    assert [v.reboot for v in verdicts] == [None, None, "docker.service"]


def test_timed_out_probes_count_as_failures(policy):
    verdicts = [policy.observe(after_grace(n), round_results(containerd=timeout())) for n in range(3)]
    assert verdicts[-1].reboot == "containerd.service"


def test_a_probe_without_result_counts_as_failure(policy):
    """A probe thread that never came back is a failure, not a pass."""
    for n in range(3):
        results = round_results()
        del results["mender-updated.service"]
        verdict = policy.observe(after_grace(n), results)
    assert verdict.reboot == "mender-updated.service"


def test_a_service_intentionally_not_running_is_healthy(policy):
    """Mender daemons don't run without connection settings (standalone profile)."""
    off = ProbeResult.not_applicable("condition not met")
    verdicts = [policy.observe(after_grace(n), round_results(mender_authd=off, mender_updated=off))
                for n in range(5)]
    assert all(v.reboot is None and v.healthy for v in verdicts)


def test_health_reflects_the_latest_round_also_during_the_grace_period(policy):
    assert not policy.observe(0, round_results(docker=failed())).healthy
    assert policy.observe(INTERVAL, round_results()).healthy
    assert not policy.observe(after_grace(0), round_results(containerd=timeout())).healthy
    assert policy.observe(after_grace(1), round_results()).healthy


def test_the_reason_names_the_unhealthy_service_and_why(policy):
    verdict = policy.observe(0, round_results(docker=failed("Cannot connect to the Docker daemon")))
    assert verdict.reason == "docker.service: Cannot connect to the Docker daemon"
    assert "\n" not in verdict.reason
    assert policy.observe(INTERVAL, round_results()).reason == "all critical services healthy"


def test_when_several_services_fail_together_the_first_critical_service_is_named(policy):
    """containerd is listed before docker: a hung containerd also stalls dockerd, so containerd is the cause."""
    for n in range(3):
        verdict = policy.observe(after_grace(n), round_results(docker=timeout(), containerd=timeout()))
    assert verdict.reboot == "containerd.service"
    assert verdict.reason.startswith("containerd.service: ")


# --- Probes -------------------------------------------------------------------------------------------------

FAKE_TOOL = """#!{python}
import json, os, sys, time
fake = json.load(open({config!r}))
tool = os.path.basename(sys.argv[0])
if "log" in fake:
    with open(fake["log"], "a") as log:
        log.write(json.dumps(sys.argv) + "\\n")
if tool == "systemctl":
    time.sleep(fake.get("systemctl_sleep", 0))
    unit = sys.argv[-1]
    state = fake["units"][unit]
    for prop in sys.argv[sys.argv.index("--property") + 1].split(","):
        print(f"{{prop}}={{state.get(prop, '')}}")
    sys.exit(0)
behaviour = fake["tools"].get(tool, {{}})
time.sleep(behaviour.get("sleep", 0))
sys.stdout.write(behaviour.get("stdout", ""))
sys.stderr.write(behaviour.get("stderr", ""))
sys.exit(behaviour.get("exit", 0))
"""

ACTIVE = {"ActiveState": "active", "SubState": "running", "MainPID": "0", "ConditionResult": "yes"}


@pytest.fixture
def tools(tmp_path, monkeypatch):
    """Fake systemctl/docker/ctr/busctl/curl first in PATH. Returns the dict that drives them (save() after changes).

    Every call is logged to fake["log"] as its argv.
    """
    config = tmp_path / "fake.json"
    fake = {"units": {service: dict(ACTIVE) for service in SERVICES}, "tools": {}, "log": str(tmp_path / "calls")}
    (tmp_path / "bin").mkdir()
    for tool in ("systemctl", "docker", "ctr", "busctl", "curl"):
        path = tmp_path / "bin" / tool
        path.write_text(FAKE_TOOL.format(python=sys.executable, config=str(config)))
        path.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ['PATH']}")

    class Fake(dict):
        def save(self):
            config.write_text(json.dumps(self))
    fake = Fake(fake)
    fake.save()
    return fake


probes = load("health_probes")


def test_the_monitor_probes_exactly_the_critical_services_containerd_before_docker():
    assert sorted(probes.CRITICAL_SERVICES) == sorted(SERVICES)
    assert sorted(probes.DAEMONS) == sorted(SERVICES)
    assert probes.CRITICAL_SERVICES.index("containerd.service") < probes.CRITICAL_SERVICES.index("docker.service")


@contextlib.contextmanager
def running_process(stopped=False):
    """A real process standing in for a daemon's main process, optionally stopped like `kill -STOP`."""
    process = subprocess.Popen(["sleep", "60"])
    try:
        if stopped:
            process.send_signal(signal.SIGSTOP)
        yield process.pid
    finally:
        process.kill()
        process.wait()


def test_running_services_that_answer_are_healthy(tools):
    with running_process() as pid:
        tools["units"]["mender-updated.service"]["MainPID"] = str(pid)
        tools.save()
        results = {service: probes.probe(service) for service in probes.CRITICAL_SERVICES}
    assert all(r.healthy for r in results.values()), results


def test_a_hung_daemon_times_out_within_the_hard_timeout(tools):
    import time
    tools["tools"]["docker"] = {"sleep": 30}
    tools.save()
    start = time.monotonic()
    result = probes.probe("docker.service", timeout=1)
    assert time.monotonic() - start < 5
    assert not result.healthy
    assert "no answer within 1 s" in result.detail


def test_a_daemon_that_refuses_fails_with_its_message(tools):
    tools["tools"]["busctl"] = {"exit": 1, "stderr": "Call failed: Connection timed out\n"}
    tools.save()
    result = probes.probe("mender-authd.service")
    assert not result.healthy
    assert "Connection timed out" in result.detail


@pytest.mark.parametrize("service", ["mender-authd.service", "mender-updated.service"])
def test_mender_daemons_off_for_lack_of_connection_settings_are_healthy(tools, service):
    tools["units"][service] = {"ActiveState": "inactive", "SubState": "dead", "MainPID": "0",
                               "ConditionResult": "no"}
    tools.save()
    assert probes.probe(service).healthy


@pytest.mark.parametrize("state, sub", [("activating", "start"), ("activating", "auto-restart"),
                                        ("failed", "failed"), ("inactive", "dead")])
def test_a_unit_that_should_run_but_is_not_active_fails(tools, state, sub):
    tools["units"]["docker.service"] = {"ActiveState": state, "SubState": sub, "MainPID": "0",
                                        "ConditionResult": "yes"}
    tools.save()
    result = probes.probe("docker.service")
    assert not result.healthy
    assert state in result.detail


def test_a_stopped_mender_updated_fails(tools):
    """mender-updated has no IPC; a stopped (kill -STOP) main process is what the probe can see."""
    with running_process(stopped=True) as pid:
        tools["units"]["mender-updated.service"]["MainPID"] = str(pid)
        tools.save()
        result = probes.probe("mender-updated.service")
    assert not result.healthy
    assert "stopped" in result.detail


def calls(tools, tool):
    log = Path(tools["log"])
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


CORE_API = "moducop-core-api-server.service"


def test_the_core_api_server_probe_asks_its_update_manager(tools):
    """GET software/core-os is answered by the server's update manager, which also answers during an update."""
    assert probes.probe(CORE_API).healthy
    curl = [argv for argv in calls(tools, "curl") if os.path.basename(argv[0]) == "curl"]
    assert len(curl) == 1
    argv = curl[0]
    assert argv[-1] == "http://127.0.0.1:8090/api/v1/software/core-os"
    assert "--fail" in argv and argv[argv.index("--max-time") + 1] == "20"


@pytest.mark.parametrize("exit_status, stderr, expected", [
    (7, "curl: (7) Failed to connect to 127.0.0.1 port 8090 after 0 ms: Couldn't connect to server\n",
     "Couldn't connect to server"),
    (22, "curl: (22) The requested URL returned error: 500\n", "returned error: 500"),
])
def test_a_core_api_server_that_does_not_answer_fails(tools, exit_status, stderr, expected):
    tools["tools"]["curl"] = {"exit": exit_status, "stderr": stderr}
    tools.save()
    result = probes.probe(CORE_API)
    assert not result.healthy
    assert expected in result.detail


def test_the_hard_timeout_covers_the_whole_probe(tools):
    tools["systemctl_sleep"] = 0.8
    tools["tools"]["docker"] = {"sleep": 0.8}
    tools.save()
    result = probes.probe("docker.service", timeout=1.2)
    assert not result.healthy
    assert "no answer within" in result.detail


# --- Health state and escalation action ---------------------------------------------------------------------

monitor = load("health_monitor")
STATUS = FILES / "ci4rail-health-status"


def status(state_dir):
    return subprocess.run(["sh", str(STATUS), "--state-dir", str(state_dir)],
                          text=True, capture_output=True, timeout=10)


def verdict(healthy, reason):
    return escalation.Verdict(healthy=healthy, reason=reason, reboot=None)


def test_status_is_healthy_after_a_healthy_round(tmp_path):
    monitor.HealthState(tmp_path / "health").publish(verdict(True, "all critical services healthy"))
    result = status(tmp_path / "health")
    assert result.returncode == 0
    assert result.stdout == "healthy: all critical services healthy\n"
    assert (tmp_path / "health/healthy").exists()


def test_status_is_unhealthy_with_the_reason_after_an_unhealthy_round(tmp_path):
    state = monitor.HealthState(tmp_path / "health")
    state.publish(verdict(True, "all critical services healthy"))
    state.publish(verdict(False, "docker.service: no answer within 20 s"))
    result = status(tmp_path / "health")
    assert result.returncode != 0
    assert result.stdout == "unhealthy: docker.service: no answer within 20 s\n"
    assert not (tmp_path / "health/healthy").exists()


def test_status_is_unhealthy_before_the_first_round(tmp_path):
    monitor.HealthState(tmp_path / "health").reset()
    for state_dir in (tmp_path / "health", tmp_path / "missing"):
        result = status(state_dir)
        assert result.returncode != 0
        assert result.stdout.startswith("unhealthy: ")
        assert result.stdout.count("\n") == 1


RESET_REASON = FILES.parent.parent / "reset-reason/files/ci4rail-reset-reason"


@pytest.fixture
def breadcrumbs(tmp_path):
    """The reset-reason state directory, and a stand-in for the reset-reason command that writes into it."""
    state = tmp_path / "data/ci4rail/reset-reason"
    command = tmp_path / "ci4rail-reset-reason"
    command.write_text(f"""#!/bin/sh
[ "$1" = mark-critical-service ] || exit 2
shift
exec {sys.executable} -I {RESET_REASON} mark-critical-service --state-dir {state} "$@"
""")
    command.chmod(0o755)
    return state, command


def test_escalation_names_the_service_for_the_reset_reason_before_it_reboots(tmp_path, monkeypatch, breadcrumbs):
    state, command = breadcrumbs
    reboot = tmp_path / "reboot"
    reboot.write_text("#!/bin/sh\ncp \"$BREADCRUMB\" \"$BREADCRUMB.seen-by-reboot\"\n")
    reboot.chmod(0o755)
    monkeypatch.setenv("BREADCRUMB", str(state / "critical-service"))
    assert monitor.escalate("docker.service", "docker.service: no answer within 20 s",
                            reset_reason=str(command), reboot=[str(reboot)])
    assert (state / "critical-service").read_text() == "docker.service\n"
    assert (state / "critical-service.seen-by-reboot").read_text() == "docker.service\n"


def test_escalation_fails_when_systemctl_reboot_does_not_return(tmp_path, monkeypatch, breadcrumbs):
    """The monitor then exits with an error and FailureAction=reboot takes over."""
    monkeypatch.setattr(monitor, "PROBE_TIMEOUT_S", 0.5)
    hang = tmp_path / "hang"
    hang.write_text("#!/bin/sh\nexec sleep 30\n")
    hang.chmod(0o755)
    assert monitor.escalate("docker.service", "why", reset_reason=str(breadcrumbs[1]), reboot=[str(hang)]) is False


def stopped(command, service_result):
    """The monitor's ExecStopPost: systemd passes the outcome in $SERVICE_RESULT."""
    return subprocess.run(
        [sys.executable, "-B", str(FILES / "health_monitor.py"), "--stopped", "--reset-reason", str(command)],
        env={**os.environ, "SERVICE_RESULT": service_result}, text=True, capture_output=True, timeout=10)


@pytest.mark.parametrize("service_result", ["watchdog", "exit-code", "signal", "core-dump"])
def test_a_failed_monitor_names_itself_in_the_breadcrumb(breadcrumbs, service_result):
    state, command = breadcrumbs
    assert stopped(command, service_result).returncode == 0
    assert (state / "critical-service").read_text() == "ci4rail-health-monitor.service\n"


def test_an_orderly_stop_of_the_monitor_leaves_no_breadcrumb(breadcrumbs):
    state, command = breadcrumbs
    assert stopped(command, "success").returncode == 0
    assert not (state / "critical-service").exists()


def test_a_failed_monitor_keeps_the_breadcrumb_of_the_service_it_escalated(breadcrumbs):
    state, command = breadcrumbs
    state.mkdir(parents=True)
    (state / "critical-service").write_text("docker.service\n")
    assert stopped(command, "exit-code").returncode == 0
    assert (state / "critical-service").read_text() == "docker.service\n"


def test_a_probe_round_ends_as_soon_as_every_probe_is_back(monkeypatch):
    """Rounds must not stretch to the watchdog ping interval (10 s) when the probes answer at once."""
    import time
    monkeypatch.setattr(monitor, "probe", lambda service: ProbeResult.ok())
    start = time.monotonic()
    results = monitor.probe_round(monitor.Systemd())
    assert time.monotonic() - start < 2
    assert set(results) == set(SERVICES)


def test_the_hard_timeout_also_ends_helpers_the_probe_command_started(tools, tmp_path):
    import time
    docker = tmp_path / "bin/docker"
    docker.write_text("#!/bin/sh\n(sleep 30; echo late)\necho done\n")
    start = time.monotonic()
    result = probes.probe("docker.service", timeout=1)
    assert time.monotonic() - start < 5
    assert "no answer within 1 s" in result.detail


def test_probe_commands_do_not_inherit_the_notify_socket(monkeypatch):
    """Only the monitor talks to systemd; children with NOTIFY_SOCKET spam the journal (NotifyAccess=main)."""
    import time
    monkeypatch.setenv("NOTIFY_SOCKET", "/run/systemd/notify")
    out = probes._run(["sh", "-c", "echo ${NOTIFY_SOCKET-unset}"], time.monotonic() + 5, 5)
    assert out.strip() == "unset"
