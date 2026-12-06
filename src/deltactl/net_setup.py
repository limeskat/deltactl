"""Plan, apply, verify, and restore host-side direct-PLC network changes.

The engine is deliberately conservative:

* it selects a **physical wired link**, never the default-route adapter;
* it snapshots the previous DHCP/static state before mutating anything;
* it never assigns a gateway or DNS server on the PLC link;
* it records what it changed so ``--restore`` can put the adapter back;
* it verifies the PLC with read-only probes and never writes PLC memory.

Windows uses ``netsh`` with UAC elevation; Linux prefers a dedicated
NetworkManager profile and falls back to runtime ``ip addr`` configuration.
"""

from __future__ import annotations

import asyncio
import datetime
import ipaddress
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Any

from deltactl import config as config_module
from deltactl.doctor import (
    CheckResult,
    _check_icmp_sync,
    _check_modbus_and_plc,
    _check_tcp502,
    _probe_tcp,
)
from deltactl.net_inventory import (
    AdapterInfo,
    NetworkSnapshot,
    choose_host_address,
    safe_collect_network_snapshot,
    select_candidate_adapter,
)

__all__ = [
    "ElevationError",
    "FixPlan",
    "FixResult",
    "LinuxIprouteDriver",
    "LinuxNmcliDriver",
    "NetSetupError",
    "NetSetupUsageError",
    "PreviousState",
    "RestoreResult",
    "WindowsNetDriver",
    "apply_fix_plan",
    "build_fix_plan",
    "format_plan",
    "make_driver",
    "plc_already_reachable",
    "resolve_target",
    "restore_last_fix",
    "verify_plan",
]

# ---------------------------------------------------------------------------
# errors and data model
# ---------------------------------------------------------------------------


class NetSetupError(RuntimeError):
    """Operational failure while preparing, applying, or restoring a fix."""

    exit_code = 1


class NetSetupUsageError(NetSetupError):
    """Bad arguments or an ambiguous adapter selection (CLI exit code 2)."""

    exit_code = 2


class ElevationError(NetSetupError):
    """The change needs administrative rights that are not available."""


@dataclass(frozen=True)
class PreviousState:
    """Adapter state captured before the tool changes anything."""

    dhcp: bool | None = None
    addresses: tuple[str, ...] = ()
    gateway: str | None = None
    dns: tuple[str, ...] = ()
    nm_profile: str | None = None
    nm_managed: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly record."""
        return {
            "dhcp": self.dhcp,
            "addresses": list(self.addresses),
            "gateway": self.gateway,
            "dns": list(self.dns),
            "nm_profile": self.nm_profile,
            "nm_managed": self.nm_managed,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PreviousState:
        """Rebuild a snapshot from a config record."""
        addresses = data.get("addresses") or []
        dns = data.get("dns") or []
        if isinstance(addresses, str):
            addresses = [addresses]
        if isinstance(dns, str):
            dns = [dns]
        return cls(
            dhcp=data.get("dhcp") if isinstance(data.get("dhcp"), bool) else None,
            addresses=tuple(str(value) for value in addresses),
            gateway=str(data["gateway"]) if data.get("gateway") else None,
            dns=tuple(str(value) for value in dns),
            nm_profile=str(data["nm_profile"]) if data.get("nm_profile") else None,
            nm_managed=bool(data.get("nm_managed", False)),
        )


@dataclass(frozen=True)
class FixPlan:
    """A fully validated, human-reviewable network change."""

    target: str
    port: int
    unit: int
    timeout: float
    adapter: AdapterInfo
    host_address: ipaddress.IPv4Interface
    previous: PreviousState
    system: str
    backend: str
    reason: str
    persist: bool = False
    runtime_only: bool = False
    nm_profile: str | None = None
    warnings: tuple[str, ...] = ()
    apply_commands: tuple[tuple[str, ...], ...] = ()
    restore_commands: tuple[tuple[str, ...], ...] = ()

    @property
    def interface(self) -> str:
        """Selected adapter name."""
        return self.adapter.name

    @property
    def prefix(self) -> int:
        """Selected prefix length."""
        return self.host_address.network.prefixlen

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly plan."""
        return {
            "target": self.target,
            "port": self.port,
            "unit": self.unit,
            "interface": self.interface,
            "adapter": self.adapter.to_dict(),
            "host_address": str(self.host_address),
            "prefix": self.prefix,
            "backend": self.backend,
            "reason": self.reason,
            "persist": self.persist,
            "runtime_only": self.runtime_only,
            "nm_profile": self.nm_profile,
            "previous": self.previous.to_dict(),
            "warnings": list(self.warnings),
            "apply_commands": [_format_argv(argv) for argv in self.apply_commands],
            "restore_commands": [_format_argv(argv) for argv in self.restore_commands],
        }


