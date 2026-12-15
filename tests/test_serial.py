# tests/test_serial.py
"""Serial (RS-232/RS-485 COM port) transport, doctor, and CLI tests.

Real end-to-end serial protocol tests run over a pymodbus
``ModbusSerialServer`` bound to a ``socket://127.0.0.1:<port>`` loopback URL,
so no physical COM hardware is required. The same URL shape is passed to the
client as ``serial_port=...``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import threading

import pytest
from pymodbus.framer import FramerType
from pymodbus.server import ModbusSerialServer

from deltactl import AsyncDeltaPLC, DeltaPLC
from deltactl.cli import main
from deltactl.doctor import run_doctor
from deltactl.errors import DeltaConnectionError, DeltaValueError
from deltactl.mock import MockServer, _build_device
from deltactl.planning import make_tags, plan_reads
from deltactl.transport import resolve_framer, validate_serial_settings


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class SerialLoopbackServer:
    """Threaded pymodbus ModbusSerialServer on a socket:// loopback URL."""

    def __init__(self, framer: str = "rtu") -> None:
        self.framer_name = framer
        self.url = f"socket://127.0.0.1:{_free_port()}"
        self._device, _values = _build_device(seed={"D100": 42})
        if framer == "rtu":
            self._framer_type, self._bytesize, self._parity = FramerType.RTU, 8, "N"
        else:
            self._framer_type, self._bytesize, self._parity = FramerType.ASCII, 7, "E"
        # pymodbus captures the running loop in the server constructor, so the
        # server itself is built on its own loop thread in _start_server().
        self._server: ModbusSerialServer | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._error: BaseException | None = None

    async def _start_server(self) -> None:
        self._server = ModbusSerialServer(
            self._device,
            framer=self._framer_type,
            port=self.url,
            baudrate=9600,
            bytesize=self._bytesize,
            parity=self._parity,
            stopbits=1,
            ignore_missing_devices=True,
        )
        await self._server.serve_forever(background=True)

    def _thread_main(self) -> None:
        loop = self._loop
        assert loop is not None
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._start_server())
        except BaseException as exc:  # noqa: BLE001 - surfaced from start()
            self._error = exc
        self._ready.set()
        if self._error is None:
            loop.run_forever()
        loop.close()

    def start(self) -> SerialLoopbackServer:
        """Bind the loopback listener on its thread; returns self."""
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._thread_main, name="delta-plc-serial-loopback", daemon=True
        )
        self._thread.start()
        assert self._ready.wait(5), "serial loopback server did not start within 5 s"
        if self._error is not None:
            self.stop()
            raise self._error
        return self

    def stop(self) -> None:
        """Shut the loopback server down; safe to call more than once."""
        if self._thread is not None and self._loop is not None:
            if self._server is not None:
                with contextlib.suppress(Exception):
                    asyncio.run_coroutine_threadsafe(self._server.shutdown(), self._loop).result(5)
            with contextlib.suppress(RuntimeError):
                self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(5)
        self._thread = None
        self._loop = None


@pytest.fixture(scope="module")
def rtu_server():
    server = SerialLoopbackServer("rtu").start()
    yield server
    server.stop()


@pytest.fixture(scope="module")
def ascii_server():
    server = SerialLoopbackServer("ascii").start()
    yield server
    server.stop()


@pytest.fixture(scope="module")
def tcp_mock():
    server = MockServer(port=0, seed={"D100": 42})
    server.start()
    yield server
    server.stop()


@pytest.fixture(autouse=True)
def _isolated_cli_config(tmp_path, monkeypatch):
    """Keep CLI tests hermetic: empty config file and no ambient DELTA_PLC_* env."""
    cfg_file = tmp_path / "config.json"
    monkeypatch.setattr("deltactl.config.get_config_path", lambda: cfg_file)
    for var in (
        "DELTA_PLC_HOST",
        "DELTA_PLC_PORT",
        "DELTA_PLC_SERIAL_PORT",
        "DELTA_PLC_BAUDRATE",
        "DELTA_PLC_BYTESIZE",
        "DELTA_PLC_PARITY",
        "DELTA_PLC_STOPBITS",
        "DELTA_PLC_LOCAL_ECHO",
        "DELTA_PLC_FRAMER",
        "DELTA_PLC_SERIES",
        "DELTA_PLC_UNIT",
        "DELTA_PLC_TIMEOUT",
    ):
        monkeypatch.delenv(var, raising=False)
    return cfg_file


