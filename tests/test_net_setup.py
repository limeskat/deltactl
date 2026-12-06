# tests/test_net_setup.py
import ipaddress
import json

import pytest

from deltactl import config as config_module
from deltactl.net_inventory import AdapterInfo, NetworkSnapshot
from deltactl.net_setup import (
    ElevationError,
    FixResult,
    NetSetupError,
    NetSetupUsageError,
    PreviousState,
    WindowsNetDriver,
    _iproute_apply_commands,
    _iproute_restore_commands,
    _nmcli_restore_commands,
    _windows_apply_commands,
    _windows_restore_commands,
    apply_fix_plan,
    build_fix_plan,
    format_plan,
    make_driver,
    restore_last_fix,
    verify_plan,
)


def windows_snapshot(*, ethernet_ip: str = "169.254.161.35/16", dhcp=True, extra=()):
    adapters = [
        AdapterInfo(
            name="Ethernet",
            description="Realtek PCIe GbE Family Controller",
            status="up",
            media="wired",
            is_physical=True,
            mac="08-8F-C3-47-6B-A5",
            speed_mbps=100,
            ipv4_cidrs=(ethernet_ip,),
            dhcp_enabled=dhcp,
            raw_media_type="802.3",
        ),
        AdapterInfo(
            name="WiFi",
            description="Intel Wireless",
            status="up",
            media="wireless",
            is_physical=True,
            ipv4_cidrs=("192.168.0.117/24",),
            dhcp_enabled=True,
            is_default_route=True,
            gateway="192.168.0.1",
            raw_media_type="Native 802.11",
        ),
        *extra,
    ]
    return NetworkSnapshot(
        adapters=tuple(adapters),
        platform="Windows",
        backend="powershell",
        default_route_interfaces=("WiFi",),
    )


def linux_snapshot(*, nm_managed=True, profile="Wired connection 1"):
    return NetworkSnapshot(
        adapters=(
            AdapterInfo(
                name="enp1s0",
                description="Intel Ethernet",
                status="up",
                media="wired",
                is_physical=True,
                ipv4_cidrs=("169.254.1.10/16",),
                dhcp_enabled=True,
                nm_managed=nm_managed,
                nm_profile=profile if nm_managed else None,
                raw_media_type="ethernet",
            ),
            AdapterInfo(
                name="wlp0s20f3",
                status="up",
                media="wireless",
                is_physical=True,
                ipv4_cidrs=("192.168.0.117/24",),
                is_default_route=True,
                nm_managed=True,
                nm_profile="Home WiFi",
            ),
        ),
        platform="Linux",
        backend="sysfs+iproute2",
        default_route_interfaces=("wlp0s20f3",),
    )


def test_build_windows_plan_and_commands():
    plan = build_fix_plan(
        "192.168.1.5",
        snapshot=windows_snapshot(),
        probe=lambda address: False,
    )
    assert plan.backend == "netsh"
    assert str(plan.host_address) == "192.168.1.250/24"
    assert plan.previous.dhcp is True
    assert any("DHCP" in warning for warning in plan.warnings)
    command = _windows_apply_commands("Ethernet", plan.host_address)[0]
    assert command[:5] == ("netsh", "interface", "ipv4", "set", "address")
    assert "name=Ethernet" in command
    assert "address=192.168.1.250" in command
    assert "mask=255.255.255.0" in command
    assert "gateway=none" in command
    assert "192.168.1.250/24" in format_plan(plan)
    assert plan.to_dict()["interface"] == "Ethernet"


def test_build_plan_collision_skips_to_249():
    plan = build_fix_plan(
        "192.168.1.5",
        snapshot=windows_snapshot(),
        probe=lambda address: str(address) == "192.168.1.250",
    )
    assert str(plan.host_address) == "192.168.1.249/24"


def test_build_plan_explicit_interface_and_address():
    plan = build_fix_plan(
        "192.168.1.5",
        snapshot=windows_snapshot(),
        interface="ethernet",
        address="192.168.1.100",
        prefix=24,
        probe=lambda address: False,
    )
    assert plan.interface == "Ethernet"
    assert str(plan.host_address) == "192.168.1.100/24"


