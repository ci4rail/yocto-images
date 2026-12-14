# Hardware watchdog armed in the SPL, never disarmed, and a healthy system before commit

To recover from a stuck device, the U-Boot SPL arms the **Hardware watchdog**. From then on no stage disarms it (kernel `WATCHDOG_NOWAYOUT`; systemd services it at runtime), including on -devtools images. Its settings belong to the **Core OS**, and an os-customization cannot weaken them. A **Health monitor** resets the device when a **Critical service** hangs. An A/B update is committed only once every Critical service is healthy, so hangs and broken services on the first boot after an update are rolled back.

## Considered Options

- **Arm the watchdog from the boot ROM with the `WDOG_ENABLE` eFuse.** Rejected: it gains only milliseconds over the SPL, cannot be undone, adds to per-device fusing, and would also be armed during ROM serial-download recovery (test farm, SD recovery), where it could reset the board in the middle of recovery.
- **Let os-customizations tune the watchdog and health timeouts.** Rejected: the watchdog is a safety function, like the Mender client configuration. A customization that switches it off would bring back the stuck devices it exists to prevent.
- **Fall back to the other slot after repeated resets of a committed rootfs.** Rejected: the other slot holds the previous release, so the Mender server's idea of the installed version, the os-customization and `/data` may no longer match it, and an aborted update can leave that slot half-written. Committing an update means "this slot is good"; making that statement trustworthy is the job of commit gating.

## Consequences

- A committed rootfs that keeps hanging stays in a reboot loop. Each boot is a window for Mender to deliver a fix.
- A debugger halt or a stopped userspace on -devtools resets the board unless the developer overrides the watchdog locally.
- The Mender bootcount is incremented only while `upgrade_available=1`, so watchdog resets count toward rollback only before commit.

## Addendum: how the systemd watchdog settings are protected (#159)

systemd services the **Hardware watchdog** with `RuntimeWatchdogSec=30s` and `RebootWatchdogSec=2min`, set in a **Core OS** drop-in in `/usr/lib/systemd/system.conf.d/` (dm-verity protected). systemd applies `/etc/systemd/system.conf` first and the drop-ins after it, so the main file cannot change these values; only a drop-in can. A small step between the os-customization preinit (which lays the customization over `/etc`) and systemd therefore mounts an empty read-only tmpfs over `/etc/systemd/system.conf.d`, replacing a symlink or file in its place first. That way no `/etc` drop-in reaches systemd, while a customization can still set other manager options in `/etc/systemd/system.conf`. The step runs from `/usr`, before systemd reads any configuration, and always hands over to systemd. The image build fails if the init chain is not as expected. The security baseline checks the effective values.

Rejected:

- **Kernel command line (`systemd.watchdog_sec=`).** systemd has a single key there that sets the runtime, reboot and kexec watchdog to the same value, so 30 s / 2 min can't be expressed. The command line also can't be changed by an update: U-Boot builds it from the persistent environment, and on closed devices it must match `required-bootargs` from the signed FIT.
- **Kernel bootconfig embedded in the signed FIT.** It could be updated over the air, but it has the same single-key limitation and hasn't been tried on hardware.
- **A drop-in in `/usr/lib/systemd/system.conf.d` on its own.** A `/etc` drop-in with the same name or a name that sorts later overrides it.
- **Enforcement inside `os-customization-preinit`.** Equivalent, but it lives in a separate generic repository that doesn't know about the watchdog policy, and it would need a patch carried in the BSP.
- **Rejecting such customizations at install time.** The os-customization manager would need a list of forbidden paths. Customizations already installed, the factory layer and the writable `/etc` state would still be able to override the values.
- **Re-applying the values over D-Bus from a service at runtime.** A unit can be masked or overridden from `/etc`.

Limits: this guards against configuration files, not against root code. Root code from a customization can still change the watchdog at runtime (D-Bus `RuntimeWatchdogUSec`, a drop-in in `/run/systemd/system.conf.d` followed by `daemon-reload`, or `fw_setenv` with an extra `systemd.watchdog_sec=` on non-secure devices). The kernel's `WATCHDOG_NOWAYOUT` limits the damage: if systemd stops servicing the watchdog, the device resets. Developers on -devtools override the watchdog in the same ways.

