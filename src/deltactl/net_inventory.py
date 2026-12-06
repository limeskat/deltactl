"""Cross-platform, link-driven network adapter inventory.

This module deliberately separates two questions that are easy to confuse:

* Which adapter is physically cabled to the PLC?  That is answered from link
  state and media type (``Get-NetAdapter`` on Windows, sysfs on Linux).
* Which adapter will the kernel use for a packet?  Route lookup answers that
  question, but it returns the default-route adapter for an off-subnet target.
  Route lookup is therefore used only for reporting and for excluding the
  default route from automatic candidate selection.

The inventory is intentionally dependency free: PowerShell CIM objects on
Windows, ``/sys/class/net`` plus ``ip -j`` and optional ``nmcli`` on Linux.
"""

from __future__ import annotations

import ipaddress
import json
import platform
import re
import shutil
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

__all__ = [
    "AdapterInfo",
    "MediaKind",
    "NetworkInventoryError",
    "NetworkSnapshot",
    "choose_host_address",
    "collect_network_snapshot",
    "parse_windows_inventory",
    "route_interface_for",
    "safe_collect_network_snapshot",
    "select_candidate_adapter",
]

MediaKind = Literal["wired", "wireless", "virtual", "loopback", "unknown"]


class NetworkInventoryError(RuntimeError):
    """Raised when the platform adapter inventory cannot be collected."""


@dataclass(frozen=True)
class AdapterInfo:
    """One network adapter as seen by the operating system."""

    name: str
    description: str = ""
    status: Literal["up", "down", "unknown"] = "unknown"
    media: MediaKind = "unknown"
    is_physical: bool = False
    mac: str | None = None
    speed_mbps: int | None = None
    ipv4_cidrs: tuple[str, ...] = ()
    manual_ipv4_cidrs: tuple[str, ...] = ()
    dhcp_enabled: bool | None = None
    is_default_route: bool = False
    gateway: str | None = None
    dns_servers: tuple[str, ...] = ()
    nm_profile: str | None = None
    nm_managed: bool = False
    raw_media_type: str | None = None
    interface_index: int | None = None
    address_states: tuple[tuple[str, str], ...] = ()

    def contains_ip(self, target: ipaddress.IPv4Address) -> bool:
        """Return True if *target* belongs to one of this adapter's IPv4 subnets."""
        for cidr in self.ipv4_cidrs:
            try:
                network = ipaddress.IPv4Interface(cidr).network
            except ValueError:
                continue
            if target in network:
                return True
        return False

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly representation."""
        return {
            "name": self.name,
            "description": self.description,
            "status": self.status,
            "media": self.media,
            "is_physical": self.is_physical,
            "mac": self.mac,
            "speed_mbps": self.speed_mbps,
            "ipv4": list(self.ipv4_cidrs),
            "manual_ipv4": list(self.manual_ipv4_cidrs),
            "dhcp_enabled": self.dhcp_enabled,
            "default_route": self.is_default_route,
            "gateway": self.gateway,
            "dns_servers": list(self.dns_servers),
            "nm_profile": self.nm_profile,
            "nm_managed": self.nm_managed,
            "raw_media_type": self.raw_media_type,
            "interface_index": self.interface_index,
            "address_states": dict(self.address_states),
        }


@dataclass(frozen=True)
class NetworkSnapshot:
    """Complete adapter inventory for one point in time."""

    adapters: tuple[AdapterInfo, ...]
    platform: str
    backend: str
    default_route_interfaces: tuple[str, ...] = ()
    error: str | None = None

    @property
    def physical_adapters(self) -> tuple[AdapterInfo, ...]:
        """Return physical adapters only."""
        return tuple(adapter for adapter in self.adapters if adapter.is_physical)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly representation for doctor reports."""
        return {
            "platform": self.platform,
            "backend": self.backend,
            "default_route_interfaces": list(self.default_route_interfaces),
            "error": self.error,
            "adapters": [adapter.to_dict() for adapter in self.adapters],
        }


# ---------------------------------------------------------------------------
# Windows inventory
# ---------------------------------------------------------------------------

