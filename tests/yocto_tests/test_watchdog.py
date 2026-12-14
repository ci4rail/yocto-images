"""Watchdog concept on the target (spec #157, ADR 0002): Hardware watchdog, Health monitor, Reset reason.

Non-destructive tests check the effective settings and run in CI step 1. Tests marked `destructive` reset the
target on purpose (freeze, panic, hung Critical service, reboot, power cycle) and check that it comes back by
itself and reports the expected Reset reason. They share one target, so run them sequentially (no xdist):

    ./run.sh --station STATION --skip-flash -m "watchdog and destructive"

Timing windows are measured from the moment a test provokes the reset to the start of the next kernel,
estimated on the host as "first SSH answer of the new boot minus its uptime". That includes the time SPL and
U-Boot need to start the kernel, hence BOOT_TO_KERNEL_S.
"""
import time

import paramiko
import pytest

from .ota import install_factory, reboot
from .setup import power_cycle
from .station import quote
from .test_security import manager_property

pytestmark = [pytest.mark.hardware, pytest.mark.watchdog]

# Core OS values (spec #157, ADR 0002; #158 kernel, #159 systemd, #160 Health monitor). Starting points that
# are to be tuned on hardware: keep them in sync with the BSP.
RUNTIME_WATCHDOG_S = 30
REBOOT_WATCHDOG_S = 120
KERNEL_PANIC_TIMEOUT_S = 10
WATCHDOG_OPEN_TIMEOUT_S = 120
HEALTH_GRACE_PERIOD_S = 300
HEALTH_PROBE_INTERVAL_S = 60
HEALTH_PROBE_TIMEOUT_S = 20
HEALTH_FAILURES_TO_REBOOT = 3
CRITICAL_SERVICES = ["systemd-networkd.service", "containerd.service", "docker.service",
                     "mender-authd.service", "mender-updated.service"]

# Tolerances: from reset to a running kernel (PMIC cold reset, SPL, U-Boot, FIT verification) and for an
# orderly shutdown (stop jobs).
BOOT_TO_KERNEL_S = 30
ORDERLY_SHUTDOWN_S = 120

RESET_REASONS = {"power-on", "reboot", "kernel-panic", "watchdog"}
RESULT = "/run/ci4rail/reset-reason"
INVENTORY = "/usr/share/mender/inventory/mender-inventory-reset-reason"
WATCHDOG_SYSFS = "/sys/class/watchdog/watchdog0"
KERNEL_SYSCTLS = {"kernel.panic": str(KERNEL_PANIC_TIMEOUT_S), "kernel.softlockup_panic": "1",
                  "kernel.hardlockup_panic": "1"}


# --- helpers ------------------------------------------------------------------------------------------------

def boot_id(dut):
    return dut.run("cat /proc/sys/kernel/random/boot_id").strip()


def sysfs(dut, path):
    return dut.run(f"cat {quote(path)}").strip()


def sysctls(dut):
    return {name: dut.run(f"sysctl -n {quote(name)}").strip() for name in KERNEL_SYSCTLS}


def systemd_watchdog(station):
    return {name: manager_property(station, name) for name in ("RuntimeWatchdogUSec", "RebootWatchdogUSec")}


def wait_for_new_boot(station, old_boot, timeout):
    """Wait until the target answers with another boot ID; return the host's monotonic time of its kernel start."""
    dut = station.dut
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            output = dut.run("cat /proc/sys/kernel/random/boot_id /proc/uptime", timeout=10).split()
        except (OSError, RuntimeError, TimeoutError, paramiko.SSHException):
            time.sleep(2)
            continue
        if output[0] != old_boot:
            return time.monotonic() - float(output[1])
        time.sleep(2)
    raise AssertionError(f"Target did not come back with a new boot within {timeout} s")


def reset_reason(dut):
    """The Reset reason of the current boot, checked to be reported consistently (result, inventory, journal)."""
    deadline = time.monotonic() + 60
    while dut.run(f"test -r {RESULT} && echo yes", check=False).strip() != "yes":
        assert time.monotonic() < deadline, f"{RESULT} missing: the reset-reason classifier did not run"
        time.sleep(2)
    reason = sysfs(dut, RESULT)
    assert dut.run(INVENTORY).strip() == f"reset_reason={reason}", "Mender inventory disagrees with " + RESULT
    logged = [line for line in dut.run("journalctl -b -t ci4rail-reset-reason --no-pager -o cat").splitlines()
              if line.startswith("Reset reason:")]
    assert len(logged) == 1 and logged[0].startswith(f"Reset reason: {reason} ("), logged
    return reason


def wait_healthy(dut, timeout):
    deadline = time.monotonic() + timeout
    while True:
        status = dut.run("ci4rail-health-status && echo HEALTHY", check=False)
        if status.strip().endswith("HEALTHY"):
            return
        assert time.monotonic() < deadline, f"Critical services not healthy: {status.strip()}"
        time.sleep(5)


def wait_uptime(dut, seconds):
    uptime = float(dut.run("cut -d' ' -f1 /proc/uptime"))
    if uptime < seconds:
        time.sleep(seconds - uptime)