## Addendum: units, kernel settings and known limits (code review of #157)

The #159 protection covered only the systemd manager settings. `/etc` could still mask or override the units of the watchdog chain, take the restart and start limit away from the **Critical services**, and switch the kernel's panic and lockup settings off through `/etc/sysctl.d`. These are protected the same way, from the **Core OS**:

- **Units.** A Core OS generator, `ci4rail-watchdog-generator`, writes into `/run/systemd/generator.early`, which comes before `/etc/systemd/system` in systemd's unit search path. It copies the units of the watchdog chain there (`ci4rail-health-monitor`, `ci4rail-reset-reason`, `ci4rail-watchdog-sysctl`), so an `/etc` unit file or mask of the same name loses, and links them into their targets, so removing the wants link in `/etc` does nothing. It also places the Critical-service drop-in (restart, start limit) there. Drop-ins merge across all directories in file-name order, so no name of ours is guaranteed to come last; instead the generator shadows every `/etc` drop-in that applies to these units (a file of the same name in a higher directory wins): for the watchdog-chain units with an empty file, for the Critical services (and the shared `<prefix>-.service.d/` and `service.d/` directories) with a copy that lacks only the protected settings, so a customer's other settings, e.g. a proxy for dockerd, still apply. The pre-systemd step of #159 now also hides `/etc/systemd/system.control` (the only customizable directory above `generator.early`) and `/etc/systemd/system-generators` (a file there with the generator's name would mask it), and the Core OS manager drop-in resets `ManagerEnvironment=`, which could otherwise set `SYSTEMD_UNIT_PATH` or `SYSTEMD_GENERATOR_PATH` for systemd itself. Persistent `systemctl set-property` no longer works; `--runtime` does.
- **Kernel settings.** The kernel boots with the panic and lockup settings from Kconfig. `ci4rail-watchdog-sysctl.service`, a protected unit, applies them again right after `systemd-sysctl` has applied `/etc/sysctl.d`. A customer's other sysctls are untouched.
- **Restart=always, not restart-on-failure.** The spec asked for restart-on-failure. The upstream units of dockerd, containerd and the Mender daemons already use `Restart=always` (the core API server's own unit only restarts on abort), and a Critical service that exits cleanly is as gone as a crashed one: with restart-on-failure it would stay down until the **Health monitor** reboots the device minutes later. A daemon that exits cleanly five times in ten minutes counts toward the start limit and reboots the device, like a crash loop.
- The os-customization repository stays generic, but its commit gating calls the Core OS command `/usr/bin/ci4rail-health-status`. That is a query, not policy: it knows no watchdog values, and on a Core OS without the command there is no gating.

Residual risks and limits:

- Root code is still not guarded (see the #159 addendum): a customization's own services run as root and can stop or mask units at runtime, set sysctls, write to `/run/systemd/`, or start a unit that `Conflicts=` with the Health monitor.
- In the shared drop-in directories (`service.d/`, `ci4rail-.service.d/`, …) only the protected settings are removed. Other settings there, e.g. a condition or `ExecStartPre=`, would apply to every service, the watchdog-chain units included; such a customization breaks the whole system and is caught by commit gating rather than prevented.
- A Critical service itself can still be masked or replaced by an `/etc` unit file. The protected drop-ins still apply to a replacement; a masked or not-running Critical service fails its probes and the Health monitor reboots the device, so commit gating rolls that customization back.
- The `mender-updated` probe only sees whether its main process is stopped or a zombie (`T`, `Z`, `X`): the daemon has no IPC to ask. A deadlocked daemon that sleeps (`S`) passes the probe.
- An orderly reboot that hangs during shutdown and is forced through by `RebootWatchdogSec` is reported as `reboot` (or `critical-service <unit>` when the Health monitor asked for it), not `watchdog`: the orderly-shutdown marker is written when the shutdown starts and ranks above the hardware evidence, so that a stale PMIC watchdog bit cannot turn requested reboots into `watchdog`.