@dataclass
class FixResult:
    """Outcome of applying a :class:`FixPlan`."""

    ok: bool
    applied: bool
    restored: bool
    message: str
    plan: FixPlan | None = None
    record: dict[str, Any] | None = None
    verification: dict[str, Any] | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly result."""
        payload: dict[str, Any] = {
            "ok": self.ok,
            "applied": self.applied,
            "restored": self.restored,
            "message": self.message,
        }
        if self.plan is not None:
            payload["plan"] = self.plan.to_dict()
        if self.record is not None:
            payload["record"] = self.record
        if self.verification is not None:
            payload["verification"] = self.verification
        if self.error is not None:
            payload["error"] = self.error
        return payload


@dataclass
class RestoreResult:
    """Outcome of restoring a recorded change."""

    ok: bool
    restored: bool
    message: str
    record: dict[str, Any] | None = None
    commands: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly result."""
        return {
            "ok": self.ok,
            "restored": self.restored,
            "message": self.message,
            "record": self.record,
            "commands": list(self.commands),
        }


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------


def _format_argv(argv: tuple[str, ...] | list[str]) -> str:
    if sys.platform == "win32":
        return subprocess.list2cmdline(list(argv))
    import shlex

    return shlex.join(argv)


def _now() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _mask(prefix: int) -> str:
    return str(ipaddress.IPv4Network(f"0.0.0.0/{prefix}").netmask)


def _normalize_system(system: str | None = None) -> str:
    name = system or platform.system()
    if name in {"Windows", "Linux"}:
        return name
    raise NetSetupError(f"network setup is not implemented for {name}")


def _parse_prefix(prefix: int) -> int:
    if not 1 <= prefix <= 30:
        raise NetSetupUsageError(f"--prefix must be between 1 and 30, got {prefix}")
    return prefix


def resolve_target(host: str) -> str:
    """Resolve a hostname to one IPv4 literal; reject IPv6-only targets."""
    text = host.strip()
    try:
        return str(ipaddress.IPv4Address(text))
    except ValueError:
        pass
    try:
        return socket.gethostbyname(text)
    except OSError as exc:
        raise NetSetupUsageError(f"cannot resolve target {host!r} to IPv4: {exc}") from exc


def _ping_in_use(address: ipaddress.IPv4Address) -> bool:
    """Best-effort collision probe for an address we are about to assign."""
    system = platform.system()
    if system == "Windows":
        cmd = ["ping", "-n", "1", "-w", "300", str(address)]
    else:
        cmd = ["ping", "-c", "1", "-W", "1", str(address)]
    try:
        result = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            timeout=2,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if result.returncode != 0:
        return False
    text = (result.stdout or "").lower()
    return "ttl=" in text or "bytes from" in text


def _adapter_previous_state(adapter: AdapterInfo) -> PreviousState:
    addresses = adapter.manual_ipv4_cidrs
    if not addresses:
        addresses = tuple(cidr for cidr in adapter.ipv4_cidrs if not cidr.startswith("169.254."))
    return PreviousState(
        dhcp=adapter.dhcp_enabled,
        addresses=addresses,
        gateway=adapter.gateway,
        dns=adapter.dns_servers,
        nm_profile=adapter.nm_profile,
        nm_managed=adapter.nm_managed,
    )


def _safe_profile_name(interface: str) -> str:
    cleaned = "".join(char if char.isalnum() or char in "-_." else "-" for char in interface)
    return f"deltactl-plc-{cleaned}"


def _windows_apply_commands(
    interface: str, address: ipaddress.IPv4Interface
) -> tuple[tuple[str, ...], ...]:
    return (
        (
            "netsh",
            "interface",
            "ipv4",
            "set",
            "address",
            f"name={interface}",
            "source=static",
            f"address={address.ip}",
            f"mask={_mask(address.network.prefixlen)}",
            "gateway=none",
        ),
    )


def _windows_restore_commands(
    interface: str, previous: PreviousState
) -> tuple[tuple[str, ...], ...]:
    if previous.dhcp is True or not previous.addresses:
        # Do not follow this with ``ipconfig /renew``: on a direct link with no
        # DHCP server it blocks for minutes waiting for a lease. Windows starts
        # DHCP and falls back to APIPA on its own once the mode changes.
        return (
            (
                "netsh",
                "interface",
                "ipv4",
                "set",
                "address",
                f"name={interface}",
                "source=dhcp",
            ),
        )

    commands: list[tuple[str, ...]] = []
    first = previous.addresses[0]
    try:
        first_iface = ipaddress.IPv4Interface(first)
    except ValueError:
        return (
            (
                "netsh",
                "interface",
                "ipv4",
                "set",
                "address",
                f"name={interface}",
                "source=dhcp",
            ),
        )
    set_argv = [
        "netsh",
        "interface",
        "ipv4",
        "set",
        "address",
        f"name={interface}",
        "source=static",
        f"address={first_iface.ip}",
        f"mask={_mask(first_iface.network.prefixlen)}",
    ]
    if previous.gateway:
        set_argv.append(f"gateway={previous.gateway}")
    else:
        set_argv.append("gateway=none")
    commands.append(tuple(set_argv))
    for cidr in previous.addresses[1:]:
        try:
            iface = ipaddress.IPv4Interface(cidr)
        except ValueError:
            continue
        commands.append(
            (
                "netsh",
                "interface",
                "ipv4",
                "add",
                "address",
                f"name={interface}",
                str(iface.ip),
                _mask(iface.network.prefixlen),
            )
        )
    if previous.dns:
        commands.append(
            (
                "netsh",
                "interface",
                "ipv4",
                "set",
                "dns",
                f"name={interface}",
                "static",
                previous.dns[0],
            )
        )
        for index, server in enumerate(previous.dns[1:], start=2):
            commands.append(
                (
                    "netsh",
                    "interface",
                    "ipv4",
                    "add",
                    "dns",
                    f"name={interface}",
                    server,
                    f"index={index}",
                )
            )
    return tuple(commands)


