# os-customizations

Example os-customization payloads (`<name>/etc/...`) for the customer profiles
that the test suite installs (`tests/config/profiles/<name>.yaml`):

- `default`: the Core OS baseline, nothing customized
- `internet-connected`: device with internet access, connected to a Mender server
- `standalone`: closed device without internet (see `standalone/README.md`)

## Mender connection settings

The Core OS contains no Mender server URL, tenant token or poll intervals. A
device connects to a Mender server only when an os-customization (the factory
layer or the user customization) provides
`etc/ci4rail/mender/connection.json`. If both provide it, the user
customization's file replaces the factory layer's file; the two are not merged.

The file is a JSON object with Mender's own property names. Only these are
allowed:

| Property | Value |
|---|---|
| `ServerURL` | server URL, e.g. `https://hosted.mender.io` |
| `Servers` | instead of `ServerURL`: `[{"ServerURL": "<url>"}, ...]` |
| `TenantToken` | the tenant token of your Mender organization |
| `UpdatePollIntervalSeconds`, `InventoryPollIntervalSeconds`, `RetryPollIntervalSeconds` | positive integers; Mender's defaults apply when omitted |

Exactly one of `ServerURL` and `Servers` is required:

```json
{
    "ServerURL": "https://hosted.mender.io",
    "TenantToken": "<your tenant token>"
}
```

`{}` means "no Mender server": use it to switch off connection settings that the
factory layer provides (as `standalone` does).

At every boot, `mender-connection-settings.service` writes the settings to
`/data/mender/mender.conf` (Mender's fallback config, owned by the image: manual
edits are lost) and starts `mender-authd`, `mender-updated` and `mender-connect`
only when they are valid. Without the file, with `{}` or with an invalid file it
writes `{}` and the daemons stay stopped; an invalid file is reported in
`journalctl -u mender-connection-settings`. Local updates through the core API
work in every case. New settings take effect at the next boot, like every
os-customization change.

The file holds the tenant token: package it with mode 0600. Replace the
placeholder token in `internet-connected/etc/ci4rail/mender/connection.json`
with your own.
