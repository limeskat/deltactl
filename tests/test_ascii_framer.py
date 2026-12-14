# tests/test_ascii_framer.py
import json

import pytest
from pymodbus.framer import FramerType

from deltactl import DeltaPLC
from deltactl.cli import main
from deltactl.doctor import run_doctor
from deltactl.errors import DeltaPLCError, DeltaValueError
from deltactl.mock import MockServer
from deltactl.planning import make_tags, plan_reads
from deltactl.transport import AsyncDeltaPLC, resolve_framer


@pytest.fixture(scope="module")
def ascii_mock():
    server = MockServer(port=0, framer="ascii", seed={"D100": 42})
    server.start()
    yield server
    server.stop()


@pytest.fixture(scope="module")
def socket_mock():
    server = MockServer(port=0, seed={"D100": 42})
    server.start()
    yield server
    server.stop()


def _cli(mock, *argv):
    return main([*argv, "--host", "127.0.0.1", "--port", str(mock.address[1]), "--timeout", "2"])


# -- resolve_framer --------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("socket", ("socket", FramerType.SOCKET)),
        ("ascii", ("ascii", FramerType.ASCII)),
        ("ASCII", ("ascii", FramerType.ASCII)),
        ("Socket", ("socket", FramerType.SOCKET)),
        (" ascii ", ("ascii", FramerType.ASCII)),
    ],
)
def test_resolve_framer_normalizes(raw, expected):
    assert resolve_framer(raw) == expected


@pytest.mark.parametrize("raw", ["rtu", "tls", "", "foo", "socket2"])
def test_resolve_framer_invalid(raw):
    with pytest.raises(DeltaValueError, match="framer"):
        resolve_framer(raw)


# -- client construction ---------------------------------------------------


async def test_async_client_framer_default_and_ascii():
    default_client = AsyncDeltaPLC("127.0.0.1", timeout=1)
    assert default_client.framer == "socket"
    await default_client.close()

    ascii_client = AsyncDeltaPLC("127.0.0.1", timeout=1, framer="ascii")
    assert ascii_client.framer == "ascii"
    await ascii_client.close()


async def test_async_client_invalid_framer():
    with pytest.raises(DeltaValueError, match="framer"):
        AsyncDeltaPLC("127.0.0.1", timeout=1, framer="rtu")


def test_sync_client_framer_default_and_ascii():
    default_client = DeltaPLC("127.0.0.1", timeout=1)
    try:
        assert default_client.framer == "socket"
    finally:
        default_client.close()

    ascii_client = DeltaPLC("127.0.0.1", timeout=1, framer="ascii")
    try:
        assert ascii_client.framer == "ascii"
        assert ascii_client._client.framer == "ascii"
    finally:
        ascii_client.close()


def test_sync_client_invalid_framer():
    with pytest.raises(DeltaValueError, match="framer"):
        DeltaPLC("127.0.0.1", timeout=1, framer="rtu")


def test_mock_server_framer_default_ascii_and_invalid():
    assert MockServer(port=0).framer == "socket"
    assert MockServer(port=0, framer="ascii").framer == "ascii"
    assert MockServer(port=0, framer="ASCII").framer == "ascii"
    with pytest.raises(DeltaValueError, match="framer"):
        MockServer(port=0, framer="rtu")


# -- real ASCII-over-TCP loopback ------------------------------------------


async def test_async_ascii_loopback(ascii_mock):
    async with AsyncDeltaPLC(
        "127.0.0.1", port=ascii_mock.address[1], timeout=2, framer="ascii"
    ) as plc:
        assert plc.framer == "ascii"
        assert plc.detected_d1001 == 0x7C21
        assert plc.detected_profile is not None
        assert await plc.read("D100") == 42
        await plc.write("D9000", 7)
        assert await plc.read("D9000") == 7
        assert await plc.read_many(["D100", "M1000"]) == {"D100": 42, "M1000": True}
        groups = plan_reads(make_tags(["D100", "D9000"]))
        results = await plc.read_planned(groups)
        assert len(results) >= 1
        assert all(result.error is None for result in results)


def test_sync_ascii_loopback(ascii_mock):
    with DeltaPLC("127.0.0.1", port=ascii_mock.address[1], timeout=2, framer="ascii") as plc:
        assert plc.framer == "ascii"
        assert plc.detected_d1001 == 0x7C21
        assert plc.read("D100") == 42
        plc.write("D9001", 99)
        assert plc.read("D9001") == 99
        assert plc.read_many(["D100", "M1000"]) == {"D100": 42, "M1000": True}
        groups = plan_reads(make_tags(["D9001"]))
        results = plc.read_planned(groups)
        assert results[0].error is None
        assert results[0].registers == [99]


async def test_mismatched_framer_socket_client_ascii_server(ascii_mock):
    client = AsyncDeltaPLC(
        "127.0.0.1", port=ascii_mock.address[1], timeout=0.5, read_retries=0, framer="socket"
    )
    try:
        with pytest.warns(UserWarning, match="failed to detect"):
            await client.connect()
        with pytest.raises(DeltaPLCError):
            await client.read("D100")
    finally:
        await client.close()


async def test_mismatched_framer_ascii_client_socket_server(socket_mock):
    client = AsyncDeltaPLC(
        "127.0.0.1", port=socket_mock.address[1], timeout=0.5, read_retries=0, framer="ascii"
    )
    try:
        with pytest.warns(UserWarning, match="failed to detect"):
            await client.connect()
        with pytest.raises(DeltaPLCError):
            await client.read("D100")
    finally:
        await client.close()


async def test_run_doctor_ascii(ascii_mock):
    report = await run_doctor("127.0.0.1", port=ascii_mock.address[1], timeout=2, framer="ascii")
    assert report.verdict == "PASS", report.to_dict()
    assert report.plc is not None
    assert report.plc["firmware"] == "0x7C21"