# -- resolve_framer ----------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("socket", ("socket", FramerType.SOCKET)),
        ("ascii", ("ascii", FramerType.ASCII)),
        ("ASCII", ("ascii", FramerType.ASCII)),
    ],
)
def test_resolve_framer_tcp(raw, expected):
    assert resolve_framer(raw) == expected
    assert resolve_framer(raw, transport="tcp") == expected


@pytest.mark.parametrize("raw", ["rtu", "tls", "", "foo"])
def test_resolve_framer_tcp_rejects_serial_framers(raw):
    with pytest.raises(DeltaValueError, match="framer"):
        resolve_framer(raw, transport="tcp")


@pytest.mark.parametrize(
    "raw,expected_name",
    [("ascii", "ascii"), ("rtu", "rtu"), ("RTU", "rtu"), (" Ascii ", "ascii")],
)
def test_resolve_framer_serial(raw, expected_name):
    name, _ft = resolve_framer(raw, transport="serial")
    assert name == expected_name


@pytest.mark.parametrize("raw", ["socket", "tls", "", "bogus"])
def test_resolve_framer_serial_rejects_tcp_framers(raw):
    with pytest.raises(DeltaValueError, match="framer"):
        resolve_framer(raw, transport="serial")


def test_resolve_framer_invalid_transport():
    with pytest.raises(DeltaValueError, match="transport"):
        resolve_framer("ascii", transport="carrier-pigeon")


def test_validate_serial_settings_defaults():
    assert validate_serial_settings("ascii") == (9600, 7, "E", 1, False)
    assert validate_serial_settings("rtu") == (9600, 8, "N", 1, False)
    assert validate_serial_settings("socket") == (9600, 8, "N", 1, False)
    assert validate_serial_settings("ascii", bytesize=8, parity="n") == (9600, 8, "N", 1, False)


# -- AsyncDeltaPLC construction / validation ---------------------------------


async def test_async_serial_construction_defaults():
    ascii_client = AsyncDeltaPLC(serial_port="COM3", timeout=1)
    try:
        assert ascii_client.transport == "serial"
        assert ascii_client.host is None
        assert ascii_client.serial_port == "COM3"
        assert ascii_client.framer == "ascii"
        assert ascii_client.baudrate == 9600
        assert ascii_client.bytesize == 7
        assert ascii_client.parity == "E"
        assert ascii_client.stopbits == 1
        assert ascii_client.handle_local_echo is False
        assert ascii_client.endpoint == "COM3"
    finally:
        await ascii_client.close()

    rtu_client = AsyncDeltaPLC(serial_port="COM4", framer="rtu", parity="n", timeout=1)
    try:
        assert rtu_client.framer == "rtu"
        assert rtu_client.bytesize == 8
        assert rtu_client.parity == "N"
        assert rtu_client.endpoint == "COM4"
    finally:
        await rtu_client.close()

    tcp_client = AsyncDeltaPLC("127.0.0.1", timeout=1)
    try:
        assert tcp_client.transport == "tcp"
        assert tcp_client.serial_port is None
        assert tcp_client.framer == "socket"
        assert tcp_client.endpoint == "127.0.0.1:502"
    finally:
        await tcp_client.close()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"serial_port": "COM3", "baudrate": 0},
        {"serial_port": "COM3", "baudrate": -9600},
        {"serial_port": "COM3", "baudrate": True},
        {"serial_port": "COM3", "bytesize": 5},
        {"serial_port": "COM3", "bytesize": 9},
        {"serial_port": "COM3", "parity": "X"},
        {"serial_port": "COM3", "parity": ""},
        {"serial_port": "COM3", "stopbits": 0},
        {"serial_port": "COM3", "stopbits": 3},
        {"serial_port": "COM3", "handle_local_echo": "yes"},
        {"serial_port": "COM3", "framer": "socket"},
        {"serial_port": "COM3", "framer": "tls"},
        {"serial_port": ""},
        {"serial_port": "   "},
        {"serial_port": 123},
    ],
)
async def test_async_serial_invalid_params(kwargs):
    with pytest.raises(DeltaValueError):
        AsyncDeltaPLC(**kwargs)


