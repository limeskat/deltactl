"""Doctor subsystem: network diagnostics, PLC health interpretation, and subnet hints."""

from __future__ import annotations

import asyncio
import datetime
import ipaddress
import platform
import re
import socket
import subprocess
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from deltactl.errors import DeltaValueError, UnknownModelCodeError
from deltactl.net_inventory import (
    AdapterInfo,
    NetworkSnapshot,
    choose_host_address,
    route_interface_for,
    safe_collect_network_snapshot,
    select_candidate_adapter,
)
from deltactl.profiles import decode_d1001, get_profile
from deltactl.transport import AsyncDeltaPLC, resolve_framer, validate_serial_settings


@dataclass
class CheckResult:
    """Individual diagnostic check result."""

    name: str
    status: str
    detail: str
    latency_ms: float | None = None

    def to_dict(self) -> dict[str, Any]:
        """Convert check result to dictionary matching JSON schema."""
        d: dict[str, Any] = {
            "name": self.name,
            "status": self.status,
            "detail": self.detail,
        }
        if self.latency_ms is not None:
            d["latency_ms"] = self.latency_ms
        return d


@dataclass
class DoctorReport:
    """Full doctor diagnostic report."""

    ts: str
    target: dict[str, Any] | None
    verdict: str
    checks: list[CheckResult]
    plc: dict[str, Any] | None
    hints: list[str]
    network: dict[str, Any] | None = None

    def exit_code(self, strict: bool = False) -> int:
        """Return process exit code based on report verdict."""
        if self.verdict == "FAIL":
            return 1
        if self.verdict == "WARN" and strict:
            return 1
        return 0

    def to_dict(self) -> dict[str, Any]:
        """Convert doctor report to dictionary matching JSON schema."""
        payload: dict[str, Any] = {
            "ts": self.ts,
            "target": self.target,
            "verdict": self.verdict,
            "checks": [c.to_dict() for c in self.checks],
            "plc": self.plc,
            "hints": list(self.hints),
        }
        if self.network is not None:
            payload["network"] = self.network
        return payload


def verdict(checks: Sequence[CheckResult], *, strict: bool = False) -> str:
    """Compute overall verdict from individual check results.

    FAIL > WARN > PASS. SKIP results are ignored.
    """
    statuses = {c.status for c in checks}
    if "FAIL" in statuses:
        return "FAIL"
    if "WARN" in statuses:
        return "WARN"
    return "PASS"


def plc_warnings(plc: dict[str, Any]) -> list[str]:
    """Inspect interpreted PLC diagnostic values and return warnings.

    Order: run, error, scan. Firmware (including 0x7C21) never produces a warning.
    """
    warnings: list[str] = []

    # 1. run mode
    if not plc.get("run", True):
        warnings.append("PLC is in STOP mode (M1000 is OFF)")

    # 2. error flag
    err = plc.get("error")
    if isinstance(err, dict) and err.get("flag", False):
        code = err.get("code", 0)
        warnings.append(f"PLC error flag active (M1067 ON, fault code {code})")

    # 3. scan time vs watchdog
    wdt_ms = plc.get("wdt_ms")
    scan_ms = plc.get("scan_ms")
    if isinstance(wdt_ms, (int, float)) and isinstance(scan_ms, dict):
        max_scan = scan_ms.get("max")
        if isinstance(max_scan, (int, float)) and max_scan >= 0.8 * wdt_ms:
            warnings.append(f"Max scan time ({max_scan} ms) >= 80% of watchdog ({wdt_ms} ms)")

    return warnings


