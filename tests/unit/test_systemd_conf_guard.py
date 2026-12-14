"""The pre-systemd step that keeps an os-customization from overriding the Core OS systemd manager config.

The guard runs between the os-customization preinit (which mounts the /etc overlay) and systemd. It must
hide every `/etc/systemd/system.conf.d` drop-in behind an empty read-only mount, so the Core OS drop-in in
`/usr/lib/systemd/system.conf.d` decides the watchdog timeouts, and it must always hand over to systemd.
"""
import os
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[2]
BSP = ROOT / "cpu01-standard-image/src/meta-ci4rail-bsp/recipes-core/systemd-watchdog-policy/files"
GUARD = BSP / "systemd-conf-guard"

FAKE = """#!/bin/sh
echo "$(basename "$0") $*" >> "$CALLS"
[ "$(basename "$0")" = mount ] && [ -n "${MOUNT_FAILS:-}" ] && exit 32
exit 0
"""


@pytest.fixture
def device(tmp_path):
    root = tmp_path / "root"
    (root / "etc/systemd").mkdir(parents=True)
    tools = tmp_path / "bin"
    tools.mkdir()
    for name in ("mount", "init"):
        (tools / name).write_text(FAKE)
        (tools / name).chmod(0o755)
    return root


def run(device, *args, **env):
    tools = device.parent / "bin"
    calls = device.parent / "calls"
    calls.write_text("")
    result = subprocess.run(
        ["sh", str(GUARD), *args],
        env=dict(os.environ, PATH=f"{tools}:" + os.environ["PATH"], CALLS=str(calls),
                 CONF_GUARD_ROOT=str(device), NEXT_INIT=str(tools / "init"),
                 GUARD_LOG=str(device.parent / "log"), **env),
        capture_output=True, text=True, timeout=30)
    return result, calls.read_text().splitlines()


def dropins(device):
    return device / "etc/systemd/system.conf.d"


def hidden_mount(device):
    return f"mount -t tmpfs -o ro,nosuid,nodev,noexec,mode=0755,size=4k tmpfs {dropins(device)}"


def test_customization_dropins_are_hidden_before_systemd_starts(device):
    dropins(device).mkdir()
    (dropins(device) / "99-override.conf").write_text("[Manager]\nRuntimeWatchdogSec=0\n")
    result, calls = run(device)
    assert result.returncode == 0, result.stderr
    assert calls == [hidden_mount(device), "init "]


def test_missing_dropin_directory_is_created_and_hidden(device):
    result, calls = run(device)
    assert result.returncode == 0, result.stderr
    assert dropins(device).is_dir()
    assert calls == [hidden_mount(device), "init "]


def symlink_to_dir(entry, elsewhere):
    elsewhere.mkdir()
    (elsewhere / "99-override.conf").write_text("[Manager]\nRuntimeWatchdogSec=0\n")
    entry.symlink_to(elsewhere)


def regular_file(entry, elsewhere):
    entry.write_text("not a directory\n")


@pytest.mark.parametrize("entry", ["etc/systemd/system.conf.d", "etc/systemd"])
@pytest.mark.parametrize("make", [symlink_to_dir, regular_file])
def test_non_directory_in_place_of_a_protected_directory_is_replaced(device, entry, make):
    """A symlink could point the mount somewhere systemd later mounts over (e.g. /tmp)."""
    if entry == "etc/systemd":
        (device / "etc/systemd").rmdir()
    elsewhere = device.parent / "elsewhere"
    make(device / entry, elsewhere)
    result, calls = run(device)
    assert result.returncode == 0, result.stderr
    for directory in (device / "etc/systemd", dropins(device)):
        assert directory.is_dir() and not directory.is_symlink()
    assert not elsewhere.exists() or (elsewhere / "99-override.conf").exists()
    assert calls == [hidden_mount(device), "init "]


def test_boot_continues_and_is_logged_when_the_dropins_cannot_be_hidden(device):
    """Never block boot; the security baseline then catches the weakened watchdog."""
    result, calls = run(device, MOUNT_FAILS="1")
    assert calls[-1] == "init "
    assert "not hidden" in (device.parent / "log").read_text()


def test_systemd_gets_the_arguments_init_was_started_with(device):
    result, calls = run(device, "--switched-root", "--system")
    assert calls[-1] == "init --switched-root --system"


SECONDS = {"s": 1, "min": 60}


def usec(value):
    """systemd time span as used in the Core OS drop-in (`30s`, `2min`)."""
    number = value.rstrip("abcdefghijklmnopqrstuvwxyz")
    return int(number) * SECONDS[value[len(number):]] * 1_000_000


def test_core_os_dropin_sets_the_watchdog_timeouts_the_security_baseline_checks():
    import configparser
    import yaml
    dropin = configparser.ConfigParser()
    dropin.optionxform = str
    dropin.read(BSP / "50-ci4rail-watchdog.conf")
    baseline = yaml.safe_load((ROOT / "tests/config/security_baseline.yaml").read_text())["security_baseline"]
    expected = baseline["systemd_watchdog"]
    assert expected == {"RuntimeWatchdogUSec": 30_000_000, "RebootWatchdogUSec": 120_000_000,
                        "WatchdogDevice": "/dev/watchdog0"}
    manager = dropin["Manager"]
    assert usec(manager["RuntimeWatchdogSec"]) == expected["RuntimeWatchdogUSec"]
    assert usec(manager["RebootWatchdogSec"]) == expected["RebootWatchdogUSec"]
    assert manager["WatchdogDevice"] == expected["WatchdogDevice"]
