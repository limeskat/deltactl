# tests/test_doctor.py
import pytest

from deltactl import doctor
from deltactl.doctor import (
    CheckResult,
    _check_address_sync,
    _check_icmp_sync,
    _check_interface_sync,
    plc_warnings,
    run_doctor,
    scan_subnet,
    subnet_hints,
    verdict,
)
from deltactl.mock import MockServer


def test_verdict_priority():
    assert verdict([CheckResult("a", "PASS", "")]) == "PASS"
    assert verdict([CheckResult("a", "PASS", ""), CheckResult("b", "SKIP", "")]) == "PASS"
    assert verdict([CheckResult("a", "WARN", "")]) == "WARN"
    assert verdict([CheckResult("a", "WARN", ""), CheckResult("b", "FAIL", "")]) == "FAIL"


def test_plc_warnings_thresholds():
    base = {
        "run": True,
        "wdt_ms": 200,
        "scan_ms": {"current": 0.4, "min": 0.1, "max": 159.9},
        "error": {"flag": False, "code": 0},
        "firmware": "0x7C21",
    }
    assert plc_warnings(base) == []
    assert plc_warnings({**base, "scan_ms": {**base["scan_ms"], "max": 160.0}})
    assert plc_warnings({**base, "run": False})
    assert plc_warnings({**base, "error": {"flag": True, "code": 5}})
    assert not any(
        "firmware" in w or "0x7C21" in w for w in plc_warnings({**base, "firmware": "0xDEAD"})
    )


def test_subnet_hints_are_copy_pasteable():
    linux = subnet_hints("192.168.1.5", "enp1s0", profile="PLC-DVP12SE", system="Linux")
    assert linux[0].startswith("deltactl net-setup --host 192.168.1.5")
    assert any("nmcli connection add" in h for h in linux)
    assert any("192.168.1.250/24" in h for h in linux)
    win = subnet_hints("192.168.1.250", "Ethernet", system="Windows")
    assert win[0].startswith("deltactl net-setup --host 192.168.1.250")
    assert 'netsh interface ipv4 set address name="Ethernet" static 192.168.1.249' in win[1]


@pytest.fixture(scope="module")
def mock():
    server = MockServer(port=0)
    server.start()
    yield server
    server.stop()


async def test_doctor_pass_and_json(mock):
    report = await run_doctor("127.0.0.1", port=mock.address[1], timeout=1)
    assert report.verdict == "PASS" and report.exit_code() == 0, report.to_dict()
    assert report.plc["wdt_ms"] == 200
    assert report.plc["firmware"] == "0x7C21"
    assert report.plc["scan_ms"] == {"current": 0.4, "min": 0.1, "max": 1.2}
    assert report.plc["station_id"] == 1
    payload = report.to_dict()
    assert payload["target"] == {"host": "127.0.0.1", "port": mock.address[1], "unit": 1}
    assert {c["name"] for c in payload["checks"]} >= {"tcp502", "modbus", "plc"}
    plc_check = next(c for c in report.checks if c.name == "plc")
    assert "station ID 1" in plc_check.detail


async def test_doctor_custom_station_id():
    server = MockServer(port=0, station_id=42)
    server.start()
    try:
        report = await run_doctor("127.0.0.1", port=server.address[1], timeout=1)
        assert report.verdict == "PASS"
        assert report.plc is not None
        assert report.plc["station_id"] == 42
    finally:
        server.stop()


async def test_doctor_warn_on_fault_and_strict():
    server = MockServer(port=0, fault_code=5)
    server.start()
    try:
        report = await run_doctor("127.0.0.1", port=server.address[1], timeout=1)
        assert report.verdict == "WARN"
        assert report.exit_code() == 0 and report.exit_code(strict=True) == 1
    finally:
        server.stop()


async def test_doctor_tcp_failure():
    report = await run_doctor("127.0.0.1", port=1, timeout=0.2)
    assert report.verdict == "FAIL" and report.exit_code() == 1
    assert any("WPLSoft" in h for h in report.hints)


async def test_doctor_passive():
    report = await run_doctor()
    assert report.verdict == "PASS" and report.target is None
    assert report.plc is None
    assert any("--host" in h for h in report.hints)


async def test_scan_opt_in(monkeypatch):
    calls = []

    async def fake_probe(host, port, timeout):
        calls.append(host)
        return host.endswith(".5")

    monkeypatch.setattr("deltactl.doctor._probe_tcp", fake_probe)
    hosts = await scan_subnet("192.168.1.0/29")
    assert "192.168.1.5" in hosts and calls


