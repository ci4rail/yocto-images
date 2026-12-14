"""The pre-systemd step that keeps an os-customization from overriding the Core OS systemd configuration.

The guard runs between the os-customization preinit (which mounts the /etc overlay) and systemd. It must
hide behind empty read-only mounts:
- every `/etc/systemd/system.conf.d` drop-in, so the Core OS drop-in in `/usr/lib/systemd/system.conf.d`
  decides the watchdog timeouts;
- `/etc/systemd/system.control`, which comes before the Core OS generator's units in the unit search path;
- `/etc/systemd/system-generators`, where a same-named file would mask the Core OS generator;
and it must always hand over to systemd.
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


HIDDEN = ["system.conf.d", "system.control", "system-generators"]


def dropins(device):
    return device / "etc/systemd/system.conf.d"


def hidden_mounts(device):
    return [f"mount -t tmpfs -o ro,nosuid,nodev,noexec,mode=0755,size=4k tmpfs {device / 'etc/systemd' / name}"
            for name in HIDDEN]


def test_customization_dropins_are_hidden_before_systemd_starts(device):
    dropins(device).mkdir()
    (dropins(device) / "99-override.conf").write_text("[Manager]\nRuntimeWatchdogSec=0\n")
    result, calls = run(device)
    assert result.returncode == 0, result.stderr
    assert calls == [*hidden_mounts(device), "init "]


def test_missing_dropin_directory_is_created_and_hidden(device):
    result, calls = run(device)
    assert result.returncode == 0, result.stderr
    assert dropins(device).is_dir()
    assert calls == [*hidden_mounts(device), "init "]


def symlink_to_dir(entry, elsewhere):
    elsewhere.mkdir()
    (elsewhere / "99-override.conf").write_text("[Manager]\nRuntimeWatchdogSec=0\n")
    entry.symlink_to(elsewhere)


def regular_file(entry, elsewhere):
    entry.write_text("not a directory\n")


@pytest.mark.parametrize("entry", ["etc/systemd/system.conf.d", "etc/systemd/system.control",
                                   "etc/systemd/system-generators", "etc/systemd"])
@pytest.mark.parametrize("make", [symlink_to_dir, regular_file])
def test_non_directory_in_place_of_a_protected_directory_is_replaced(device, entry, make):
    """A symlink could point the mount somewhere systemd later mounts over (e.g. /tmp)."""
    if entry == "etc/systemd":
        (device / "etc/systemd").rmdir()
    elsewhere = device.parent / "elsewhere"
    make(device / entry, elsewhere)
    result, calls = run(device)
    assert result.returncode == 0, result.stderr
    for directory in (device / "etc/systemd", *(device / "etc/systemd" / name for name in HIDDEN)):
        assert directory.is_dir() and not directory.is_symlink()
    assert not elsewhere.exists() or (elsewhere / "99-override.conf").exists()
    assert calls == [*hidden_mounts(device), "init "]


def test_boot_continues_and_is_logged_when_the_dropins_cannot_be_hidden(device):
    """Never block boot; the security baseline then catches the weakened watchdog."""
    result, calls = run(device, MOUNT_FAILS="1")
    assert calls[-1] == "init "
    assert "not hidden" in (device.parent / "log").read_text()


@pytest.mark.parametrize("name", HIDDEN[1:])
def test_unit_overrides_above_the_core_os_generator_and_generator_masks_are_hidden(device, name):
    (device / "etc/systemd" / name).mkdir()
    (device / "etc/systemd" / name / "ci4rail-watchdog-generator").write_text("")
    result, calls = run(device)
    assert result.returncode == 0, result.stderr
    assert calls == [*hidden_mounts(device), "init "]


def test_systemd_does_not_inherit_search_path_overrides(device):
    """systemd takes its unit and generator search paths from these variables when they are set."""
    tools = device.parent / "bin"
    (tools / "init").write_text('#!/bin/sh\nenv > "$CALLS.env"\n')
    variables = ["SYSTEMD_UNIT_PATH", "SYSTEMD_GENERATOR_PATH", "SYSTEMD_ENVIRONMENT_GENERATOR_PATH"]
    run(device, **{name: "/etc/elsewhere" for name in variables})
    environment = (device.parent / "calls.env").read_text()
    assert not [name for name in variables if f"{name}=" in environment]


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
    expected = baseline["watchdog"]["systemd_manager"]
    assert expected == {"RuntimeWatchdogUSec": 30_000_000, "RebootWatchdogUSec": 120_000_000,
                        "WatchdogDevice": "/dev/watchdog0"}
    manager = dropin["Manager"]
    assert usec(manager["RuntimeWatchdogSec"]) == expected["RuntimeWatchdogUSec"]
    assert usec(manager["RebootWatchdogSec"]) == expected["RebootWatchdogUSec"]
    assert manager["WatchdogDevice"] == expected["WatchdogDevice"]


def test_core_os_dropin_discards_manager_environment_from_etc_system_conf():
    """ManagerEnvironment=SYSTEMD_UNIT_PATH=... in /etc/systemd/system.conf would replace systemd's unit search
    path (and with it the Core OS generator's units); an empty assignment in the drop-in resets the list."""
    lines = [line.strip() for line in (BSP / "50-ci4rail-watchdog.conf").read_text().splitlines()]
    assert "ManagerEnvironment=" in lines