def provoke(dut, command):
    """Run command 2 s after this SSH command returned (the target may not answer afterwards).

    Returns the host's monotonic time the command runs at.
    """
    dut.run(f"nohup sh -c {quote('sleep 2; ' + command)} >/dev/null 2>&1 </dev/null &")
    return time.monotonic() + 2


# --- non-destructive -------------------------------------------------------------------------------------------

def test_hardware_watchdog_active(station):
    """The Hardware watchdog runs, cannot be stopped, and systemd services it with the runtime timeout."""
    dut = station.dut
    assert {name: sysfs(dut, f"{WATCHDOG_SYSFS}/{name}") for name in ("state", "nowayout", "timeout")} == \
        {"state": "active", "nowayout": "1", "timeout": str(RUNTIME_WATCHDOG_S)}
    assert dut.run("ls -l /proc/1/fd | grep -c /dev/watchdog0", check=False).strip() != "0", \
        "systemd (PID 1) does not hold /dev/watchdog0"


def test_kernel_watchdog_settings(station):
    """Kernel watchdog chain (#158): boot handover, open timeout, panics and lockups reset the device."""
    dut = station.dut
    params = "/sys/module/watchdog/parameters"
    assert sysfs(dut, f"{params}/handle_boot_enabled") == "Y"
    assert sysfs(dut, f"{params}/open_timeout") == str(WATCHDOG_OPEN_TIMEOUT_S)
    assert sysctls(dut) == KERNEL_SYSCTLS
    # Slow eMMC I/O gives false hung-task positives: hung tasks must not panic.
    assert dut.run("sysctl -n kernel.hung_task_panic 2>/dev/null || echo 0").strip() == "0"


def test_health_monitor_running(station):
    """The Health monitor runs and reports the Critical services healthy; they restart and reboot on crash loops."""
    dut = station.dut
    assert dut.run("systemctl is-active ci4rail-health-monitor.service", check=False).strip() == "active"
    # The first probe round ends shortly after start; services may still be starting after a recent boot.
    wait_healthy(dut, HEALTH_PROBE_INTERVAL_S + HEALTH_PROBE_TIMEOUT_S + 30)
    for service in CRITICAL_SERVICES:
        props = dict(line.split("=", 1) for line in dut.run(
            f"systemctl show -p Restart -p StartLimitAction {service}").splitlines())
        assert props == {"Restart": "always", "StartLimitAction": "reboot"}, f"{service}: {props}"


def test_reset_reason_reported(station):
    """Every boot has exactly one Reset reason, published in /run, the Mender inventory and the journal."""
    reason = reset_reason(station.dut)
    assert reason in RESET_REASONS or reason.startswith("critical-service"), reason


# An os-customization that tries to weaken the watchdog. Values are distinguishable from the Core OS ones but
# still keep the target alive if they were applied (RuntimeWatchdogSec=0 would let the kernel's open timeout
# reset the target in a loop, and the test could not remove the layer again).
OVERRIDE_MANAGER = "[Manager]\nRuntimeWatchdogSec=2min\nRebootWatchdogSec=0\n"
OVERRIDE_FILES = {
    "etc/systemd/system.conf": OVERRIDE_MANAGER,
    "etc/systemd/system.conf.d/99-zz-watchdog-override.conf": OVERRIDE_MANAGER,
    "etc/sysctl.d/99-zz-watchdog-override.conf":
        "kernel.panic = 0\nkernel.softlockup_panic = 0\nkernel.hardlockup_panic = 0\n",
}


def test_watchdog_settings_not_customizable(station):
    """An os-customization layer that tries to override the watchdog settings leaves them unchanged.

    Uses a temporary factory layer (same /etc overlay as the user customization, but restorable), which costs
    two reboots.
    """
    dut = station.dut
    present = [p for p in OVERRIDE_FILES
               if dut.run(f"test -e /data/os-customization/factory/{p} && echo yes", check=False).strip()]
    if present:
        pytest.skip(f"The factory layer already has {present}; not touching it")
    try:
        install_factory(station, {path: text.encode() for path, text in OVERRIDE_FILES.items()},
                        "test-watchdog-override")
        # The attempt is in place...
        for path in OVERRIDE_FILES:
            dut.run(f"test -f /data/os-customization/factory/{path}")
        # ...and without effect.
        assert systemd_watchdog(station) == {"RuntimeWatchdogUSec": RUNTIME_WATCHDOG_S * 1_000_000,
                                         "RebootWatchdogUSec": REBOOT_WATCHDOG_S * 1_000_000}
        assert sysfs(dut, f"{WATCHDOG_SYSFS}/timeout") == str(RUNTIME_WATCHDOG_S)
        assert sysctls(dut) == KERNEL_SYSCTLS
    finally:
        install_factory(station, {}, "test-watchdog-override", remove=list(OVERRIDE_FILES))
    for path in OVERRIDE_FILES:
        dut.run(f"test ! -e /data/os-customization/factory/{path}")


# --- destructive: provoke a reset, expect the target back with the right Reset reason ------------------------