async def test_async_mutual_exclusion():
    with pytest.raises(DeltaValueError, match="mutually exclusive"):
        AsyncDeltaPLC("127.0.0.1", serial_port="COM3")
    with pytest.raises(DeltaValueError, match="host|serial_port"):
        AsyncDeltaPLC()
    with pytest.raises(DeltaValueError, match="framer"):
        AsyncDeltaPLC("127.0.0.1", framer="rtu")
    with pytest.raises(DeltaValueError, match="framer"):
        AsyncDeltaPLC(serial_port="COM3", framer="socket")


async def test_async_missing_pyserial_maps_to_connection_error(monkeypatch):
    def raising_client(*args, **kwargs):
        raise RuntimeError("Please install pyserial (pip install pyserial)")

    monkeypatch.setattr("deltactl.transport.AsyncModbusSerialClient", raising_client)
    with pytest.raises(DeltaConnectionError, match="pyserial"):
        AsyncDeltaPLC(serial_port="COM3")


# -- DeltaPLC (sync facade) construction -------------------------------------


def test_sync_serial_construction_no_connect():
    plc = DeltaPLC(serial_port="COM3", timeout=1)
    try:
        assert plc.transport == "serial"
        assert plc.framer == "ascii"
        assert plc.serial_port == "COM3"
        assert plc.host is None
        assert plc.baudrate == 9600
        assert plc.bytesize == 7
        assert plc.parity == "E"
        assert plc.stopbits == 1
        assert plc.handle_local_echo is False
        assert plc.endpoint == "COM3"
    finally:
        plc.close()

    rtu = DeltaPLC(serial_port="COM4", framer="RTU", timeout=1)
    try:
        assert rtu.framer == "rtu"
        assert rtu.bytesize == 8
        assert rtu.parity == "N"
    finally:
        rtu.close()

    tcp = DeltaPLC("127.0.0.1", timeout=1)
    try:
        assert tcp.transport == "tcp"
        assert tcp.framer == "socket"
        assert tcp.endpoint == "127.0.0.1:502"
    finally:
        tcp.close()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"host": "127.0.0.1", "serial_port": "COM3"},
        {},
        {"serial_port": ""},
        {"serial_port": "COM3", "baudrate": 0},
        {"serial_port": "COM3", "bytesize": 6},
        {"serial_port": "COM3", "parity": "Z"},
        {"serial_port": "COM3", "stopbits": 3},
        {"serial_port": "COM3", "handle_local_echo": 1},
        {"serial_port": "COM3", "framer": "socket"},
        {"host": "127.0.0.1", "framer": "rtu"},
    ],
)
def test_sync_invalid_params_fail_before_thread(kwargs):
    before = threading.active_count()
    with pytest.raises(DeltaValueError):
        DeltaPLC(**kwargs)
    assert threading.active_count() == before


def test_sync_missing_pyserial_maps_to_connection_error(monkeypatch):
    def raising_client(*args, **kwargs):
        raise RuntimeError("Please install pyserial (pip install pyserial)")

    monkeypatch.setattr("deltactl.transport.AsyncModbusSerialClient", raising_client)
    with pytest.raises(DeltaConnectionError, match="pyserial"):
        DeltaPLC(serial_port="COM3", timeout=1)


# -- real serial loopback (async) --------------------------------------------


async def _exercise_async_serial(plc) -> None:
    assert plc.transport == "serial"
    assert plc.detected_d1001 == 0x7C21
    assert plc.detected_profile is not None
    assert await plc.read("D100") == 42
    assert await plc.read_u16("D100") == 42
    assert await plc.read_many(["D100", "M1000"]) == {"D100": 42, "M1000": True}
    groups = plan_reads(make_tags(["D100", "D9000"]))
    results = await plc.read_planned(groups)
    assert len(results) >= 1
    assert all(result.error is None for result in results)
    await plc.write("D9000", 7)
    assert await plc.read("D9000") == 7
    await plc.write_u16("D9001", 99)
    assert await plc.read_u16("D9001") == 99
    await plc.write_bits("M900", True)
    assert await plc.read("M900") is True


async def test_async_serial_loopback_rtu(rtu_server):
    async with AsyncDeltaPLC(serial_port=rtu_server.url, framer="rtu", timeout=2) as plc:
        assert plc.framer == "rtu"
        assert plc.bytesize == 8
        assert plc.parity == "N"
        await _exercise_async_serial(plc)


