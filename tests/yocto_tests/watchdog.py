"""Effective watchdog settings on the target, compared with the `watchdog` section of the security baseline.

Used by test_security.py (every profile) and test_watchdog.py (with an os-customization that tries to override
them), so both check the same values from config/security_baseline.yaml.
"""
from .station import quote

HARDWARE_WATCHDOG = "/sys/class/watchdog/watchdog0"
WATCHDOG_PARAMETERS = "/sys/module/watchdog/parameters"


def manager_property(dut, name):
    """A property of systemd's manager object; integers for `t` (e.g. RuntimeWatchdogUSec), else strings."""
    output = dut.run("busctl get-property org.freedesktop.systemd1 /org/freedesktop/systemd1 "
                     f"org.freedesktop.systemd1.Manager {quote(name)}")
    kind, value = output.strip().split(" ", 1)
    return int(value) if kind == "t" else value.strip('"')


def unit_properties(dut, unit, names):
    """`systemctl show` values of the unit, as strings (time spans as systemctl prints them, e.g. 10min)."""
    output = dut.run(f"systemctl show {' '.join('-p ' + quote(n) for n in names)} {quote(unit)}")
    shown = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    return {name: shown.get(name) for name in names}


def read(dut, path):
    return dut.run(f"cat {quote(path)}", check=False).strip()


def strings(values):
    return {key: str(value) for key, value in values.items()}


def watchdog_differences(dut, expected):
    """Every setting of the baseline's `watchdog` section that the target does not have, as readable lines."""
    actual, wanted = {}, {}
    if "systemd_manager" in expected:
        wanted["systemd manager"] = expected["systemd_manager"]
        actual["systemd manager"] = {name: manager_property(dut, name) for name in expected["systemd_manager"]}
    if "hardware_watchdog" in expected:
        wanted["hardware watchdog"] = strings(expected["hardware_watchdog"])
        actual["hardware watchdog"] = {name: read(dut, f"{HARDWARE_WATCHDOG}/{name}")
                                       for name in expected["hardware_watchdog"]}
    if "kernel_watchdog_parameters" in expected:
        wanted["watchdog module"] = strings(expected["kernel_watchdog_parameters"])
        actual["watchdog module"] = {name: read(dut, f"{WATCHDOG_PARAMETERS}/{name}")
                                     for name in expected["kernel_watchdog_parameters"]}
    if "kernel_sysctls" in expected:
        wanted["sysctl"] = strings(expected["kernel_sysctls"])
        actual["sysctl"] = {name: dut.run(f"sysctl -n {quote(name)}", check=False).strip()
                            for name in expected["kernel_sysctls"]}
    for unit, properties in (expected.get("units") or {}).items():
        wanted[unit] = strings(properties)
        actual[unit] = unit_properties(dut, unit, list(properties))
    for service in expected.get("critical_services") or []:
        properties = strings(expected.get("critical_service_units") or {})
        wanted[service] = properties
        actual[service] = unit_properties(dut, service, list(properties))
    return [f"{group}: {name} is {actual[group][name]!r}, expected {value!r}"
            for group, values in wanted.items() for name, value in values.items()
            if actual[group][name] != value]
