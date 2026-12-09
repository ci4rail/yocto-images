# Mender connection settings come only from an os-customization

The Core OS no longer contains any Mender connection settings (server URL, tenant token, poll intervals): a production image must not carry our tenant token, and each customer chooses their own server. An os-customization (factory layer or user customization) supplies them in `/etc/ci4rail/mender/connection.json`, and an image service rewrites `/data/mender/mender.conf` (Mender's fallback config) from it on every boot, before the Mender daemons start. Without valid settings the file is `{}` and the Mender server daemons stay stopped; local installs through the core API still work.

## Considered Options

- **Overlay `/etc/mender/mender.conf` from the customization.** Rejected: the OTA installation protection requires every non-connection field in that file to match the build-time value, so the customization would have to copy them and would fail validation whenever an OS release changes one.
- **Let the patched Mender client take the protected fields from the build-time policy, so `/etc/mender/mender.conf` holds only connection settings.** Rejected: it changes the security-relevant client patch for a configuration convenience.

## Consequences

- `/data/mender/mender.conf` is owned by the image; manual edits are lost at the next boot.
- Because os-customizations take effect at boot, new connection settings need a reboot.