def subnet_hints(
    target: str,
    interface: str,
    *,
    profile: str | None = None,
    host_ip: str | None = None,
    prefix: int = 24,
    system: str | None = None,
) -> list[str]:
    """Generate safe, copy-pasteable network configuration hints.

    The target must be an IPv4 literal; a hostname is never turned into a
    ``hostname/24`` subnet.  The primary hint is always the mutating
    ``deltactl net-setup`` command so the user gets planning, confirmation,
    snapshotting, verification, and ``--restore`` support.  Manual commands are
    included for operators who prefer to run them directly.
    """
    system_name = system or platform.system()
    try:
        target_ip = ipaddress.IPv4Address(target)
    except ValueError:
        return []
    if not 1 <= prefix <= 30:
        return []

    if host_ip is None:
        try:
            chosen = choose_host_address(target_ip, prefix, [])
        except (RuntimeError, ValueError):
            return []
        host_ip = str(chosen.ip)
    else:
        try:
            host_ip = str(ipaddress.IPv4Address(host_ip))
        except ValueError:
            return []

    network = ipaddress.IPv4Network(f"{target_ip}/{prefix}", strict=False)
    if ipaddress.IPv4Address(host_ip) not in network:
        return []
    mask = str(network.netmask)
    iface_arg = f' --interface "{interface}"' if interface else ""
    hints = [f"deltactl net-setup --host {target_ip}{iface_arg}"]

    if system_name == "Windows":
        if interface:
            hints.append(
                f'netsh interface ipv4 set address name="{interface}" '
                f"static {host_ip} {mask} gateway=none"
            )
        return hints

    if not interface:
        return hints
    if profile:
        profile_name = f"deltactl-plc-{interface}"
        hints.append(
            "nmcli connection add type ethernet "
            f"ifname {interface} con-name {profile_name} "
            f"ipv4.method manual ipv4.addresses {host_ip}/{prefix} "
            "ipv4.never-default yes ipv6.method ignore connection.autoconnect no"
        )
    else:
        hints.append(f"sudo ip addr replace {host_ip}/{prefix} dev {interface}")
    return hints


async def _probe_tcp(host: str, port: int, timeout: float) -> bool:
    """Test TCP port availability on a target host."""
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port),
            timeout=timeout,
        )
        try:
            writer.close()
            await writer.wait_closed()
        except OSError:
            pass
        return True
    except (OSError, asyncio.TimeoutError):
        return False
    except Exception:  # noqa: BLE001
        return False


async def scan_subnet(
    cidr: str,
    *,
    port: int = 502,
    timeout: float = 0.2,
    concurrency: int = 64,
) -> list[str]:
    """Scan a CIDR block for hosts with open TCP ports."""
    try:
        net = ipaddress.ip_network(cidr, strict=False)
        targets = [str(h) for h in net.hosts()] or [str(net.network_address)]
    except ValueError:
        return []

    sem = asyncio.Semaphore(concurrency)

    async def _worker(ip_str: str) -> str | None:
        async with sem:
            ok = await _probe_tcp(ip_str, port, timeout)
            if ok:
                return ip_str
            return None

    tasks = [_worker(ip_str) for ip_str in targets]
    results = await asyncio.gather(*tasks)
    found = [ip for ip in results if ip is not None]
    return sorted(found, key=lambda ip: ipaddress.ip_address(ip))


def _adapter_summary(adapter: AdapterInfo) -> str:
    """One compact adapter line for passive/active diagnostics."""
    addresses = ", ".join(adapter.ipv4_cidrs) or "no IPv4"
    dhcp = (
        "dhcp"
        if adapter.dhcp_enabled is True
        else "static"
        if adapter.dhcp_enabled is False
        else "dhcp?"
    )
    flags = []
    if adapter.is_default_route:
        flags.append("default route")
    if adapter.media == "wired" and adapter.is_physical:
        flags.append("wired")
    elif adapter.media == "wireless":
        flags.append("wireless")
    elif adapter.media == "virtual":
        flags.append("virtual")
    suffix = f" [{', '.join(flags)}]" if flags else ""
    return f"{adapter.name}: {adapter.status}, {addresses}, {dhcp}{suffix}"


