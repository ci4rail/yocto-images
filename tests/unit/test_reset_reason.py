"""The boot-time Reset reason classifier: hardware inputs x breadcrumbs -> Reset reason (see GLOSSARY.md).

The hardware inputs (PCA9450 PMIC PWRON_STAT, the watchdog's bootstatus) are injected as raw values; the
breadcrumbs (orderly-shutdown marker, critical-service marker, pstore records) live in a fake root.
"""
from pathlib import Path
import os
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
FILES = ROOT / "cpu01-standard-image/src/meta-ci4rail-bsp/recipes-core/reset-reason/files"
SCRIPT = FILES / "ci4rail-reset-reason"

# PCA9450 PWRON_STAT bits (datasheet register 0x05)
PWRON = 0x80
WDOGB = 0x40
NO_PMIC_EVENT = 0x00
# /sys/class/watchdog/watchdog0/bootstatus
WDIOF_CARDRESET = 0x20


@pytest.fixture
def device(tmp_path):
    (tmp_path / "data/ci4rail/reset-reason").mkdir(parents=True)
    (tmp_path / "sys/fs/pstore").mkdir(parents=True)
    (tmp_path / "sys/class/watchdog/watchdog0").mkdir(parents=True)
    (tmp_path / "sys/class/watchdog/watchdog0/bootstatus").write_text("0\n")
    return tmp_path


def classify(device, pmic="none"):
    """Run the classifier; pmic is the raw PWRON_STAT value, "none" (PMIC not readable) or "read" (real I2C read)."""
    pmic_arg = pmic if isinstance(pmic, str) else hex(pmic)
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "classify",
         "--state-dir", str(device / "data/ci4rail/reset-reason"),
         "--pstore-dir", str(device / "sys/fs/pstore"),
         "--watchdog-bootstatus", str(device / "sys/class/watchdog/watchdog0/bootstatus"),
         "--pmic-pwron-stat", pmic_arg,
         "--i2c-devices", str(device / "sys/bus/i2c/devices"),
         "--result", str(device / "run/ci4rail/reset-reason")],
        text=True, capture_output=True, timeout=30)


def reason(device, pmic="none"):
    result = classify(device, pmic)
    assert result.returncode == 0, result.stderr
    return (device / "run/ci4rail/reset-reason").read_text()


def test_power_cycle_is_power_on(device):
    assert reason(device, PWRON) == "power-on\n"


def test_watchdog_reset_reported_by_pmic_is_watchdog(device):
    assert reason(device, WDOGB) == "watchdog\n"


def test_watchdog_reset_reported_by_the_watchdog_itself_is_watchdog(device):
    (device / "sys/class/watchdog/watchdog0/bootstatus").write_text(f"{WDIOF_CARDRESET}\n")
    assert reason(device, "none") == "watchdog\n"


def shutdown(device, target):
    """The orderly-shutdown step that runs while the system goes down for `target`."""
    result = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "mark-shutdown",
         "--state-dir", str(device / "data/ci4rail/reset-reason"), "--target", target],
        text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("pmic", [NO_PMIC_EVENT, PWRON, "none"])
def test_orderly_reboot_is_reboot(device, pmic):
    shutdown(device, "reboot")
    assert reason(device, pmic) == "reboot\n"


def test_breadcrumbs_count_for_one_boot_only(device):
    shutdown(device, "reboot")
    assert reason(device, NO_PMIC_EVENT) == "reboot\n"
    assert reason(device, PWRON) == "power-on\n"


def test_soc_reset_without_pmic_event_or_breadcrumb_is_reboot(device):
    """e.g. `reboot -f`: the SoC reset itself (PSCI), the PMIC saw nothing, no orderly shutdown ran."""
    assert reason(device, NO_PMIC_EVENT) == "reboot\n"


@pytest.mark.parametrize("pmic", [NO_PMIC_EVENT, PWRON, "none"])
def test_orderly_power_off_then_power_on_is_power_on(device, pmic):
    shutdown(device, "poweroff")
    assert reason(device, pmic) == "power-on\n"


def mark_critical_service(device, unit, *options):
    """The command the Health monitor runs before its orderly reboot (contract with #160)."""
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "mark-critical-service",
         "--state-dir", str(device / "data/ci4rail/reset-reason"), *options, unit],
        text=True, capture_output=True, timeout=30)


def health_monitor_reboots_for(device, unit):
    """The Health monitor names the Critical service it reboots for."""
    result = mark_critical_service(device, unit)
    assert result.returncode == 0, result.stderr


def test_the_health_monitor_names_the_service_on_data(device):
    health_monitor_reboots_for(device, "docker.service")
    assert (device / "data/ci4rail/reset-reason/critical-service").read_text() == "docker.service\n"


