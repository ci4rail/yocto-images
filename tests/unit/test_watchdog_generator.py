"""The Core OS systemd generator that keeps an os-customization from weakening the watchdog chain (ADR 0002).

systemd runs the generator before it loads any unit; it writes into /run/systemd/generator.early, which comes
before /etc/systemd/system in the unit search path. The generator must make the units of the watchdog chain
(Health monitor, Reset reason, kernel watchdog sysctls) and the restart/start-limit settings of the Critical
services win over anything a customization puts into /etc: unit files, masks, disabled wants links, drop-ins.

The tests install the real BSP files into a fake root and run the generator like systemd does.
"""
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
BSP = ROOT / "cpu01-standard-image/src/meta-ci4rail-bsp/recipes-core"
POLICY = BSP / "systemd-watchdog-policy/files"
GENERATOR = POLICY / "ci4rail-watchdog-generator"

# Where the recipes install the files the generator reads (mirrors their do_install).
INSTALLED = {
    "usr/lib/systemd/system/ci4rail-health-monitor.service": BSP / "health-monitor/files/ci4rail-health-monitor.service",
    "usr/lib/systemd/system/ci4rail-reset-reason.service": BSP / "reset-reason/files/ci4rail-reset-reason.service",
    "usr/lib/systemd/system/ci4rail-watchdog-sysctl.service": POLICY / "ci4rail-watchdog-sysctl.service",
    "usr/libexec/ci4rail/health-monitor/health_probes.py": BSP / "health-monitor/files/health_probes.py",
    "usr/libexec/ci4rail/health-monitor/health_escalation.py": BSP / "health-monitor/files/health_escalation.py",
    "usr/share/ci4rail/watchdog/50-ci4rail-critical-service.conf": POLICY / "50-ci4rail-critical-service.conf",
}

BASELINE = yaml.safe_load((ROOT / "tests/config/security_baseline.yaml").read_text())["security_baseline"]["watchdog"]
CRITICAL_SERVICES = BASELINE["critical_services"]
PROTECTED_UNITS = ["ci4rail-health-monitor.service", "ci4rail-reset-reason.service",
                   "ci4rail-watchdog-sysctl.service"]
WANTED_BY = {"ci4rail-health-monitor.service": "multi-user.target",
             "ci4rail-reset-reason.service": "sysinit.target",
             "ci4rail-watchdog-sysctl.service": "sysinit.target"}
CRITICAL_DROPIN = "50-ci4rail-critical-service.conf"


@pytest.fixture
def device(tmp_path):
    root = tmp_path / "root"
    for path, source in INSTALLED.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(source, root / path)
    (root / "etc/systemd/system").mkdir(parents=True)
    return root


def generate(device):
    out = device.parent / "run/systemd"
    dirs = [out / "generator", out / "generator.early", out / "generator.late"]
    for d in dirs:
        shutil.rmtree(d, ignore_errors=True)
        d.mkdir(parents=True)
    result = subprocess.run([sys.executable, "-I", str(GENERATOR), *map(str, dirs)],
                            env=dict(os.environ, CI4RAIL_GENERATOR_ROOT=str(device)),
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return dirs[1]


def etc(device, path, text=""):
    file = device / "etc/systemd" / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text)
    return file


def settings(text):
    """Key=value assignments of a unit file or drop-in, in order (sections and comments dropped)."""
    return [line.strip() for line in text.splitlines()
            if "=" in line and not line.lstrip().startswith(("#", ";"))]


# --- units of the watchdog chain ------------------------------------------------------------------------------

@pytest.mark.parametrize("unit", PROTECTED_UNITS)
def test_watchdog_chain_units_come_from_the_core_os_even_when_masked_or_replaced_in_etc(device, unit):
    etc(device, f"system/{unit}", "")  # an empty unit file masks the unit, like a symlink to /dev/null
    early = generate(device)
    assert (early / unit).read_text() == (device / "usr/lib/systemd/system" / unit).read_text()


@pytest.mark.parametrize("unit", PROTECTED_UNITS)
def test_watchdog_chain_units_stay_enabled_when_etc_drops_their_wants_link(device, unit):
    early = generate(device)
    link = early / f"{WANTED_BY[unit]}.wants" / unit
    assert link.is_symlink() and link.resolve() == (early / unit).resolve()


@pytest.mark.parametrize("unit", PROTECTED_UNITS)
def test_customization_dropins_of_watchdog_chain_units_are_neutralized(device, unit):
    etc(device, f"system/{unit}.d/zz-override.conf", "[Unit]\nFailureAction=none\n[Service]\nWatchdogSec=0\n")
    etc(device, f"system.attached/{unit}.d/10-attached.conf", "[Service]\nExecStart=\nExecStart=/bin/true\n")
    early = generate(device)
    assert settings((early / f"{unit}.d/zz-override.conf").read_text()) == []
    assert settings((early / f"{unit}.d/10-attached.conf").read_text()) == []


def test_dropins_of_an_alias_of_a_watchdog_chain_unit_are_neutralized(device):
    """A symlink in /etc makes another name an alias; its drop-in directory applies to the unit too."""
    (device / "etc/systemd/system/watchdog-alias.service").symlink_to("ci4rail-health-monitor.service")
    etc(device, "system/watchdog-alias.service.d/override.conf", "[Service]\nWatchdogSec=0\n")
    early = generate(device)
    assert settings((early / "watchdog-alias.service.d/override.conf").read_text()) == []


