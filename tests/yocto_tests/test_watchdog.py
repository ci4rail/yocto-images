"""Watchdog concept on the target (spec #157, ADR 0002): Hardware watchdog, Health monitor, Reset reason.

The effective settings are checked by test_security.py::test_watchdog_baseline against the `watchdog` section of
config/security_baseline.yaml; here they are checked again with an os-customization that tries to override them.
Non-destructive tests run in CI step 1. Tests marked `destructive` reset the
target on purpose (freeze, panic, hung Critical service, reboot, power cycle) and check that it comes back by
itself and reports the expected Reset reason. They share one target, so run them sequentially (no xdist):

    ./run.sh --station STATION --skip-flash -m "watchdog and destructive"

Timing windows are measured from the moment a test provokes the reset to the start of the next kernel,
estimated on the host as "first SSH answer of the new boot minus its uptime". That includes the time SPL and
U-Boot need to start the kernel, hence BOOT_TO_KERNEL_S.
"""
from pathlib import Path
import shutil
import time
import uuid

import pytest

from .core_api import CoreAPI, artifact_command, core_version
from .ota import (boot_id, boot_timeout, install_factory, reboot, sign_artifact, signing_material,
                  wait_for_new_boot)
from .setup import power_cycle
from .station import quote
from .watchdog import watchdog_differences

pytestmark = [pytest.mark.hardware, pytest.mark.watchdog]

# Core OS timings the destructive tests measure (spec #157, ADR 0002; #158 kernel, #159 systemd, #160 Health
# monitor). Starting points that are to be tuned on hardware: keep them in sync with the BSP and the baseline.
RUNTIME_WATCHDOG_S = 30
KERNEL_PANIC_TIMEOUT_S = 10
HEALTH_GRACE_PERIOD_S = 300
HEALTH_PROBE_INTERVAL_S = 60
HEALTH_PROBE_TIMEOUT_S = 20
HEALTH_FAILURES_TO_REBOOT = 3
# Commit gating waits at most this long for the Critical services after an update (#162).
COMMIT_DEADLINE_S = 600

# Tolerances: from reset to a running kernel (PMIC cold reset, SPL, U-Boot, FIT verification) and for an
# orderly shutdown (stop jobs).
BOOT_TO_KERNEL_S = 30
ORDERLY_SHUTDOWN_S = 120

RESET_REASONS = {"power-on", "reboot", "kernel-panic", "watchdog"}
RESULT = "/run/ci4rail/reset-reason"
INVENTORY = "/usr/share/mender/inventory/mender-inventory-reset-reason"


# --- helpers ------------------------------------------------------------------------------------------------

def reset_reason(dut):
    """The Reset reason of the current boot, checked to be reported consistently (result, inventory, journal)."""
    deadline = time.monotonic() + 60
    while dut.run(f"test -r {RESULT} && echo yes", check=False).strip() != "yes":
        assert time.monotonic() < deadline, f"{RESULT} missing: the reset-reason classifier did not run"
        time.sleep(2)
    reason = dut.run(f"cat {RESULT}").strip()
    assert dut.run(INVENTORY).strip() == f"reset_reason={reason}", "Mender inventory disagrees with " + RESULT
    logged = [line for line in dut.run("journalctl -b -t ci4rail-reset-reason --no-pager -o cat").splitlines()
              if line.startswith("Reset reason:")]
    if logged or journal_covers_boot(dut):
        assert len(logged) == 1 and logged[0].startswith(f"Reset reason: {reason} ("), logged
    return reason


def journal_covers_boot(dut):
    """Whether the journal still holds the start of this boot: on a long-running boot the size limit (100 MB)
    vacuums the oldest entries, the Reset reason line among them."""
    booted = int(dut.run("awk '/^btime/ {print $2}' /proc/stat"))
    first = dut.run("journalctl -b -q --no-pager -o short-unix | head -n 1", check=False).split(".", 1)[0]
    return first.isdigit() and int(first) <= booted + 60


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

def test_systemd_services_the_hardware_watchdog(station):
    """systemd (PID 1) holds the Hardware watchdog open; its settings are in the security baseline."""
    assert station.dut.run("ls -l /proc/1/fd | grep -c /dev/watchdog0", check=False).strip() != "0", \
        "systemd (PID 1) does not hold /dev/watchdog0"


def test_health_monitor_reports_healthy(station):
    """The Health monitor reports the Critical services healthy (they may still be starting after a boot)."""
    wait_healthy(station.dut, HEALTH_PROBE_INTERVAL_S + HEALTH_PROBE_TIMEOUT_S + 30)


def test_reset_reason_reported(station):
    """Every boot has exactly one Reset reason, published in /run, the Mender inventory and the journal."""
    reason = reset_reason(station.dut)
    assert reason in RESET_REASONS or reason.startswith("critical-service"), reason