def _check_interface_sync(
    target: str | None,
    snapshot: NetworkSnapshot | None = None,
) -> tuple[CheckResult, str | None]:
    """Check link state and the physical candidate separately from routing.

    ``Find-NetRoute`` / ``ip route get`` is used only to report the current
    route.  The candidate comes from physical-media and carrier inventory, so an
    off-subnet PLC does not produce a wireless adapter hint.
    """
    snap = snapshot if snapshot is not None else safe_collect_network_snapshot()
    system = snap.platform

    if target is None:
        if snap.error:
            return CheckResult("interface", "WARN", f"network inventory failed: {snap.error}"), None
        if not snap.adapters:
            return CheckResult("interface", "WARN", "no network adapters discovered"), None
        detail = "; ".join(_adapter_summary(adapter) for adapter in snap.adapters)
        return CheckResult("interface", "PASS", f"Adapters: {detail}"), None

    try:
        target_ip = ipaddress.IPv4Address(target)
    except ValueError:
        try:
            target_ip = ipaddress.IPv4Address(socket.gethostbyname(target))
        except (OSError, ValueError):
            return (
                CheckResult("interface", "SKIP", f"cannot resolve target {target!r}"),
                None,
            )

    if snap.error:
        return (
            CheckResult("interface", "WARN", f"network inventory failed: {snap.error}"),
            None,
        )

    route_dev = route_interface_for(str(target_ip), system=system)
    if target_ip.is_loopback:
        return (
            CheckResult(
                "interface",
                "PASS",
                f"Target {target_ip} is loopback; current route: {route_dev or 'loopback'}",
            ),
            route_dev,
        )
    selected, candidates, reason = select_candidate_adapter(snap.adapters, target_ip)

    if selected is not None:
        detail = (
            f"{selected.name} is {selected.status} ({selected.media}); "
            f"current route: {route_dev or 'unknown'}"
        )
        return CheckResult("interface", "PASS", detail), selected.name

    already_on_subnet = [
        adapter
        for adapter in snap.adapters
        if adapter.status == "up" and adapter.contains_ip(target_ip)
    ]
    if already_on_subnet:
        names = ", ".join(adapter.name for adapter in already_on_subnet)
        detail = (
            f"Target {target_ip} is inside local subnet on {names}; "
            f"current route: {route_dev or 'unknown'}"
        )
        return CheckResult("interface", "PASS", detail), route_dev

    if len(candidates) > 1:
        return CheckResult("interface", "WARN", reason), route_dev
    return CheckResult("interface", "WARN", reason), route_dev


def _check_address_sync(
    target: str | None,
    _detected_interface: str | None,
    snapshot: NetworkSnapshot | None = None,
) -> tuple[CheckResult, bool]:
    """Check whether *target* is inside any local IPv4 subnet.

    Returns ``(check, outside_subnets)``.  Repeated APIPA networks are removed
    from the passive display.  A routing-interface name is deliberately not
    used here; subnet containment is an address question, not a route question.
    """
    snap = snapshot if snapshot is not None else safe_collect_network_snapshot()
    if snap.error:
        return CheckResult("address", "SKIP", f"network inventory failed: {snap.error}"), False

    networks: list[ipaddress.IPv4Network] = []
    seen_networks: set[str] = set()
    for adapter in snap.adapters:
        for cidr in adapter.ipv4_cidrs:
            try:
                network = ipaddress.IPv4Network(cidr, strict=False)
            except ValueError:
                continue
            key = str(network)
            if key not in seen_networks:
                seen_networks.add(key)
                networks.append(network)

    if target is None:
        display = [str(network) for network in networks if not network.is_loopback]
        if display:
            return (
                CheckResult("address", "PASS", f"Local subnets: {', '.join(display)}"),
                False,
            )
        return CheckResult("address", "SKIP", "no local IPv4 subnets discovered"), False

    try:
        tgt_ip = ipaddress.ip_address(target)
    except ValueError:
        try:
            tgt_ip = ipaddress.ip_address(socket.gethostbyname(target))
        except (OSError, ValueError) as exc:
            return CheckResult("address", "SKIP", f"cannot resolve target: {exc}"), False
    if not isinstance(tgt_ip, ipaddress.IPv4Address):
        return CheckResult("address", "SKIP", f"target {tgt_ip} is not IPv4"), False

    src_ip = None
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect((str(tgt_ip), 80))
            src_ip = sock.getsockname()[0]
    except OSError:
        pass

    if not networks and not tgt_ip.is_loopback:
        return CheckResult("address", "SKIP", "no local IPv4 subnets discovered"), False

    in_local = tgt_ip.is_loopback or any(tgt_ip in network for network in networks)
    if in_local:
        detail = f"Target {tgt_ip} within local subnet"
        if src_ip:
            detail += f" (source IP {src_ip})"
        return CheckResult("address", "PASS", detail), False

    detail = f"Target {tgt_ip} is outside all local IPv4 subnets"
    if src_ip:
        detail += f" (source IP {src_ip})"
    return CheckResult("address", "WARN", detail), True