def _nmcli_apply_commands(
    interface: str, profile: str, address: ipaddress.IPv4Interface, persist: bool
) -> tuple[tuple[str, ...], ...]:
    return (
        (
            "nmcli",
            "connection",
            "add",
            "type",
            "ethernet",
            "ifname",
            interface,
            "con-name",
            profile,
            "ipv4.method",
            "manual",
            "ipv4.addresses",
            str(address),
            "ipv4.never-default",
            "yes",
            "ipv6.method",
            "ignore",
            "connection.autoconnect",
            "yes" if persist else "no",
        ),
        ("nmcli", "connection", "up", profile),
    )


def _nmcli_restore_commands(
    interface: str, profile: str, previous: PreviousState
) -> tuple[tuple[str, ...], ...]:
    commands: list[tuple[str, ...]] = [("nmcli", "connection", "delete", profile)]
    if previous.nm_profile and previous.nm_profile != profile:
        commands.append(("nmcli", "connection", "up", previous.nm_profile))
    else:
        commands.append(("nmcli", "device", "connect", interface))
    return tuple(commands)


def _iproute_apply_commands(
    interface: str, address: ipaddress.IPv4Interface
) -> tuple[tuple[str, ...], ...]:
    return (("ip", "addr", "replace", str(address), "dev", interface),)


def _iproute_restore_commands(
    interface: str, address: ipaddress.IPv4Interface
) -> tuple[tuple[str, ...], ...]:
    return (("ip", "addr", "del", str(address), "dev", interface),)


# ---------------------------------------------------------------------------
# plan construction
# ---------------------------------------------------------------------------


def build_fix_plan(
    target: str,
    *,
    port: int = 502,
    unit: int = 1,
    timeout: float = 2.0,
    snapshot: NetworkSnapshot | None = None,
    interface: str | None = None,
    address: str | None = None,
    prefix: int = 24,
    persist: bool = False,
    runtime_only: bool = False,
    probe: Any = None,
    system: str | None = None,
) -> FixPlan:
    """Validate arguments and build a plan without changing anything.

    ``probe`` is an optional ``Callable[[IPv4Address], bool]`` used for address
    collision checks; tests and callers can disable the network probe.
    """
    system_name = _normalize_system(system or (snapshot.platform if snapshot is not None else None))
    prefix = _parse_prefix(prefix)
    target_ip = ipaddress.IPv4Address(target)

    snap = snapshot
    if snap is None:
        snap = safe_collect_network_snapshot(system_name)
    if snap.error:
        raise NetSetupError(f"network inventory failed: {snap.error}")

    selected, candidates, reason = select_candidate_adapter(
        snap.adapters, target_ip, explicit_interface=interface
    )
    if selected is None:
        if len(candidates) > 1:
            raise NetSetupUsageError(reason)
        raise NetSetupError(reason)
    if reason == "unique_wired_candidate":
        reason = (
            f"target {target_ip} is outside all local IPv4 subnets; "
            f"selected the unique wired link {selected.name!r}"
        )
    elif reason == "explicit":
        reason = f"using explicitly selected adapter {selected.name!r}"

    collision_probe = _ping_in_use if probe is None else probe
    host_address = choose_host_address(
        target_ip,
        prefix,
        snap.adapters,
        address,
        is_unavailable=collision_probe,
    )
    previous = _adapter_previous_state(selected)

    backend: str
    nm_profile: str | None = None
    if system_name == "Windows":
        backend = "netsh"
    elif runtime_only:
        backend = "iproute2"
    elif selected.nm_managed:
        backend = "nmcli"
    else:
        backend = "iproute2"

    warnings: list[str] = []
    if system_name == "Windows":
        if previous.dhcp:
            warnings.append(
                f"Applying a static address disables DHCP on {selected.name!r}; "
                "use --restore to return it to DHCP."
            )
        elif previous.dhcp is None:
            warnings.append(
                f"DHCP state on {selected.name!r} could not be determined; applying a "
                "static address may disable DHCP. Use --restore to revert."
            )
        if previous.addresses or previous.gateway or previous.dns:
            warnings.append(
                "Existing addresses, gateway, and DNS on this adapter are snapshotted; "
                "--restore puts them back."
            )
        if not _is_windows_admin():
            warnings.append("Windows will request administrator/UAC approval to apply this change.")
        warnings.append("No gateway or DNS server will be set on the PLC link.")
    elif backend == "nmcli":
        nm_profile = _safe_profile_name(selected.name)
        warnings.append(
            f"A dedicated NetworkManager profile {nm_profile!r} will be created; "
            "it will not become the default route."
        )
        if not persist:
            warnings.append(
                "Autoconnect is disabled for the dedicated profile; a reboot or link "
                "reset returns to the previous profile. Pass --persist to keep it."
            )
    else:
        warnings.append(
            "This is a runtime-only iproute2 change; it clears on reboot or a link flap."
        )
        if persist:
            raise NetSetupError(
                "--persist requires NetworkManager (nmcli) managing the selected interface"
            )

    if system_name == "Windows":
        apply_commands = _windows_apply_commands(selected.name, host_address)
        restore_commands = _windows_restore_commands(selected.name, previous)
    elif backend == "nmcli":
        assert nm_profile is not None
        apply_commands = _nmcli_apply_commands(selected.name, nm_profile, host_address, persist)
        restore_commands = _nmcli_restore_commands(selected.name, nm_profile, previous)
    else:
        apply_commands = _iproute_apply_commands(selected.name, host_address)
        restore_commands = _iproute_restore_commands(selected.name, host_address)

    return FixPlan(
        target=str(target_ip),
        port=port,
        unit=unit,
        timeout=timeout,
        adapter=selected,
        host_address=host_address,
        previous=previous,
        system=system_name,
        backend=backend,
        reason=reason,
        persist=persist,
        runtime_only=runtime_only,
        nm_profile=nm_profile,
        warnings=tuple(warnings),
        apply_commands=apply_commands,
        restore_commands=restore_commands,
    )


