# ModuCop OS Images

The Linux images for Ci4Rail ModuCop devices: an immutable Core OS, OTA updates through Mender, and customer-specific configuration on top of it.

## Language

**Core OS**:
The signed, read-only root filesystem image that is the same for every customer; it is replaced as a whole by an A/B update.
_Avoid_: base image, firmware

**os-customization**:
A versioned package of customer-specific `/etc` files laid over the **Core OS**, delivered and rolled back as its own update.
_Avoid_: profile (in product language), overlay, config package

**Factory layer**:
The **os-customization** installed in production that survives a factory reset; it lies below the **User customization**.
_Avoid_: default customization, factory customization

**User customization**:
The customer's **os-customization**; where it and the **Factory layer** ship the same file, the **User customization** wins.
_Avoid_: customer layer, active customization

**Mender client configuration**:
The Mender settings fixed at **Core OS** build time and enforced by the OTA installation protection, such as the artifact verification keys.
_Avoid_: mender config (ambiguous)

**Connection settings**:
The Mender settings that tie a device to a Mender server: server URL, tenant token and poll intervals. They are never part of the **Core OS**; only the **Factory layer** or the **User customization** supplies them.
_Avoid_: mender config (ambiguous), server config

**Hardware watchdog**:
The SoC timer that resets the device unless it is serviced in time. It is armed early in boot and stays armed until the next reset; no stage turns it off.
_Avoid_: wdog, watchdog daemon

**Reset reason**:
Why the device last restarted: `power-on` (power cycle or brown-out), `reboot` (an orderly reboot someone asked for), `critical-service` (an orderly reboot because a **Critical service** failed), `kernel-panic`, or `watchdog` (the **Hardware watchdog** expired because the system hung).
_Avoid_: boot reason, crash reason

**Critical service**:
A **Core OS** service the device cannot do its job without (OTA, the container runtime, networking, the core API server). If it hangs or keeps failing, the device resets instead of running on without it.
_Avoid_: essential service, system service (too broad)

**Health monitor**:
The **Core OS** service that checks the **Critical services** and reboots the device in an orderly way when one of them stops responding. It does not check the customer's application containers.
_Avoid_: watchdog daemon, supervisor, container health check