def _check_icmp_sync(target: str | None) -> CheckResult:
    """Run ICMP ping probes synchronously."""
    if target is None:
        return CheckResult("icmp", "SKIP", "no target host specified")

    is_windows = platform.system() == "Windows"
    if is_windows:
        cmd = ["ping", "-n", "3", "-w", "1000", target]
    else:
        cmd = ["ping", "-c", "3", "-i", "0.2", "-W", "1", target]

    try:
        res = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        return CheckResult("icmp", "SKIP", "ping binary not found")
    except subprocess.TimeoutExpired:
        return CheckResult("icmp", "WARN", "ping timed out (0/3 replies)")
    except OSError as e:
        return CheckResult("icmp", "SKIP", f"ping error: {e}")

    # Fallback if -i 0.2 was rejected by ping implementation
    if not is_windows and res.returncode == 2 and "-i" in cmd:
        try:
            cmd = ["ping", "-c", "3", "-W", "1", target]
            res = subprocess.run(
                cmd,
                check=False,
                capture_output=True,
                text=True,
                timeout=5,
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            return CheckResult("icmp", "WARN", "ping timed out (0/3 replies)")
        except (subprocess.SubprocessError, OSError) as e:
            return CheckResult("icmp", "SKIP", f"ping error: {e}")

    stdout = res.stdout
    received = 0
    m_recv = re.search(r"(\d+)\s+(?:packets\s+)?received", stdout, re.IGNORECASE)
    if not m_recv:
        m_recv = re.search(r"Received\s*=\s*(\d+)", stdout, re.IGNORECASE)
    if m_recv:
        received = int(m_recv.group(1))

    latency_ms: float | None = None
    m_lat = re.search(r"rtt min/avg/max/mdev = [\d.]+/([\d.]+)/", stdout)
    if not m_lat:
        m_lat = re.search(r"Average\s*=\s*(\d+)ms", stdout, re.IGNORECASE)
    if m_lat:
        try:
            latency_ms = float(m_lat.group(1))
        except ValueError:
            pass

    if received > 0:
        if latency_ms is not None:
            detail = f"{received}/3 replies, avg {latency_ms:.2f} ms"
        else:
            detail = f"{received}/3 replies"
        return CheckResult("icmp", "PASS", detail, latency_ms=latency_ms)
    return CheckResult("icmp", "WARN", "0/3 replies")


def _check_arp_sync(target: str | None = None) -> CheckResult:
    """Inspect local ARP/neighbor cache for Delta PLC MAC addresses."""
    delta_ouis = {"5C:8D:E5", "00:18:23", "00:06:6E", "20:F8:5E"}
    norm_ouis = {oui.lower().replace("-", ":") for oui in delta_ouis}

    if platform.system() == "Windows":
        cmd = ["arp", "-a"] + ([target] if target else [])
    else:
        cmd = ["ip", "neigh", "show"] + ([target] if target else [])
    try:
        res = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        try:
            res = subprocess.run(
                ["arp", "-a"] + ([target] if target else []),
                check=False,
                capture_output=True,
                text=True,
                timeout=5,
                stdin=subprocess.DEVNULL,
            )
        except (subprocess.SubprocessError, OSError):
            return CheckResult("arp", "SKIP", "ARP tool not available")
    except (subprocess.SubprocessError, OSError) as e:
        return CheckResult("arp", "SKIP", f"ARP check failed: {e}")

    stdout = res.stdout
    mac_pattern = re.compile(
        r"([0-9a-fA-F]{2}[:-][0-9a-fA-F]{2}[:-][0-9a-fA-F]{2}[:-]"
        r"[0-9a-fA-F]{2}[:-][0-9a-fA-F]{2}[:-][0-9a-fA-F]{2})"
    )
    matches: list[str] = []
    for line in stdout.splitlines():
        m = mac_pattern.search(line)
        if m:
            mac = m.group(1)
            mac_norm = mac.lower().replace("-", ":")
            if any(mac_norm.startswith(prefix) for prefix in norm_ouis):
                matches.append(line.strip())

    if matches:
        return CheckResult("arp", "PASS", f"Found Delta PLC: {'; '.join(matches)}")
    return CheckResult("arp", "PASS", "No Delta PLC MAC found in ARP cache")


def _get_nmcli_profile(interface: str) -> str | None:
    """Detect active NetworkManager connection profile name for an interface."""
    if platform.system() != "Linux":
        return None
    try:
        res = subprocess.run(
            ["nmcli", "-t", "-f", "NAME,DEVICE", "connection", "show", "--active"],
            check=False,
            capture_output=True,
            text=True,
            timeout=2,
            stdin=subprocess.DEVNULL,
        )
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                parts = line.split(":")
                if len(parts) >= 2 and parts[1].strip() == interface:
                    return parts[0].strip()
    except (subprocess.SubprocessError, OSError):
        pass
    return None


def _describe_exception(exc: BaseException) -> str:
    """Format Windows' empty ``TimeoutError()`` as something actionable."""
    name = type(exc).__name__
    errno = getattr(exc, "errno", None)
    text = str(exc) or "timed out or connection refused"
    if errno is not None:
        return f"{name} (errno={errno}): {text}"
    return f"{name}: {text}"


async def _check_tcp502(host: str, port: int, timeout: float) -> CheckResult:
    """Probe TCP port 502 connection status."""
    start = time.perf_counter()
    connect_timeout = min(3.0, timeout) if timeout > 0 else 3.0
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port),
            timeout=connect_timeout,
        )
        latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
        try:
            writer.close()
            await writer.wait_closed()
        except OSError:
            pass
        return CheckResult(
            "tcp502",
            "PASS",
            f"Connected to {host}:{port} in {latency_ms} ms",
            latency_ms=latency_ms,
        )
    except (OSError, asyncio.TimeoutError) as e:
        return CheckResult(
            "tcp502",
            "FAIL",
            f"Connection to {host}:{port} failed: {_describe_exception(e)}",
        )
    except Exception as e:  # noqa: BLE001
        return CheckResult(
            "tcp502",
            "FAIL",
            f"Connection to {host}:{port} failed: {_describe_exception(e)}",
        )


