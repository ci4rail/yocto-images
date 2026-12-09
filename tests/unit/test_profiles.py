"""Host-only checks of customer profiles: baselines, payloads and versioning."""
import json
from pathlib import Path
import shutil
import tarfile

import pytest
import yaml

from yocto_tests import profiles
from yocto_tests.customization import build_customization

COMMON = yaml.safe_load((Path(__file__).parents[1] / "config/security_baseline.yaml").read_text())["security_baseline"]


@pytest.mark.parametrize("name", profiles.profile_names())
def test_every_profile_loads_and_has_a_payload(name):
    profile = profiles.load_profile(name)
    assert (profiles.etc_dir(profile) / "ci4rail-profile").read_text().strip() == name


def test_unknown_profile_is_rejected():
    with pytest.raises(ValueError, match="Unknown profile"):
        profiles.load_profile("nope")


def test_merge_replaces_lists_and_null_and_merges_dicts():
    base = {"a": [1, 2], "b": {"x": 1, "y": 2}, "c": {"z": 1}}
    merged = profiles.merge(base, {"a": [3], "b": {"y": 5}, "c": None})
    assert merged == {"a": [3], "b": {"x": 1, "y": 5}, "c": None}
    assert base["a"] == [1, 2] and base["b"]["y"] == 2, "base must not be modified"


def test_without_profile_the_common_baseline_applies():
    assert profiles.effective_baseline(COMMON, None) == COMMON


def test_internet_connected_baseline():
    baseline = profiles.effective_baseline(COMMON, profiles.load_profile("internet-connected"))
    assert baseline["allowed_tcp_ports"] == [22]
    assert baseline["allowed_udp_ports"] == []
    assert baseline["egress_monitor"] is None
    assert baseline["abuse_test"]["tcp_iterations"] == COMMON["abuse_test"]["tcp_iterations"]
    assert "avahi-daemon" not in baseline["allowed_root_network_processes"]


def test_standalone_baseline_only_allows_ssh_https_snmp():
    baseline = profiles.effective_baseline(COMMON, profiles.load_profile("standalone"))
    assert baseline["allowed_tcp_ports"] == [22, 443]
    assert baseline["allowed_udp_ports"] == [161]
    assert baseline["egress_monitor"]["allowed_udp_dports"] == [53, 67, 123]
    assert baseline["egress_monitor"]["allowed_tcp_dports"] == [53]
    assert baseline["abuse_test"]["udp_ports"] == [161]


def test_standalone_snmp_credentials_match_customization():
    profile = profiles.load_profile("standalone")
    conf = (profiles.etc_dir(profile) / "snmp/snmpd.conf").read_text()
    cfg = profile["snmpv3"]
    assert (f'createUser {cfg["user"]} {cfg["auth_protocol"]} "{cfg["auth_passphrase"]}" '
            f'{cfg["priv_protocol"]} "{cfg["priv_passphrase"]}"') in conf
    assert f'rouser {cfg["user"]} priv' in conf
    assert "community" not in "\n".join(l for l in conf.splitlines() if not l.startswith("#"))


def test_standalone_firewall_matches_baseline():
    profile = profiles.load_profile("standalone")
    rules = (profiles.etc_dir(profile) / "nftables.conf").read_text()
    assert "tcp dport { 22, 443 } accept" in rules and "udp dport 161 accept" in rules
    assert rules.count("policy drop") == 2, "input and output default to drop"
    assert "tailscale" not in rules


def test_standalone_never_falls_back_to_public_dns():
    conf = (profiles.etc_dir(profiles.load_profile("standalone")) / "systemd/resolved.conf.d/10-no-fallback-dns.conf").read_text()
    assert "\nFallbackDNS=\n" in conf


