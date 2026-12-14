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