def _list_serial_ports() -> list[str]:
    """Enumerate available COM/serial ports via pyserial (empty if unavailable)."""
    try:
        from serial.tools.list_ports import comports  # type: ignore[import-untyped]

        return [str(port.device) for port in comports()]
    except Exception:  # noqa: BLE001 - pyserial missing or enumeration failed
        return []


def _is_serial_url(serial_port: str) -> bool:
    """True for loopback/virtual serial URLs that skip the OS port registry."""
    lowered = serial_port.strip().lower()
    return "://" in lowered or "nullmodem" in lowered or lowered.startswith("__pymodbus")


def _check_serial_port_sync(serial_port: str) -> CheckResult:
    """Verify a serial/COM port exists in the OS registry (URLs skipped)."""
    if _is_serial_url(serial_port):
        return CheckResult(
            "serial_port",
            "PASS",
            f"Serial endpoint {serial_port} is a loopback/virtual URL; registry check skipped",
        )
    try:
        from serial.tools.list_ports import comports  # type: ignore[import-untyped]
    except Exception as exc:  # noqa: BLE001
        return CheckResult(
            "serial_port",
            "FAIL",
            f"pyserial is required for serial/COM port support; install pyserial>=3.5 ({exc})",
        )
    try:
        devices = [str(port.device) for port in comports()]
    except Exception as exc:  # noqa: BLE001
        return CheckResult("serial_port", "WARN", f"could not enumerate serial ports: {exc}")
    wanted = serial_port.strip().lower()
    if any(device.lower() == wanted for device in devices):
        return CheckResult("serial_port", "PASS", f"Serial port {serial_port} found")
    available = ", ".join(devices) if devices else "none found"
    return CheckResult(
        "serial_port",
        "FAIL",
        f"Serial port {serial_port} not found (available: {available})",
    )


_SERIAL_HINTS = [
    (
        "Serial check failed: make sure the COM port is free (close WPLSoft/ISPSoft "
        "and other serial monitors that may hold the port)."
    ),
    (
        "Verify the serial settings match the PLC COM port: Delta DVP factory default "
        "is Modbus ASCII 9600 baud, 7 data bits, even parity, 1 stop bit (7E1); "
        "RTU setups commonly use 9600 8N1."
    ),
    (
        "Check RS-232/RS-485 wiring (TX/RX crossed, shield/common grounded) and "
        "RS-485 termination/biasing, and confirm the PLC station/unit ID."
    ),
]