async def test_async_serial_loopback_ascii(ascii_server):
    async with AsyncDeltaPLC(serial_port=ascii_server.url, framer="ascii", timeout=2) as plc:
        assert plc.framer == "ascii"
        assert plc.bytesize == 7
        assert plc.parity == "E"
        await _exercise_async_serial(plc)


# -- real serial loopback (sync) ---------------------------------------------


def test_sync_serial_loopback_rtu(rtu_server):
    with DeltaPLC(serial_port=rtu_server.url, framer="rtu", timeout=2) as plc:
        assert plc.transport == "serial"
        assert plc.detected_d1001 == 0x7C21
        assert plc.read("D100") == 42
        plc.write("D9002", 123)
        assert plc.read("D9002") == 123
        assert plc.read_many(["D100", "M1000"]) == {"D100": 42, "M1000": True}
        groups = plan_reads(make_tags(["D9002"]))
        results = plc.read_planned(groups)
        assert results[0].error is None
        assert results[0].registers == [123]
        plc.write_u16("D9003", 55)
        assert plc.read_u16("D9003") == 55
        plc.write_bits("M901", True)
        assert plc.read_bits("M901") is True


def test_sync_serial_loopback_ascii(ascii_server):
    with DeltaPLC(serial_port=ascii_server.url, framer="ascii", timeout=2) as plc:
        assert plc.framer == "ascii"
        assert plc.detected_d1001 == 0x7C21
        assert plc.read("D100") == 42
        plc.write("D9004", 77)
        assert plc.read("D9004") == 77


# -- doctor ------------------------------------------------------------------


async def test_doctor_serial_rtu(rtu_server):
    report = await run_doctor(serial_port=rtu_server.url, framer="rtu", timeout=2)
    assert report.verdict == "PASS", report.to_dict()
    names = {check.name for check in report.checks}
    assert names == {"serial_port", "modbus", "plc", "model"}
    assert report.target is not None
    assert report.target["transport"] == "serial"
    assert report.target["serial_port"] == rtu_server.url
    assert report.target["bytesize"] == 8
    assert report.target["parity"] == "N"
    assert "host" not in report.target
    assert report.plc is not None
    assert report.plc["firmware"] == "0x7C21"


async def test_doctor_serial_ascii_defaults(ascii_server):
    report = await run_doctor(serial_port=ascii_server.url, timeout=2)
    assert report.verdict == "PASS", report.to_dict()
    assert report.target is not None
    assert report.target["framer"] == "ascii"
    assert report.target["bytesize"] == 7
    assert report.target["parity"] == "E"


async def test_doctor_passive_lists_serial_ports():
    report = await run_doctor()
    serial_check = next(check for check in report.checks if check.name == "serial_ports")
    assert serial_check.status == "PASS"


async def test_doctor_serial_missing_port_fails_with_hints():
    report = await run_doctor(serial_port="COM9999", timeout=0.5)
    assert report.verdict == "FAIL"
    serial_check = next(check for check in report.checks if check.name == "serial_port")
    assert serial_check.status == "FAIL"
    joined_hints = " ".join(report.hints)
    assert "WPLSoft" in joined_hints
    assert "7E1" in joined_hints
    assert "baud" in joined_hints.lower()
    assert "RS-485" in joined_hints
    assert "unit" in joined_hints.lower()


async def test_doctor_serial_unreachable_url_fails_with_hints():
    url = f"socket://127.0.0.1:{_free_port()}"
    report = await run_doctor(serial_port=url, framer="rtu", timeout=0.5)
    assert report.verdict == "FAIL"
    modbus_check = next(check for check in report.checks if check.name == "modbus")
    assert modbus_check.status == "FAIL"
    joined_hints = " ".join(report.hints)
    assert "RS-485" in joined_hints


async def test_doctor_serial_mutual_exclusion_and_scan():
    with pytest.raises(DeltaValueError, match="mutually exclusive"):
        await run_doctor("127.0.0.1", serial_port="COM3")
    with pytest.raises(DeltaValueError, match="scan"):
        await run_doctor(serial_port="COM3", scan="192.168.1.0/24")


# -- CLI ---------------------------------------------------------------------


def _serial_argv(server, *argv):
    return [*argv, "--serial-port", server.url, "--timeout", "2"]


def test_cli_read_serial_rtu(rtu_server, capsys):
    assert main(_serial_argv(rtu_server, "read", "D100", "--framer", "rtu")) == 0
    assert "D100 = 42" in capsys.readouterr().out