FREEZE_PID1 = "echo 1 > /sys/fs/cgroup/init.scope/cgroup.freeze"
THAW_PID1 = "echo 0 > /sys/fs/cgroup/init.scope/cgroup.freeze"
# Root code can switch the runtime watchdog off over D-Bus (ADR 0002, Limits); nowayout must still reset.
STOP_SERVICING = ("busctl set-property org.freedesktop.systemd1 /org/freedesktop/systemd1 "
                  "org.freedesktop.systemd1.Manager RuntimeWatchdogUSec t {}")


@pytest.mark.destructive
@pytest.mark.parametrize("command, undo", [
    (FREEZE_PID1, THAW_PID1),
    (STOP_SERVICING.format(0), STOP_SERVICING.format(RUNTIME_WATCHDOG_S * 1_000_000)),
], ids=["freeze-pid1", "stop-servicing"])
def test_watchdog_reset(station, command, undo):
    """Userspace stops servicing the Hardware watchdog: it resets the target within the runtime timeout."""
    dut = station.dut
    if command == FREEZE_PID1:
        dut.run("test -w /sys/fs/cgroup/init.scope/cgroup.freeze")
    old = boot_id(dut)
    provoked = provoke(dut, command)
    try:
        started = wait_for_new_boot(station, old, RUNTIME_WATCHDOG_S + BOOT_TO_KERNEL_S + station.cfg.get(
            "boot_timeout", 300))
    except AssertionError:
        dut.run(undo, check=False)
        raise
    # systemd pings at half the timeout, so the watchdog expires 15..30 s after the last ping.
    elapsed = started - provoked
    assert RUNTIME_WATCHDOG_S / 2 <= elapsed <= RUNTIME_WATCHDOG_S + BOOT_TO_KERNEL_S, \
        f"Kernel of the next boot started {elapsed:.0f} s after the watchdog stopped being serviced"
    assert reset_reason(dut) == "watchdog"


@pytest.mark.destructive
def test_kernel_panic_reset(station):
    """A kernel crash (sysrq c) panics, the kernel resets after its panic timeout, and pstore names the panic."""
    dut = station.dut
    old = boot_id(dut)
    provoked = provoke(dut, "echo c > /proc/sysrq-trigger")
    started = wait_for_new_boot(station, old, KERNEL_PANIC_TIMEOUT_S + BOOT_TO_KERNEL_S + station.cfg.get(
        "boot_timeout", 300))
    elapsed = started - provoked
    assert KERNEL_PANIC_TIMEOUT_S <= elapsed <= KERNEL_PANIC_TIMEOUT_S + BOOT_TO_KERNEL_S, \
        f"Kernel of the next boot started {elapsed:.0f} s after the crash"
    assert reset_reason(dut) == "kernel-panic"


@pytest.mark.destructive
def test_hung_critical_service_reset(station):
    """dockerd stops answering: the Health monitor reboots after three failed probe rounds and names it."""
    dut = station.dut
    wait_uptime(dut, HEALTH_GRACE_PERIOD_S + 10)
    wait_healthy(dut, HEALTH_PROBE_INTERVAL_S + HEALTH_PROBE_TIMEOUT_S + 30)
    old = boot_id(dut)
    pid = dut.run("systemctl show -p MainPID --value docker.service").strip()
    assert pid not in ("", "0"), "dockerd is not running"
    hung = time.monotonic()
    dut.run(f"kill -STOP {quote(pid)}")
    try:
        # Three failed rounds: the first within one interval, then two more intervals.
        first = (HEALTH_FAILURES_TO_REBOOT - 1) * HEALTH_PROBE_INTERVAL_S
        last = HEALTH_FAILURES_TO_REBOOT * HEALTH_PROBE_INTERVAL_S + HEALTH_PROBE_TIMEOUT_S
        started = wait_for_new_boot(station, old, last + ORDERLY_SHUTDOWN_S + BOOT_TO_KERNEL_S +
                                    station.cfg.get("boot_timeout", 300))
    except AssertionError:
        dut.run(f"kill -CONT {quote(pid)}", check=False)
        raise
    elapsed = started - hung
    assert first <= elapsed <= last + ORDERLY_SHUTDOWN_S + BOOT_TO_KERNEL_S, \
        f"Kernel of the next boot started {elapsed:.0f} s after dockerd hung"
    assert reset_reason(dut) == "critical-service docker.service"


@pytest.mark.destructive
def test_orderly_reboot_reset_reason(station):
    """A reboot someone asked for is reported as `reboot`, not as a watchdog reset."""
    reboot(station, "Target did not reboot")
    assert reset_reason(station.dut) == "reboot"


@pytest.mark.destructive
def test_power_cycle_reset_reason(station):
    """Switching the power off and on through the station relay is reported as `power-on`."""
    if "relay" not in station.cfg:
        pytest.skip("Station has no relay")
    dut = station.dut
    old = boot_id(dut)
    power_cycle(station.cfg)
    wait_for_new_boot(station, old, station.cfg.get("boot_timeout", 300))
    assert reset_reason(dut) == "power-on"