async def _check_modbus_and_plc(
    host: str | None,
    port: int,
    unit: int,
    timeout: float,
    series: str = "auto",
    framer: str | None = None,
    *,
    serial_port: str | None = None,
    baudrate: int = 9600,
    bytesize: int | None = None,
    parity: str | None = None,
    stopbits: int = 1,
    handle_local_echo: bool = False,
) -> tuple[CheckResult, CheckResult, CheckResult, dict[str, Any] | None]:
    """Perform Modbus diagnostic reads and interpret PLC state."""
    start = time.perf_counter()
    tags = [
        "M1000",
        "M1067",
        "D1000",
        "D1001",
        "D1002",
        "D1010",
        "D1011",
        "D1012",
        "D1067",
        "D1121",
    ]
    try:
        async with AsyncDeltaPLC(
            host,
            port=port,
            serial_port=serial_port,
            baudrate=baudrate,
            bytesize=bytesize,
            parity=parity,
            stopbits=stopbits,
            handle_local_echo=handle_local_echo,
            unit=unit,
            timeout=timeout,
            framer=framer,
        ) as plc_client:
            data = await plc_client.read_many(tags)
        latency_ms = round((time.perf_counter() - start) * 1000.0, 2)

        raw_d1001 = int(data["D1001"])
        plc: dict[str, Any] = {
            "run": bool(data["M1000"]),
            "station_id": int(data["D1121"]),
            "firmware": f"0x{raw_d1001:04X}",
            "capacity_steps": int(data["D1002"]),
            "wdt_ms": int(data["D1000"]),
            "scan_ms": {
                "current": round(float(data["D1010"]) / 10.0, 1),
                "min": round(float(data["D1011"]) / 10.0, 1),
                "max": round(float(data["D1012"]) / 10.0, 1),
            },
            "error": {
                "flag": bool(data["M1067"]),
                "code": int(data["D1067"]),
            },
        }
        modbus_res = CheckResult(
            "modbus",
            "PASS",
            f"Read {len(tags)} diagnostic tags in {latency_ms} ms",
            latency_ms=latency_ms,
        )
        warns = plc_warnings(plc)
        mode_str = "RUN mode" if plc["run"] else "STOP mode"
        if warns:
            plc_res = CheckResult("plc", "WARN", "; ".join(warns))
        else:
            plc_res = CheckResult(
                "plc",
                "PASS",
                f"{mode_str}, station ID {plc['station_id']}, no faults, scan max {plc['scan_ms']['max']} ms / WDT {plc['wdt_ms']} ms",
            )

        try:
            det_profile, _fw = decode_d1001(raw_d1001)
            if series == "auto":
                model_res = CheckResult(
                    "model",
                    "PASS",
                    f"Detected model {det_profile.name} (firmware 0x{raw_d1001:04X})",
                )
            else:
                conf_profile = get_profile(series)
                if conf_profile == det_profile:
                    model_res = CheckResult(
                        "model",
                        "PASS",
                        f"Model matches configured {conf_profile.name} (firmware 0x{raw_d1001:04X})",
                    )
                else:
                    model_res = CheckResult(
                        "model",
                        "WARN",
                        f"Configured {conf_profile.name} differs from detected {det_profile.name} (firmware 0x{raw_d1001:04X})",
                    )
        except UnknownModelCodeError:
            model_res = CheckResult(
                "model",
                "WARN",
                f"Unrecognized model code (firmware 0x{raw_d1001:04X})",
            )
        except Exception as e:  # noqa: BLE001
            model_res = CheckResult(
                "model",
                "WARN",
                f"Model check failed: {e}",
            )

        return modbus_res, plc_res, model_res, plc
    except Exception as e:  # noqa: BLE001
        modbus_res = CheckResult("modbus", "FAIL", f"Modbus read error: {e}")
        plc_res = CheckResult("plc", "SKIP", "PLC check skipped due to Modbus failure")
        model_res = CheckResult("model", "SKIP", f"Model check skipped due to Modbus failure: {e}")
        return modbus_res, plc_res, model_res, None


def _resolve_ipv4(host: str) -> ipaddress.IPv4Address | None:
    try:
        return ipaddress.IPv4Address(host)
    except ValueError:
        try:
            return ipaddress.IPv4Address(socket.gethostbyname(host))
        except (OSError, ValueError):
            return None


def _subnet_hints_for_doctor(
    host: str,
    snapshot: NetworkSnapshot,
    hints: list[str],
) -> None:
    """Append remediation hints using the physical link candidate, not the route."""
    target_ip = _resolve_ipv4(host)
    if target_ip is None:
        hints.append(f"Cannot resolve {host!r} to IPv4; check the hostname/address.")
        return

    selected, candidates, reason = select_candidate_adapter(snapshot.adapters, target_ip)
    if selected is None:
        hints.append(f"Cannot choose a wired PLC adapter automatically: {reason}")
        if candidates:
            names = ", ".join(adapter.name for adapter in candidates)
            hints.append(f"Candidate adapters: {names}. Re-run with --interface <name>.")
        hints.append(
            f"After confirming the Ethernet cable, run: deltactl net-setup --host {target_ip}"
        )
        return

    try:
        host_address = choose_host_address(target_ip, 24, snapshot.adapters)
        host_ip = str(host_address.ip)
    except (RuntimeError, ValueError):
        host_ip = None
    profile = selected.nm_profile
    if profile is None and snapshot.platform == "Linux":
        profile = _get_nmcli_profile(selected.name)
    hints.extend(
        subnet_hints(
            str(target_ip),
            selected.name,
            profile=profile,
            host_ip=host_ip,
            prefix=24,
            system=snapshot.platform,
        )
    )