_WINDOWS_INVENTORY_PS = r"""
$ErrorActionPreference = 'SilentlyContinue'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }
$phys = @(Get-NetAdapter -Physical | Select-Object Name, InterfaceIndex, InterfaceDescription, Status, LinkSpeed, MacAddress, PhysicalMediaType, Virtual)
$all  = @(Get-NetAdapter | Select-Object Name, InterfaceIndex, InterfaceDescription, Status, LinkSpeed, MacAddress, PhysicalMediaType, Virtual)
$ips  = @(Get-NetIPAddress -AddressFamily IPv4 | Select-Object InterfaceIndex, InterfaceAlias, IPAddress, PrefixLength, AddressState, PrefixOrigin)
$ifcs = @(Get-NetIPInterface -AddressFamily IPv4 | Select-Object InterfaceIndex, InterfaceAlias, Dhcp, InterfaceMetric, ConnectionState)
$defs = @(Get-NetRoute -AddressFamily IPv4 -DestinationPrefix '0.0.0.0/0' | Select-Object InterfaceIndex, InterfaceAlias, NextHop)
$dns  = @(Get-DnsClientServerAddress -AddressFamily IPv4 | Select-Object InterfaceIndex, ServerAddresses)
[PSCustomObject]@{
  physical = $phys
  adapters = $all
  ipv4     = $ips
  ipif     = $ifcs
  defaults = $defs
  dns      = $dns
} | ConvertTo-Json -Depth 6 -Compress
"""


def _as_list(value: Any) -> list[Any]:
    """Normalize PowerShell's single-object/array JSON ambiguity."""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _parse_speed_mbps(value: Any) -> int | None:
    """Parse ``100 Mbps`` / ``1 Gbps`` / ``2.5 Gbps`` into Mbps."""
    text = _as_text(value)
    if not text:
        return None
    match = re.search(r"([\d.]+)\s*([KMGT]?bps)", text, re.IGNORECASE)
    if not match:
        return None
    try:
        number = float(match.group(1))
    except ValueError:
        return None
    unit = match.group(2).lower()
    multiplier = {"bps": 1 / 1_000_000, "kbps": 0.001, "mbps": 1, "gbps": 1000, "tbps": 1_000_000}
    return round(number * multiplier.get(unit, 1))


def _normalize_status(value: Any) -> Literal["up", "down", "unknown"]:
    text = (_as_text(value) or "").lower()
    if text in {"up", "connected"}:
        return "up"
    if text in {"disconnected", "disabled", "not present", "down", "lower layer down"}:
        return "down"
    return "unknown"


_WINDOWS_ADDRESS_STATES = {
    0: "Invalid",
    1: "Tentative",
    2: "Duplicate",
    3: "Deprecated",
    4: "Preferred",
}
_WINDOWS_PREFIX_ORIGINS = {
    0: "Other",
    1: "Manual",
    2: "WellKnown",
    3: "Dhcp",
    4: "RouterAdvertisement",
}


def _enum_text(value: Any, mapping: dict[int, str]) -> str:
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return mapping.get(value, str(value))
    return (_as_text(value) or "").strip()


def _windows_media(raw_media: str | None, is_physical: bool, is_virtual: bool) -> MediaKind:
    text = (raw_media or "").lower()
    if "802.11" in text or "wireless" in text or "wi-fi" in text:
        return "wireless"
    if "802.3" in text:
        return "wired" if is_physical and not is_virtual else "virtual"
    return "unknown" if is_physical else "virtual"


def _index_or_name(item: dict[str, Any]) -> tuple[int | None, str | None]:
    return _as_int(item.get("InterfaceIndex")), _as_text(item.get("InterfaceAlias"))