def test_build_plan_uses_explicit_address_without_probe():
    plan = build_fix_plan(
        "192.168.1.5",
        snapshot=windows_snapshot(),
        address="192.168.1.100",
        probe=lambda address: False,
    )
    assert str(plan.host_address) == "192.168.1.100/24"


def test_build_plan_errors():
    with pytest.raises(NetSetupUsageError, match="prefix"):
        build_fix_plan("192.168.1.5", snapshot=windows_snapshot(), prefix=31)

    two = windows_snapshot(
        extra=(
            AdapterInfo(
                name="Ethernet 2",
                status="up",
                media="wired",
                is_physical=True,
                ipv4_cidrs=(),
            ),
        )
    )
    with pytest.raises(NetSetupUsageError, match="Multiple"):
        build_fix_plan("192.168.1.5", snapshot=two, probe=lambda address: False)

    no_link = NetworkSnapshot(
        adapters=(AdapterInfo("Ethernet", status="down", media="wired", is_physical=True),),
        platform="Windows",
        backend="powershell",
    )
    with pytest.raises(NetSetupError, match="No eligible"):
        build_fix_plan("192.168.1.5", snapshot=no_link)

    with pytest.raises(NetSetupError, match="already inside"):
        build_fix_plan(
            "192.168.1.5",
            snapshot=windows_snapshot(ethernet_ip="192.168.1.250/24"),
        )


def test_build_linux_nmcli_plan():
    plan = build_fix_plan(
        "192.168.1.5",
        snapshot=linux_snapshot(),
        probe=lambda address: False,
    )
    assert plan.backend == "nmcli"
    assert plan.nm_profile == "deltactl-plc-enp1s0"
    assert "autoconnect" in " ".join(plan.apply_commands[0])
    assert "no" in plan.apply_commands[0]
    assert "ipv4.never-default" in plan.apply_commands[0]
    assert any("NetworkManager" in warning for warning in plan.warnings)

    persisted = build_fix_plan(
        "192.168.1.5",
        snapshot=linux_snapshot(),
        persist=True,
        probe=lambda address: False,
    )
    assert persisted.apply_commands[0][-1] == "yes"


def test_build_linux_iproute_plan_and_persist_error():
    plan = build_fix_plan(
        "192.168.1.5",
        snapshot=linux_snapshot(nm_managed=False),
        probe=lambda address: False,
    )
    assert plan.backend == "iproute2"
    assert plan.apply_commands == (("ip", "addr", "replace", "192.168.1.250/24", "dev", "enp1s0"),)
    assert any("runtime-only" in warning for warning in plan.warnings)

    runtime = build_fix_plan(
        "192.168.1.5",
        snapshot=linux_snapshot(),
        runtime_only=True,
        probe=lambda address: False,
    )
    assert runtime.backend == "iproute2"

    with pytest.raises(NetSetupError, match="requires NetworkManager"):
        build_fix_plan(
            "192.168.1.5",
            snapshot=linux_snapshot(nm_managed=False),
            persist=True,
        )


@pytest.fixture
def isolated_config(tmp_path, monkeypatch):
    cfg_file = tmp_path / "config.json"
    monkeypatch.setattr("deltactl.config.get_config_path", lambda: cfg_file)
    return cfg_file


class FakeDriver:
    backend = "netsh"
    system = "Windows"

    def __init__(self):
        self.applied = False
        self.restored = False

    def apply(self, plan):
        self.applied = True

    def wait_for_address(self, plan, timeout=3.0):
        return True

    def restore(self, record):
        self.restored = True


async def test_apply_plan_records_and_verifies(monkeypatch, isolated_config):
    plan = build_fix_plan(
        "192.168.1.5",
        snapshot=windows_snapshot(),
        probe=lambda address: False,
    )
    driver = FakeDriver()

    async def fake_verify(plan, driver):
        return {"ok": True, "checks": [], "error": None}

    monkeypatch.setattr("deltactl.net_setup.verify_plan", fake_verify)
    result = await apply_fix_plan(plan, driver=driver, verify=True)
    assert result.ok and result.applied and not result.restored
    assert driver.applied
    history = json.loads(isolated_config.read_text())["network_fixes"]
    assert history[-1]["interface"] == "Ethernet"
    assert history[-1]["applied"]["address"] == "192.168.1.250"
    assert history[-1]["verified"] is True