def test_masked_customization_dropins_are_left_alone(device):
    dropin = device / "etc/systemd/system/ci4rail-health-monitor.service.d/masked.conf"
    dropin.parent.mkdir(parents=True)
    dropin.symlink_to("/dev/null")
    early = generate(device)
    assert not (early / "ci4rail-health-monitor.service.d/masked.conf").exists()


# --- Critical services ------------------------------------------------------------------------------------

def core_os_settings():
    return settings((POLICY / CRITICAL_DROPIN).read_text())


@pytest.mark.parametrize("service", CRITICAL_SERVICES)
def test_every_critical_service_gets_the_core_os_restart_and_start_limit(device, service):
    early = generate(device)
    assert settings((early / f"{service}.d/{CRITICAL_DROPIN}").read_text()) == core_os_settings()


def test_core_os_restart_and_start_limit_are_the_ones_the_security_baseline_checks():
    expected = BASELINE["critical_service_units"]
    values = dict(s.split("=", 1) for s in core_os_settings() if s.split("=", 1)[1])
    assert values == {"Restart": expected["Restart"], "StartLimitBurst": str(expected["StartLimitBurst"]),
                      "StartLimitIntervalSec": expected["StartLimitIntervalUSec"],
                      "StartLimitAction": expected["StartLimitAction"]}


def test_a_customization_dropin_with_the_core_os_name_does_not_replace_it(device):
    etc(device, f"system/docker.service.d/{CRITICAL_DROPIN}", "[Service]\nRestart=no\n")
    early = generate(device)
    assert settings((early / f"docker.service.d/{CRITICAL_DROPIN}").read_text()) == core_os_settings()


WEAKENING = """# keep docker quiet
[Unit]
StartLimitAction=none
StartLimitInterval=0
StartLimitBurst=1000
Description=Docker with proxy
[Service]
Restart=no
RestartPreventExitStatus=1 \\
    2 3
Environment=HTTP_PROXY=http://proxy:3128
"""


@pytest.mark.parametrize("directory", ["system/docker.service.d", "system.attached/docker.service.d",
                                       "system/service.d"])
def test_customization_dropins_of_critical_services_keep_everything_but_the_protected_settings(device, directory):
    etc(device, f"{directory}/zz-override.conf", WEAKENING)
    early = generate(device)
    name = directory.split("/", 1)[1]
    assert settings((early / name / "zz-override.conf").read_text()) == [
        "Description=Docker with proxy", "Environment=HTTP_PROXY=http://proxy:3128"]


def test_dash_prefix_dropins_of_critical_services_are_filtered(device):
    """systemd also applies systemd-.service.d/ to systemd-networkd.service and mender-.service.d/ to Mender."""
    etc(device, "system/systemd-.service.d/zz.conf", "[Service]\nRestart=no\nNice=5\n")
    etc(device, "system/mender-.service.d/zz.conf", "[Unit]\nStartLimitAction=none\n")
    early = generate(device)
    assert settings((early / "systemd-.service.d/zz.conf").read_text()) == ["Nice=5"]
    assert settings((early / "mender-.service.d/zz.conf").read_text()) == []


def test_dropins_of_unrelated_units_are_not_touched(device):
    etc(device, "system/tailscaled.service.d/10-disable.conf", "[Service]\nRestart=no\n")
    early = generate(device)
    assert not (early / "tailscaled.service.d").exists()


def test_without_customization_only_core_os_files_are_generated(device):
    early = generate(device)
    generated = sorted(str(p.relative_to(early)) for p in early.rglob("*") if not p.is_dir())
    assert generated == sorted(
        PROTECTED_UNITS
        + [f"{WANTED_BY[u]}.wants/{u}" for u in PROTECTED_UNITS]
        + [f"{s}.d/{CRITICAL_DROPIN}" for s in CRITICAL_SERVICES])


# --- kernel watchdog sysctls ------------------------------------------------------------------------------

def sysctl_policy():
    lines = (POLICY / "ci4rail-watchdog-sysctl.conf").read_text().splitlines()
    return dict((part.strip() for part in line.split("=", 1)) for line in lines
                if line.strip() and not line.startswith(("#", ";")))


def test_sysctl_policy_is_the_one_the_security_baseline_checks():
    assert sysctl_policy() == BASELINE["kernel_sysctls"]


def test_sysctl_policy_matches_the_kernel_configuration_the_kernel_boots_with():
    kconfig = (BSP.parent / "recipes-kernel/linux/linux-toradex/watchdog.cfg").read_text().splitlines()
    assert f"CONFIG_PANIC_TIMEOUT={sysctl_policy()['kernel.panic']}" in kconfig
    assert ("CONFIG_BOOTPARAM_SOFTLOCKUP_PANIC=y" in kconfig) == (sysctl_policy()["kernel.softlockup_panic"] == "1")
    assert ("CONFIG_BOOTPARAM_HARDLOCKUP_PANIC=y" in kconfig) == (sysctl_policy()["kernel.hardlockup_panic"] == "1")


def test_sysctl_policy_is_applied_after_the_customizations_sysctl_files():
    unit = (POLICY / "ci4rail-watchdog-sysctl.service").read_text()
    assert "After=systemd-sysctl.service" in unit.replace(" systemd-modules-load.service", "")
    assert "ExecStart=/usr/lib/systemd/systemd-sysctl /usr/share/ci4rail/watchdog/ci4rail-watchdog-sysctl.conf" \
        in unit.splitlines()