def test_standalone_has_no_dns_driven_clients():
    etc = profiles.etc_dir(profiles.load_profile("standalone"))
    chrony = [l for l in (etc / "chrony.conf").read_text().splitlines() if l and not l.startswith("#")]
    assert not [l for l in chrony if l.split()[0] in ("server", "pool", "peer")], "NTP servers must not be names"
    assert "sourcedir /run/chrony-dhcp" in chrony
    # {} switches off Mender connection settings, also those of the factory layer.
    assert json.loads((etc / "ci4rail/mender/connection.json").read_text()) == {}


def test_stand_in_container_only_answers_on_root():
    assert "location = / {" in profiles.NGINX_CONF and "location / { return 404; }" in profiles.NGINX_CONF


def test_internet_connected_firewall_closes_ingress_and_opens_egress():
    profile = profiles.load_profile("internet-connected")
    rules = (profiles.etc_dir(profile) / "nftables.conf").read_text()
    assert "hook input" in rules and "hook output" not in rules
    assert 'iifname "tailscale0" tcp dport 22 accept' in rules
    assert "dport 443" not in rules


def test_payload_version_follows_content(tmp_path, monkeypatch):
    tree = tmp_path / "os-customizations/p/etc"
    tree.mkdir(parents=True)
    (tree / "f").write_text("one")
    monkeypatch.setattr(profiles, "CUSTOMIZATION_DIR", tmp_path / "os-customizations")
    profile = {"name": "p", "customization": "p"}
    first = profiles.payload_version(profile)
    assert profiles.payload_version(profile) == first
    (tree / "f").write_text("two")
    assert profiles.payload_version(profile) != first
    assert first.startswith("profile-p-")


@pytest.mark.parametrize("name", profiles.profile_names())
def test_customization_artifact_contains_payload(tmp_path, name):
    tool = shutil.which("mender-artifact")
    if not tool:
        pytest.skip("mender-artifact not installed")
    profile = profiles.load_profile(name)
    artifact = build_customization(tool, "profile-test", "moducop-cpu01", tmp_path, {},
                                   etc=profiles.etc_dir(profile))
    assert artifact.is_file()
    with tarfile.open(tmp_path / "customization.tar") as tar:
        names = tar.getnames()
    assert "manifest.json" in names and "etc/ci4rail-profile" in names


class FakeAPI:
    def __init__(self, station, current):
        self.current, self.deployed = current, []

    def wait_ready(self):
        pass

    def request(self, endpoint):
        return 200, {"current": self.current}

    def deploy(self, endpoint, artifact, expected):
        self.deployed.append((endpoint, expected))


class FakeDut:
    def __init__(self):
        self.commands = []

    def run(self, command, **kwargs):
        self.commands.append(command)
        return "device_type=moducop-cpu01\n"

    def put(self, source, destination):
        self.commands.append(f"put {destination}")


def test_ensure_profile_is_idempotent(tmp_path, monkeypatch):
    profile = profiles.load_profile("internet-connected")
    expected = {"name": "core-os-customization", "version": profiles.payload_version(profile)}
    api = FakeAPI(None, expected)
    monkeypatch.setattr(profiles, "CoreAPI", lambda station: api)
    station = type("S", (), {"dut": FakeDut(), "cfg": {}})()
    assert profiles.ensure_profile(station, profile, tmp_path) is False
    assert not api.deployed and not station.dut.commands


def test_ensure_profile_deploys_when_other_customization_is_installed(tmp_path, monkeypatch):
    if not shutil.which("mender-artifact"):
        pytest.skip("mender-artifact not installed")
    profile = profiles.load_profile("internet-connected")
    api = FakeAPI(None, {"name": "core-os-customization", "version": "profile-standalone-0"})
    monkeypatch.setattr(profiles, "CoreAPI", lambda station: api)
    station = type("S", (), {"dut": FakeDut(), "cfg": {}})()
    assert profiles.ensure_profile(station, profile, tmp_path) is True
    [(endpoint, expected)] = api.deployed
    assert endpoint == "/software/core-os-customization"
    assert expected["version"] == profiles.payload_version(profile)