async def test_apply_plan_keeps_address_on_failed_verification(monkeypatch, isolated_config):
    plan = build_fix_plan(
        "192.168.1.5",
        snapshot=windows_snapshot(),
        probe=lambda address: False,
    )
    driver = FakeDriver()

    async def fake_verify(plan, driver):
        return {"ok": False, "checks": [], "error": "no reply"}

    monkeypatch.setattr("deltactl.net_setup.verify_plan", fake_verify)
    result = await apply_fix_plan(plan, driver=driver, verify=True)
    assert not result.ok and result.applied and not result.restored
    assert not driver.restored
    assert "net-setup --restore" in result.message
    assert json.loads(isolated_config.read_text())["network_fixes"][-1]["verified"] is False


async def test_apply_plan_rolls_back_on_failed_verification(monkeypatch, isolated_config):
    plan = build_fix_plan(
        "192.168.1.5",
        snapshot=windows_snapshot(),
        probe=lambda address: False,
    )
    driver = FakeDriver()

    async def fake_verify(plan, driver):
        return {"ok": False, "checks": [], "error": "no reply"}

    monkeypatch.setattr("deltactl.net_setup.verify_plan", fake_verify)
    result = await apply_fix_plan(plan, driver=driver, verify=True, rollback_on_failure=True)
    assert not result.ok and result.restored and driver.restored
    assert json.loads(isolated_config.read_text()).get("network_fixes") == []


async def test_apply_plan_failure_does_not_record(isolated_config):
    plan = build_fix_plan(
        "192.168.1.5",
        snapshot=windows_snapshot(),
        probe=lambda address: False,
    )

    class FailingDriver(FakeDriver):
        def apply(self, plan):
            raise ElevationError("UAC cancelled")

    result = await apply_fix_plan(plan, driver=FailingDriver(), verify=False)
    assert not result.ok and not result.applied
    assert "UAC cancelled" in result.message
    assert json.loads(isolated_config.read_text()).get("network_fixes", []) == []


async def test_verify_plan_success_and_failure(monkeypatch):
    from deltactl.doctor import CheckResult

    plan = build_fix_plan(
        "192.168.1.5",
        snapshot=NetworkSnapshot(
            adapters=(
                AdapterInfo(
                    name="Ethernet",
                    status="up",
                    media="wired",
                    is_physical=True,
                    ipv4_cidrs=(),
                ),
            ),
            platform="Windows",
            backend="powershell",
        ),
        probe=lambda address: False,
    )
    fake = FakeDriver()

    monkeypatch.setattr(
        "deltactl.net_setup._check_icmp_sync",
        lambda target: CheckResult("icmp", "PASS", "3/3 replies"),
    )

    async def fake_tcp(host, port, timeout):
        return CheckResult("tcp502", "PASS", "connected")

    async def fake_modbus(host, port, unit, timeout):
        return (
            CheckResult("modbus", "PASS", "read"),
            CheckResult("plc", "PASS", "run"),
            CheckResult("model", "PASS", "model"),
            {},
        )

    monkeypatch.setattr("deltactl.net_setup._check_tcp502", fake_tcp)
    monkeypatch.setattr("deltactl.net_setup._check_modbus_and_plc", fake_modbus)
    result = await verify_plan(plan, fake)
    assert result["ok"] is True
    assert {check["name"] for check in result["checks"]} >= {"address", "modbus"}

    fake.wait_for_address = lambda plan, timeout=3.0: False
    failed = await verify_plan(plan, fake)
    assert failed["ok"] is False
    assert failed["error"]


