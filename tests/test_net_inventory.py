# tests/test_net_inventory.py
import ipaddress
import json
from pathlib import Path

import pytest

from deltactl.net_inventory import (
    AdapterInfo,
    NetworkSnapshot,
    choose_host_address,
    parse_windows_inventory,
    route_interface_for,
    safe_collect_network_snapshot,
    select_candidate_adapter,
)


def _incident_payload() -> dict:
    physical = [
        {
            "Name": "Ethernet",
            "InterfaceIndex": 21,
            "InterfaceDescription": "Realtek PCIe GbE Family Controller",
            "Status": "Up",
            "LinkSpeed": "100 Mbps",
            "MacAddress": "08-8F-C3-47-6B-A5",
            "PhysicalMediaType": "802.3",
            "Virtual": False,
        },
        {
            "Name": "WiFi",
            "InterfaceIndex": 19,
            "InterfaceDescription": "Intel(R) Wireless-AC 9462",
            "Status": "Up",
            "LinkSpeed": "150 Mbps",
            "MacAddress": "50-84-92-26-42-BF",
            "PhysicalMediaType": "Native 802.11",
            "Virtual": False,
        },
    ]
    adapters = physical + [
        {
            "Name": "Ethernet 2",
            "InterfaceIndex": 14,
            "InterfaceDescription": "HMI Ethernet Adapter",
            "Status": "Disconnected",
            "LinkSpeed": "10 Mbps",
            "MacAddress": "00-FF-8B-0B-79-74",
            "PhysicalMediaType": "Unspecified",
            "Virtual": False,
        },
        {
            "Name": "Ethernet 3",
            "InterfaceIndex": 2,
            "InterfaceDescription": "DIACom Ethernet Adapter",
            "Status": "Disconnected",
            "LinkSpeed": "10 Mbps",
            "MacAddress": "00-FF-04-35-CE-61",
            "PhysicalMediaType": "Unspecified",
            "Virtual": False,
        },
    ]
    ipv4 = [
        {
            "InterfaceIndex": 21,
            "InterfaceAlias": "Ethernet",
            "IPAddress": "169.254.161.35",
            "PrefixLength": 16,
            "AddressState": 4,
            "PrefixOrigin": 2,
        },
        {
            "InterfaceIndex": 19,
            "InterfaceAlias": "WiFi",
            "IPAddress": "192.168.0.117",
            "PrefixLength": 24,
            "AddressState": 4,
            "PrefixOrigin": 3,
        },
        {
            "InterfaceIndex": 14,
            "InterfaceAlias": "Ethernet 2",
            "IPAddress": "169.254.87.63",
            "PrefixLength": 16,
            "AddressState": 1,
            "PrefixOrigin": 2,
        },
        {
            "InterfaceIndex": 2,
            "InterfaceAlias": "Ethernet 3",
            "IPAddress": "169.254.250.77",
            "PrefixLength": 16,
            "AddressState": 1,
            "PrefixOrigin": 2,
        },
    ]
    ipif = [
        {"InterfaceIndex": 21, "InterfaceAlias": "Ethernet", "Dhcp": 1},
        {"InterfaceIndex": 19, "InterfaceAlias": "WiFi", "Dhcp": 1},
        {"InterfaceIndex": 14, "InterfaceAlias": "Ethernet 2", "Dhcp": 1},
        {"InterfaceIndex": 2, "InterfaceAlias": "Ethernet 3", "Dhcp": 1},
    ]
    defaults = [{"InterfaceIndex": 19, "InterfaceAlias": "WiFi", "NextHop": "192.168.0.1"}]
    dns = [{"InterfaceIndex": 19, "ServerAddresses": ["192.168.0.1"]}]
    return {
        "physical": physical,
        "adapters": adapters,
        "ipv4": ipv4,
        "ipif": ipif,
        "defaults": defaults,
        "dns": dns,
    }