@pytest.mark.parametrize("name, restores", [("default", True), ("internet-connected", True),
                                             ("standalone", False)])
def test_ensure_profile_restores_root_unless_the_profile_locks_it(tmp_path, monkeypatch, name, restores):
    """chpasswd's root lock stays in the state layer of /etc when standalone is removed."""
    profile = profiles.load_profile(name)
    dut = FakeDut()
    api = FakeAPI(None, {"name": "core-os-customization", "version": "profile-other-0"})
    api.deploy = lambda endpoint, artifact, expected: dut.commands.append("DEPLOY")
    monkeypatch.setattr(profiles, "CoreAPI", lambda station: api)
    monkeypatch.setattr(profiles, "artifact_tool", lambda cfg: "mender-artifact")
    monkeypatch.setattr(profiles, "build_customization", lambda *args, **kwargs: tmp_path / "c.mender")
    monkeypatch.setattr(profiles, "ensure_https_container", lambda *args: None)
    station = type("S", (), {"dut": dut, "cfg": {}})()
    assert profiles.ensure_profile(station, profile, tmp_path) is True
    restore = [i for i, c in enumerate(dut.commands)
               if "/run/rootfs-etc/shadow" in c and "chpasswd -e" in c]
    if restores:
        assert len(restore) == 1 and restore[0] < dut.commands.index("DEPLOY"), dut.commands
    else:
        assert not restore, dut.commands


def test_standalone_key_users_match_customization():
    import paramiko
    import subprocess
    profile = profiles.load_profile("standalone")
    access = profiles.ssh_access(profile)
    users = profiles.key_users(profile)
    assert [u["username"] for u in users] == ["moducop", "ci4rail"]
    etc = profiles.etc_dir(profile)
    for user in users:
        name = user["username"]
        key = paramiko.Ed25519Key.from_private_key_file(user["key_file"])
        authorized = (etc / "ssh/authorized_keys" / name).read_text()
        assert f"{key.get_name()} {key.get_base64()}" in authorized, name
        stored = (etc / "ci4rail/user-passwords" / name).read_text().strip()
        salt = stored.split("$")[2]
        computed = subprocess.run(["openssl", "passwd", "-6", "-salt", salt, user["sudo_password"]],
                                  check=True, capture_output=True, text=True).stdout.strip()
        assert computed == stored, name
        assert (etc / "sudoers.d" / name).read_text().splitlines()[-1] == f"{name} ALL=(ALL:ALL) ALL"
    # Each user has its own key.
    assert len({(etc / "ssh/authorized_keys" / u["username"]).read_text() for u in users}) == len(users)
    assert profiles.target_logins() == [access]


def test_standalone_locks_root():
    etc = profiles.etc_dir(profiles.load_profile("standalone"))
    assert (etc / "ci4rail/user-passwords/root").read_text().strip() == "!"


def test_standalone_payload_has_no_symlink_outside_etc():
    etc = profiles.etc_dir(profiles.load_profile("standalone"))
    for path in etc.rglob("*"):
        if path.is_symlink():
            target = (path.parent / path.readlink()).resolve()
            assert target.is_relative_to(etc.resolve()), f"{path} -> {path.readlink()}"


def test_payload_modes(tmp_path, monkeypatch):
    from yocto_tests import customization
    monkeypatch.setattr(customization, "artifact_command", lambda command: None)
    monkeypatch.setattr(customization, "sign_artifact", lambda *args: None)
    etc = profiles.etc_dir(profiles.load_profile("standalone"))
    customization.build_customization("mender-artifact", "v", "dev", tmp_path, {}, etc=etc)
    with tarfile.open(tmp_path / "customization.tar") as tar:
        members = {m.name: m for m in tar.getmembers()}
    assert all(m.uid == 0 and m.gid == 0 for m in members.values())
    assert all(not m.mode & 0o022 for m in members.values() if not m.issym())
    assert members["etc/ci4rail/user-passwords/moducop"].mode == 0o600
    assert members["etc/sudoers.d/moducop"].mode == 0o440
    assert members["etc/ci4rail/user-passwords/ci4rail"].mode == 0o600
    assert members["etc/ci4rail/user-passwords/root"].mode == 0o600
    assert members["etc/sudoers.d/ci4rail"].mode == 0o440
    assert members["etc/systemd/system/sysinit.target.wants/ci4rail-user-passwords.service"].issym()
    assert members["etc/NetworkManager/system-connections/end0.nmconnection"].mode == 0o600
    assert members["etc/snmp/snmpd.conf"].mode == 0o600
    assert members["etc/snmp"].mode & 0o777 == 0o755
    assert members["etc/systemd/system/multi-user.target.wants/ci4rail-end0-fallback.service"].issym()