def format_plan(plan: FixPlan) -> str:
    """Render the plan used by both ``--dry-run`` and the confirmation prompt."""
    adapter = plan.adapter
    media = adapter.raw_media_type or adapter.media
    speed = f"{adapter.speed_mbps} Mbps" if adapter.speed_mbps else "speed unknown"
    current = ", ".join(adapter.ipv4_cidrs) or "none"
    dhcp = (
        "enabled"
        if adapter.dhcp_enabled is True
        else "disabled"
        if adapter.dhcp_enabled is False
        else "unknown"
    )
    lines = [
        f"PLC target:        {plan.target}:{plan.port} (unit {plan.unit})",
        f"Current problem:   {plan.reason}",
        (
            f"Selected adapter:  {adapter.name} ({adapter.description or media}, "
            f"{media}, {adapter.status}, {speed}, MAC {adapter.mac or 'unknown'})"
        ),
        f"Current IPv4:      {current} (DHCP {dhcp})",
        f"Planned change:    set static IPv4 {plan.host_address}",
        f"Backend:           {plan.backend}",
    ]
    if plan.previous.dhcp is not None:
        lines.append(f"Previous DHCP:     {'enabled' if plan.previous.dhcp else 'disabled'}")
    if plan.previous.addresses:
        lines.append(f"Previous IPv4:     {', '.join(plan.previous.addresses)}")
    if plan.warnings:
        lines.append("Warnings:")
        lines.extend(f"  - {warning}" for warning in plan.warnings)
    lines.append("Commands:")
    for argv in plan.apply_commands:
        rendered = _format_argv(argv)
        if plan.system == "Linux" and _euid() != 0:
            rendered = f"sudo {rendered}" if argv[0] != "sudo" else rendered
        lines.append(f"  {rendered}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# command execution
# ---------------------------------------------------------------------------


def _is_windows_admin() -> bool:
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        return bool(ctypes.windll.shell32.IsUserAnAdmin())  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        return False


def _euid() -> int | None:
    geteuid = getattr(os, "geteuid", None)
    if geteuid is None:
        return None
    try:
        return int(geteuid())
    except OSError:
        return None


def _run_direct(
    argv: tuple[str, ...] | list[str],
    *,
    timeout: float = 60.0,
    inherit_stdin: bool = False,
) -> subprocess.CompletedProcess[str]:
    try:
        if inherit_stdin:
            # sudo needs the terminal for its password prompt; keep stderr
            # inherited so the prompt is visible, and capture only stdout.
            interactive = subprocess.run(
                list(argv),
                check=False,
                stdout=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                shell=False,
            )
            return subprocess.CompletedProcess(
                list(argv), interactive.returncode, interactive.stdout or "", ""
            )
        return subprocess.run(
            list(argv),
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            shell=False,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise NetSetupError(f"cannot run {_format_argv(argv)}: {exc}") from exc


def _run_as_admin_windows(argv: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
    """Launch *argv* through UAC and wait for it to finish."""
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ElevationError(
            "administrator rights are required; run this command in an elevated terminal:\n"
            f"  {_format_argv(argv)}"
        )
    try:
        import ctypes
        from ctypes import wintypes

        class SHELLEXECUTEINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("fMask", wintypes.ULONG),
                ("hwnd", wintypes.HWND),
                ("lpVerb", wintypes.LPCWSTR),
                ("lpFile", wintypes.LPCWSTR),
                ("lpParameters", wintypes.LPCWSTR),
                ("lpDirectory", wintypes.LPCWSTR),
                ("nShow", ctypes.c_int),
                ("hInstApp", wintypes.HINSTANCE),
                ("lpIDList", ctypes.c_void_p),
                ("lpClass", wintypes.LPCWSTR),
                ("hkeyClass", wintypes.HKEY),
                ("dwHotKey", wintypes.DWORD),
                ("hIcon", wintypes.HANDLE),
                ("hProcess", wintypes.HANDLE),
            ]

        SEE_MASK_NOCLOSEPROCESS = 0x00000040
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)  # type: ignore[attr-defined]
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(SHELLEXECUTEINFO)]
        shell32.ShellExecuteExW.restype = wintypes.BOOL
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.GetExitCodeProcess.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        info = SHELLEXECUTEINFO()
        info.cbSize = ctypes.sizeof(SHELLEXECUTEINFO)
        info.fMask = SEE_MASK_NOCLOSEPROCESS
        info.lpVerb = "runas"
        info.lpFile = argv[0]
        info.lpParameters = subprocess.list2cmdline(list(argv[1:]))
        info.nShow = 1
        if not shell32.ShellExecuteExW(ctypes.byref(info)):
            error = ctypes.get_last_error()  # type: ignore[attr-defined]
            if error == 1223:
                raise ElevationError(
                    "UAC was cancelled; no network change was made.\n"
                    f"Run this command in an elevated terminal:\n  {_format_argv(argv)}"
                )
            raise ElevationError(
                f"UAC elevation failed (Windows error {error}).\n"
                f"Run this command in an elevated terminal:\n  {_format_argv(argv)}"
            )
        kernel32.WaitForSingleObject(info.hProcess, 120_000)
        exit_code = wintypes.DWORD()
        kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(exit_code))
        kernel32.CloseHandle(info.hProcess)
        return subprocess.CompletedProcess(list(argv), int(exit_code.value), "", "")
    except ElevationError:
        raise
    except Exception as exc:  # ctypes/UAC is platform-specific
        raise ElevationError(f"UAC elevation failed: {exc}") from exc