def test_windows_incident_regression_selects_ethernet():
    snapshot = parse_windows_inventory(json.dumps(_incident_payload()))
    by_name = {adapter.name: adapter for adapter in snapshot.adapters}
    ethernet = by_name["Ethernet"]
    wifi = by_name["WiFi"]

    assert ethernet.status == "up"
    assert ethernet.media == "wired"
    assert ethernet.is_physical
    assert ethernet.dhcp_enabled is True
    assert ethernet.is_default_route is False
    assert wifi.media == "wireless"
    assert wifi.is_default_route is True
    assert wifi.gateway == "192.168.0.1"
    assert by_name["Ethernet 2"].status == "down"

    selected, candidates, reason = select_candidate_adapter(
        snapshot.adapters, ipaddress.IPv4Address("192.168.1.5")
    )
    assert selected is not None and selected.name == "Ethernet"
    assert candidates == [selected]
    assert reason == "unique_wired_candidate"

    address = choose_host_address(ipaddress.IPv4Address("192.168.1.5"), 24, snapshot.adapters)
    assert str(address) == "192.168.1.250/24"


def test_windows_parser_handles_manual_and_duplicate_states():
    payload = _incident_payload()
    payload["ipv4"][0]["PrefixOrigin"] = 1
    payload["ipv4"][0]["AddressState"] = 2
    snapshot = parse_windows_inventory(payload)
    ethernet = next(adapter for adapter in snapshot.adapters if adapter.name == "Ethernet")
    assert ethernet.manual_ipv4_cidrs == ("169.254.161.35/16",)
    assert dict(ethernet.address_states)["169.254.161.35"] == "Duplicate"


def test_windows_parser_rejects_empty_payload():
    from deltactl.net_inventory import NetworkInventoryError

    with pytest.raises(NetworkInventoryError):
        parse_windows_inventory({"adapters": [], "physical": []})
    with pytest.raises(NetworkInventoryError):
        parse_windows_inventory("not json")


def test_linux_desktop_fixture_selects_usb_ethernet(tmp_path, monkeypatch):
    from deltactl.net_inventory import _collect_linux

    root = tmp_path / "net"
    root.mkdir()

    def add(name: str, *, devtype: str | None = None, carrier: str | None = "1") -> Path:
        path = root / name
        path.mkdir()
        (path / "type").write_text("1")
        (path / "operstate").write_text("up" if carrier == "1" else "down")
        (path / "address").write_text("00:11:22:33:44:55")
        (path / "ifindex").write_text("7")
        if carrier is not None:
            (path / "carrier").write_text(carrier)
        if devtype is not None:
            (path / "uevent").write_text(f"DEVTYPE={devtype}\n")
        return path

    add("wlp0s20f3", devtype="wlan").joinpath("wireless").mkdir()
    add("enp2s0", carrier="0").joinpath("device").mkdir()
    usb = add("enx00e04c6801a2")
    usb.joinpath("device").mkdir()
    (usb / "speed").write_text("1000")
    add("docker0", devtype="bridge")
    add("wg0", devtype="wireguard")
    lo = add("lo")
    (lo / "type").write_text("772")

    def fake_json(argv, *, timeout=5.0):
        if "addr" in argv:
            return [
                {
                    "ifname": "wlp0s20f3",
                    "addr_info": [{"family": "inet", "local": "192.168.0.117", "prefixlen": 24}],
                },
                {
                    "ifname": "enx00e04c6801a2",
                    "addr_info": [{"family": "inet", "local": "10.1.2.3", "prefixlen": 24}],
                },
            ]
        if "route" in argv:
            return [{"dst": "default", "gateway": "192.168.0.1", "dev": "wlp0s20f3"}]
        return None

    monkeypatch.setattr("deltactl.net_inventory._run_json", fake_json)
    monkeypatch.setattr(
        "deltactl.net_inventory._collect_nmcli",
        lambda: {
            "wlp0s20f3": {
                "type": "wifi",
                "state": "connected",
                "connection": "Home WiFi",
            },
            "enx00e04c6801a2": {
                "type": "ethernet",
                "state": "disconnected",
                "connection": "",
            },
            "docker0": {"type": "bridge", "state": "unmanaged", "connection": ""},
        },
    )

    snapshot = _collect_linux(root)
    by_name = {adapter.name: adapter for adapter in snapshot.adapters}
    assert by_name["wlp0s20f3"].media == "wireless"
    assert by_name["wlp0s20f3"].is_default_route
    assert by_name["enp2s0"].status == "down"
    assert by_name["enx00e04c6801a2"].media == "wired"
    assert by_name["enx00e04c6801a2"].nm_managed is True
    assert by_name["enx00e04c6801a2"].speed_mbps == 1000
    assert by_name["docker0"].media == "virtual"
    assert by_name["wg0"].media == "virtual"
    assert by_name["lo"].media == "loopback"

    selected, _candidates, _reason = select_candidate_adapter(
        snapshot.adapters, ipaddress.IPv4Address("192.168.7.5")
    )
    assert selected is not None and selected.name == "enx00e04c6801a2"