def test_naming_a_service_can_keep_the_name_already_given(device):
    health_monitor_reboots_for(device, "docker.service")
    assert mark_critical_service(device, "ci4rail-health-monitor.service", "--keep-existing").returncode == 0
    assert (device / "data/ci4rail/reset-reason/critical-service").read_text() == "docker.service\n"


@pytest.mark.parametrize("pmic", [NO_PMIC_EVENT, PWRON, "none"])
def test_health_monitor_reboot_is_critical_service_naming_the_unit(device, pmic):
    health_monitor_reboots_for(device, "docker.service")
    shutdown(device, "reboot")
    assert reason(device, pmic) == "critical-service docker.service\n"


def test_health_monitor_reboot_forced_through_by_the_watchdog_still_names_the_unit(device):
    health_monitor_reboots_for(device, "mender-updated.service")
    assert reason(device, WDOGB) == "critical-service mender-updated.service\n"


def kernel_logged(device, kind, record=0):
    """A ramoops dmesg record as the kernel presents it in pstore after the reset (kind: Panic or Oops)."""
    (device / f"sys/fs/pstore/dmesg-ramoops-{record}").write_text(
        f"{kind}#1 Part1\n<6>[    0.000000] Booting Linux\n<0>[   42.000000] Kernel panic - not syncing: sysrq\n")


@pytest.mark.parametrize("pmic", [NO_PMIC_EVENT, WDOGB, PWRON, "none"])
def test_kernel_panic_recorded_in_pstore_is_kernel_panic(device, pmic):
    kernel_logged(device, "Panic")
    assert reason(device, pmic) == "kernel-panic\n"


def test_kernel_panic_during_a_health_monitor_reboot_is_kernel_panic(device):
    health_monitor_reboots_for(device, "docker.service")
    shutdown(device, "reboot")
    kernel_logged(device, "Panic")
    assert reason(device, NO_PMIC_EVENT) == "kernel-panic\n"


def test_oops_that_did_not_panic_is_not_kernel_panic(device):
    kernel_logged(device, "Oops")
    shutdown(device, "reboot")
    assert reason(device, NO_PMIC_EVENT) == "reboot\n"


def test_kernel_panic_counts_for_one_boot_only(device):
    kernel_logged(device, "Oops", record=0)
    kernel_logged(device, "Panic", record=1)
    (device / "sys/fs/pstore/console-ramoops-0").write_text("previous boot console\n")
    assert reason(device, NO_PMIC_EVENT) == "kernel-panic\n"
    assert reason(device, NO_PMIC_EVENT) == "reboot\n"


def test_one_journal_line_with_the_reason_and_its_evidence(device):
    health_monitor_reboots_for(device, "docker.service")
    shutdown(device, "reboot")
    result = classify(device, WDOGB)
    assert result.returncode == 0, result.stderr
    [line] = result.stdout.splitlines()
    assert line.startswith("Reset reason: critical-service docker.service (")
    assert "pmic_pwron_stat=0x40" in line
    assert "orderly_shutdown=reboot" in line