def _run_privileged(
    argv: tuple[str, ...], *, system: str, allow_polkit: bool = False
) -> subprocess.CompletedProcess[str]:
    """Run a mutating command, requesting elevation only when needed."""
    if system == "Windows":
        if _is_windows_admin():
            return _run_direct(argv)
        return _run_as_admin_windows(argv)

    if _euid() == 0:
        return _run_direct(argv)

    if allow_polkit:
        direct = _run_direct(argv)
        if direct.returncode == 0:
            return direct
        text = f"{direct.stderr}\n{direct.stdout}".lower()
        if not any(
            marker in text
            for marker in ("not authorized", "authorization", "permission denied", "polkit")
        ):
            return direct
    if shutil.which("sudo") and sys.stdin.isatty() and sys.stdout.isatty():
        return _run_direct(("sudo", "--", *argv), inherit_stdin=True)
    raise ElevationError(
        f"root privileges are required; run this command with sudo:\n  sudo -- {_format_argv(argv)}"
    )


# ---------------------------------------------------------------------------
# drivers
# ---------------------------------------------------------------------------


class _BaseDriver:
    backend = "unknown"
    system = "unknown"

    def apply(self, plan: FixPlan) -> None:
        raise NotImplementedError

    def wait_for_address(self, plan: FixPlan, timeout: float = 3.0) -> bool:
        raise NotImplementedError

    def restore(self, record: dict[str, Any]) -> None:
        raise NotImplementedError


class WindowsNetDriver(_BaseDriver):
    """``netsh`` driver with UAC elevation and duplicate-address detection."""

    backend = "netsh"
    system = "Windows"

    def apply(self, plan: FixPlan) -> None:
        for argv in plan.apply_commands:
            result = _run_privileged(argv, system="Windows")
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or "").strip()
                raise NetSetupError(f"netsh failed ({result.returncode}): {detail or 'no output'}")

    def address_state(self, interface: str, address: str) -> str | None:
        script = (
            "& { param($alias,$ip) Get-NetIPAddress -InterfaceAlias $alias "
            "-IPAddress $ip -AddressFamily IPv4 -ErrorAction SilentlyContinue "
            "| Select-Object -First 1 -ExpandProperty AddressState }"
        )
        cmd = [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            script,
            interface,
            address,
        ]
        kwargs: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "timeout": 10,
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

    def wait_for_address(self, plan: FixPlan, timeout: float = 3.0) -> bool:
        deadline = time.monotonic() + timeout
        address = str(plan.host_address.ip)
        while True:
            state = self.address_state(plan.interface, address)
            if state is not None:
                lowered = state.lower()
                if lowered in {"duplicate", "2"}:
                    raise NetSetupError(
                        f"address conflict: {address} is marked Duplicate on {plan.interface!r}"
                    )
                if lowered in {"preferred", "deprecated", "4", "3"}:
                    return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.4)

    def restore(self, record: dict[str, Any]) -> None:
        interface = str(record.get("interface") or "")
        if not interface:
            raise NetSetupError("network restore record is missing its interface")
        previous = PreviousState.from_dict(record.get("previous") or {})
        for argv in _windows_restore_commands(interface, previous):
            result = _run_privileged(argv, system="Windows")
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or "").strip()
                text = f"{result.stderr}\n{result.stdout}".lower()
                if "already exists" in text:
                    continue
                raise NetSetupError(
                    f"restore command failed ({result.returncode}): {detail or 'no output'}"
                )