# -- CLI -------------------------------------------------------------------


def test_cli_framer_help_text():
    from deltactl.cli import build_parser

    help_text = build_parser().format_help()
    assert "--framer" in help_text
    assert "DVPSimulator" in help_text


def test_cli_read_write_ascii_flag(ascii_mock, capsys):
    assert _cli(ascii_mock, "read", "D100", "--framer", "ascii") == 0
    assert "D100 = 42" in capsys.readouterr().out
    assert _cli(ascii_mock, "write", "D9002", "123", "--framer", "ascii") == 0
    capsys.readouterr()
    assert _cli(ascii_mock, "read", "D9002", "--framer", "ascii") == 0
    assert "D9002 = 123" in capsys.readouterr().out


def test_cli_watch_ascii_flag(ascii_mock, capsys):
    assert _cli(ascii_mock, "watch", "D100", "--count", "1", "--framer", "ascii") == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[0])["values"] == {"D100": 42}


def test_cli_doctor_ascii_flag(ascii_mock, capsys):
    assert _cli(ascii_mock, "doctor", "--framer", "ascii", "--json") in (0, 1)
    payload = json.loads(capsys.readouterr().out)
    modbus_check = next(c for c in payload["checks"] if c["name"] == "modbus")
    assert modbus_check["status"] == "PASS"


def test_cli_series_detect_ascii_flag(ascii_mock, capsys):
    assert _cli(ascii_mock, "series-detect", "--framer", "ascii") == 0
    assert "0x7C21" in capsys.readouterr().out


def test_cli_framer_env_var(ascii_mock, capsys, monkeypatch):
    monkeypatch.setenv("DELTA_PLC_FRAMER", "ascii")
    assert _cli(ascii_mock, "read", "D100") == 0
    assert "D100 = 42" in capsys.readouterr().out


def test_cli_framer_config_file(ascii_mock, capsys, tmp_path, monkeypatch):
    cfg_file = tmp_path / "config.json"
    monkeypatch.setattr("deltactl.config.get_config_path", lambda: cfg_file)
    cfg_file.write_text(json.dumps({"schema_version": 1, "framer": "ascii"}))
    assert _cli(ascii_mock, "read", "D100") == 0
    assert "D100 = 42" in capsys.readouterr().out


def test_cli_framer_precedence(ascii_mock, capsys, tmp_path, monkeypatch):
    cfg_file = tmp_path / "config.json"
    monkeypatch.setattr("deltactl.config.get_config_path", lambda: cfg_file)
    # Config (socket, wrong) overridden by env (ascii, right).
    cfg_file.write_text(json.dumps({"schema_version": 1, "framer": "socket"}))
    monkeypatch.setenv("DELTA_PLC_FRAMER", "ascii")
    assert _cli(ascii_mock, "read", "D100") == 0
    capsys.readouterr()
    # Env (socket, wrong) overridden by flag (ascii, right).
    monkeypatch.setenv("DELTA_PLC_FRAMER", "socket")
    assert _cli(ascii_mock, "read", "D100", "--framer", "ascii") == 0
    assert "D100 = 42" in capsys.readouterr().out


def test_cli_framer_empty_config_is_socket(socket_mock, capsys, tmp_path, monkeypatch):
    cfg_file = tmp_path / "config.json"
    monkeypatch.setattr("deltactl.config.get_config_path", lambda: cfg_file)
    cfg_file.write_text(json.dumps({"schema_version": 1, "framer": ""}))
    assert _cli(socket_mock, "read", "D100") == 0
    assert "D100 = 42" in capsys.readouterr().out


def test_cli_framer_invalid_flag(ascii_mock, capsys):
    with pytest.raises(SystemExit) as exc:
        _cli(ascii_mock, "read", "D100", "--framer", "rtu")
    assert exc.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


def test_cli_framer_invalid_env(ascii_mock, capsys, monkeypatch):
    monkeypatch.setenv("DELTA_PLC_FRAMER", "rtu")
    with pytest.raises(SystemExit) as exc:
        _cli(ascii_mock, "read", "D100")
    assert exc.value.code == 2
    assert "unknown framer 'rtu'" in capsys.readouterr().err


def test_cli_framer_invalid_config(ascii_mock, capsys, tmp_path, monkeypatch):
    cfg_file = tmp_path / "config.json"
    monkeypatch.setattr("deltactl.config.get_config_path", lambda: cfg_file)
    cfg_file.write_text(json.dumps({"schema_version": 1, "framer": "bogus"}))
    with pytest.raises(SystemExit) as exc:
        _cli(ascii_mock, "read", "D100")
    assert exc.value.code == 2
    assert "unknown framer 'bogus'" in capsys.readouterr().err


def test_cli_mock_ascii_flag_and_env(monkeypatch):
    captured = []

    def fake_serve(self):
        captured.append(self)
        raise KeyboardInterrupt

    monkeypatch.setattr("deltactl.mock.MockServer.serve", fake_serve)
    assert main(["mock", "--listen", "127.0.0.1:0", "--framer", "ascii"]) == 0
    assert captured[-1].framer == "ascii"

    monkeypatch.setenv("DELTA_PLC_FRAMER", "ascii")
    assert main(["mock", "--listen", "127.0.0.1:0"]) == 0
    assert captured[-1].framer == "ascii"


def test_cli_mock_invalid_framer_env(capsys, monkeypatch):
    monkeypatch.setenv("DELTA_PLC_FRAMER", "rtu")
    with pytest.raises(SystemExit) as exc:
        main(["mock", "--listen", "127.0.0.1:0"])
    assert exc.value.code == 2
    assert "unknown framer 'rtu'" in capsys.readouterr().err