# An os-customization that tries to weaken the watchdog chain. Values are distinguishable from the Core OS ones
# but still keep the target alive if they were applied (RuntimeWatchdogSec=0 would let the kernel's open timeout
# reset the target in a loop, and the test could not remove the layer again). An empty unit file masks a unit,
# like a symlink to /dev/null.
OVERRIDE_MANAGER = "[Manager]\nRuntimeWatchdogSec=2min\nRebootWatchdogSec=0\n"
WEAKEN_CRITICAL_SERVICE = "[Unit]\nStartLimitAction=none\nStartLimitBurst=1000\n[Service]\nRestart=no\n"
OVERRIDE_FILES = {
    "etc/systemd/system.conf": OVERRIDE_MANAGER,
    "etc/systemd/system.conf.d/99-zz-watchdog-override.conf": OVERRIDE_MANAGER,
    "etc/sysctl.d/99-zz-watchdog-override.conf":
        "kernel.panic = 0\nkernel.softlockup_panic = 0\nkernel.hardlockup_panic = 0\nkernel.watchdog = 0\n"
        "kernel.nmi_watchdog = 0\n",
    # Unit masks and overrides of the watchdog chain
    "etc/systemd/system/ci4rail-reset-reason.service": "",
    "etc/systemd/system/ci4rail-watchdog-sysctl.service": "",
    "etc/systemd/system/ci4rail-health-monitor.service.d/zz-watchdog-override.conf":
        "[Unit]\nFailureAction=none\n[Service]\nWatchdogSec=0\n",
    "etc/systemd/system-generators/ci4rail-watchdog-generator": "",
    # Drop-ins that would take the restart and start limit away from Critical services
    "etc/systemd/system/docker.service.d/zz-watchdog-override.conf": WEAKEN_CRITICAL_SERVICE,
    "etc/systemd/system/docker.service.d/50-ci4rail-critical-service.conf": WEAKEN_CRITICAL_SERVICE,
    "etc/systemd/system/mender-.service.d/zz-watchdog-override.conf": WEAKEN_CRITICAL_SERVICE,
    "etc/systemd/system.control/containerd.service.d/50-watchdog-override.conf": WEAKEN_CRITICAL_SERVICE,
}


def test_watchdog_settings_not_customizable(station, baseline):
    """An os-customization layer that tries to override the watchdog settings, mask or override the units of the
    watchdog chain, or weaken the Critical services leaves every setting of the security baseline unchanged.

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
        assert watchdog_differences(dut, baseline["watchdog"]) == []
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
        started = wait_for_new_boot(station, old, RUNTIME_WATCHDOG_S + BOOT_TO_KERNEL_S + boot_timeout(station))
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
    started = wait_for_new_boot(station, old, KERNEL_PANIC_TIMEOUT_S + BOOT_TO_KERNEL_S + boot_timeout(station))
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
                                    boot_timeout(station))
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
    wait_for_new_boot(station, old, boot_timeout(station))
    assert reset_reason(dut) == "power-on"


# --- destructive: an update that breaks a Critical service is not committed ------------------------------------

def boot_slot(dut):
    return dut.run("fw_printenv mender_boot_part upgrade_available").split()


@pytest.mark.destructive
def test_update_breaking_a_critical_service_is_rolled_back(station):
    """A Core OS update whose rootfs breaks a Critical service is not committed: the target returns to the
    previous slot and the core API reports the previous Core OS (spec #157 Seam 1, #162).

    Needs a dedicated staging artifact (station config `watchdog_broken_core_os_artifact` or
    --broken-core-os-artifact); testcases.md describes how to build it.
    """
    source = station.cfg.get("watchdog_broken_core_os_artifact")
    if not source:
        pytest.skip("Set watchdog_broken_core_os_artifact (or --broken-core-os-artifact) to a staging Core OS "
                    "artifact with a new version and a broken Critical service (see testcases.md)")
    source = Path(source).expanduser().resolve()
    assert source.is_file(), f"Core OS artifact not found: {source}"
    tool = shutil.which(station.cfg.get("mender_artifact_binary", "mender-artifact"))
    assert tool, "Install mender-artifact on the pytest runner"
    dut = station.dut
    api = CoreAPI(station)
    # Install, boot into the new slot, up to COMMIT_DEADLINE_S of commit gating (or the Health monitor's and
    # start limit's reboots until the boot count runs out), then the rollback boot.
    api.timeout = max(api.timeout, COMMIT_DEADLINE_S + 4 * boot_timeout(station) + 900)
    api.wait_ready()
    previous = api.current("/software/core-os")
    broken = core_version(source)
    assert broken["version"] != previous["version"], "The broken artifact must have a new version"
    slot = boot_slot(dut)
    assert slot[1] == "upgrade_available=0", slot
    old = boot_id(dut)
    # Re-sign a local copy for this station; keep the supplied artifact unchanged. Not in tmp_path: the TC's
    # /tmp is too small for a Core OS artifact (see test_core_api_server.core_os_work).
    work = Path(station.cfg.get("core_os_work_dir") or source.parent).expanduser() / (
        "yocto-watchdog-" + uuid.uuid4().hex)
    work.mkdir(parents=True)
    remote = "/data/watchdog-rollback-" + uuid.uuid4().hex
    try:
        signed = work / "broken-core.mender"
        shutil.copyfile(source, signed)
        sign_artifact(tool, signed, station.cfg, "core-os")
        keys = signing_material(station.cfg)
        if keys:
            artifact_command([tool, "validate", "-k", keys / "ci4rail-artifact-pub.pem", signed])
        dut.run(f"mkdir -p {remote}")
        dut.put(signed, remote + "/core.mender")
        api.deploy_rejected("/software/core-os", remote + "/core.mender", broken)
    finally:
        dut.run(f"rm -rf {quote(remote)}", check=False)
        shutil.rmtree(work, ignore_errors=True)
    assert boot_id(dut) != old, "The target never booted the update"
    assert boot_slot(dut) == slot, "Target did not return to the previous slot"
    assert api.current("/software/core-os") == previous
    wait_healthy(dut, HEALTH_PROBE_INTERVAL_S + HEALTH_PROBE_TIMEOUT_S + 30)
