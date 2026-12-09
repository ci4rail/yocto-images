"""The boot-time writer of Mender's fallback config from the os-customization's connection settings."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = (ROOT / "cpu01-standard-image/src/meta-ci4rail-bsp/recipes-mender/"
          "mender-connection-settings/files/mender-connection-settings")
OS_CUSTOMIZATIONS = ROOT / "os-customizations"


@pytest.fixture
def device(tmp_path):
    (tmp_path / "etc").mkdir()
    (tmp_path / "data/mender").mkdir(parents=True)
    return tmp_path


def run(device):
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "--source", str(device / "etc/connection.json"),
         "--target", str(device / "data/mender/mender.conf"), "--flag", str(device / "run/enabled")],
        text=True, capture_output=True, timeout=30)


def source(device, content):
    (device / "etc/connection.json").write_text(
        content if isinstance(content, str) else json.dumps(content))


def target(device):
    return json.loads((device / "data/mender/mender.conf").read_text())


def enabled(device):
    return (device / "run/enabled").exists()


VALID = [
    {"ServerURL": "https://hosted.mender.io", "TenantToken": "token"},
    {"ServerURL": "https://mender.example.test"},
    {"Servers": [{"ServerURL": "https://a.example.test"}, {"ServerURL": "https://b.example.test"}],
     "TenantToken": "token"},
    {"ServerURL": "https://hosted.mender.io", "TenantToken": "token",
     "UpdatePollIntervalSeconds": 1800, "InventoryPollIntervalSeconds": 28800,
     "RetryPollIntervalSeconds": 300},
]


@pytest.mark.parametrize("settings", VALID)
def test_valid_settings_written_and_enabled(device, settings):
    source(device, settings)
    result = run(device)
    assert result.returncode == 0, result.stderr
    assert target(device) == settings
    assert enabled(device)
    assert (device / "data/mender/mender.conf").stat().st_mode & 0o777 == 0o600


def test_missing_source_disables_without_error(device):
    (device / "data/mender/mender.conf").write_text('{"TenantToken": "stale"}')
    result = run(device)
    assert result.returncode == 0, result.stderr
    assert target(device) == {}
    assert not enabled(device)


@pytest.mark.parametrize("content", ["{}", " {}\n"])
def test_empty_object_disables_without_error(device, content):
    source(device, content)
    result = run(device)
    assert result.returncode == 0, result.stderr
    assert target(device) == {}
    assert not enabled(device)


INVALID = [
    "{",
    "[]",
    '"https://hosted.mender.io"',
    '{"ServerURL": "https://a.test", "ServerURL": "https://b.test"}',
    '{"ServerURL": "https://a.test", "serverurl": "https://b.test"}',
    {"TenantToken": "token"},
    {"UpdatePollIntervalSeconds": 60},
    {"ServerURL": "https://a.test", "Servers": [{"ServerURL": "https://b.test"}]},
    {"ServerURL": "https://a.test", "ArtifactVerifyKeys": ["/data/attacker.pem"]},
    {"ServerURL": "https://a.test", "RootfsPartA": "/dev/attacker"},
    {"serverurl": "https://a.test"},
    {"ServerURL": ""},
    {"ServerURL": "hosted.mender.io"},
    {"ServerURL": 1},
    {"Servers": []},
    {"Servers": [{"ServerURL": "https://a.test", "Extra": 1}]},
    {"Servers": ["https://a.test"]},
    {"ServerURL": "https://a.test", "TenantToken": ""},
    {"ServerURL": "https://a.test", "TenantToken": 5},
    {"ServerURL": "https://a.test", "UpdatePollIntervalSeconds": 0},
    {"ServerURL": "https://a.test", "UpdatePollIntervalSeconds": "60"},
    {"ServerURL": "https://a.test", "UpdatePollIntervalSeconds": True},
    {"ServerURL": "https://a.test", "RetryPollIntervalSeconds": 1.5},
]


@pytest.mark.parametrize("content", INVALID)
def test_invalid_settings_disable_with_error(device, content):
    (device / "data/mender/mender.conf").write_text('{"TenantToken": "stale"}')
    (device / "run").mkdir()
    (device / "run/enabled").touch()
    source(device, content)
    result = run(device)
    assert result.returncode == 1
    assert "Mender server connection disabled" in result.stderr
    assert target(device) == {}
    assert not enabled(device)


def test_symlinked_source_rejected(device, tmp_path_factory):
    real = tmp_path_factory.mktemp("elsewhere") / "connection.json"
    real.write_text(json.dumps(VALID[0]))
    (device / "etc/connection.json").symlink_to(real)
    assert run(device).returncode == 1
    assert target(device) == {}
    assert not enabled(device)


def test_symlinked_target_replaced(device, tmp_path_factory):
    other = tmp_path_factory.mktemp("elsewhere") / "victim"
    other.write_text("keep")
    (device / "data/mender/mender.conf").symlink_to(other)
    source(device, VALID[0])
    assert run(device).returncode == 0
    assert not (device / "data/mender/mender.conf").is_symlink()
    assert target(device) == VALID[0]
    assert other.read_text() == "keep"


def test_unchanged_target_not_rewritten(device):
    source(device, VALID[0])
    assert run(device).returncode == 0
    path = device / "data/mender/mender.conf"
    os.utime(path, (1, 1))
    assert run(device).returncode == 0
    assert path.stat().st_mtime == 1


def test_removed_settings_disable_on_next_boot(device):
    source(device, VALID[0])
    assert run(device).returncode == 0 and enabled(device)
    (device / "etc/connection.json").unlink()
    assert run(device).returncode == 0
    assert target(device) == {}
    assert not enabled(device)


@pytest.mark.parametrize("payload", sorted(OS_CUSTOMIZATIONS.glob("*/etc/ci4rail/mender/connection.json")),
                         ids=lambda path: path.parts[-6])
def test_os_customization_payloads_are_accepted(device, payload):
    source(device, payload.read_text())
    result = run(device)
    assert result.returncode == 0, result.stderr