def test_restore_helpers():
    previous = PreviousState(
        dhcp=True,
        addresses=("169.254.161.35/16",),
        gateway=None,
        dns=(),
    )
    commands = _windows_restore_commands("Ethernet", previous)
    assert commands[0][-1] == "source=dhcp"
    # ipconfig /renew hangs on a direct link with no DHCP server, so restore
    # must rely on netsh alone and let Windows renew on its own.
    assert len(commands) == 1
    assert not any(command[0] == "ipconfig" for command in commands)

    static = PreviousState(
        dhcp=False,
        addresses=("192.168.1.250/24", "192.168.1.251/24"),
        gateway="192.168.1.1",
        dns=("192.168.1.1",),
    )
    commands = _windows_restore_commands("Ethernet", static)
    assert any("gateway=192.168.1.1" in command for command in commands)
    assert any("add" in command and "192.168.1.251" in command for command in commands)

    assert _iproute_apply_commands("eth0", ipaddress.IPv4Interface("192.168.1.250/24"))[0][:3] == (
        "ip",
        "addr",
        "replace",
    )
    assert _iproute_restore_commands("eth0", ipaddress.IPv4Interface("192.168.1.250/24"))[0][
        :3
    ] == ("ip", "addr", "del")
    assert _nmcli_restore_commands("eth0", "deltactl-plc-eth0", static)[0][-1] == (
        "deltactl-plc-eth0"
    )


def test_restore_last_fix(monkeypatch, isolated_config):
    config_module.record_network_fix(
        {
            "id": "abc",
            "platform": "win32",
            "backend": "netsh",
            "interface": "Ethernet",
            "target": "192.168.1.5",
            "previous": {"dhcp": True, "addresses": [], "gateway": None, "dns": []},
            "applied": {"address": "192.168.1.250", "prefix": 24},
        }
    )
    driver = FakeDriver()
    result = restore_last_fix(driver=driver)
    assert result.ok and result.restored and driver.restored
    assert json.loads(isolated_config.read_text())["network_fixes"] == []

    again = restore_last_fix(driver=driver)
    assert again.ok and not again.restored

    config_module.record_network_fix(
        {
            "id": "def",
            "backend": "netsh",
            "interface": "Ethernet",
            "previous": {"dhcp": True, "addresses": []},
            "applied": {"address": "192.168.1.250", "prefix": 24},
        }
    )
    dry = restore_last_fix(dry_run=True, driver=driver)
    assert dry.ok and not dry.restored and dry.commands
    assert json.loads(isolated_config.read_text())["network_fixes"]


def test_restore_refuses_foreign_platform_record(isolated_config):
    config_module.record_network_fix(
        {
            "id": "foreign",
            "system": "Plan9",
            "backend": "netsh",
            "interface": "Ethernet",
            "previous": {"dhcp": True, "addresses": []},
            "applied": {"address": "192.168.1.250", "prefix": 24},
        }
    )
    result = restore_last_fix(driver=FakeDriver())
    assert not result.ok and not result.restored
    assert "recorded change was made on Plan9" in result.message


def test_make_driver_and_unknown_backend():
    assert make_driver(backend="netsh").backend == "netsh"
    assert make_driver(backend="nmcli").backend == "nmcli"
    assert make_driver(backend="iproute2").backend == "iproute2"
    with pytest.raises(NetSetupError):
        make_driver(backend="bogus")


def test_windows_driver_apply_and_restore(monkeypatch):
    plan = build_fix_plan(
        "192.168.1.5",
        snapshot=windows_snapshot(),
        probe=lambda address: False,
    )
    calls = []

    class Result:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(argv, *, system, allow_polkit=False):
        calls.append(tuple(argv))
        return Result()

    monkeypatch.setattr("deltactl.net_setup._run_privileged", fake_run)
    driver = WindowsNetDriver()
    driver.apply(plan)
    assert calls and calls[0][0] == "netsh"

    record = {
        "interface": "Ethernet",
        "previous": {"dhcp": True, "addresses": [], "gateway": None, "dns": []},
        "applied": {"address": "192.168.1.250", "prefix": 24},
    }
    calls.clear()
    driver.restore(record)
    assert calls[0][0] == "netsh" and calls[0][-1] == "source=dhcp"