async def test_doctor_passive_check_set():
    report = await run_doctor()
    names = {c.name for c in report.checks}
    assert names == {"interface", "address", "arp", "serial_ports"}


def test_route_lookup_parameter_binding(monkeypatch):
    from deltactl.net_inventory import route_interface_for

    recorded_cmds = []

    class FakeResult:
        returncode = 0
        stdout = "Ethernet0\n"

    def fake_run(cmd, *args, **kwargs):
        recorded_cmds.append(list(cmd))
        return FakeResult()

    monkeypatch.setattr("deltactl.net_inventory.platform.system", lambda: "Windows")
    monkeypatch.setattr("deltactl.net_inventory.subprocess.run", fake_run)

    dev = route_interface_for("192.168.1.50; injection")
    assert dev == "Ethernet0"
    route_cmd = recorded_cmds[0]
    assert "192.168.1.50; injection" not in route_cmd[6]
    assert route_cmd[-1] == "192.168.1.50; injection"
    assert "param($addr)" in route_cmd[6]


def test_interface_inventory_failure_warns():
    from deltactl.net_inventory import NetworkSnapshot

    snapshot = NetworkSnapshot(
        adapters=(),
        platform="Linux",
        backend="unavailable",
        error="ip: command not found",
    )
    res, dev = _check_interface_sync("192.168.1.50", snapshot)
    assert dev is None
    assert res.status == "WARN"
    assert "inventory failed" in res.detail


def test_doctor_hint_uses_link_candidate_not_route():
    from deltactl import doctor
    from deltactl.net_inventory import AdapterInfo, NetworkSnapshot

    snapshot = NetworkSnapshot(
        adapters=(
            AdapterInfo(
                name="Ethernet",
                description="Realtek",
                status="up",
                media="wired",
                is_physical=True,
                ipv4_cidrs=("169.254.161.35/16",),
                dhcp_enabled=True,
            ),
            AdapterInfo(
                name="WiFi",
                description="Intel",
                status="up",
                media="wireless",
                is_physical=True,
                ipv4_cidrs=("192.168.0.117/24",),
                dhcp_enabled=True,
                is_default_route=True,
                gateway="192.168.0.1",
            ),
        ),
        platform="Windows",
        backend="powershell",
        default_route_interfaces=("WiFi",),
    )
    hints: list[str] = []
    doctor._subnet_hints_for_doctor("192.168.1.5", snapshot, hints)
    assert hints
    assert all("WiFi" not in hint for hint in hints)
    assert any("Ethernet" in hint for hint in hints)
    assert any("deltactl net-setup" in hint for hint in hints)


def test_icmp_fallback_timeout_returns_warn(monkeypatch):
    import subprocess

    monkeypatch.setattr("deltactl.doctor.platform.system", lambda: "Linux")

    first_call = True

    def fake_run(cmd, *args, **kwargs):
        nonlocal first_call
        if first_call:
            first_call = False

            class InitialResult:
                returncode = 2
                stdout = ""

            return InitialResult()
        raise subprocess.TimeoutExpired(cmd, 5)

    monkeypatch.setattr("deltactl.doctor.subprocess.run", fake_run)
    res = _check_icmp_sync("192.168.1.50")
    assert res.status == "WARN"
    assert "ping timed out" in res.detail or "0/3 replies" in res.detail


def test_subnet_hints_matrix():
    h1 = subnet_hints("192.168.1.5", "eth0", system="Linux", profile="Wired")
    assert any("nmcli" in h for h in h1)
    assert not any("ip addr add" in h for h in h1)

    h2 = subnet_hints("192.168.1.250", "eth0", system="Linux")
    assert h2[0].startswith("deltactl net-setup")
    assert "192.168.1.249/24" in h2[-1]

    h3 = subnet_hints("192.168.1.5", "Ethernet", system="Windows")
    assert any("netsh" in h for h in h3)

    h4 = subnet_hints("plc.local", "eth0", system="Linux")
    assert h4 == []


async def test_probe_tcp_and_invalid_scan(mock):
    from deltactl.doctor import _probe_tcp

    assert await _probe_tcp("127.0.0.1", mock.address[1], timeout=1.0) is True
    assert await _probe_tcp("127.0.0.1", 1, timeout=0.1) is False
    assert await scan_subnet("not-a-cidr") == []