def test_selection_refuses_ambiguity_and_default_route():
    def adapter(name, *, default=False, status="up", media="wired", ip=()):
        return AdapterInfo(
            name=name,
            status=status,
            media=media,
            is_physical=True,
            ipv4_cidrs=tuple(ip),
            is_default_route=default,
        )

    target = ipaddress.IPv4Address("192.168.1.5")
    selected, candidates, reason = select_candidate_adapter(
        [adapter("eth0"), adapter("eth1")], target
    )
    assert selected is None and len(candidates) == 2 and "Multiple" in reason

    selected, candidates, reason = select_candidate_adapter([adapter("eth0", default=True)], target)
    assert selected is None and candidates == [] and "default route" in reason

    selected, candidates, reason = select_candidate_adapter(
        [adapter("eth0", status="down")], target
    )
    assert selected is None and "No eligible" in reason

    selected, _candidates, reason = select_candidate_adapter(
        [adapter("eth0", ip=("192.168.1.250/24",))], target
    )
    assert selected is None and "already inside" in reason

    selected, _candidates, reason = select_candidate_adapter(
        [adapter("eth0")], ipaddress.IPv4Address("127.0.0.1")
    )
    assert selected is None and "loopback" in reason


def test_explicit_interface_validation():
    adapters = [
        AdapterInfo("Ethernet", status="up", media="wired", is_physical=True),
        AdapterInfo("Ethernet 2", status="down", media="wired", is_physical=True),
    ]
    target = ipaddress.IPv4Address("192.168.1.5")
    selected, _candidates, reason = select_candidate_adapter(
        adapters, target, explicit_interface="ethernet"
    )
    assert selected is not None and selected.name == "Ethernet" and reason == "explicit"

    selected, candidates, reason = select_candidate_adapter(
        adapters, target, explicit_interface="Ethernet 2"
    )
    assert selected is None and candidates[0].name == "Ethernet 2" and "no link" in reason

    selected, _candidates, reason = select_candidate_adapter(
        adapters, target, explicit_interface="missing"
    )
    assert selected is None and "not found" in reason


def test_choose_host_address_collisions_and_validation():
    target = ipaddress.IPv4Address("192.168.1.5")
    occupied = [
        AdapterInfo(
            name="WiFi",
            status="up",
            media="wireless",
            ipv4_cidrs=("192.168.1.250/24",),
        )
    ]
    chosen = choose_host_address(target, 24, occupied)
    assert str(chosen) == "192.168.1.249/24"

    chosen = choose_host_address(
        target,
        24,
        [],
        is_unavailable=lambda address: str(address) in {"192.168.1.250", "192.168.1.249"},
    )
    assert str(chosen) == "192.168.1.251/24"

    assert str(choose_host_address("192.168.1.250", 24, [])) == "192.168.1.249/24"
    assert str(choose_host_address(target, 24, [], "192.168.1.100")) == "192.168.1.100/24"

    with pytest.raises(ValueError, match="not in target subnet"):
        choose_host_address(target, 24, [], "10.0.0.1")
    with pytest.raises(ValueError, match="conflicts"):
        choose_host_address(target, 24, [], "192.168.1.5")
    with pytest.raises(ValueError, match="Prefix length"):
        choose_host_address(target, 31, [])


def test_route_lookup_linux_json(monkeypatch):
    monkeypatch.setattr(
        "deltactl.net_inventory._run_json", lambda argv, timeout=5.0: [{"dev": "enp1s0"}]
    )
    assert route_interface_for("192.168.1.5", system="Linux") == "enp1s0"