def test_windows_driver_address_state_and_duplicate(monkeypatch):
    class Result:
        returncode = 0
        stdout = "Preferred\n"

    monkeypatch.setattr("deltactl.net_setup.subprocess.run", lambda *a, **kw: Result())
    driver = WindowsNetDriver()
    assert driver.address_state("Ethernet", "192.168.1.250") == "Preferred"

    states = iter(["Tentative", "Preferred"])

    class SequenceResult:
        returncode = 0

        @property
        def stdout(self):
            return next(states) + "\n"

    monkeypatch.setattr("deltactl.net_setup.subprocess.run", lambda *a, **kw: SequenceResult())
    plan = build_fix_plan(
        "192.168.1.5",
        snapshot=windows_snapshot(),
        probe=lambda address: False,
    )
    monkeypatch.setattr("deltactl.net_setup.time.sleep", lambda seconds: None)
    assert driver.wait_for_address(plan) is True

    duplicate = iter(["Duplicate"])

    class DuplicateResult:
        returncode = 0

        @property
        def stdout(self):
            return next(duplicate) + "\n"

    monkeypatch.setattr("deltactl.net_setup.subprocess.run", lambda *a, **kw: DuplicateResult())
    with pytest.raises(NetSetupError, match="conflict"):
        driver.wait_for_address(plan)


def test_resolve_target_and_previous_state_roundtrip():
    from deltactl.net_setup import resolve_target

    assert resolve_target("192.168.1.5") == "192.168.1.5"
    assert resolve_target("localhost") == "127.0.0.1"
    with pytest.raises(NetSetupUsageError):
        resolve_target("does-not-exist.invalid")
    previous = PreviousState(
        dhcp=True,
        addresses=("169.254.161.35/16",),
        gateway="192.168.0.1",
        dns=("8.8.8.8",),
        nm_profile="Wired connection 1",
        nm_managed=True,
    )
    assert PreviousState.from_dict(previous.to_dict()) == previous


def test_result_to_dicts():
    from deltactl.net_setup import RestoreResult

    plan = build_fix_plan(
        "192.168.1.5",
        snapshot=windows_snapshot(),
        probe=lambda address: False,
    )
    result = FixResult(
        ok=False,
        applied=True,
        restored=False,
        message="failed",
        plan=plan,
        record={"id": "x"},
        verification={"ok": False},
        error="boom",
    )
    payload = result.to_dict()
    assert payload["plan"]["interface"] == "Ethernet"
    assert payload["record"]["id"] == "x"
    assert payload["error"] == "boom"

    restore = RestoreResult(
        ok=True,
        restored=True,
        message="restored",
        record={"id": "x"},
        commands=("cmd",),
    )
    assert restore.to_dict()["commands"] == ["cmd"]


def test_ping_in_use(monkeypatch):
    from deltactl.net_setup import _ping_in_use

    class Result:
        def __init__(self, returncode=0, stdout=""):
            self.returncode = returncode
            self.stdout = stdout

    monkeypatch.setattr(
        "deltactl.net_setup.subprocess.run",
        lambda *a, **kw: Result(0, "Reply from 192.168.1.250: bytes=32 TTL=64"),
    )
    assert _ping_in_use(ipaddress.IPv4Address("192.168.1.250")) is True

    monkeypatch.setattr("deltactl.net_setup.subprocess.run", lambda *a, **kw: Result(1, ""))
    assert _ping_in_use(ipaddress.IPv4Address("192.168.1.250")) is False

    def raises(*args, **kwargs):
        raise OSError("no ping")

    monkeypatch.setattr("deltactl.net_setup.subprocess.run", raises)
    assert _ping_in_use(ipaddress.IPv4Address("192.168.1.250")) is False


def test_build_plan_invalid_system_and_inventory():
    with pytest.raises(NetSetupError, match="not implemented"):
        build_fix_plan("192.168.1.5", system="Darwin")

    failed = NetworkSnapshot(adapters=(), platform="Windows", backend="unavailable", error="x")
    with pytest.raises(NetSetupError, match="inventory failed"):
        build_fix_plan("192.168.1.5", snapshot=failed)

    # No snapshot: collect through the safe wrapper.
    from deltactl import net_setup

    original = net_setup.safe_collect_network_snapshot
    try:
        net_setup.safe_collect_network_snapshot = lambda system=None: windows_snapshot()
        plan = build_fix_plan("192.168.1.5", system="Windows", probe=lambda address: False)
        assert plan.backend == "netsh"
    finally:
        net_setup.safe_collect_network_snapshot = original