def parse_windows_inventory(payload: str | dict[str, Any]) -> NetworkSnapshot:
    """Parse the single PowerShell inventory snapshot.

    Joins all tables by ``InterfaceIndex`` first and falls back to the interface
    alias.  Exposed for tests and for callers that already have a snapshot.
    """
    if isinstance(payload, str):
        try:
            data = json.loads(payload.lstrip("\ufeff"))
        except json.JSONDecodeError as exc:
            raise NetworkInventoryError(f"invalid PowerShell inventory JSON: {exc}") from exc
    else:
        data = payload
    if not isinstance(data, dict):
        raise NetworkInventoryError("PowerShell inventory did not return a JSON object")

    physical_rows = [row for row in _as_list(data.get("physical")) if isinstance(row, dict)]
    adapter_rows = [row for row in _as_list(data.get("adapters")) if isinstance(row, dict)]
    if not adapter_rows:
        adapter_rows = physical_rows
    if not adapter_rows:
        raise NetworkInventoryError("no network adapters were reported by PowerShell")

    physical_indices = {
        idx for row in physical_rows if (idx := _as_int(row.get("InterfaceIndex"))) is not None
    }
    physical_names = {
        name for row in physical_rows if (name := _as_text(row.get("Name"))) is not None
    }

    ipv4_by_index: dict[int, list[dict[str, Any]]] = {}
    ipv4_by_name: dict[str, list[dict[str, Any]]] = {}
    ipif_by_index: dict[int, dict[str, Any]] = {}
    ipif_by_name: dict[str, dict[str, Any]] = {}
    default_by_index: dict[int, dict[str, Any]] = {}
    default_by_name: dict[str, dict[str, Any]] = {}
    dns_by_index: dict[int, list[str]] = {}
    dns_by_name: dict[str, list[str]] = {}

    for row in _as_list(data.get("ipv4")):
        if not isinstance(row, dict):
            continue
        idx, name = _index_or_name(row)
        if idx is not None:
            ipv4_by_index.setdefault(idx, []).append(row)
        if name is not None:
            ipv4_by_name.setdefault(name, []).append(row)

    for row in _as_list(data.get("ipif")):
        if not isinstance(row, dict):
            continue
        idx, name = _index_or_name(row)
        if idx is not None:
            ipif_by_index[idx] = row
        if name is not None:
            ipif_by_name[name] = row

    for row in _as_list(data.get("defaults")):
        if not isinstance(row, dict):
            continue
        idx, name = _index_or_name(row)
        if idx is not None:
            default_by_index[idx] = row
        if name is not None:
            default_by_name[name] = row

    for row in _as_list(data.get("dns")):
        if not isinstance(row, dict):
            continue
        idx, name = _index_or_name(row)
        servers = [str(server) for server in _as_list(row.get("ServerAddresses")) if server]
        if idx is not None:
            dns_by_index[idx] = servers
        if name is not None:
            dns_by_name[name] = servers

    adapters: list[AdapterInfo] = []
    for row in adapter_rows:
        name = _as_text(row.get("Name")) or _as_text(row.get("InterfaceAlias"))
        if not name:
            continue
        idx = _as_int(row.get("InterfaceIndex"))
        raw_media = _as_text(row.get("PhysicalMediaType"))
        is_virtual = bool(row.get("Virtual", False))
        is_physical = (idx is not None and idx in physical_indices) or name in physical_names
        if not is_virtual and raw_media and "802." in raw_media.lower():
            # Older PowerShell builds omit -Physical rows occasionally.
            is_physical = True
        media = _windows_media(raw_media, is_physical, is_virtual)

        ip_rows = ipv4_by_index.get(idx, []) if idx is not None else []
        if not ip_rows:
            ip_rows = ipv4_by_name.get(name, [])
        cidrs: list[str] = []
        manual_cidrs: list[str] = []
        address_states: list[tuple[str, str]] = []
        for ip_row in ip_rows:
            ip_text = _as_text(ip_row.get("IPAddress"))
            prefix = _as_int(ip_row.get("PrefixLength"))
            state = _enum_text(ip_row.get("AddressState"), _WINDOWS_ADDRESS_STATES) or "Unknown"
            if not ip_text or prefix is None:
                continue
            try:
                cidr = str(ipaddress.IPv4Interface(f"{ip_text}/{prefix}"))
            except ValueError:
                continue
            address_states.append((ip_text, state))
            if state.lower() == "invalid":
                continue
            cidrs.append(cidr)
            origin = _enum_text(ip_row.get("PrefixOrigin"), _WINDOWS_PREFIX_ORIGINS)
            if origin.lower() == "manual":
                manual_cidrs.append(cidr)

        ipif = ipif_by_index.get(idx, {}) if idx is not None else {}
        if not ipif:
            ipif = ipif_by_name.get(name, {})
        dhcp_text = (_as_text(ipif.get("Dhcp")) or "").lower()
        dhcp_enabled: bool | None
        if dhcp_text in {"enabled", "1", "true"}:
            dhcp_enabled = True
        elif dhcp_text in {"disabled", "0", "false"}:
            dhcp_enabled = False
        else:
            dhcp_enabled = None

        default_row = default_by_index.get(idx, {}) if idx is not None else {}
        if not default_row:
            default_row = default_by_name.get(name, {})
        dns_servers = dns_by_index.get(idx, []) if idx is not None else []
        if not dns_servers:
            dns_servers = dns_by_name.get(name, [])

        adapters.append(
            AdapterInfo(
                name=name,
                description=_as_text(row.get("InterfaceDescription")) or "",
                status=_normalize_status(row.get("Status")),
                media=media,
                is_physical=is_physical,
                mac=_as_text(row.get("MacAddress")),
                speed_mbps=_parse_speed_mbps(row.get("LinkSpeed")),
                ipv4_cidrs=tuple(dict.fromkeys(cidrs)),
                manual_ipv4_cidrs=tuple(dict.fromkeys(manual_cidrs)),
                dhcp_enabled=dhcp_enabled,
                is_default_route=bool(default_row),
                gateway=_as_text(default_row.get("NextHop")),
                dns_servers=tuple(dict.fromkeys(dns_servers)),
                raw_media_type=raw_media,
                interface_index=idx,
                address_states=tuple(address_states),
            )
        )

    defaults: list[str] = []
    for row in _as_list(data.get("defaults")):
        if isinstance(row, dict):
            name = _as_text(row.get("InterfaceAlias")) or _as_text(row.get("Name"))
            if name and name not in defaults:
                defaults.append(name)
    return NetworkSnapshot(
        adapters=tuple(adapters),
        platform="Windows",
        backend="powershell",
        default_route_interfaces=tuple(defaults),
    )