async def run_doctor(
    host: str | None = None,
    *,
    port: int = 502,
    serial_port: str | None = None,
    baudrate: int = 9600,
    bytesize: int | None = None,
    parity: str | None = None,
    stopbits: int = 1,
    handle_local_echo: bool = False,
    unit: int = 1,
    scan: str | None = None,
    strict: bool = False,
    timeout: float = 2.0,
    series: str = "auto",
    framer: str | None = None,
) -> DoctorReport:
    """Run system network and PLC diagnostics.

    One adapter inventory snapshot is collected per run.  Route lookup is used
    only for reporting; the physical candidate comes from link/media inventory.
    With ``serial_port`` the Ethernet-only checks are skipped and serial/COM
    checks run instead; with neither host nor serial port the run is passive
    (informational Ethernet checks plus a ``serial_ports`` enumeration).
    """
    host_clean = host.strip() if isinstance(host, str) and host.strip() else None
    if host is not None and host_clean is None and not isinstance(host, str):
        raise DeltaValueError(f"invalid host {host!r}: expected a non-empty string")
    serial_clean = (
        serial_port.strip() if isinstance(serial_port, str) and serial_port.strip() else None
    )
    if serial_port is not None and serial_clean is None and not isinstance(serial_port, str):
        raise DeltaValueError(f"invalid serial_port {serial_port!r}: expected a non-empty string")
    if host_clean is not None and serial_clean is not None:
        raise DeltaValueError(
            "host and serial_port are mutually exclusive: specify either host "
            "(Modbus TCP) or serial_port (serial COM), not both"
        )
    if serial_clean is not None and scan is not None:
        raise DeltaValueError("--scan cannot be used with serial_port (serial COM transport)")
    transport = "serial" if serial_clean is not None else "tcp"
    resolved_framer_raw = (
        framer if framer is not None else ("ascii" if transport == "serial" else "socket")
    )
    resolved_framer, _ = resolve_framer(resolved_framer_raw, transport=transport)
    baudrate_v, bytesize_v, parity_v, stopbits_v, local_echo_v = validate_serial_settings(
        resolved_framer,
        baudrate=baudrate,
        bytesize=bytesize,
        parity=parity,
        stopbits=stopbits,
        handle_local_echo=handle_local_echo,
    )
    ts = datetime.datetime.now().astimezone().isoformat(timespec="milliseconds")
    checks: list[CheckResult] = []
    hints: list[str] = []
    plc_dict: dict[str, Any] | None = None
    # Serial mode skips Ethernet-only checks, so no network snapshot is needed.
    snapshot = (
        await asyncio.to_thread(safe_collect_network_snapshot) if serial_clean is None else None
    )

    if serial_clean is not None:
        target_serial: dict[str, Any] = {
            "transport": "serial",
            "serial_port": serial_clean,
            "baudrate": baudrate_v,
            "bytesize": bytesize_v,
            "parity": parity_v,
            "stopbits": stopbits_v,
            "handle_local_echo": local_echo_v,
            "framer": resolved_framer,
            "unit": unit,
        }
        serial_res = await asyncio.to_thread(_check_serial_port_sync, serial_clean)
        checks.append(serial_res)
        if serial_res.status == "PASS":
            modbus_res, plc_res, model_res, plc_dict = await _check_modbus_and_plc(
                None,
                port,
                unit,
                timeout,
                series=series,
                framer=resolved_framer,
                serial_port=serial_clean,
                baudrate=baudrate_v,
                bytesize=bytesize_v,
                parity=parity_v,
                stopbits=stopbits_v,
                handle_local_echo=local_echo_v,
            )
            checks.append(modbus_res)
            checks.append(plc_res)
            checks.append(model_res)
            if modbus_res.status == "FAIL":
                hints.extend(_SERIAL_HINTS)
        else:
            checks.append(
                CheckResult(
                    "modbus", "SKIP", "Modbus check skipped because serial port check failed"
                )
            )
            checks.append(
                CheckResult("plc", "SKIP", "PLC check skipped because serial port check failed")
            )
            checks.append(
                CheckResult("model", "SKIP", "Model check skipped because serial port check failed")
            )
            hints.extend(_SERIAL_HINTS)
        return DoctorReport(
            ts=ts,
            target=target_serial,
            verdict=verdict(checks, strict=strict),
            checks=checks,
            plc=plc_dict,
            hints=hints,
            network=None,
        )

    assert snapshot is not None  # collected above for every non-serial mode
    if host_clean is None:
        # Passive mode: informational checks only
        iface_res, _ = await asyncio.to_thread(_check_interface_sync, None, snapshot)
        checks.append(iface_res)

        addr_res, _ = await asyncio.to_thread(_check_address_sync, None, None, snapshot)
        checks.append(addr_res)

        arp_res = await asyncio.to_thread(_check_arp_sync)
        checks.append(arp_res)

        ports_found = await asyncio.to_thread(_list_serial_ports)
        if ports_found:
            checks.append(
                CheckResult(
                    "serial_ports", "PASS", f"Available serial/COM ports: {', '.join(ports_found)}"
                )
            )
        else:
            checks.append(
                CheckResult(
                    "serial_ports",
                    "PASS",
                    "No serial/COM ports found (pyserial enumeration returned none)",
                )
            )

        if scan is not None:
            found = await scan_subnet(scan, port=port, timeout=0.2, concurrency=64)
            detail = (
                f"Discovered {len(found)} host(s): {', '.join(found)}"
                if found
                else f"No hosts responding on port {port}"
            )
            checks.append(CheckResult("scan", "PASS", detail))

        hints.append("Supply --host <ip> for Modbus/L7 checks.")
        hints.append("Supply --serial-port <COM> for serial Modbus checks.")
        return DoctorReport(
            ts=ts,
            target=None,
            verdict=verdict(checks, strict=strict),
            checks=checks,
            plc=None,
            hints=hints,
            network=snapshot.to_dict(),
        )

    # Host mode
    host = host_clean
    assert host is not None
    target = {"host": host, "port": port, "unit": unit}

    iface_res, dev = await asyncio.to_thread(_check_interface_sync, host, snapshot)
    checks.append(iface_res)

    addr_res, outside_subnets = await asyncio.to_thread(_check_address_sync, host, dev, snapshot)
    checks.append(addr_res)
    if outside_subnets:
        _subnet_hints_for_doctor(host, snapshot, hints)

    icmp_res = await asyncio.to_thread(_check_icmp_sync, host)
    checks.append(icmp_res)

    tcp_res = await _check_tcp502(host, port, timeout)
    checks.append(tcp_res)

    arp_res = await asyncio.to_thread(_check_arp_sync, str(_resolve_ipv4(host) or host))
    checks.append(arp_res)

    if tcp_res.status == "PASS":
        modbus_res, plc_res, model_res, plc_dict = await _check_modbus_and_plc(
            host, port, unit, timeout, series=series, framer=resolved_framer
        )
        checks.append(modbus_res)
        checks.append(plc_res)
        checks.append(model_res)
    else:
        checks.append(
            CheckResult(
                "modbus",
                "SKIP",
                "Modbus check skipped because TCP 502 connection failed",
            )
        )
        checks.append(
            CheckResult(
                "plc",
                "SKIP",
                "PLC check skipped because TCP 502 connection failed",
            )
        )
        checks.append(
            CheckResult(
                "model",
                "SKIP",
                "Model check skipped because TCP 502 connection failed",
            )
        )
        if icmp_res.status == "PASS":
            hints.append(
                "TCP 502 connection failed while ICMP ping succeeded: "
                "close WPLSoft/ISPSoft and power-cycle the PLC."
            )

    if scan is not None:
        found = await scan_subnet(scan, port=port, timeout=0.2, concurrency=64)
        detail = (
            f"Discovered {len(found)} host(s): {', '.join(found)}"
            if found
            else f"No hosts responding on port {port}"
        )
        checks.append(CheckResult("scan", "PASS", detail))

    v = verdict(checks, strict=strict)
    return DoctorReport(
        ts=ts,
        target=target,
        verdict=v,
        checks=checks,
        plc=plc_dict,
        hints=hints,
        network=snapshot.to_dict(),
    )