def test_build_plan_explicit_interface_already_on_subnet():
    snapshot = windows_snapshot(ethernet_ip="192.168.1.250/24")
    with pytest.raises(NetSetupError, match="already inside"):
        build_fix_plan(
            "192.168.1.5",
            snapshot=snapshot,
            interface="Ethernet",
        )


def test_format_linux_plan_adds_sudo(monkeypatch):
    plan = build_fix_plan(
        "192.168.1.5",
        snapshot=linux_snapshot(nm_managed=False),
        probe=lambda address: False,
    )
    monkeypatch.setattr("deltactl.net_setup._euid", lambda: 1000)
    rendered = format_plan(plan)
    assert "sudo ip addr replace" in rendered


def test_format_windows_restore_invalid_and_dns():
    previous = PreviousState(
        dhcp=False,
        addresses=("not-a-cidr",),
        gateway=None,
        dns=(),
    )
    commands = _windows_restore_commands("Ethernet", previous)
    assert commands[0][-1] == "source=dhcp"

    with_dns = PreviousState(
        dhcp=False,
        addresses=("192.168.1.250/24",),
        gateway=None,
        dns=("1.1.1.1", "8.8.8.8"),
    )
    commands = _windows_restore_commands("Ethernet", with_dns)
    assert any("add" in command and "dns" in command for command in commands)
    assert any("gateway=none" in command for command in commands)


def test_restore_commands_for_records():
    from deltactl.net_setup import _restore_commands_for_record

    assert _restore_commands_for_record(
        {
            "interface": "eth0",
            "backend": "nmcli",
            "previous": {"nm_profile": "Wired connection 1"},
            "applied": {"nm_profile": "deltactl-plc-eth0"},
        }
    )
    assert _restore_commands_for_record(
        {
            "interface": "eth0",
            "backend": "iproute2",
            "applied": {"address": "192.168.1.250", "prefix": 24},
        }
    )
    assert (
        _restore_commands_for_record(
            {
                "interface": "eth0",
                "backend": "iproute2",
                "applied": {"address": "bad", "prefix": 24},
            }
        )
        == ()
    )
    assert _restore_commands_for_record({"interface": "eth0", "backend": "other"}) == ()


def test_linux_nmcli_driver_apply_and_restore(monkeypatch):
    from deltactl.net_setup import LinuxNmcliDriver

    plan = build_fix_plan(
        "192.168.1.5",
        snapshot=linux_snapshot(),
        probe=lambda address: False,
    )
    driver = LinuxNmcliDriver()
    calls = []

    class Result:
        returncode = 0
        stdout = ""
        stderr = ""

    def run_nmcli(argv):
        calls.append(tuple(argv))
        return Result()

    monkeypatch.setattr(driver, "_run_nmcli", run_nmcli)
    monkeypatch.setattr(driver, "_profile_exists", lambda profile: False)
    driver.apply(plan)
    assert calls[0][:3] == ("nmcli", "connection", "add")
    assert calls[-1][:3] == ("nmcli", "connection", "up")

    calls.clear()
    monkeypatch.setattr(driver, "_profile_exists", lambda profile: True)
    driver.apply(plan)
    assert calls[0][:3] == ("nmcli", "connection", "modify")

    record = {
        "interface": "enp1s0",
        "previous": {"nm_profile": "Wired connection 1"},
        "applied": {"nm_profile": "deltactl-plc-enp1s0"},
    }
    calls.clear()
    driver.restore(record)
    assert calls[0][:3] == ("nmcli", "connection", "delete")
    assert calls[1][-1] == "Wired connection 1"

    with pytest.raises(NetSetupError, match="profile"):
        import dataclasses

        driver.apply(dataclasses.replace(plan, nm_profile=None))
    with pytest.raises(NetSetupError, match="missing"):
        driver.restore({"interface": "enp1s0", "applied": {}})