def _run_powershell_json(script: str, *, timeout: float = 15.0) -> Any:
    """Run one non-interactive PowerShell command and parse its JSON output."""
    cmd = [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
        script,
    ]
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
        "stdin": subprocess.DEVNULL,
    }
    if platform.system() == "Windows":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = subprocess.run(cmd, check=False, **kwargs)
    except (OSError, subprocess.SubprocessError) as exc:
        raise NetworkInventoryError(f"PowerShell inventory failed: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise NetworkInventoryError(
            f"PowerShell inventory exited {result.returncode}: {detail or 'no output'}"
        )
    text = (result.stdout or "").strip()
    if not text:
        raise NetworkInventoryError("PowerShell inventory returned no output")
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise NetworkInventoryError(f"PowerShell inventory returned invalid JSON: {exc}") from exc


def _collect_windows() -> NetworkSnapshot:
    return parse_windows_inventory(_run_powershell_json(_WINDOWS_INVENTORY_PS))


# ---------------------------------------------------------------------------
# Linux inventory
# ---------------------------------------------------------------------------


def _read_sysfs(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def _run_json(argv: list[str], *, timeout: float = 5.0) -> Any:
    try:
        result = subprocess.run(
            argv,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise NetworkInventoryError(f"{argv[0]} failed: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise NetworkInventoryError(
            f"{argv[0]} exited {result.returncode}: {detail or 'no output'}"
        )
    try:
        return json.loads(result.stdout or "null")
    except json.JSONDecodeError as exc:
        raise NetworkInventoryError(f"{argv[0]} returned invalid JSON: {exc}") from exc


def _classify_linux_media(ifname: str, net_dir: Path) -> tuple[MediaKind, bool]:
    """Classify one Linux interface from sysfs.

    ``type == 1`` is ARPHRD_ETHER.  A ``device`` symlink distinguishes a real
    PCIe/USB Ethernet port from bridges, veth pairs, WireGuard, and tunnels.
    """
    if ifname == "lo" or _read_sysfs(net_dir / "type") == "772":
        return "loopback", False
    if (net_dir / "wireless").exists() or (net_dir / "phy80211").exists():
        return "wireless", (net_dir / "device").exists()

    is_phys = (net_dir / "device").exists()
    devtype = ""
    uevent = _read_sysfs(net_dir / "uevent") or ""
    for line in uevent.splitlines():
        if line.startswith("DEVTYPE="):
            devtype = line.split("=", 1)[1].strip().lower()
            break
    if devtype in {"wlan", "wwan"}:
        return "wireless", is_phys
    if devtype in {"bridge", "vlan", "bond", "veth", "tun", "tap", "wireguard", "dummy"}:
        return "virtual", False
    if is_phys and _read_sysfs(net_dir / "type") == "1":
        return "wired", True
    return "virtual", False


def _linux_status(net_dir: Path) -> Literal["up", "down", "unknown"]:
    carrier = _read_sysfs(net_dir / "carrier")
    if carrier == "1":
        return "up"
    if carrier == "0":
        return "down"
    operstate = (_read_sysfs(net_dir / "operstate") or "").lower()
    if operstate == "up":
        return "up"
    if operstate in {"down", "lowerlayerdown"}:
        return "down"
    return "unknown"


def _split_nmcli(line: str) -> list[str]:
    """Split nmcli terse output, honouring backslash-escaped colons."""
    fields: list[str] = []
    current: list[str] = []
    escaped = False
    for char in line:
        if escaped:
            current.append(char)
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == ":":
            fields.append("".join(current))
            current = []
        else:
            current.append(char)
    fields.append("".join(current))
    return fields


def _collect_nmcli() -> dict[str, dict[str, str]]:
    """Return ``{device: {type,state,connection}}`` when NetworkManager exists."""
    if not shutil.which("nmcli"):
        return {}
    try:
        result = subprocess.run(
            ["nmcli", "-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "dev", "status"],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if result.returncode != 0:
        return {}
    devices: dict[str, dict[str, str]] = {}
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        fields = _split_nmcli(line)
        if len(fields) < 4:
            continue
        device, dev_type, state, connection = fields[:4]
        if not device:
            continue
        devices[device] = {"type": dev_type, "state": state, "connection": connection}
    return devices


def _parse_ip_addr_json(data: Any) -> dict[str, list[str]]:
    """Extract ``{ifname: [cidr, ...]}`` from ``ip -j -4 addr show``."""
    addresses: dict[str, list[str]] = {}
    for link in _as_list(data):
        if not isinstance(link, dict):
            continue
        ifname = _as_text(link.get("ifname"))
        if not ifname:
            continue
        for info in _as_list(link.get("addr_info")):
            if not isinstance(info, dict):
                continue
            if (_as_text(info.get("family")) or "inet").lower() != "inet":
                continue
            local = _as_text(info.get("local"))
            prefix = _as_int(info.get("prefixlen"))
            if not local or prefix is None:
                continue
            try:
                cidr = str(ipaddress.IPv4Interface(f"{local}/{prefix}"))
            except ValueError:
                continue
            addresses.setdefault(ifname, []).append(cidr)
    return addresses


def _parse_ip_route_json(data: Any) -> tuple[list[str], dict[str, str]]:
    """Extract default-route interface names and gateways from ``ip -j route``."""
    interfaces: list[str] = []
    gateways: dict[str, str] = {}
    for route in _as_list(data):
        if not isinstance(route, dict):
            continue
        dev = _as_text(route.get("dev"))
        if not dev:
            continue
        if dev not in interfaces:
            interfaces.append(dev)
        gateway = _as_text(route.get("gateway"))
        if gateway:
            gateways.setdefault(dev, gateway)
    return interfaces, gateways


def _linux_addr_fallback() -> dict[str, list[str]]:
    """Fallback for old iproute2 that lacks ``-j``."""
    try:
        result = subprocess.run(
            ["ip", "-o", "-4", "addr", "show"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise NetworkInventoryError(f"ip addr failed: {exc}") from exc
    if result.returncode != 0:
        raise NetworkInventoryError(f"ip addr exited {result.returncode}")
    addresses: dict[str, list[str]] = {}
    for line in result.stdout.splitlines():
        match = re.match(r"^\d+:\s+(\S+)\s+inet\s+(\d+\.\d+\.\d+\.\d+/\d+)", line)
        if match:
            addresses.setdefault(match.group(1), []).append(match.group(2))
    return addresses


def _linux_route_fallback() -> tuple[list[str], dict[str, str]]:
    try:
        result = subprocess.run(
            ["ip", "route", "show", "default"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return [], {}
    interfaces: list[str] = []
    gateways: dict[str, str] = {}
    for line in result.stdout.splitlines():
        match = re.search(r"\bdev\s+(\S+)", line)
        if not match:
            continue
        dev = match.group(1)
        if dev not in interfaces:
            interfaces.append(dev)
        gateway = re.search(r"\bvia\s+(\S+)", line)
        if gateway:
            gateways.setdefault(dev, gateway.group(1))
    return interfaces, gateways


def _collect_linux(root: Path | None = None) -> NetworkSnapshot:
    net_root = root or Path("/sys/class/net")
    if not net_root.is_dir():
        raise NetworkInventoryError(f"{net_root} does not exist")

    try:
        addr_json = _run_json(["ip", "-j", "-4", "addr", "show"])
        addresses = _parse_ip_addr_json(addr_json)
    except NetworkInventoryError:
        addresses = _linux_addr_fallback()

    try:
        route_json = _run_json(["ip", "-j", "route", "show", "default"])
        defaults, gateways = _parse_ip_route_json(route_json)
    except NetworkInventoryError:
        defaults, gateways = _linux_route_fallback()

    nm_devices = _collect_nmcli()
    adapters: list[AdapterInfo] = []
    for ifname in sorted(
        (entry.name for entry in net_root.iterdir() if entry.is_dir()), key=lambda value: value
    ):
        net_dir = net_root / ifname
        media, is_physical = _classify_linux_media(ifname, net_dir)
        mac = _read_sysfs(net_dir / "address")
        speed_text = _read_sysfs(net_dir / "speed")
        speed_mbps: int | None = None
        if speed_text is not None:
            try:
                speed_value = int(speed_text)
                if speed_value > 0:
                    speed_mbps = speed_value
            except ValueError:
                pass
        ifindex = _as_int(_read_sysfs(net_dir / "ifindex"))
        nm = nm_devices.get(ifname, {})
        nm_state = (nm.get("state") or "").lower()
        nm_managed = bool(nm) and nm_state not in {"unmanaged", "unavailable"}
        nm_profile = nm.get("connection") or None
        if nm_profile in {"--", ""}:
            nm_profile = None
        uevent = _read_sysfs(net_dir / "device" / "uevent") or ""
        description = ""
        for line in uevent.splitlines():
            if line.startswith("DRIVER="):
                description = line.split("=", 1)[1].strip()
                break

        adapters.append(
            AdapterInfo(
                name=ifname,
                description=description,
                status=_linux_status(net_dir),
                media=media,
                is_physical=is_physical,
                mac=mac if mac and mac != "00:00:00:00:00:00" else None,
                speed_mbps=speed_mbps,
                ipv4_cidrs=tuple(dict.fromkeys(addresses.get(ifname, []))),
                manual_ipv4_cidrs=(),
                # Linux does not expose DHCP-vs-static consistently through
                # sysfs; NetworkManager profile state is captured separately.
                dhcp_enabled=None,
                is_default_route=ifname in defaults,
                gateway=gateways.get(ifname),
                dns_servers=(),
                nm_profile=nm_profile,
                nm_managed=nm_managed,
                raw_media_type=nm.get("type") or None,
                interface_index=ifindex,
            )
        )

    return NetworkSnapshot(
        adapters=tuple(adapters),
        platform="Linux",
        backend="sysfs+iproute2",
        default_route_interfaces=tuple(defaults),
    )


# ---------------------------------------------------------------------------
# Public collection and selection
# ---------------------------------------------------------------------------


def collect_network_snapshot(system: str | None = None) -> NetworkSnapshot:
    """Collect one adapter snapshot for the current platform.

    Raises :class:`NetworkInventoryError` if the platform is unsupported or the
    OS inventory cannot be read.
    """
    system_name = system or platform.system()
    if system_name == "Windows":
        return _collect_windows()
    if system_name == "Linux":
        return _collect_linux()
    raise NetworkInventoryError(f"network inventory is not implemented for {system_name}")


def safe_collect_network_snapshot(system: str | None = None) -> NetworkSnapshot:
    """Collect a snapshot and represent enumeration failure as data.

    Doctor must never crash because PowerShell or ``ip`` is unavailable; the
    error becomes a WARN check instead.
    """
    system_name = system or platform.system()
    try:
        return collect_network_snapshot(system_name)
    except Exception as exc:  # noqa: BLE001 - surfaced as diagnostics
        return NetworkSnapshot(
            adapters=(),
            platform=system_name,
            backend="unavailable",
            error=f"{type(exc).__name__}: {exc}",
        )


def _coerce_ipv4(value: ipaddress.IPv4Address | str) -> ipaddress.IPv4Address:
    if isinstance(value, ipaddress.IPv4Address):
        return value
    return ipaddress.IPv4Address(value)


def select_candidate_adapter(
    adapters: Iterable[AdapterInfo],
    target_ip: ipaddress.IPv4Address | str,
    explicit_interface: str | None = None,
) -> tuple[AdapterInfo | None, list[AdapterInfo], str]:
    """Select the physical wired link that should carry the PLC subnet.

    Returns ``(selected, candidates, reason)``.  An explicit interface is
    honoured after existence/link validation.  Otherwise this function never
    guesses between multiple adapters and never chooses wireless, virtual,
    loopback, disconnected, or default-route links.
    """
    target = _coerce_ipv4(target_ip)
    adapter_list = list(adapters)

    if target.is_loopback:
        return None, [], f"Target {target} is a loopback address; no Ethernet setup is needed"

    if explicit_interface is not None:
        match = next(
            (a for a in adapter_list if a.name == explicit_interface),
            None,
        )
        if match is None:
            match = next(
                (a for a in adapter_list if a.name.casefold() == explicit_interface.casefold()),
                None,
            )
        if match is None:
            names = ", ".join(a.name for a in adapter_list) or "none"
            return None, [], f"Interface {explicit_interface!r} not found (available: {names})"
        if match.status != "up":
            return (
                None,
                [match],
                f"Interface {match.name!r} has no link carrier (status={match.status})",
            )
        if match.contains_ip(target):
            return (
                None,
                [match],
                (
                    f"Target {target} is already inside a local subnet on {match.name!r}; "
                    "no host-side subnet change is needed"
                ),
            )
        return match, [match], "explicit"

    already_on_subnet = [
        adapter
        for adapter in adapter_list
        if adapter.status == "up" and adapter.contains_ip(target)
    ]
    if already_on_subnet:
        names = ", ".join(adapter.name for adapter in already_on_subnet)
        return (
            None,
            already_on_subnet,
            f"Target {target} is already inside a local subnet on: {names}",
        )

    wired_up = [
        adapter
        for adapter in adapter_list
        if adapter.is_physical and adapter.media == "wired" and adapter.status == "up"
    ]
    candidates = [adapter for adapter in wired_up if not adapter.is_default_route]
    if len(candidates) == 1:
        return candidates[0], candidates, "unique_wired_candidate"
    if not candidates:
        if wired_up:
            names = ", ".join(adapter.name for adapter in wired_up)
            return (
                None,
                [],
                "Only wired link(s) carry the default route; pass --interface to confirm: " + names,
            )
        return (
            None,
            [],
            (
                "No eligible up physical wired adapter found. "
                "Check the Ethernet cable, or pass --interface explicitly."
            ),
        )
    names = ", ".join(adapter.name for adapter in candidates)
    return None, candidates, f"Multiple up wired adapters found; pass --interface: {names}"


def _preferred_host_octets(network: ipaddress.IPv4Network) -> list[ipaddress.IPv4Address]:
    """Return a bounded preference list, avoiding the common gateway address .1."""
    base = int(network.network_address)
    last = network.prefixlen == 24
    preferred: list[ipaddress.IPv4Address] = []
    if last:
        for octet in (250, 249, 251, 248, 252, 247, 253, 246, 254, 242, 241, 240):
            preferred.append(ipaddress.IPv4Address(base + octet))
    # Descending high hosts are least likely to be gateways or DHCP pool members.
    first = int(network.network_address) + 1
    final = int(network.broadcast_address) - 1
    for value in range(final, max(first - 1, final - 1024), -1):
        preferred.append(ipaddress.IPv4Address(value))
    for value in range(first, min(final, first + 1024) + 1):
        preferred.append(ipaddress.IPv4Address(value))
    return preferred


def choose_host_address(
    target_ip: ipaddress.IPv4Address | str,
    prefix: int,
    adapters: Iterable[AdapterInfo],
    explicit_address: str | None = None,
    *,
    reserved: Iterable[ipaddress.IPv4Address | str] = (),
    is_unavailable: Callable[[ipaddress.IPv4Address], bool] | None = None,
) -> ipaddress.IPv4Interface:
    """Choose a free host address in *target*'s subnet.

    Defaults to ``.250`` for a /24, then ``.249``, ``.251`` and nearby hosts.
    The target itself, network/broadcast addresses, addresses on any local
    adapter, and optional extra reservations are never returned.
    """
    if not 1 <= prefix <= 30:
        raise ValueError(f"Prefix length must be between 1 and 30, got /{prefix}")

    target = _coerce_ipv4(target_ip)
    network = ipaddress.IPv4Network(f"{target}/{prefix}", strict=False)
    local_ips: set[ipaddress.IPv4Address] = set()
    for adapter in adapters:
        for cidr in adapter.ipv4_cidrs:
            try:
                local_ips.add(ipaddress.IPv4Interface(cidr).ip)
            except ValueError:
                continue
    forbidden = local_ips | {target, network.network_address, network.broadcast_address}
    for value in reserved:
        address = ipaddress.ip_address(value)
        if isinstance(address, ipaddress.IPv4Address):
            forbidden.add(address)

    if explicit_address is not None:
        address = ipaddress.ip_address(explicit_address)
        if not isinstance(address, ipaddress.IPv4Address):
            raise ValueError(f"{address} is not an IPv4 address")
        if address not in network:
            raise ValueError(f"{address} is not in target subnet {network}")
        if address in forbidden:
            raise ValueError(
                f"{address} conflicts with the target, a network/broadcast address, "
                "or an existing local address"
            )
        if is_unavailable is not None and is_unavailable(address):
            raise ValueError(f"{address} is already answering on the network")
        return ipaddress.IPv4Interface(f"{address}/{prefix}")

    seen: set[ipaddress.IPv4Address] = set()
    for address in _preferred_host_octets(network):
        if address in seen:
            continue
        seen.add(address)
        if address in forbidden:
            continue
        if address.packed[-1] == 1:
            # .1 is commonly a gateway on adjacent bench networks.
            continue
        if is_unavailable is not None and is_unavailable(address):
            continue
        return ipaddress.IPv4Interface(f"{address}/{prefix}")

    raise RuntimeError(f"No free host address available in {network}")


def route_interface_for(
    target: str,
    *,
    system: str | None = None,
    timeout: float = 10.0,
) -> str | None:
    """Return the interface the kernel currently routes *target* through.

    This is a reporting/exclusion helper only.  For an off-subnet target it
    returns the default-route adapter, which is exactly why it must never be
    used as the physical link candidate.
    """
    system_name = system or platform.system()
    if system_name == "Windows":
        script = (
            "& { param($addr) Find-NetRoute -RemoteIPAddress $addr "
            "| Select-Object -First 1 -ExpandProperty InterfaceAlias }"
        )
        cmd = [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            script,
            target,
        ]
        kwargs: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "timeout": timeout,
            "stdin": subprocess.DEVNULL,
        }
        if platform.system() == "Windows":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            result = subprocess.run(cmd, check=False, **kwargs)
        except (OSError, subprocess.SubprocessError):
            return None
        if result.returncode != 0:
            return None
        for line in result.stdout.splitlines():
            if line.strip():
                return line.strip()
        return None

    if system_name == "Linux":
        try:
            data = _run_json(["ip", "-j", "route", "get", target], timeout=timeout)
            for route in _as_list(data):
                if isinstance(route, dict):
                    dev = _as_text(route.get("dev"))
                    if dev:
                        return dev
        except NetworkInventoryError:
            pass
        try:
            result = subprocess.run(
                ["ip", "route", "get", target],
                check=False,
                capture_output=True,
                text=True,
                timeout=timeout,
                stdin=subprocess.DEVNULL,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        match = re.search(r"\bdev\s+(\S+)", result.stdout or "")
        return match.group(1) if match else None

    return None