def test_safe_collect_reports_unsupported_platform():
    snapshot = safe_collect_network_snapshot("Darwin")
    assert isinstance(snapshot, NetworkSnapshot)
    assert snapshot.error and "not implemented" in snapshot.error
    assert snapshot.to_dict()["adapters"] == []


def test_windows_collection_is_one_powershell_process(monkeypatch):
    from deltactl.net_inventory import collect_network_snapshot

    calls = []

    class Result:
        returncode = 0
        stdout = json.dumps(_incident_payload())
        stderr = ""

    def fake_run(cmd, **kwargs):
        calls.append((list(cmd), kwargs))
        return Result()

    monkeypatch.setattr("deltactl.net_inventory.platform.system", lambda: "Windows")
    monkeypatch.setattr("deltactl.net_inventory.subprocess.run", fake_run)
    snapshot = collect_network_snapshot("Windows")
    assert snapshot.backend == "powershell"
    assert len(calls) == 1
    command, kwargs = calls[0]
    assert "-NonInteractive" in command
    assert kwargs["timeout"] >= 10
    assert kwargs["check"] is False


def test_powershell_json_failure_modes(monkeypatch):
    from deltactl.net_inventory import NetworkInventoryError, _run_powershell_json

    class Result:
        def __init__(self, returncode=0, stdout="", stderr=""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    monkeypatch.setattr(
        "deltactl.net_inventory.subprocess.run", lambda *a, **kw: Result(1, "", "boom")
    )
    with pytest.raises(NetworkInventoryError, match="exited 1"):
        _run_powershell_json("x")

    monkeypatch.setattr("deltactl.net_inventory.subprocess.run", lambda *a, **kw: Result(0, "", ""))
    with pytest.raises(NetworkInventoryError, match="no output"):
        _run_powershell_json("x")

    monkeypatch.setattr(
        "deltactl.net_inventory.subprocess.run", lambda *a, **kw: Result(0, "not json", "")
    )
    with pytest.raises(NetworkInventoryError, match="invalid JSON"):
        _run_powershell_json("x")

    def raises(*args, **kwargs):
        raise OSError("powershell missing")

    monkeypatch.setattr("deltactl.net_inventory.subprocess.run", raises)
    with pytest.raises(NetworkInventoryError, match="failed"):
        _run_powershell_json("x")


def test_run_json_failure_modes(monkeypatch):
    from deltactl.net_inventory import NetworkInventoryError, _run_json

    class Result:
        def __init__(self, returncode=0, stdout='{"ok": true}', stderr=""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    monkeypatch.setattr("deltactl.net_inventory.subprocess.run", lambda *a, **kw: Result())
    assert _run_json(["ip"]) == {"ok": True}

    monkeypatch.setattr(
        "deltactl.net_inventory.subprocess.run",
        lambda *a, **kw: Result(1, "", "bad"),
    )
    with pytest.raises(NetworkInventoryError, match="exited 1"):
        _run_json(["ip"])

    monkeypatch.setattr(
        "deltactl.net_inventory.subprocess.run",
        lambda *a, **kw: Result(0, "not json", ""),
    )
    with pytest.raises(NetworkInventoryError, match="invalid JSON"):
        _run_json(["ip"])


def test_linux_fallbacks_and_nmcli_parser(tmp_path, monkeypatch):
    from deltactl.net_inventory import (
        NetworkInventoryError,
        _collect_linux,
        _collect_nmcli,
        _linux_addr_fallback,
        _linux_route_fallback,
        _split_nmcli,
    )

    root = tmp_path / "net"
    eth = root / "eth0"
    eth.mkdir(parents=True)
    (eth / "type").write_text("1")
    (eth / "operstate").write_text("up")
    (eth / "carrier").write_text("1")
    (eth / "device").mkdir()
    (eth / "address").write_text("00:11:22:33:44:55")

    def fail_json(argv, *, timeout=5.0):
        raise NetworkInventoryError("no -j")

    monkeypatch.setattr("deltactl.net_inventory._run_json", fail_json)
    monkeypatch.setattr(
        "deltactl.net_inventory._linux_addr_fallback",
        lambda: {"eth0": ["192.168.1.250/24"]},
    )
    monkeypatch.setattr(
        "deltactl.net_inventory._linux_route_fallback",
        lambda: (["wlan0"], {"wlan0": "192.168.0.1"}),
    )
    monkeypatch.setattr("deltactl.net_inventory._collect_nmcli", dict)
    snapshot = _collect_linux(root)
    assert snapshot.adapters[0].ipv4_cidrs == ("192.168.1.250/24",)
    assert snapshot.default_route_interfaces == ("wlan0",)

    class Result:
        returncode = 0
        stdout = (
            "eth0:ethernet:connected:Wired connection 1\n"
            "wlan0:wifi:disconnected:\n"
            "bridge0:bridge:unmanaged:\\:\n"
        )

    monkeypatch.setattr("deltactl.net_inventory.shutil.which", lambda name: "nmcli")
    monkeypatch.setattr("deltactl.net_inventory.subprocess.run", lambda *a, **kw: Result())
    devices = _collect_nmcli()
    assert devices["eth0"]["connection"] == "Wired connection 1"
    assert devices["bridge0"]["state"] == "unmanaged"
    assert _split_nmcli("a:b\\:c:d") == ["a", "b:c", "d"]

    class AddrResult:
        returncode = 0
        stdout = "2: eth0    inet 192.168.1.250/24 brd 192.168.1.255 scope global eth0\n"
        stderr = ""

    monkeypatch.setattr("deltactl.net_inventory.subprocess.run", lambda *a, **kw: AddrResult())
    assert _linux_addr_fallback() == {"eth0": ["192.168.1.250/24"]}

    class RouteResult:
        returncode = 0
        stdout = "default via 192.168.0.1 dev wlan0 proto dhcp metric 600\n"
        stderr = ""

    monkeypatch.setattr("deltactl.net_inventory.subprocess.run", lambda *a, **kw: RouteResult())
    assert _linux_route_fallback() == (["wlan0"], {"wlan0": "192.168.0.1"})


def test_route_lookup_linux_text_fallback(monkeypatch):
    from deltactl.net_inventory import NetworkInventoryError, route_interface_for

    def fail_json(argv, *, timeout=5.0):
        raise NetworkInventoryError("no -j")

    class Result:
        returncode = 0
        stdout = "192.168.1.5 via 192.168.1.1 dev enp1s0 src 192.168.1.250"

    monkeypatch.setattr("deltactl.net_inventory._run_json", fail_json)
    monkeypatch.setattr("deltactl.net_inventory.subprocess.run", lambda *a, **kw: Result())
    assert route_interface_for("192.168.1.5", system="Linux") == "enp1s0"


def test_helper_classification_and_to_dict():
    from deltactl.net_inventory import (
        _parse_speed_mbps,
        _windows_media,
    )

    assert _parse_speed_mbps("100 Mbps") == 100
    assert _parse_speed_mbps("1 Gbps") == 1000
    assert _parse_speed_mbps("2.5 Gbps") == 2500
    assert _parse_speed_mbps("unknown") is None
    assert _windows_media("Native 802.11", True, False) == "wireless"
    assert _windows_media("802.3", True, False) == "wired"
    assert _windows_media("802.3", True, True) == "virtual"
    assert _windows_media(None, False, False) == "virtual"

    adapter = AdapterInfo(
        name="Ethernet",
        status="up",
        media="wired",
        is_physical=True,
        ipv4_cidrs=("192.168.1.250/24", "not-a-cidr"),
    )
    assert adapter.contains_ip(ipaddress.IPv4Address("192.168.1.5")) is True
    assert adapter.contains_ip(ipaddress.IPv4Address("10.0.0.1")) is False
    assert adapter.to_dict()["ipv4"] == ["192.168.1.250/24", "not-a-cidr"]


def test_choose_host_address_exhaustion():
    with pytest.raises(RuntimeError, match="No free host"):
        choose_host_address(
            "192.168.1.5",
            24,
            [],
            is_unavailable=lambda address: True,
        )


def test_collect_linux_missing_sysfs(tmp_path):
    from deltactl.net_inventory import NetworkInventoryError, _collect_linux

    with pytest.raises(NetworkInventoryError, match="does not exist"):
        _collect_linux(tmp_path / "missing")
