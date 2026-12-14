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