def test_subnet_hints_validate_inputs():
    assert subnet_hints("plc.local", "eth0", system="Linux") == []
    assert subnet_hints("192.168.1.5", "eth0", prefix=31, system="Linux") == []
    assert subnet_hints("192.168.1.5", "eth0", host_ip="bad", system="Linux") == []
    assert subnet_hints("192.168.1.5", "eth0", host_ip="10.0.0.1", system="Linux") == []
    only_net_setup = subnet_hints("192.168.1.5", "", system="Windows")
    assert only_net_setup == ["deltactl net-setup --host 192.168.1.5"]


def test_interface_sync_snapshot_paths(monkeypatch):
    from deltactl.net_inventory import AdapterInfo, NetworkSnapshot

    monkeypatch.setattr("deltactl.doctor.route_interface_for", lambda target, system=None: "WiFi")
    wiring = AdapterInfo(
        name="Ethernet",
        status="up",
        media="wired",
        is_physical=True,
        ipv4_cidrs=("169.254.161.35/16",),
    )
    wifi = AdapterInfo(
        name="WiFi",
        status="up",
        media="wireless",
        is_physical=True,
        ipv4_cidrs=("192.168.0.117/24",),
        is_default_route=True,
    )
    snapshot = NetworkSnapshot(
        adapters=(wiring, wifi),
        platform="Windows",
        backend="powershell",
        default_route_interfaces=("WiFi",),
    )
    res, dev = _check_interface_sync("192.168.1.5", snapshot)
    assert res.status == "PASS" and dev == "Ethernet"
    assert "WiFi" in res.detail

    error = NetworkSnapshot(adapters=(), platform="Linux", backend="unavailable", error="no ip")
    res, dev = _check_interface_sync(None, error)
    assert res.status == "WARN" and "failed" in res.detail
    res, dev = _check_interface_sync(None, NetworkSnapshot((), "Linux", "sysfs"))
    assert res.status == "WARN" and "no network adapters" in res.detail

    res, dev = _check_interface_sync("not-a-host.invalid", snapshot)
    assert res.status == "SKIP" and dev is None

    local = NetworkSnapshot(
        adapters=(
            AdapterInfo(
                name="Ethernet",
                status="up",
                media="wired",
                is_physical=True,
                ipv4_cidrs=("192.168.1.250/24",),
            ),
        ),
        platform="Windows",
        backend="powershell",
    )
    res, dev = _check_interface_sync("192.168.1.5", local)
    assert res.status == "PASS" and "inside local subnet" in res.detail

    two = NetworkSnapshot(
        adapters=(
            wiring,
            AdapterInfo("Ethernet 2", status="up", media="wired", is_physical=True),
        ),
        platform="Windows",
        backend="powershell",
    )
    res, _dev = _check_interface_sync("192.168.1.5", two)
    assert res.status == "WARN" and "Multiple" in res.detail


def test_address_sync_snapshot_paths(monkeypatch):
    from deltactl.net_inventory import AdapterInfo, NetworkSnapshot

    error = NetworkSnapshot(adapters=(), platform="Linux", backend="unavailable", error="no ip")
    res, outside = _check_address_sync("192.168.1.5", None, error)
    assert res.status == "SKIP" and outside is False

    empty = NetworkSnapshot((), "Linux", "sysfs")
    res, outside = _check_address_sync(None, None, empty)
    assert res.status == "SKIP" and outside is False

    bad = NetworkSnapshot(
        adapters=(
            AdapterInfo(
                name="Ethernet",
                status="up",
                media="wired",
                is_physical=True,
                ipv4_cidrs=("not-a-cidr",),
            ),
        ),
        platform="Linux",
        backend="sysfs",
    )
    res, outside = _check_address_sync(None, None, bad)
    assert res.status == "SKIP"

    res, outside = _check_address_sync("not-a-host.invalid", None, bad)
    assert res.status == "SKIP" and outside is False

    res, outside = _check_address_sync("127.0.0.1", None, empty)
    assert res.status == "PASS" and outside is False