def test_linux_nmcli_driver_wait_and_delete_idempotent(monkeypatch):
    from deltactl.net_setup import LinuxNmcliDriver

    plan = build_fix_plan(
        "192.168.1.5",
        snapshot=linux_snapshot(),
        probe=lambda address: False,
    )
    driver = LinuxNmcliDriver()
    states = iter([False, True])
    monkeypatch.setattr(driver, "_address_live", lambda interface, address: next(states))
    monkeypatch.setattr("deltactl.net_setup.time.sleep", lambda seconds: None)
    assert driver.wait_for_address(plan) is True

    class Missing:
        returncode = 1
        stdout = ""
        stderr = "Error: unknown connection 'deltactl-plc-enp1s0'"

    class Ok:
        returncode = 0
        stdout = ""
        stderr = ""

    def run_nmcli(argv):
        return Missing() if "delete" in argv else Ok()

    monkeypatch.setattr(driver, "_run_nmcli", run_nmcli)
    driver.restore(
        {
            "interface": "enp1s0",
            "previous": {},
            "applied": {"nm_profile": "deltactl-plc-enp1s0"},
        }
    )

    class Failure:
        returncode = 1
        stdout = ""
        stderr = "permission denied"

    monkeypatch.setattr(driver, "_run_nmcli", lambda argv: Failure())
    with pytest.raises(NetSetupError, match="restore failed"):
        driver.restore(
            {
                "interface": "enp1s0",
                "previous": {},
                "applied": {"nm_profile": "deltactl-plc-enp1s0"},
            }
        )


