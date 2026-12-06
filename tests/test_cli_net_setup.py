# tests/test_cli_net_setup.py
import json

import pytest

from deltactl.cli import main
from deltactl.net_inventory import AdapterInfo, NetworkSnapshot
from deltactl.net_setup import FixResult, RestoreResult


def snapshot(*, ethernet_ip="169.254.161.35/16", extra=()):
    return NetworkSnapshot(
        adapters=(
            AdapterInfo(
                name="Ethernet",
                description="Realtek",
                status="up",
                media="wired",
                is_physical=True,
                ipv4_cidrs=(ethernet_ip,),
                dhcp_enabled=True,
                raw_media_type="802.3",
            ),
            AdapterInfo(
                name="WiFi",
                status="up",
                media="wireless",
                is_physical=True,
                ipv4_cidrs=("192.168.0.117/24",),
                is_default_route=True,
            ),
            *extra,
        ),
        platform="Windows",
        backend="powershell",
        default_route_interfaces=("WiFi",),
    )


@pytest.fixture
def offline(monkeypatch):
    async def unreachable(target, port=502, timeout=2.0):
        return False

    monkeypatch.setattr("deltactl.cli.plc_already_reachable", unreachable)
    monkeypatch.setattr("deltactl.cli.safe_collect_network_snapshot", lambda: snapshot())
    monkeypatch.setattr("deltactl.net_setup._ping_in_use", lambda address: False)


def test_net_setup_dry_run_text_and_json(capsys, offline):
    assert main(["net-setup", "--host", "192.168.1.5", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "Planned change" in out and "192.168.1.250/24" in out
    assert "Dry run" in out

    assert main(["net-setup", "--host", "192.168.1.5", "--dry-run", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert payload["plan"]["interface"] == "Ethernet"
    assert payload["plan"]["host_address"] == "192.168.1.250/24"


def test_net_setup_already_reachable(capsys, monkeypatch):
    async def reachable(target, port=502, timeout=2.0):
        return True

    monkeypatch.setattr("deltactl.cli.plc_already_reachable", reachable)
    assert main(["net-setup", "--host", "192.168.1.5"]) == 0
    assert "already reachable" in capsys.readouterr().out


def test_net_setup_apply_yes(capsys, monkeypatch, offline):
    calls = []

    async def fake_apply(plan, rollback_on_failure=False):
        calls.append(plan)
        return FixResult(
            ok=True,
            applied=True,
            restored=False,
            message="configured successfully",
            plan=plan,
            verification={
                "ok": True,
                "checks": [{"status": "PASS", "name": "tcp502", "detail": "ok"}],
            },
        )

    monkeypatch.setattr("deltactl.cli.apply_fix_plan", fake_apply)
    assert main(["net-setup", "--host", "192.168.1.5", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "PASS: configured successfully" in out
    assert calls and calls[0].interface == "Ethernet"


def test_net_setup_json_requires_yes(offline):
    with pytest.raises(SystemExit) as exc:
        main(["net-setup", "--host", "192.168.1.5", "--json"])
    assert exc.value.code == 2


def test_net_setup_restore_no_record(capsys, monkeypatch):
    monkeypatch.setattr(
        "deltactl.cli.restore_last_fix",
        lambda interface=None, dry_run=False: RestoreResult(
            ok=True,
            restored=False,
            message="no recorded network change to restore",
        ),
    )
    assert main(["net-setup", "--restore", "--dry-run"]) == 0
    assert "nothing" not in capsys.readouterr().out
    assert main(["net-setup", "--restore", "--dry-run", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True and payload["restored"] is False


def test_net_setup_restore_yes(capsys, monkeypatch):
    calls = []

    def fake_restore(interface=None, dry_run=False):
        calls.append((interface, dry_run))
        return RestoreResult(
            ok=True,
            restored=True,
            message="restored the previous configuration",
            commands=("netsh interface ipv4 set address name=Ethernet source=dhcp",),
        )

    monkeypatch.setattr("deltactl.cli.restore_last_fix", fake_restore)
    assert main(["net-setup", "--restore", "--yes"]) == 0
    assert calls == [(None, False)]
    out = capsys.readouterr().out
    assert "restored" in out and "source=dhcp" in out


def test_net_setup_prefix_validation(offline):
    with pytest.raises(SystemExit) as exc:
        main(["net-setup", "--host", "192.168.1.5", "--dry-run", "--prefix", "40"])
    assert exc.value.code == 2


def test_net_setup_validates_interface_and_address_before_precheck(offline):
    with pytest.raises(SystemExit) as exc:
        main(
            [
                "net-setup",
                "--host",
                "192.168.1.5",
                "--dry-run",
                "--interface",
                "Missing",
            ]
        )
    assert exc.value.code == 2

    with pytest.raises(SystemExit) as exc:
        main(
            [
                "net-setup",
                "--host",
                "192.168.1.5",
                "--dry-run",
                "--address",
                "10.0.0.1",
            ]
        )
    assert exc.value.code == 2

    with pytest.raises(SystemExit) as exc:
        main(
            [
                "net-setup",
                "--host",
                "192.168.1.5",
                "--dry-run",
                "--address",
                "not-an-ip",
            ]
        )
    assert exc.value.code == 2


def test_net_setup_ambiguous_interface(monkeypatch, capsys):
    async def unreachable(target, port=502, timeout=2.0):
        return False

    two = snapshot(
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
    monkeypatch.setattr("deltactl.cli.plc_already_reachable", unreachable)
    monkeypatch.setattr("deltactl.cli.safe_collect_network_snapshot", lambda: two)
    assert main(["net-setup", "--host", "192.168.1.5", "--dry-run"]) == 2
    assert "Multiple" in capsys.readouterr().err


def test_net_setup_requires_subnet_change(monkeypatch, capsys):
    async def unreachable(target, port=502, timeout=2.0):
        return False

    monkeypatch.setattr("deltactl.cli.plc_already_reachable", unreachable)
    monkeypatch.setattr(
        "deltactl.cli.safe_collect_network_snapshot",
        lambda: snapshot(ethernet_ip="192.168.1.250/24"),
    )
    assert main(["net-setup", "--host", "192.168.1.5", "--dry-run"]) == 1
    assert "already inside" in capsys.readouterr().err