def test_standalone_end0_fallback_matches_customization():
    import configparser
    profile = profiles.load_profile("standalone")
    etc = profiles.etc_dir(profile)
    conf = dict(line.split("=", 1) for line in
                (etc / "ci4rail/end0-fallback/end0-fallback.conf").read_text().splitlines()
                if line and not line.startswith("#"))
    fallback = profile["end0_fallback"]
    assert conf["FALLBACK_ADDRESS"] == fallback["address"]
    assert int(conf["FALLBACK_TIMEOUT"]) == fallback["timeout"]
    # The test's TC address is in the fallback subnet but not the fallback address itself.
    import ipaddress
    target, tc = ipaddress.ip_interface(fallback["address"]), ipaddress.ip_interface(fallback["tc_address"])
    assert tc.network == target.network and tc.ip != target.ip
    nm = configparser.ConfigParser(interpolation=None)
    nm.read_string((etc / "NetworkManager/system-connections/end0.nmconnection").read_text())
    assert nm["connection"]["interface-name"] == "end0"
    assert nm["ipv4"]["method"] == "auto"
    assert nm["ipv4"]["dhcp-timeout"] == "2147483647", "DHCP must keep trying while the fallback is used"
    assert "ci4rail-end0-fallback" in profile["services_active"]


def test_dhcp_ntp_servers_parses_chrony_sources():
    from yocto_tests.test_profiles import dhcp_ntp_servers

    class FakeHost:
        def run(self, command, timeout=60, check=True, input=None, secret=False):
            assert "/run/chrony-dhcp/*.sources" in command
            return "server 192.168.24.1 iburst\nserver 192.168.24.2 iburst\n\nEXIT=0"

    assert dhcp_ntp_servers(FakeHost()) == ["192.168.24.1", "192.168.24.2"]


IO4EDGE_LINKS = {"usb_io_ctrl"} | {f"usb_ext{n}" for n in range(1, 9)}


@pytest.mark.parametrize("name", ["internet-connected", "standalone"])
def test_profile_opens_the_io4edge_links_only(name):
    profile = profiles.load_profile(name)
    etc = profiles.etc_dir(profile)
    rules = (etc / "nftables.conf").read_text()
    # internet-connected has no output chain: egress is open.
    directions = ("iifname", "oifname") if "hook output" in rules else ("iifname",)
    for direction in directions:
        assert f'{direction} "usb_io_ctrl" accept' in rules
        assert f'{direction} "usb_ext*" accept' in rules
    conf = (etc / "avahi/avahi-daemon.conf").read_text().splitlines()
    allowed = next(line for line in conf if line.startswith("allow-interfaces="))
    assert set(allowed.split("=", 1)[1].split(",")) == IO4EDGE_LINKS
    assert "disable-publishing=yes" in conf
    assert not (etc / "systemd/system/avahi-daemon.service.d").exists()
    assert not (etc / "systemd/system/avahi-daemon.socket.d").exists()
    assert "avahi-daemon" in profile["services_active"]
    # mDNS must stay closed toward the LAN.
    baseline = profiles.effective_baseline(COMMON, profile)
    assert 5353 not in baseline["allowed_udp_ports"]