def test_subnet_hint_doctor_paths(monkeypatch):
    from deltactl.net_inventory import AdapterInfo, NetworkSnapshot

    hints: list[str] = []
    doctor._subnet_hints_for_doctor("not-a-host.invalid", NetworkSnapshot((), "Linux", "x"), hints)
    assert "Cannot resolve" in hints[0]

    hints = []
    multiple = NetworkSnapshot(
        adapters=(
            AdapterInfo("Ethernet", status="up", media="wired", is_physical=True),
            AdapterInfo("Ethernet 2", status="up", media="wired", is_physical=True),
        ),
        platform="Windows",
        backend="powershell",
    )
    doctor._subnet_hints_for_doctor("192.168.1.5", multiple, hints)
    assert any("Candidate adapters" in hint for hint in hints)
    assert any("net-setup" in hint for hint in hints)

    hints = []
    no_link = NetworkSnapshot(
        adapters=(AdapterInfo("Ethernet", status="down", media="wired", is_physical=True),),
        platform="Windows",
        backend="powershell",
    )
    doctor._subnet_hints_for_doctor("192.168.1.5", no_link, hints)
    assert any("No eligible" in hint for hint in hints)

    original_choose = doctor.choose_host_address
    calls = {"count": 0}

    def flaky_choose(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("full")
        return original_choose(*args, **kwargs)

    monkeypatch.setattr("deltactl.doctor.choose_host_address", flaky_choose)
    hints = []
    single = NetworkSnapshot(
        adapters=(AdapterInfo("Ethernet", status="up", media="wired", is_physical=True),),
        platform="Windows",
        backend="powershell",
    )
    doctor._subnet_hints_for_doctor("192.168.1.5", single, hints)
    assert any("192.168.1.250" in hint for hint in hints)


def test_describe_exception_and_tcp_detail():
    from deltactl.doctor import _describe_exception

    assert _describe_exception(TimeoutError()) == "TimeoutError: timed out or connection refused"
    assert "errno=10061" in _describe_exception(OSError(10061, "refused"))


async def test_tcp_failure_detail_is_not_empty():
    from deltactl.doctor import _check_tcp502

    result = await _check_tcp502("127.0.0.1", 1, 0.2)
    assert result.status == "FAIL"
    assert not result.detail.endswith(":")
    assert "Error" in result.detail or "error" in result.detail


def test_arp_sync_paths(monkeypatch):
    from deltactl.doctor import _check_arp_sync

    class Result:
        returncode = 0
        stdout = "192.168.1.5 5c-8d-e5-20-96-27 dynamic\n"
        stderr = ""

    monkeypatch.setattr("deltactl.doctor.platform.system", lambda: "Windows")
    monkeypatch.setattr("deltactl.doctor.subprocess.run", lambda *a, **kw: Result())
    result = _check_arp_sync("192.168.1.5")
    assert result.status == "PASS" and "5c-8d" in result.detail

    def missing(*args, **kwargs):
        raise FileNotFoundError

    monkeypatch.setattr("deltactl.doctor.subprocess.run", missing)
    assert _check_arp_sync().status == "SKIP"

    def broken(*args, **kwargs):
        raise OSError("arp broke")

    monkeypatch.setattr("deltactl.doctor.subprocess.run", broken)
    result = _check_arp_sync()
    assert result.status == "SKIP" and "failed" in result.detail


def test_get_nmcli_profile(monkeypatch):
    from deltactl.doctor import _get_nmcli_profile

    class Result:
        returncode = 0
        stdout = "Wired connection 1:enp1s0\n"
        stderr = ""

    monkeypatch.setattr("deltactl.doctor.platform.system", lambda: "Linux")
    monkeypatch.setattr("deltactl.doctor.subprocess.run", lambda *a, **kw: Result())
    assert _get_nmcli_profile("enp1s0") == "Wired connection 1"


async def test_run_doctor_passive_inventory_error_and_scan(monkeypatch):
    from deltactl.net_inventory import NetworkSnapshot

    monkeypatch.setattr(
        "deltactl.doctor.safe_collect_network_snapshot",
        lambda: NetworkSnapshot((), "Linux", "unavailable", error="ip missing"),
    )
    report = await run_doctor()
    assert report.verdict == "WARN"
    assert report.network is not None and report.network["error"] == "ip missing"

    async def fake_scan(cidr, port=502, timeout=0.2, concurrency=64):
        return ["192.168.1.5"]

    monkeypatch.setattr("deltactl.doctor.scan_subnet", fake_scan)
    report = await run_doctor(scan="192.168.1.0/24")
    scan_check = next(check for check in report.checks if check.name == "scan")
    assert "192.168.1.5" in scan_check.detail