def _linux_address_live(interface: str, address: ipaddress.IPv4Interface) -> bool:
    """Return True when *address* is present on *interface* in ``ip -j`` output."""
    result = _run_direct(("ip", "-j", "-4", "addr", "show", "dev", interface))
    if result.returncode != 0:
        return False
    try:
        links = json.loads(result.stdout or "[]")
    except json.JSONDecodeError:
        return False
    if not isinstance(links, list):
        links = [links]
    target = str(address.ip)
    prefix = address.network.prefixlen
    for link in links:
        if not isinstance(link, dict):
            continue
        for info in link.get("addr_info") or []:
            if not isinstance(info, dict):
                continue
            try:
                prefix_matches = int(info.get("prefixlen", -1)) == prefix
            except (TypeError, ValueError):
                continue
            if str(info.get("local")) == target and prefix_matches:
                return True
    return False


class LinuxNmcliDriver(_BaseDriver):
    """Dedicated NetworkManager profile driver."""

    backend = "nmcli"
    system = "Linux"

    def _run_nmcli(self, argv: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
        return _run_privileged(argv, system="Linux", allow_polkit=True)

    def _profile_exists(self, profile: str) -> bool:
        result = _run_direct(("nmcli", "-t", "-f", "NAME", "connection", "show"))
        if result.returncode != 0:
            return False
        return any(line.strip() == profile for line in result.stdout.splitlines())

    def apply(self, plan: FixPlan) -> None:
        profile = plan.nm_profile
        if not profile:
            raise NetSetupError("NetworkManager plan is missing its profile name")
        common = [
            "nmcli",
            "connection",
        ]
        if self._profile_exists(profile):
            argv: tuple[str, ...] = (
                *common,
                "modify",
                profile,
                "ipv4.method",
                "manual",
                "ipv4.addresses",
                str(plan.host_address),
                "ipv4.never-default",
                "yes",
                "ipv6.method",
                "ignore",
                "connection.autoconnect",
                "yes" if plan.persist else "no",
            )
        else:
            argv = (
                *common,
                "add",
                "type",
                "ethernet",
                "ifname",
                plan.interface,
                "con-name",
                profile,
                "ipv4.method",
                "manual",
                "ipv4.addresses",
                str(plan.host_address),
                "ipv4.never-default",
                "yes",
                "ipv6.method",
                "ignore",
                "connection.autoconnect",
                "yes" if plan.persist else "no",
            )
        result = self._run_nmcli(argv)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise NetSetupError(
                f"nmcli profile failed ({result.returncode}): {detail or 'no output'}"
            )
        result = self._run_nmcli(("nmcli", "connection", "up", profile))
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise NetSetupError(
                f"nmcli activation failed ({result.returncode}): {detail or 'no output'}"
            )

    def _address_live(self, interface: str, address: ipaddress.IPv4Interface) -> bool:
        return _linux_address_live(interface, address)

    def wait_for_address(self, plan: FixPlan, timeout: float = 3.0) -> bool:
        deadline = time.monotonic() + timeout
        while True:
            if self._address_live(plan.interface, plan.host_address):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.4)

    def restore(self, record: dict[str, Any]) -> None:
        interface = str(record.get("interface") or "")
        profile = str(record.get("applied", {}).get("nm_profile") or "")
        if not interface or not profile:
            raise NetSetupError("network restore record is missing its interface/profile")
        previous = PreviousState.from_dict(record.get("previous") or {})
        for argv in _nmcli_restore_commands(interface, profile, previous):
            result = self._run_nmcli(argv)
            if result.returncode != 0:
                # Deleting a profile that is already gone is idempotent success.
                text = f"{result.stderr}\n{result.stdout}".lower()
                if "delete" in argv and (
                    "not found" in text or "does not exist" in text or "unknown connection" in text
                ):
                    continue
                detail = (result.stderr or result.stdout or "").strip()
                raise NetSetupError(
                    f"nmcli restore failed ({result.returncode}): {detail or 'no output'}"
                )


