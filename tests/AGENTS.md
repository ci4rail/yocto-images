Pytest suite for ModuCop target integration tests and local harness unit tests.

All tests shall use pytest.

Hardware tests execute against CPU01 and CPU01Plus targets. CI uses closed devices with staging keys and `ci4rail/tdx-installer:14e89c2c`; the development installer `tdx-installer-dev:v3` is rejected for closed devices.

# Test environment

The target is connected to a test computer (TC) that is in the same network as the target and the development computer or ci runner.

The TC is a raspberry pi that has these connections to the target device:
- USB /dev/ttyUSBx to target console
- USB acting as a USB gadget - mass storage, used to provide the image file for flashing the target device
- USB acting as a master - to flash the device in recovery mode
- Tinkerforge Industrial Dual Relay Bricklet - Relay 0 for power control, Relay 1 for recovery mode

# Who executes the tests

Test shall be executable from the development computer (DC) and the test computer (TC).

# Device flashing

Unless `--skip-flash` is set, session setup converts the supplied TEZI tarball into a disk image with `scripts/make-gadget-image.sh`, transfers it to the TC, and runs the configured tdx-installer container. This erases target eMMC except fuses. After flashing, setup releases recovery, power cycles the target, and waits for SSH. A station lock prevents concurrent use.

# Tests

Hardware tests in `yocto_tests/test_functional.py` cover SSH password authentication; Docker login, BusyBox and Compose networking; gpsd access from a container and a 3D GNSS fix; ETH1 and ETH2 throughput; LTE connectivity; eMMC and removable SD card throughput; Wi-Fi throughput; serial loopback; and io4edge discovery and reachability. Tests for optional hardware use the station's `features` list and skip when the feature is absent. The SD card test is marked `destructive` and overwrites the configured removable card.

`yocto_tests/test_persistence.py` checks that a journal entry survives a target reboot, that journal rotation creates a new file, that `/var/log` uses at most 100 MB after rotation and reboot, and that the root filesystem has at least 10% available capacity. It also sends over 100 MB of random log input, verifies that the journal accepted each chunk, and checks that persistent journal data stays within 100 MB after rotation. The logging test reboots the shared target, so run hardware tests sequentially.

`yocto_tests/test_watchdog.py` (marker `watchdog`, ADR 0002) checks that systemd holds the Hardware watchdog, the Health monitor reports healthy, the Reset reason (result, Mender inventory, one journal line) and that a temporary factory-layer os-customization that tries to weaken the watchdog chain (systemd manager files, `/etc/sysctl.d`, masks and drop-ins of the watchdog-chain units, a mask of the Core OS generator, drop-ins of Critical services including `system.control`) leaves every setting of the baseline's `watchdog` section unchanged (two reboots). Its `destructive` tests reset the target on purpose (frozen PID 1, systemd no longer servicing the watchdog, sysrq crash, SIGSTOPped dockerd, orderly reboot, relay power cycle) and expect it back with Reset reason `watchdog`, `kernel-panic`, `critical-service docker.service`, `reboot` or `power-on` within the spec's timings; `test_update_breaking_a_critical_service_is_rolled_back` deploys a dedicated staging Core OS artifact with a broken Critical service (`--broken-core-os-artifact`, see `testcases.md`; skipped without) and expects the rollback. They are not run in CI: `-m "watchdog and destructive"`, sequentially. `yocto_tests/watchdog.py` reads the effective watchdog settings for both test files.

Hardware security tests in `yocto_tests/test_security.py` cover TCP and UDP attack surface against the baseline, Nmap vulnerability-script output, privileged network services, nftables egress counters, and malformed TCP/UDP traffic followed by an availability check. The checks use `config/security_baseline.yaml`; the Nmap test checks vulnerability strings rather than CVSS scores. `test_watchdog_baseline` checks the baseline's `watchdog` section (systemd manager watchdog, Hardware watchdog, kernel panic and lockup sysctls, watchdog-chain units, restart and start limit of the Critical services) and `test_systemd_overrides_of_the_watchdog_policy_are_hidden` the empty read-only `/etc/systemd/{system.conf.d,system.control,system-generators}`.