def test_linux_iproute_driver(monkeypatch):
    from deltactl.net_setup import LinuxIprouteDriver

    plan = build_fix_plan(
        "192.168.1.5",
        snapshot=linux_snapshot(nm_managed=False),
        probe=lambda address: False,
    )
    driver = LinuxIprouteDriver()
    calls = []

    class Result:
        def __init__(self, returncode=0, stdout="", stderr=""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    monkeypatch.setattr(
        "deltactl.net_setup._run_privileged",
        lambda argv, system: calls.append(tuple(argv)) or Result(),
    )
    driver.apply(plan)
    assert calls[0][:3] == ("ip", "addr", "replace")

    states = iter([False, True])
    monkeypatch.setattr(driver, "_address_live", lambda interface, address: next(states))
    monkeypatch.setattr("deltactl.net_setup.time.sleep", lambda seconds: None)
    assert driver.wait_for_address(plan) is True

    driver.restore(
        {
            "interface": "enp1s0",
            "applied": {"address": "192.168.1.250", "prefix": 24},
        }
    )
    assert calls[-1][:3] == ("ip", "addr", "del")

    monkeypatch.setattr(
        "deltactl.net_setup._run_privileged",
        lambda argv, system: Result(1, "", "Cannot assign requested address"),
    )
    driver.restore(
        {
            "interface": "enp1s0",
            "applied": {"address": "192.168.1.250", "prefix": 24},
        }
    )

    monkeypatch.setattr(
        "deltactl.net_setup._run_privileged",
        lambda argv, system: Result(1, "", "permission denied"),
    )
    with pytest.raises(NetSetupError, match="restore failed"):
        driver.restore(
            {
                "interface": "enp1s0",
                "applied": {"address": "192.168.1.250", "prefix": 24},
            }
        )
    with pytest.raises(NetSetupError, match="missing"):
        driver.restore({"interface": "enp1s0", "applied": {}})


def test_linux_address_live_parses_ip_json(monkeypatch):
    from deltactl.net_setup import _linux_address_live

    class Result:
        def __init__(self, returncode=0, stdout=""):
            self.returncode = returncode
            self.stdout = stdout

    monkeypatch.setattr(
        "deltactl.net_setup._run_direct",
        lambda argv, **kwargs: Result(
            0,
            '[{"ifname":"eth0","addr_info":[{"local":"192.168.1.250","prefixlen":24}]}]',
        ),
    )
    assert _linux_address_live("eth0", ipaddress.IPv4Interface("192.168.1.250/24")) is True
    assert _linux_address_live("eth0", ipaddress.IPv4Interface("192.168.1.250/25")) is False

    monkeypatch.setattr("deltactl.net_setup._run_direct", lambda argv, **kwargs: Result(1, ""))
    assert _linux_address_live("eth0", ipaddress.IPv4Interface("192.168.1.250/24")) is False

    monkeypatch.setattr(
        "deltactl.net_setup._run_direct", lambda argv, **kwargs: Result(0, "not json")
    )
    assert _linux_address_live("eth0", ipaddress.IPv4Interface("192.168.1.250/24")) is False


def test_run_privileged_paths(monkeypatch):
    from deltactl.net_setup import _run_privileged

    class Result:
        returncode = 0
        stdout = ""
        stderr = ""

    monkeypatch.setattr("deltactl.net_setup._is_windows_admin", lambda: True)
    monkeypatch.setattr("deltactl.net_setup._run_direct", lambda argv, **kwargs: Result())
    assert _run_privileged(("netsh",), system="Windows").returncode == 0

    monkeypatch.setattr("deltactl.net_setup._is_windows_admin", lambda: False)
    monkeypatch.setattr("deltactl.net_setup._run_as_admin_windows", lambda argv: Result())
    assert _run_privileged(("netsh",), system="Windows").returncode == 0

    monkeypatch.setattr("deltactl.net_setup._euid", lambda: 0)
    assert _run_privileged(("ip",), system="Linux").returncode == 0

    monkeypatch.setattr("deltactl.net_setup._euid", lambda: 1000)
    monkeypatch.setattr("deltactl.net_setup._run_direct", lambda argv, **kwargs: Result())
    assert _run_privileged(("nmcli",), system="Linux", allow_polkit=True).returncode == 0

    class Denied:
        returncode = 1
        stdout = ""
        stderr = "Error: Not authorized"

    monkeypatch.setattr("deltactl.net_setup._run_direct", lambda argv, **kwargs: Denied())
    monkeypatch.setattr("deltactl.net_setup.shutil.which", lambda name: "sudo")
    monkeypatch.setattr("deltactl.net_setup.sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("deltactl.net_setup.sys.stdout.isatty", lambda: True)
    assert _run_privileged(("nmcli",), system="Linux", allow_polkit=True).returncode == 1

    monkeypatch.setattr("deltactl.net_setup.shutil.which", lambda name: None)
    with pytest.raises(ElevationError, match="sudo"):
        _run_privileged(("ip",), system="Linux")


def test_run_direct_and_uac_non_tty(monkeypatch):
    from deltactl.net_setup import _run_as_admin_windows, _run_direct

    def raises(*args, **kwargs):
        raise OSError("missing")

    monkeypatch.setattr("deltactl.net_setup.subprocess.run", raises)
    with pytest.raises(NetSetupError, match="cannot run"):
        _run_direct(("nope",))

    monkeypatch.setattr("deltactl.net_setup.sys.stdin.isatty", lambda: False)
    with pytest.raises(ElevationError, match="elevated terminal"):
        _run_as_admin_windows(("netsh",))


async def test_plc_already_reachable(monkeypatch):
    from deltactl.net_setup import plc_already_reachable

    async def fake_probe(host, port, timeout):
        return True

    monkeypatch.setattr("deltactl.net_setup._probe_tcp", fake_probe)
    assert await plc_already_reachable("192.168.1.5", 502, 0.1) is True


async def test_apply_plan_verification_exception_and_rollback_failure(monkeypatch, isolated_config):
    plan = build_fix_plan(
        "192.168.1.5",
        snapshot=windows_snapshot(),
        probe=lambda address: False,
    )

    class FailingRollbackDriver(FakeDriver):
        def restore(self, record):
            raise NetSetupError("rollback broke")

    async def broken_verify(plan, driver):
        raise RuntimeError("verify blew up")

    monkeypatch.setattr("deltactl.net_setup.verify_plan", broken_verify)
    result = await apply_fix_plan(
        plan,
        driver=FailingRollbackDriver(),
        verify=True,
        rollback_on_failure=True,
    )
    assert not result.ok and not result.restored
    assert "rollback also failed" in result.message