def test_cli_read_serial_ascii_default(ascii_server, capsys):
    assert main(_serial_argv(ascii_server, "read", "D100")) == 0
    assert "D100 = 42" in capsys.readouterr().out


def test_cli_read_serial_json_shape(rtu_server, capsys):
    assert main(_serial_argv(rtu_server, "read", "D100", "--framer", "rtu", "--json")) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["transport"] == "serial"
    assert payload["serial_port"] == rtu_server.url
    assert payload["baudrate"] == 9600
    assert payload["bytesize"] == 8
    assert payload["parity"] == "N"
    assert "host" not in payload
    assert "port" not in payload
    assert payload["values"] == {"D100": 42}


def test_cli_write_serial(rtu_server, capsys):
    assert main(_serial_argv(rtu_server, "write", "D9005", "321", "--framer", "rtu")) == 0
    assert "D9005 = 321" in capsys.readouterr().out
    capsys.readouterr()
    assert main(_serial_argv(rtu_server, "read", "D9005", "--framer", "rtu")) == 0
    assert "D9005 = 321" in capsys.readouterr().out


def test_cli_write_serial_json(rtu_server, capsys):
    assert main(_serial_argv(rtu_server, "write", "D9006", "5", "--framer", "rtu", "--json")) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["transport"] == "serial"
    assert payload["serial_port"] == rtu_server.url
    assert payload["wrote"] == {"D9006": 5}


def test_cli_watch_serial(rtu_server, capsys):
    assert main(_serial_argv(rtu_server, "watch", "D100", "--count", "1", "--framer", "rtu")) == 0
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[0])
    assert payload["values"] == {"D100": 42}
    assert payload["transport"] == "serial"
    assert payload["serial_port"] == rtu_server.url


def test_cli_doctor_serial(rtu_server, capsys):
    argv = _serial_argv(rtu_server, "doctor", "--framer", "rtu", "--json")
    assert main(argv) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["target"]["transport"] == "serial"
    assert payload["target"]["serial_port"] == rtu_server.url
    assert "host" not in payload["target"]
    names = {check["name"] for check in payload["checks"]}
    assert names == {"serial_port", "modbus", "plc", "model"}
    modbus_check = next(c for c in payload["checks"] if c["name"] == "modbus")
    assert modbus_check["status"] == "PASS"


def test_cli_series_detect_serial(rtu_server, capsys):
    assert main(_serial_argv(rtu_server, "series-detect", "--framer", "rtu")) == 0
    out = capsys.readouterr().out
    assert "0x7C21" in out
    assert rtu_server.url in out


def test_cli_serial_explicit_params_and_local_echo(rtu_server, capsys):
    argv = [
        "read",
        "D100",
        "--serial-port",
        rtu_server.url,
        "--framer",
        "rtu",
        "--baudrate",
        "9600",
        "--bytesize",
        "8",
        "--parity",
        "n",
        "--stopbits",
        "1",
        "--local-echo",
        "--timeout",
        "2",
    ]
    assert main(argv) == 0
    assert "D100 = 42" in capsys.readouterr().out


def test_cli_serial_env_var(rtu_server, capsys, monkeypatch):
    monkeypatch.setenv("DELTA_PLC_SERIAL_PORT", rtu_server.url)
    monkeypatch.setenv("DELTA_PLC_FRAMER", "rtu")
    assert main(["read", "D100", "--timeout", "2"]) == 0
    assert "D100 = 42" in capsys.readouterr().out


def test_cli_serial_flag_beats_env_and_config_host(rtu_server, capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("DELTA_PLC_HOST", "127.0.0.1")
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps({"schema_version": 1, "host": "127.0.0.1", "port": 1}))
    assert main(_serial_argv(rtu_server, "read", "D100", "--framer", "rtu")) == 0
    assert "D100 = 42" in capsys.readouterr().out


def test_cli_host_flag_beats_env_serial(tcp_mock, rtu_server, capsys, monkeypatch):
    monkeypatch.setenv("DELTA_PLC_SERIAL_PORT", rtu_server.url)
    monkeypatch.setenv("DELTA_PLC_FRAMER", "rtu")
    argv = [
        "read",
        "D100",
        "--host",
        "127.0.0.1",
        "--port",
        str(tcp_mock.address[1]),
        "--framer",
        "socket",
        "--timeout",
        "2",
    ]
    assert main(argv) == 0
    assert "D100 = 42" in capsys.readouterr().out