class LinuxIprouteDriver(_BaseDriver):
    """Runtime-only ``ip addr`` driver for unmanaged interfaces."""

    backend = "iproute2"
    system = "Linux"

    def apply(self, plan: FixPlan) -> None:
        for argv in plan.apply_commands:
            result = _run_privileged(argv, system="Linux")
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or "").strip()
                raise NetSetupError(
                    f"ip addr failed ({result.returncode}): {detail or 'no output'}"
                )

    def _address_live(self, interface: str, address: ipaddress.IPv4Interface) -> bool:
        return _linux_address_live(interface, address)

    def wait_for_address(self, plan: FixPlan, timeout: float = 3.0) -> bool:
        deadline = time.monotonic() + timeout
        while True:
            if self._address_live(plan.interface, plan.host_address):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.4)

    def restore(self, record: dict[str, Any]) -> None:
        interface = str(record.get("interface") or "")
        applied = record.get("applied") or {}
        cidr = f"{applied.get('address')}/{applied.get('prefix')}"
        if not interface or not applied.get("address") or not applied.get("prefix"):
            raise NetSetupError("network restore record is missing its interface/address")
        argv: tuple[str, ...] = ("ip", "addr", "del", cidr, "dev", interface)
        result = _run_privileged(argv, system="Linux")
        if result.returncode != 0:
            text = f"{result.stderr}\n{result.stdout}".lower()
            if "cannot assign requested address" in text or "cannot find device" in text:
                return
            detail = (result.stderr or result.stdout or "").strip()
            raise NetSetupError(
                f"ip addr restore failed ({result.returncode}): {detail or 'no output'}"
            )


def make_driver(plan: FixPlan | None = None, *, backend: str | None = None) -> _BaseDriver:
    """Return the driver for *plan* (or an explicit backend name)."""
    name = backend or (plan.backend if plan is not None else None)
    if name == "netsh":
        return WindowsNetDriver()
    if name == "nmcli":
        return LinuxNmcliDriver()
    if name == "iproute2":
        return LinuxIprouteDriver()
    raise NetSetupError(f"unknown network setup backend: {name!r}")


# ---------------------------------------------------------------------------
# config records
# ---------------------------------------------------------------------------


def _record_plan(plan: FixPlan, verification_ok: bool | None = None) -> dict[str, Any]:
    record: dict[str, Any] = {
        "id": f"{int(time.time() * 1000):x}-{os.getpid():x}",
        "ts": _now(),
        "platform": sys.platform,
        "system": plan.system,
        "backend": plan.backend,
        "interface": plan.interface,
        "target": plan.target,
        "previous": plan.previous.to_dict(),
        "applied": {
            "address": str(plan.host_address.ip),
            "prefix": plan.prefix,
            "nm_profile": plan.nm_profile,
            "persist": plan.persist,
        },
        "verified": verification_ok,
        "status": "planned",
    }
    return config_module.record_network_fix(record)


# ---------------------------------------------------------------------------
# verification
# ---------------------------------------------------------------------------


async def verify_plan(plan: FixPlan, driver: _BaseDriver) -> dict[str, Any]:
    """Verify the local address and run read-only PLC probes."""
    checks: list[CheckResult] = []
    address_ok = False
    error: str | None = None
    try:
        address_ok = await asyncio.to_thread(driver.wait_for_address, plan, 3.0)
        if address_ok:
            checks.append(
                CheckResult(
                    "address",
                    "PASS",
                    f"{plan.host_address} is active on {plan.interface}",
                )
            )
        else:
            checks.append(
                CheckResult(
                    "address",
                    "FAIL",
                    f"{plan.host_address} did not become active on {plan.interface}",
                )
            )
    except NetSetupError as exc:
        error = str(exc)
        checks.append(CheckResult("address", "FAIL", str(exc)))

    if address_ok:
        icmp = await asyncio.to_thread(_check_icmp_sync, plan.target)
        checks.append(icmp)
        tcp = await _check_tcp502(plan.target, plan.port, plan.timeout)
        checks.append(tcp)
        if tcp.status == "PASS":
            modbus, plc, model, _plc_data = await _check_modbus_and_plc(
                plan.target, plan.port, plan.unit, plan.timeout
            )
            checks.append(modbus)
            checks.append(plc)
            checks.append(model)
        else:
            checks.append(
                CheckResult("modbus", "SKIP", "Modbus check skipped because TCP 502 failed")
            )

    ok = address_ok and all(
        check.status != "FAIL"
        for check in checks
        if check.name in {"address", "icmp", "tcp502", "modbus"}
    )
    if not ok and error is None:
        error = (
            "; ".join(
                f"{check.name}: {check.detail}"
                for check in checks
                if check.status in {"FAIL", "SKIP"}
            )
            or "verification failed"
        )
    return {
        "ok": ok,
        "checks": [check.to_dict() for check in checks],
        "error": error,
    }


async def plc_already_reachable(target: str, port: int = 502, timeout: float = 2.0) -> bool:
    """Return True when TCP 502 is already accepting connections."""
    return await _probe_tcp(target, port, max(0.2, min(timeout, 3.0)))


# ---------------------------------------------------------------------------
# apply / restore
# ---------------------------------------------------------------------------