`yocto_tests/test_secure_boot.py` checks the closed staging state (dm-verity, read-only root). `yocto_tests/test_core_api_server.py::test_core_os_rejects_manipulated_fit` deploys CoreOS artifacts with a valid OTA signature but an unsigned or wrongly signed boot FIT (`yocto_tests/fit.py`) and expects failure and rollback; it runs in CI step 5 before the CoreOS update. `test_*_rejects_bad_ota_signature` deploys CoreOS, os-customization and application artifacts that are unsigned or signed with an unknown key and expect failure without install or reboot. `yocto_tests/test_profiles.py` verifies an installed profile (`--profile`): services, firewall, HTTPS, SNMPv3, internet reachability, the io4edge links (firewall open, avahi restricted to them), the Mender connection settings (`/data/mender/mender.conf` written from the payload's `etc/ci4rail/mender/connection.json`, Mender daemons running only with settings; for standalone, the `{}` overriding a temporary factory-layer `connection.json`, which costs two reboots), and for standalone the SSH restriction to the key users `moducop` and `ci4rail`, sudo with password, no serial console login and the end0 static fallback when DHCP fails. `yocto_tests/test_io4edge_update.py` (markers `hardware` and `profile`, so it runs in CI steps 2, 3 and 4) swaps the firmware of the station's `io4edge_update_device` (CPU01 microcontroller) between `fw_esp_cpu01uc_default` 1.1.0 and 1.1.1-rc.1 and back through the core API. The firmware repository is private and this one is public: never commit or bundle the packages; the test downloads them with the runner's authenticated `gh` (or reads `io4edge_firmware_dir`) and checks pinned SHA-256 hashes. `unit/test_profiles.py` covers profile merging, payloads and versioning; `unit/test_mender_connection_settings.py` the boot-time writer of the Mender connection settings (meta-ci4rail-bsp `mender-connection-settings`); `unit/test_health_monitor.py` the Health monitor (meta-ci4rail-bsp `recipes-core/health-monitor`): escalation (grace period, three failed probes in a row, which Critical service is named), the probes against fake `systemctl`/`docker`/`ctr`/`busctl`/`curl`, the health state read by `ci4rail-health-status` and naming the Critical service for the Reset reason; `unit/test_reset_reason.py` the Reset reason classifier and its breadcrumbs (meta-ci4rail-bsp `recipes-core/reset-reason`); `unit/test_systemd_conf_guard.py` the pre-systemd step that hides `/etc/systemd/{system.conf.d,system.control,system-generators}` and the Core OS manager drop-in; `unit/test_watchdog_generator.py` the Core OS generator that protects the watchdog-chain units and the Critical services' restart and start limit from `/etc`, and the kernel watchdog sysctls (meta-ci4rail-bsp `recipes-core/systemd-watchdog-policy`); `unit/test_bootfit_slots.py` the rootfs update module's slot handling and its commit gating on `ci4rail-health-status`; `unit/test_ota_protection.py` the OTA protection policy, including that the written fallback config passes it (needs `g++`, OpenSSL and nlohmann-json headers); `unit/test_io4edge_update.py` the io4edge test helpers.

`unit/test_harness.py` covers configuration and closed-device guards, shell quoting and sensitive output, station lock cleanup, network inventory parsing, nftables counters, package allowlisting, installer machine selection and timeout cleanup, power-cycle relay behavior, reflashed SSH host-key policy, and target login fallback with sudo. Unit tests do not require target hardware. `unit/test_oss_clearing_bundle.py` covers `scripts/create-oss-clearing-bundle.py` (attribution collection, source-header copyright scan, archiver fallback for empty SPDX source archives, copyright and source policy, preview/bundle output; needs `zstd`).

# Test setup configuration

Copy `config/station.example.yaml` to a local station configuration. It defines the platform, target and TC connections, image path, serial port, relay/brickd settings, optional hardware features, network and storage thresholds, SIM APN, Wi-Fi credentials, Docker credentials, and SSH credentials. Environment references in YAML are expanded on the pytest runner. Keep credentials outside committed files and CI artifacts.

Run through `run.sh` or a Python virtual environment. Hardware runs need `--station` and either `--image` or `image_file` in station configuration. Use `--skip-flash` to reuse an installed target. Run harness unit tests with `.venv/bin/python -m pytest unit`; `pytest.ini` selects hardware tests by default. Hardware tests share one target and must not run with pytest-xdist. See `README.md` for full setup and run instructions.

# Agreed implementation details

- Always run pytest in a Python virtual environment.
- Cover CPU01 and CPU01Plus standard images only.
- Open devices may use ci4rail/tdx-installer-dev:v3; closed devices need the
  signed installer bundle.
- On the development computer, use the current user's SSH configuration/key
  to access the TC. On the TC, run commands locally.
- CI publishes a pytest package as a GitHub artifact. The testfarm CI runner
  downloads it and acts as development computer (`tc.local: false`), driving the
  TC over SSH (`ci-run.sh`, `config/station-ci-*.yaml`).
- CI tests only run against closed devices with the staging signing material.
- Customer profiles (`config/profiles/*.yaml`, payloads in `../os-customizations/`)
  are installed with `--profile` through the core API during the test; the
  profile's `security_baseline` overrides the common baseline.
- A profile's `ssh_access` (user, test key, sudo password) is the fallback
  target login while that profile blocks the station's root login; the harness
  then runs target commands through sudo.
- TC system utilities are managed separately through Ansible. The TC user
  has Docker access without sudo and noninteractive sudo access.
- Keep the existing security baseline, performance thresholds and password
  authentication expectations.

- After successful flashing, power cycle the target before waiting for SSH;
  the installer's warm reboot is insufficient.