def going_down_for(device, job, failed=()):
    """Run the orderly-shutdown step the way its unit does: systemd's job queue holds `job`, and `failed`
    lists (unit, Result, StartLimitAction) of the failed services."""
    bindir = device / "bin"
    bindir.mkdir()
    jobs = f"1234 {job} start running\\n" if job else ""
    units = "".join(f"{unit} loaded failed failed Some service\\n" for unit, _, _ in failed)
    show = "\\n".join(f"Id={unit}\\nResult={result}\\nStartLimitAction={action}\\n"
                      for unit, result, action in failed)
    systemctl = bindir / "systemctl"
    systemctl.write_text(f"""#!/bin/sh
case "$1" in
  list-jobs) printf '{jobs}' ;;
  list-units) printf '{units}' ;;
  show) printf '{show}' ;;
esac
exit 0
""")
    systemctl.chmod(0o755)
    result = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "mark-shutdown",
         "--state-dir", str(device / "data/ci4rail/reset-reason")],
        text=True, capture_output=True, timeout=30,
        env={**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"})
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("job, expected", [
    ("reboot.target", "reboot\n"),
    ("kexec.target", "reboot\n"),
    ("poweroff.target", "power-on\n"),
    ("halt.target", "power-on\n"),
    (None, "reboot\n"),
])
def test_orderly_shutdown_tells_reboot_from_power_off(device, job, expected):
    going_down_for(device, job)
    assert reason(device, PWRON) == expected


INVENTORY = FILES / "mender-inventory-reset-reason"


def inventory(device):
    result = subprocess.run(
        ["sh", str(INVENTORY)], text=True, capture_output=True, timeout=30,
        env={**os.environ, "RESET_REASON_RESULT": str(device / "run/ci4rail/reset-reason")})
    assert result.returncode == 0, result.stderr
    return result.stdout


@pytest.mark.parametrize("prepare, expected", [
    (lambda d: None, "power-on"),
    (lambda d: health_monitor_reboots_for(d, "docker.service"), "critical-service docker.service"),
])
def test_mender_inventory_reports_the_reset_reason_of_this_boot(device, prepare, expected):
    prepare(device)
    classify(device, PWRON)
    assert inventory(device) == f"reset_reason={expected}\n"


def test_mender_inventory_has_no_reset_reason_before_classification(device):
    assert inventory(device) == ""


def test_without_a_pmic_to_read_it_still_classifies(device):
    """The real PMIC read (I2C) finds no PCA9450 here; that must count as "unreadable", not fail the boot step."""
    (device / "sys/bus/i2c/devices").mkdir(parents=True)
    result = classify(device, pmic="read")
    assert result.returncode == 0, result.stderr
    assert (device / "run/ci4rail/reset-reason").read_text() == "power-on\n"
    assert "pmic_pwron_stat=unreadable" in result.stdout


def test_garbled_critical_service_marker_is_critical_service_without_a_name(device):
    (device / "data/ci4rail/reset-reason/critical-service").write_text("docker.service; rm -rf /\n")
    assert reason(device, NO_PMIC_EVENT) == "critical-service\n"


def test_health_monitor_that_failed_itself_is_critical_service(device):
    """The monitor's own watchdog/failure reboots (FailureAction=reboot); it names itself (#160)."""
    health_monitor_reboots_for(device, "ci4rail-health-monitor.service")
    shutdown(device, "reboot")
    assert reason(device, NO_PMIC_EVENT) == "critical-service ci4rail-health-monitor.service\n"


def test_critical_service_crash_loop_is_critical_service_naming_the_unit(device):
    """StartLimitAction=reboot leaves no breadcrumb of its own; the orderly shutdown finds the unit."""
    going_down_for(device, "reboot.target", failed=[
        ("snmpd.service", "exit-code", "none"),
        ("docker.service", "start-limit-hit", "reboot"),
    ])
    assert reason(device, NO_PMIC_EVENT) == "critical-service docker.service\n"


def test_start_limit_without_reboot_action_is_not_critical_service(device):
    going_down_for(device, "reboot.target", failed=[("snmpd.service", "start-limit-hit", "none")])
    assert reason(device, NO_PMIC_EVENT) == "reboot\n"


def test_crash_loop_does_not_overwrite_the_health_monitors_breadcrumb(device):
    health_monitor_reboots_for(device, "mender-updated.service")
    going_down_for(device, "reboot.target", failed=[("docker.service", "start-limit-hit", "reboot")])
    assert reason(device, NO_PMIC_EVENT) == "critical-service mender-updated.service\n"


def load_classifier():
    import importlib.machinery
    import importlib.util
    loader = importlib.machinery.SourceFileLoader("ci4rail_reset_reason", str(SCRIPT))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def test_pmic_read_hands_the_kernel_an_i2c_rdwr_buffer(monkeypatch):
    """Regression (found on CPU01): the ioctl got the buffer's raw address as int -> OverflowError on arm64."""
    import ctypes
    import fcntl
    classifier = load_classifier()
    monkeypatch.setattr(classifier, "find_pmic", lambda _: (0, 0x25))
    monkeypatch.setattr(classifier, "PWRON_STAT_CLEAR_AFTER_READ", False)
    monkeypatch.setattr(os, "open", lambda *_: 99)
    monkeypatch.setattr(os, "close", lambda _: None)

    def fake_ioctl(fd, request, arg, *rest):
        assert not isinstance(arg, int), "pass the I2C_RDWR struct itself, not its address"
        data = ctypes.cast(ctypes.addressof(arg), ctypes.POINTER(ctypes.c_void_p * 2)).contents
        read_buf = ctypes.cast(ctypes.c_void_p.from_address(data[0] + 16 + 8), ctypes.POINTER(ctypes.c_uint8))
        read_buf[0] = WDOGB
        return 0
    monkeypatch.setattr(fcntl, "ioctl", fake_ioctl)
    assert classifier.read_pwron_stat("/unused") == WDOGB


def test_an_unexpected_error_reading_the_pmic_counts_as_unreadable(monkeypatch):
    classifier = load_classifier()

    def broken(_):
        raise OverflowError("boom")
    monkeypatch.setattr(classifier, "read_pwron_stat", broken)
    assert classifier.pmic_pwron_stat("read", "/unused") is None