def test_cli_env_serial_beats_config_host(rtu_server, capsys, monkeypatch, tmp_path):
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps({"schema_version": 1, "host": "127.0.0.1", "port": 1}))
    monkeypatch.setenv("DELTA_PLC_SERIAL_PORT", rtu_server.url)
    assert main(["read", "D100", "--framer", "rtu", "--timeout", "2"]) == 0
    assert "D100 = 42" in capsys.readouterr().out


def test_cli_both_host_and_serial_flags_error(rtu_server, capsys):
    with pytest.raises(SystemExit) as exc:
        main(["read", "D100", "--host", "127.0.0.1", "--serial-port", rtu_server.url])
    assert exc.value.code == 2
    assert "mutually exclusive" in capsys.readouterr().err


def test_cli_both_env_transports_error(rtu_server, capsys, monkeypatch):
    monkeypatch.setenv("DELTA_PLC_HOST", "127.0.0.1")
    monkeypatch.setenv("DELTA_PLC_SERIAL_PORT", rtu_server.url)
    with pytest.raises(SystemExit) as exc:
        main(["read", "D100"])
    assert exc.value.code == 2
    assert "DELTA_PLC_HOST" in capsys.readouterr().err


def test_cli_both_config_transports_error(capsys, tmp_path):
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps({"schema_version": 1, "host": "127.0.0.1", "serial_port": "COM3"})
    )
    with pytest.raises(SystemExit) as exc:
        main(["read", "D100"])
    assert exc.value.code == 2
    assert "config" in capsys.readouterr().err


def test_cli_serial_rejects_socket_framer(rtu_server, capsys):
    with pytest.raises(SystemExit) as exc:
        main(_serial_argv(rtu_server, "read", "D100", "--framer", "socket"))
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "socket" in err
    assert "invalid choice" in err


def test_cli_tcp_rejects_rtu_framer(tcp_mock, capsys):
    argv = [
        "read",
        "D100",
        "--host",
        "127.0.0.1",
        "--port",
        str(tcp_mock.address[1]),
        "--framer",
        "rtu",
    ]
    with pytest.raises(SystemExit) as exc:
        main(argv)
    assert exc.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


def test_cli_doctor_serial_rejects_scan(rtu_server, capsys):
    with pytest.raises(SystemExit) as exc:
        main(_serial_argv(rtu_server, "doctor", "--scan", "192.168.1.0/24", "--framer", "rtu"))
    assert exc.value.code == 2
    assert "--scan" in capsys.readouterr().err


def test_cli_net_setup_rejects_serial_port(rtu_server, capsys):
    with pytest.raises(SystemExit) as exc:
        main(_serial_argv(rtu_server, "net-setup", "--dry-run"))
    assert exc.value.code == 2
    assert "net-setup" in capsys.readouterr().err


@pytest.mark.parametrize(
    "extra",
    [
        ["--baudrate", "0"],
        ["--baudrate", "-1"],
        ["--bytesize", "5"],
        ["--parity", "X"],
        ["--stopbits", "3"],
    ],
)
def test_cli_serial_invalid_flag_params(rtu_server, capsys, extra):
    argv = ["read", "D100", "--serial-port", rtu_server.url, "--framer", "rtu", *extra]
    with pytest.raises(SystemExit) as exc:
        main(argv)
    assert exc.value.code == 2
    assert capsys.readouterr().err


def test_cli_serial_invalid_env_params(rtu_server, capsys, monkeypatch):
    monkeypatch.setenv("DELTA_PLC_SERIAL_PORT", rtu_server.url)
    monkeypatch.setenv("DELTA_PLC_BAUDRATE", "fast")
    with pytest.raises(SystemExit) as exc:
        main(["read", "D100", "--framer", "rtu"])
    assert exc.value.code == 2
    assert "BAUDRATE" in capsys.readouterr().err


def test_cli_serial_local_echo_env(rtu_server, capsys, monkeypatch):
    monkeypatch.setenv("DELTA_PLC_SERIAL_PORT", rtu_server.url)
    monkeypatch.setenv("DELTA_PLC_LOCAL_ECHO", "true")
    monkeypatch.setenv("DELTA_PLC_FRAMER", "rtu")
    assert main(["read", "D100", "--timeout", "2"]) == 0
    assert "D100 = 42" in capsys.readouterr().out