async def apply_fix_plan(
    plan: FixPlan,
    *,
    driver: _BaseDriver | None = None,
    rollback_on_failure: bool = False,
    verify: bool = True,
) -> FixResult:
    """Apply *plan*, record it, verify it, and optionally roll back."""
    active_driver = driver or make_driver(plan)
    # Snapshot before mutating so a crash between netsh/ip and verification still
    # leaves enough information for --restore.
    record = _record_plan(plan)
    try:
        active_driver.apply(plan)
    except Exception as exc:  # noqa: BLE001 - surfaced as an actionable result
        config_module.remove_network_fix(str(record["id"]))
        return FixResult(
            ok=False,
            applied=False,
            restored=False,
            message=f"network change failed: {exc}",
            plan=plan,
            error=str(exc),
        )
    updated = config_module.update_network_fix(str(record["id"]), {"status": "applied"})
    if updated is not None:
        record = updated

    verification: dict[str, Any] | None = None
    if verify:
        try:
            verification = await verify_plan(plan, active_driver)
        except Exception as exc:  # noqa: BLE001 - verification must not lose the record
            verification = {"ok": False, "checks": [], "error": str(exc)}
        verified = bool(verification.get("ok"))
        config_module.update_network_fix(
            str(record["id"]),
            {
                "verified": verified,
                "status": "verified" if verified else "verification_failed",
            },
        )
        record["verified"] = verified
        record["status"] = "verified" if verified else "verification_failed"
        if not verified:
            if rollback_on_failure:
                try:
                    active_driver.restore(record)
                    config_module.remove_network_fix(str(record["id"]))
                except Exception as restore_exc:  # noqa: BLE001
                    return FixResult(
                        ok=False,
                        applied=True,
                        restored=False,
                        message=(
                            f"verification failed and rollback also failed: {restore_exc}. "
                            f"Run: deltactl net-setup --restore"
                        ),
                        plan=plan,
                        record=record,
                        verification=verification,
                        error=str(verification.get("error") or restore_exc),
                    )
                return FixResult(
                    ok=False,
                    applied=True,
                    restored=True,
                    message=(
                        "verification failed; the previous adapter state was restored. "
                        "Run deltactl doctor --host "
                        f"{plan.target} for diagnostics."
                    ),
                    plan=plan,
                    record=record,
                    verification=verification,
                    error=str(verification.get("error") or "verification failed"),
                )
            return FixResult(
                ok=False,
                applied=True,
                restored=False,
                message=(
                    "address applied but PLC verification failed; the address was kept "
                    "for debugging. Run: deltactl net-setup --restore"
                ),
                plan=plan,
                record=record,
                verification=verification,
                error=str(verification.get("error") or "verification failed"),
            )

    return FixResult(
        ok=True,
        applied=True,
        restored=False,
        message=(
            f"configured {plan.host_address} on {plan.interface}; "
            f"PLC {plan.target}:{plan.port} is reachable"
        ),
        plan=plan,
        record=record,
        verification=verification,
    )


def restore_last_fix(
    interface: str | None = None,
    *,
    dry_run: bool = False,
    driver: _BaseDriver | None = None,
) -> RestoreResult:
    """Restore the most recent recorded change, optionally for one interface."""
    record = config_module.latest_network_fix(interface)
    if record is None:
        return RestoreResult(
            ok=True,
            restored=False,
            message="no recorded network change to restore",
        )
    record_system = record.get("system")
    if record_system and record_system != platform.system():
        return RestoreResult(
            ok=False,
            restored=False,
            message=(
                f"recorded change was made on {record_system}, "
                f"but this machine is {platform.system()}"
            ),
            record=record,
        )
    record_id = str(record.get("id") or "")
    backend = str(record.get("backend") or "")
    active_driver = driver or make_driver(backend=backend)
    commands = tuple(_format_argv(tuple(argv)) for argv in _restore_commands_for_record(record))
    if dry_run:
        return RestoreResult(
            ok=True,
            restored=False,
            message="dry run: no restore command executed",
            record=record,
            commands=commands,
        )
    try:
        active_driver.restore(record)
    except Exception as exc:  # noqa: BLE001
        return RestoreResult(
            ok=False,
            restored=False,
            message=f"restore failed: {exc}",
            record=record,
            commands=commands,
        )
    if record_id:
        config_module.remove_network_fix(record_id)
    return RestoreResult(
        ok=True,
        restored=True,
        message=f"restored the previous configuration of {record.get('interface')!r}",
        record=record,
        commands=commands,
    )


def _restore_commands_for_record(record: dict[str, Any]) -> tuple[tuple[str, ...], ...]:
    """Build the display command list for a recorded change."""
    interface = str(record.get("interface") or "")
    previous = PreviousState.from_dict(record.get("previous") or {})
    backend = str(record.get("backend") or "")
    if backend == "netsh":
        return _windows_restore_commands(interface, previous)
    if backend == "nmcli":
        profile = str(record.get("applied", {}).get("nm_profile") or "")
        return _nmcli_restore_commands(interface, profile, previous)
    if backend == "iproute2":
        applied = record.get("applied") or {}
        try:
            address = ipaddress.IPv4Interface(f"{applied.get('address')}/{applied.get('prefix')}")
        except ValueError:
            return ()
        return _iproute_restore_commands(interface, address)
    return ()
