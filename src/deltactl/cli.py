"""Command-line interface for the Delta DVP PLC driver.

Implements ``deltactl read``, ``deltactl write``, ``deltactl watch``, ``deltactl doctor``, ``deltactl mock``, and ``deltactl config``.
The argument parser is assembled so every command extends through the same
:func:`_add_common` helper without duplicating the global options.

Exit codes follow the CLI contract: ``0`` success, ``1`` operational failure,
``2`` usage. Every value is validated and encoded *before* a :class:`DeltaPLC`
is constructed, so a usage error never opens a socket.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import datetime
import io
import ipaddress
import json
import logging
import math
import os
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from . import __version__
from .addressing import View, expand_tags, parse_raw, parse_tag, validate_span
from .client import DeltaPLC
from .config import clear_config, get_config_path, load_config, resolve_setting, save_config
from .doctor import DoctorReport, run_doctor
from .errors import (
    AddressRangeError,
    AddressSyntaxError,
    BlockBoundaryError,
    DeltaPLCError,
    DeltaValueError,
    PollerError,
    ReadOnlyAddressError,
)
from .mock import MockServer
from .net_inventory import safe_collect_network_snapshot
from .net_setup import (
    NetSetupError,
    NetSetupUsageError,
    apply_fix_plan,
    build_fix_plan,
    format_plan,
    plc_already_reachable,
    resolve_target,
    restore_last_fix,
)
from .packing import DType, encode_values, mask_u16
from .planning import Tag, make_tag, plan_chunks
from .poller import CsvWriter, FrameWriter, NdjsonWriter, TableWriter, TagPoller
from .profiles import SeriesProfile, get_profile
from .transport import AsyncDeltaPLC, resolve_framer, validate_serial_settings

__all__ = ["build_parser", "main"]

_DTYPES = ("u16", "i16", "i32", "u32", "f32")
_RAW_TYPES = ("d", "m", "x", "y", "s", "tc", "tv", "cc", "cv")

# argparse's negative-number matcher accepts decimal only, so `-0x10` and
# friends are rewritten to decimal before parsing to keep them positional.
_NEG_BASE_RE = re.compile(r"^-0[xXbBoO][0-9a-fA-F]+$")


def _rewrite_negative_base(token: str) -> str:
    """Rewrite ``-0x10`` tokens to decimal so argparse keeps them positional."""
    if _NEG_BASE_RE.match(token):
        try:
            return str(int(token, 0))
        except ValueError:
            return token
    return token


# Pre-I/O validation errors that are the caller's fault and exit 2.
_USAGE_ERRORS = (
    AddressSyntaxError,
    AddressRangeError,
    BlockBoundaryError,
    DeltaValueError,
    PollerError,
)


# -- parser ----------------------------------------------------------------


def _add_common(parser: argparse.ArgumentParser) -> None:
    """Add the global options shared by the root parser and every subcommand.

    ``default=argparse.SUPPRESS`` keeps a flag given before the subcommand from
    being overwritten by the subparser's default (subparser results are copied
    onto the namespace, so a suppressed default simply disappears).
    """
    group = parser.add_argument_group("global options")
    group.add_argument("--host", metavar="HOST", default=argparse.SUPPRESS)
    group.add_argument("--port", type=int, metavar="PORT", default=argparse.SUPPRESS)
    group.add_argument(
        "--serial-port",
        metavar="PORT",
        default=argparse.SUPPRESS,
        help="serial COM port for RS-232/RS-485 Modbus (e.g. COM3); selects serial transport",
    )
    group.add_argument("--baudrate", type=int, metavar="BAUD", default=argparse.SUPPRESS)
    group.add_argument(
        "--bytesize", type=int, choices=(7, 8), metavar="BITS", default=argparse.SUPPRESS
    )
    group.add_argument(
        "--parity",
        type=str.upper,
        choices=("N", "E", "O"),
        metavar="PARITY",
        default=argparse.SUPPRESS,
        help="serial parity: N (none), E (even), or O (odd)",
    )
    group.add_argument(
        "--stopbits", type=int, choices=(1, 2), metavar="BITS", default=argparse.SUPPRESS
    )
    group.add_argument("--local-echo", action="store_true", default=argparse.SUPPRESS)
    group.add_argument("--unit", type=int, metavar="ID", default=argparse.SUPPRESS)
    group.add_argument("--timeout", type=float, metavar="SECONDS", default=argparse.SUPPRESS)
    group.add_argument("--series", metavar="SERIES", default=argparse.SUPPRESS)
    group.add_argument(
        "--framer",
        type=str.lower,
        choices=("socket", "ascii", "rtu"),
        default=argparse.SUPPRESS,
        metavar="FRAMER",
        help=(
            "Modbus framer: socket (TCP default), ascii (ASCII-over-TCP for "
            "WPLSoft DVPSimulator and serial default 7E1), or rtu (serial RTU, typically 8N1)"
        ),
    )
    group.add_argument("--strict-series", action="store_true", default=argparse.SUPPRESS)
    group.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    group.add_argument("-v", "--verbose", action="count", default=argparse.SUPPRESS)
    group.add_argument("-q", "--quiet", action="store_true", default=argparse.SUPPRESS)


def _add_read_options(parser: argparse.ArgumentParser) -> None:
    """Add the ``read``-specific positionals and options."""
    parser.add_argument("tags", nargs="*", metavar="TAG")
    parser.add_argument("--count", type=int, metavar="N", default=argparse.SUPPRESS)
    parser.add_argument("--dtype", type=str.lower, choices=_DTYPES, default=argparse.SUPPRESS)
    parser.add_argument("--raw", metavar="ADDR", default=argparse.SUPPRESS)
    parser.add_argument(
        "--raw-type",
        type=str.lower,
        choices=_RAW_TYPES,
        default=argparse.SUPPRESS,
    )


def _add_write_options(parser: argparse.ArgumentParser) -> None:
    """Add the ``write``-specific positionals and options."""
    parser.add_argument("args", nargs="+", metavar="ARG")
    parser.add_argument("--dtype", type=str.lower, choices=_DTYPES, default=argparse.SUPPRESS)
    parser.add_argument("--raw", metavar="ADDR", default=argparse.SUPPRESS)
    parser.add_argument(
        "--raw-type",
        type=str.lower,
        choices=_RAW_TYPES,
        default=argparse.SUPPRESS,
    )
    parser.add_argument("--dry-run", action="store_true", default=argparse.SUPPRESS)


def _add_watch_options(parser: argparse.ArgumentParser) -> None:
    """Add the ``watch``-specific positionals and options."""
    parser.add_argument("tags", nargs="+", metavar="TAG")
    parser.add_argument(
        "--interval",
        type=float,
        default=0.5,
        metavar="SECONDS",
    )
    parser.add_argument(
        "--on-change",
        action="store_true",
        default=False,
    )
    parser.add_argument(
        "--deadband",
        type=float,
        default=0.0,
        metavar="FLOAT",
    )
    parser.add_argument(
        "--heartbeat",
        type=float,
        default=10.0,
        metavar="SECONDS",
    )
    parser.add_argument(
        "--format",
        type=str.lower,
        choices=("ndjson", "csv", "table"),
        default=None,
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--duration",
        type=float,
        default=None,
        metavar="SECONDS",
    )
    group.add_argument(
        "--count",
        type=int,
        default=None,
        metavar="N",
    )
    parser.add_argument(
        "--dtype",
        type=str.lower,
        choices=_DTYPES,
        default=argparse.SUPPRESS,
    )


def _add_doctor_options(parser: argparse.ArgumentParser) -> None:
    """Add the ``doctor``-specific options."""
    parser.add_argument(
        "--scan",
        metavar="CIDR",
        default=None,
        help="scan CIDR subnet on Modbus port",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        default=False,
        help="exit 1 on WARN verdict",
    )


def _add_net_setup_options(parser: argparse.ArgumentParser) -> None:
    """Add the ``net-setup``-specific options."""
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="show the plan without changing network settings",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        default=False,
        help="apply without an interactive confirmation",
    )
    parser.add_argument(
        "--interface",
        metavar="NAME",
        default=None,
        help="physical adapter to configure instead of auto-selecting one",
    )
    parser.add_argument(
        "--address",
        metavar="IP",
        default=None,
        help="host IPv4 address to assign (default: free address, usually .250)",
    )
    parser.add_argument(
        "--prefix",
        type=int,
        metavar="N",
        default=24,
        help="subnet prefix length (default 24)",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--persist",
        action="store_true",
        default=False,
        help="Linux/NetworkManager: keep the dedicated profile across reboots",
    )
    mode.add_argument(
        "--runtime-only",
        action="store_true",
        default=False,
        help="Linux: use ip addr instead of a NetworkManager profile",
    )
    parser.add_argument(
        "--rollback-on-failure",
        action="store_true",
        default=False,
        help="restore the previous adapter state if PLC verification fails",
    )
    parser.add_argument(
        "--restore",
        action="store_true",
        default=False,
        help="undo the most recent recorded network change",
    )


def _parse_listen(text: str) -> tuple[str, int]:
    """Parse a listen address formatted as ``HOST:PORT`` or ``[IPV6]:PORT``."""
    text = text.strip()
    if text.startswith("["):
        closing = text.find("]")
        if closing == -1 or len(text) <= closing + 1 or text[closing + 1] != ":":
            raise ValueError(f"invalid listen address: {text!r}")
        host = text[1:closing]
        port_str = text[closing + 2 :]
    else:
        parts = text.rsplit(":", 1)
        if len(parts) != 2:
            raise ValueError(f"invalid listen address: {text!r}")
        host, port_str = parts[0], parts[1]

    if not host:
        raise ValueError(f"invalid listen address (missing host): {text!r}")
    try:
        port = int(port_str)
    except ValueError:
        raise ValueError(f"invalid listen port in {text!r}: expected integer") from None
    if not (0 <= port <= 65535):
        raise ValueError(f"listen port {port} out of range (0-65535)")
    return host, port


def _add_mock_options(parser: argparse.ArgumentParser) -> None:
    """Add the ``mock``-specific options."""
    parser.add_argument(
        "--listen",
        type=_parse_listen,
        default=("127.0.0.1", 5020),
        metavar="HOST:PORT",
        help="bind address (default 127.0.0.1:5020)",
    )
    parser.add_argument(
        "--seed",
        metavar="FILE",
        default=None,
        help="JSON file to seed registers/coils",
    )
    parser.add_argument(
        "--fault-code",
        type=int,
        default=None,
        metavar="N",
        help="simulate fault code in D1067 and set M1067",
    )
    parser.add_argument(
        "--plc-stop",
        action="store_true",
        default=False,
        help="simulate PLC in STOP mode (M1000=False)",
    )
    scan_group = parser.add_mutually_exclusive_group()
    scan_group.add_argument(
        "--fixed-scan-ms",
        type=float,
        default=None,
        metavar="F",
        help="fixed scan time in milliseconds",
    )
    scan_group.add_argument(
        "--live-scan",
        action="store_true",
        default=False,
        help="simulate live scan times",
    )
    parser.add_argument(
        "--max-clients",
        type=int,
        default=4,
        metavar="N",
        help="maximum concurrent clients (default 4)",
    )


def _add_config_options(parser: argparse.ArgumentParser) -> None:
    """Add the ``config``-specific subparsers."""
    cfg_subparsers = parser.add_subparsers(
        dest="config_command", metavar="CONFIG_COMMAND", required=True
    )

    set_series = cfg_subparsers.add_parser("set-series", help="set default PLC series")
    _add_common(set_series)
    set_series.add_argument("series", metavar="SERIES", help="PLC series or model alias")
    set_series.set_defaults(_parser=set_series)

    get_series = cfg_subparsers.add_parser("get-series", help="get default PLC series")
    _add_common(get_series)
    get_series.set_defaults(_parser=get_series)

    show = cfg_subparsers.add_parser("show", help="show configuration")
    _add_common(show)
    show.set_defaults(_parser=show)

    clear = cfg_subparsers.add_parser("clear", help="clear configuration")
    _add_common(clear)
    clear.set_defaults(_parser=clear)


def build_parser() -> argparse.ArgumentParser:
    """Build the ``deltactl`` parser containing all commands."""
    parser = argparse.ArgumentParser(
        prog="deltactl", description="Delta DVP PLC driver over Modbus TCP."
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    _add_common(parser)
    parser.set_defaults(_parser=parser)
    subparsers = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)

    read = subparsers.add_parser("read", help="read one or more tags")
    _add_common(read)
    _add_read_options(read)
    read.set_defaults(_parser=read)

    write = subparsers.add_parser("write", help="write one or more values to a tag")
    _add_common(write)
    _add_write_options(write)
    write.set_defaults(_parser=write)

    watch = subparsers.add_parser("watch", help="poll tags on an interval and stream frames")
    _add_common(watch)
    _add_watch_options(watch)
    watch.set_defaults(_parser=watch)

    doctor = subparsers.add_parser("doctor", help="diagnose network and PLC health")
    _add_common(doctor)
    _add_doctor_options(doctor)
    doctor.set_defaults(_parser=doctor)

    net_setup = subparsers.add_parser(
        "net-setup", help="configure a host Ethernet link for a direct PLC connection"
    )
    _add_common(net_setup)
    _add_net_setup_options(net_setup)
    net_setup.set_defaults(_parser=net_setup)

    mock = subparsers.add_parser("mock", help="run a hardware-faithful mock PLC server")
    _add_common(mock)
    _add_mock_options(mock)
    mock.set_defaults(_parser=mock)

    config = subparsers.add_parser("config", help="manage persistent configuration")
    _add_common(config)
    _add_config_options(config)
    config.set_defaults(_parser=config)

    series_detect = subparsers.add_parser(
        "series-detect", help="detect PLC hardware model and firmware"
    )
    _add_common(series_detect)
    series_detect.add_argument(
        "--save",
        action="store_true",
        default=False,
        help="save detected series to config file",
    )
    series_detect.set_defaults(_parser=series_detect)

    return parser


# -- entry point -----------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI and return the process exit code."""
    tokens = list(sys.argv[1:] if argv is None else argv)
    tokens = [_rewrite_negative_base(t) for t in tokens]
    parser = build_parser()
    args = parser.parse_args(tokens)
    _configure_logging(args)
    try:
        if args.command == "read":
            return _cmd_read(args)
        if args.command == "write":
            return _cmd_write(args)
        if args.command == "watch":
            return _cmd_watch(args)
        if args.command == "doctor":
            return _cmd_doctor(args)
        if args.command == "net-setup":
            return _cmd_net_setup(args)
        if args.command == "mock":
            return _cmd_mock(args)
        if args.command == "config":
            if args.config_command == "set-series":
                return _cmd_config_set_series(args)
            if args.config_command == "get-series":
                return _cmd_config_get_series(args)
            if args.config_command == "show":
                return _cmd_config_show(args)
            if args.config_command == "clear":
                return _cmd_config_clear(args)
            return 2
        if args.command == "series-detect":
            return _cmd_series_detect(args)
        return 2
    except _USAGE_ERRORS as exc:
        return _fail(exc, 2)
    except NetSetupUsageError as exc:
        return _fail(exc, 2)
    except NetSetupError as exc:
        return _fail(exc, 1)
    except ReadOnlyAddressError as exc:
        return _fail(exc, 1)
    except DeltaPLCError as exc:
        return _fail(exc, 1)
    except OSError as exc:
        return _fail(exc, 1)
    except ValueError as exc:
        # `expand_tags`, `int(...)`, `float(...)`, and malformed env values.
        return _fail(exc, 2)
    except KeyboardInterrupt:
        return 130


def _fail(exc: object, code: int) -> int:
    """Print ``error: <exc>`` to stderr and return *code* (data stays on stdout)."""
    print(f"error: {exc}", file=sys.stderr)
    return code


def _configure_logging(args: argparse.Namespace) -> None:
    """Raise (``-v``, repeatable) or lower (``-q``) the log level on stderr."""
    verbose = getattr(args, "verbose", 0) or 0
    quiet = bool(getattr(args, "quiet", False))
    if not verbose and not quiet:
        return
    if quiet:
        level = logging.ERROR
    elif verbose >= 2:
        level = logging.DEBUG
    elif verbose >= 1:
        level = logging.INFO
    else:  # pragma: no cover - defensive; unreachable given the guard above
        level = logging.WARNING
    logging.basicConfig(level=level, stream=sys.stderr, force=True)


# -- global option resolution ---------------------------------------------


def _resolve_framer_setting(
    args: argparse.Namespace, parser: argparse.ArgumentParser, *, transport: str = "tcp"
) -> str:
    """Resolve and validate the framer with flag > env > config > default.

    An empty value means the transport default (``"socket"`` for TCP, like an
    empty ``series`` means ``"auto"``); anything invalid for *transport* is a
    usage error via ``parser.error``, matching the unknown-series handling in
    :func:`_connection_settings`.
    """
    default = "socket" if transport == "tcp" else "ascii"
    raw = resolve_setting(args, "framer", "DELTA_PLC_FRAMER", "framer", default)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raw = default
    try:
        framer, _framer_type = resolve_framer(str(raw), transport=transport)
    except DeltaValueError:
        parser.error(
            f"unknown framer '{raw}': invalid choice '{str(raw).strip().lower()}' "
            f"for transport '{transport}'"
        )
    return framer


@dataclass(frozen=True)
class _ConnectionSettings:
    """Fully resolved global CLI settings for one command invocation."""

    host: str | None
    port: int
    unit: int
    timeout: float
    series: str
    strict_series: bool
    framer: str
    transport: str | None
    serial_port: str | None
    baudrate: int
    bytesize: int
    parity: str
    stopbits: int
    handle_local_echo: bool


def _clean_setting(value: Any) -> str | None:
    """Strip *value* to a non-empty string, else ``None``."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _parse_bool_setting(
    raw: Any, parser: argparse.ArgumentParser, env: str = "DELTA_PLC_LOCAL_ECHO"
) -> bool:
    """Parse a boolean env/config value, else ``parser.error``."""
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int):
        return bool(raw)
    text = str(raw).strip().lower()
    if text in ("1", "true", "yes", "on", "y"):
        return True
    if text in ("0", "false", "no", "off", "n", ""):
        return False
    parser.error(f"invalid {env}={raw!r}: expected a boolean (true/false, 1/0)")
    return False  # pragma: no cover - parser.error raises


def _serial_int_setting(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    attr: str,
    env: str,
    key: str,
    default: int,
) -> int:
    """Resolve an integer serial setting, else ``parser.error``."""
    raw = resolve_setting(args, attr, env, key, default)
    if isinstance(raw, bool):
        parser.error(f"invalid {env}={raw!r}: expected an integer")
    try:
        return int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        parser.error(f"invalid {env}={raw!r}: expected an integer")
    return default  # pragma: no cover - parser.error raises


def _connection_settings(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    *,
    required: bool = True,
) -> _ConnectionSettings:
    """Resolve common settings with flag > env > config > default.

    Transport selection: an explicit ``--host``/``--serial-port`` flag always
    wins over env/config counterparts; both flags together are an error.
    Without flags, env wins over config, and both being set at the same level
    (both env vars, or both config keys) is an ambiguous-config error.
    """
    flag_host = _clean_setting(getattr(args, "host", None))
    flag_serial = _clean_setting(getattr(args, "serial_port", None))
    if flag_host is not None and flag_serial is not None:
        parser.error("--host and --serial-port are mutually exclusive: specify only one transport")
    env_host = _clean_setting(os.environ.get("DELTA_PLC_HOST"))
    env_serial = _clean_setting(os.environ.get("DELTA_PLC_SERIAL_PORT"))
    config_data = load_config()
    cfg_host = _clean_setting(config_data.get("host"))
    cfg_serial = _clean_setting(config_data.get("serial_port"))

    transport: str | None = None
    host: str | None = None
    serial_port: str | None = None
    if flag_serial is not None:
        transport, serial_port = "serial", flag_serial
    elif flag_host is not None:
        transport, host = "tcp", flag_host
    elif env_host is not None and env_serial is not None:
        parser.error(
            "both DELTA_PLC_HOST and DELTA_PLC_SERIAL_PORT are set: "
            "specify only one transport (--host or --serial-port)"
        )
    elif env_serial is not None:
        transport, serial_port = "serial", env_serial
    elif env_host is not None:
        transport, host = "tcp", env_host
    elif cfg_host is not None and cfg_serial is not None:
        parser.error(
            "both host and serial_port are set in the config file: "
            "specify only one transport (--host or --serial-port)"
        )
    elif cfg_serial is not None:
        transport, serial_port = "serial", cfg_serial
    elif cfg_host is not None:
        transport, host = "tcp", cfg_host

    if transport is None and required:
        parser.error(
            "--host is required (or set DELTA_PLC_HOST) "
            "or --serial-port is required (or set DELTA_PLC_SERIAL_PORT)"
        )

    effective_transport = transport or "tcp"
    raw_framer = resolve_setting(args, "framer", "DELTA_PLC_FRAMER", "framer", None)
    if raw_framer is None or (isinstance(raw_framer, str) and not raw_framer.strip()):
        framer = "ascii" if effective_transport == "serial" else "socket"
    else:
        try:
            framer, _framer_type = resolve_framer(str(raw_framer), transport=effective_transport)
        except DeltaValueError:
            parser.error(
                f"unknown framer '{raw_framer}': invalid choice "
                f"'{str(raw_framer).strip().lower()}' for transport '{effective_transport}'"
            )

    baudrate = _serial_int_setting(args, parser, "baudrate", "DELTA_PLC_BAUDRATE", "baudrate", 9600)
    bytesize_raw = resolve_setting(args, "bytesize", "DELTA_PLC_BYTESIZE", "bytesize", None)
    bytesize: int | None
    if bytesize_raw is None or (isinstance(bytesize_raw, str) and not bytesize_raw.strip()):
        bytesize = None
    elif isinstance(bytesize_raw, bool):
        parser.error(f"invalid DELTA_PLC_BYTESIZE={bytesize_raw!r}: expected 7 or 8")
        bytesize = None
    else:
        try:
            bytesize = int(bytesize_raw)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            parser.error(f"invalid DELTA_PLC_BYTESIZE={bytesize_raw!r}: expected 7 or 8")
            bytesize = None
    parity_raw = resolve_setting(args, "parity", "DELTA_PLC_PARITY", "parity", None)
    parity: str | None
    if parity_raw is None or (isinstance(parity_raw, str) and not parity_raw.strip()):
        parity = None
    else:
        parity = str(parity_raw).strip().upper()
    stopbits = _serial_int_setting(args, parser, "stopbits", "DELTA_PLC_STOPBITS", "stopbits", 1)
    if getattr(args, "local_echo", False):
        handle_local_echo = True
    else:
        handle_local_echo = _parse_bool_setting(
            resolve_setting(args, "local_echo", "DELTA_PLC_LOCAL_ECHO", "local_echo", False),
            parser,
        )
    try:
        baudrate_v, bytesize_v, parity_v, stopbits_v, local_echo_v = validate_serial_settings(
            framer,
            baudrate=baudrate,
            bytesize=bytesize,
            parity=parity,
            stopbits=stopbits,
            handle_local_echo=handle_local_echo,
        )
    except DeltaValueError as exc:
        parser.error(str(exc))

    port = _resolve_int(args, "port", "DELTA_PLC_PORT", "port", 502)
    unit = _resolve_int(args, "unit", "DELTA_PLC_UNIT", "unit", 1)
    timeout = _resolve_float(args, "timeout", "DELTA_PLC_TIMEOUT", "timeout", 2.0)
    series = resolve_setting(args, "series", "DELTA_PLC_SERIES", "series", "auto")
    if not series:
        series = "auto"
    strict_series = bool(getattr(args, "strict_series", False))
    if series != "auto":
        try:
            get_profile(series)
        except (ValueError, DeltaValueError):
            parser.error(f"unknown series '{series}'")
    return _ConnectionSettings(
        host=host,
        port=port,
        unit=unit,
        timeout=timeout,
        series=str(series),
        strict_series=strict_series,
        framer=framer,
        transport=transport,
        serial_port=serial_port,
        baudrate=baudrate_v,
        bytesize=bytesize_v,
        parity=parity_v,
        stopbits=stopbits_v,
        handle_local_echo=local_echo_v,
    )


# Backwards-compatible alias for the pre-serial resolver name.
_common_settings = _connection_settings


def _require_transport(settings: _ConnectionSettings, parser: argparse.ArgumentParser) -> None:
    """Error when neither a TCP host nor a serial port was resolved."""
    if settings.transport is None:
        parser.error(
            "--host is required (or set DELTA_PLC_HOST) "
            "or --serial-port is required (or set DELTA_PLC_SERIAL_PORT)"
        )


def _client_kwargs(settings: _ConnectionSettings) -> dict[str, Any]:
    """Keyword arguments shared by ``DeltaPLC``/``AsyncDeltaPLC`` construction."""
    return {
        "port": settings.port,
        "serial_port": settings.serial_port,
        "baudrate": settings.baudrate,
        "bytesize": settings.bytesize,
        "parity": settings.parity,
        "stopbits": settings.stopbits,
        "handle_local_echo": settings.handle_local_echo,
        "unit": settings.unit,
        "timeout": settings.timeout,
        "series": settings.series,
        "strict_series": settings.strict_series,
        "framer": settings.framer,
    }


def _resolve_int(args: argparse.Namespace, attr: str, env: str, key: str, default: int) -> int:
    """Flag value, else env parsed as decimal, else config file, else default."""
    raw = resolve_setting(args, attr, env, key, default)
    try:
        return int(raw)
    except ValueError:
        raise DeltaValueError(f"invalid {env}={raw!r}: expected an integer") from None


def _resolve_float(
    args: argparse.Namespace, attr: str, env: str, key: str, default: float
) -> float:
    """Flag value, else env parsed as float, else config file, else default."""
    raw = resolve_setting(args, attr, env, key, default)
    try:
        return float(raw)
    except ValueError:
        raise DeltaValueError(f"invalid {env}={raw!r}: expected a number") from None


def _check_dtype_target(
    text: str,
    dtype: str | None,
    parser: argparse.ArgumentParser,
    profile: SeriesProfile | None = None,
) -> None:
    """Reject ``--dtype`` unless *text* is a plain (non-bit) word tag."""
    if dtype is None:
        return
    parsed = parse_tag(text, profile=profile)
    if parsed.address.view is not View.WORD or parsed.address.bit is not None:
        parser.error(f"--dtype is only valid for word tags, not {parsed.display}")


# -- read ------------------------------------------------------------------


def _cmd_read(args: argparse.Namespace) -> int:
    """Implement ``deltactl read``."""
    parser: argparse.ArgumentParser = args._parser
    raw = getattr(args, "raw", None)
    raw_type = getattr(args, "raw_type", None)
    dtype = getattr(args, "dtype", None)
    count = getattr(args, "count", None)
    tags = list(args.tags)

    if count is not None and count < 1:
        parser.error("--count must be at least 1")
    if raw is not None and tags:
        parser.error("--raw cannot be combined with positional tags")
    if raw is None and raw_type is not None:
        parser.error("--raw-type requires --raw")

    settings = _connection_settings(args, parser, required=False)
    configured_profile = get_profile(settings.series) if settings.series != "auto" else None

    if raw is not None:
        tag_texts = [parse_raw(raw, raw_type or "d", profile=configured_profile).display]
    else:
        if not tags:
            parser.error("read requires at least one tag")
        tag_texts = expand_tags(tags, profile=configured_profile)
        if count is not None and len(tag_texts) > 1:
            parser.error("--count requires exactly one tag or raw address")

    for text in tag_texts:
        _check_dtype_target(text, dtype, parser, profile=configured_profile)
    resolved = [
        make_tag(
            text,
            dtype=DType(dtype) if dtype is not None else None,
            profile=configured_profile,
        )
        for text in tag_texts
    ]

    single = len(resolved) == 1
    value_count = (count or 1) if single else 1
    for tag in resolved:
        if tag.address.bit is not None and value_count > 1:
            raise DeltaValueError(f"{tag.name} is a D word bit; --count is not supported")
        plan_chunks(tag.address, tag.width, value_count, profile=configured_profile)

    _require_transport(settings, parser)

    use_json = bool(getattr(args, "json", False))

    with DeltaPLC(settings.host, **_client_kwargs(settings)) as plc:
        if single:
            values = _read_one(plc, resolved[0], value_count)
            results = [(resolved[0].name, values)]
        else:
            results = _read_many(plc, resolved)

    _emit_read(results, settings, use_json)
    return 0


def _read_one(plc: DeltaPLC, tag: Tag, count: int) -> list[int | float | bool]:
    """Read *count* values for one resolved tag, always as a list."""
    if tag.dtype is DType.BIT:
        if tag.address.bit is not None:
            return [bool(plc.read(tag.name))]
        bits = plc.read_bits(tag.name, count)
        res_bits: list[int | float | bool] = list(bits) if isinstance(bits, list) else [bits]
        return res_bits
    values = plc.read(_read_name(tag), count)
    res_vals: list[int | float | bool] = list(values) if isinstance(values, list) else [values]
    return res_vals


def _read_many(plc: DeltaPLC, tags: Sequence[Tag]) -> list[tuple[str, Any]]:
    """Read several tags in one coalesced pass, keyed by canonical display name."""
    names = [_read_name(tag) for tag in tags]
    values = plc.read_many(names)
    return [(tag.name, [values[name]]) for tag, name in zip(tags, names)]


def _read_name(tag: Tag) -> str:
    """Tag text for the driver: keeps an inline suffix, adds a resolved one."""
    if ":" in tag.name:
        return tag.name
    if tag.dtype in (DType.I16, DType.I32, DType.U32, DType.F32):
        return f"{tag.name}:{tag.dtype.value}"
    return tag.name


def _emit_read(
    results: Sequence[tuple[str, Any]], settings: _ConnectionSettings, use_json: bool
) -> None:
    """Print a read result as JSON or one ``NAME = value`` line per value."""
    if use_json:
        values_payload = {
            name: (values[0] if len(values) == 1 else list(values)) for name, values in results
        }
        if settings.transport == "serial":
            payload: dict[str, Any] = {
                "transport": "serial",
                "serial_port": settings.serial_port,
                "baudrate": settings.baudrate,
                "bytesize": settings.bytesize,
                "parity": settings.parity,
                "stopbits": settings.stopbits,
                "framer": settings.framer,
                "unit": settings.unit,
                "ts": _timestamp(),
                "values": values_payload,
            }
        else:
            payload = {
                "transport": "tcp",
                "host": settings.host,
                "port": settings.port,
                "unit": settings.unit,
                "ts": _timestamp(),
                "values": values_payload,
            }
        print(json.dumps(payload))
        return
    for name, values in results:
        if len(values) == 1:
            print(f"{name} = {_format_value(values[0])}")
        else:
            for index, value in enumerate(values):
                print(f"{name}[{index}] = {_format_value(value)}")


# -- write -----------------------------------------------------------------


def _cmd_write(args: argparse.Namespace) -> int:
    """Implement ``deltactl write``."""
    parser: argparse.ArgumentParser = args._parser
    raw = getattr(args, "raw", None)
    raw_type = getattr(args, "raw_type", None)
    dtype = getattr(args, "dtype", None)
    dry_run = bool(getattr(args, "dry_run", False))
    items = list(args.args)

    if raw is None and raw_type is not None:
        parser.error("--raw-type requires --raw")

    settings = _connection_settings(args, parser, required=False)
    configured_profile = get_profile(settings.series) if settings.series != "auto" else None

    if raw is not None:
        tag_text = parse_raw(raw, raw_type or "d", profile=configured_profile).display
        value_texts = items
    else:
        tag_text = items[0]
        value_texts = items[1:]
        if not value_texts:
            parser.error("write requires at least one value")

    _check_dtype_target(tag_text, dtype, parser, profile=configured_profile)
    tag = make_tag(
        tag_text,
        dtype=DType(dtype) if dtype is not None else None,
        profile=configured_profile,
    )
    explicit = dtype is not None or ":" in tag_text
    count = len(value_texts)

    if tag.address.bit is not None and count > 1:
        raise DeltaValueError(f"{tag.name} is a D word bit: exactly one value is required")

    total = count * tag.width if tag.address.view is View.WORD else count
    validate_span(
        tag.address,
        total,
        write=True,
        allow_block_crossing=True,
        profile=configured_profile,
    )

    values = [_parse_value(text, tag) for text in value_texts]
    encoded, display = _encode_write_values(tag, values, explicit)
    frames = _plan_frames(tag, encoded, count, profile=configured_profile)

    if dry_run:
        _emit_dry_run(frames, bool(getattr(args, "json", False)))
        return 0

    _require_transport(settings, parser)

    with DeltaPLC(settings.host, **_client_kwargs(settings)) as plc:
        _perform_write(plc, tag, values, explicit)

    _emit_write(tag.name, display, bool(getattr(args, "json", False)), settings)
    return 0


def _parse_value(text: str, tag: Tag) -> int | float | bool:
    """Parse one positional value for *tag*'s dtype."""
    if tag.dtype is DType.BIT:
        lowered = text.strip().lower()
        if lowered in ("true", "1"):
            return True
        if lowered in ("false", "0"):
            return False
        raise DeltaValueError(f"invalid bit value {text!r}: expected true/false/1/0")
    if tag.dtype is DType.F32:
        return float(text)
    return int(text, 0)


def _encode_write_values(
    tag: Tag, values: Sequence[int | float | bool], explicit: bool
) -> tuple[list[Any], list[Any]]:
    """Return ``(registers, display_values)`` for a pre-validated write.

    Untyped plain-D writes mask through :func:`mask_u16` (the driver's untyped
    semantics); an explicit dtype encodes so its typed range applies.
    """
    if tag.dtype is DType.BIT:
        bits = [bool(value) for value in values]
        return bits, bits
    if explicit:
        return encode_values(values, tag.dtype), list(values)
    masked: list[int] = []
    for value in values:
        if isinstance(value, bool) or not isinstance(value, int):
            raise DeltaValueError(f"{value!r} is not an integer for a D word")
        masked.append(mask_u16(value))
    return masked, masked


def _perform_write(
    plc: DeltaPLC, tag: Tag, values: Sequence[int | float | bool], explicit: bool
) -> None:
    """Send a pre-validated write through the appropriate client method."""
    payload: Any = values[0] if len(values) == 1 else list(values)
    if tag.dtype is DType.BIT:
        if tag.address.bit is not None:
            plc.write(tag.name, values[0])
        else:
            plc.write_bits(tag.name, payload)
        return
    if explicit:
        method = {
            DType.U16: plc.write_u16,
            DType.I16: plc.write_i16,
            DType.I32: plc.write_i32,
            DType.U32: plc.write_u32,
            DType.F32: plc.write_f32,
        }[tag.dtype]
        method(tag.name, payload)
        return
    plc.write(tag.name, payload)


def _plan_frames(
    tag: Tag,
    encoded: Sequence[Any],
    count: int,
    profile: SeriesProfile | None = None,
) -> list[dict[str, Any]]:
    """Build the dry-run frame list for a pre-validated, pre-encoded write."""
    if tag.address.bit is not None:
        # A word-bit write is a read-modify-write in the driver; show the write leg.
        return [_frame(6, tag.address.wire, 1, [int(bool(encoded[0]))])]
    frames: list[dict[str, Any]] = []
    for chunk in plan_chunks(tag.address, tag.width, count, profile=profile):
        if tag.dtype is DType.BIT:
            function = 5 if chunk.values == 1 else 15
            values = encoded[chunk.first : chunk.first + chunk.values]
        else:
            function = 6 if chunk.values == 1 and tag.width == 1 else 16
            values = encoded[chunk.first * tag.width : (chunk.first + chunk.values) * tag.width]
        frames.append(_frame(function, chunk.start, chunk.count, values))
    return frames


def _frame(function: int, wire: int, count: int, values: Sequence[Any]) -> dict[str, Any]:
    """One dry-run frame: function code, wire address, count, encoded values."""
    return {
        "fc": function,
        "wire": f"0x{wire:04x}",
        "count": count,
        "values": [int(value) if isinstance(value, bool) else value for value in values],
    }


def _emit_dry_run(frames: Sequence[dict[str, Any]], use_json: bool) -> None:
    """Print dry-run frames; no I/O and exit 0."""
    if use_json:
        print(json.dumps({"dry_run": True, "frames": list(frames)}))
        return
    for frame in frames:
        print(
            f"FC{frame['fc']} wire={frame['wire']} count={frame['count']} values={frame['values']}"
        )


def _emit_write(
    name: str,
    values: Sequence[Any],
    use_json: bool,
    settings: _ConnectionSettings | None = None,
) -> None:
    """Print a successful write as JSON or ``NAME = value`` line(s)."""
    if use_json:
        payload_value: Any = values[0] if len(values) == 1 else list(values)
        payload: dict[str, Any] = {"wrote": {name: payload_value}}
        if settings is not None and settings.transport == "serial":
            payload = {
                "transport": "serial",
                "serial_port": settings.serial_port,
                "baudrate": settings.baudrate,
                "bytesize": settings.bytesize,
                "parity": settings.parity,
                "stopbits": settings.stopbits,
                "framer": settings.framer,
                "wrote": {name: payload_value},
            }
        print(json.dumps(payload))
        return
    if len(values) == 1:
        print(f"{name} = {_format_value(values[0])}")
    else:
        for index, value in enumerate(values):
            print(f"{name}[{index}] = {_format_value(value)}")


# -- watch -----------------------------------------------------------------


async def _watch(
    plc: AsyncDeltaPLC,
    tags: Sequence[Tag],
    args: argparse.Namespace,
    writer: FrameWriter,
) -> int:
    """Poll *tags* via :class:`TagPoller` until stopped or finished."""
    poller = TagPoller(
        plc,
        tags,
        interval=args.interval,
        on_change=args.on_change,
        deadband=args.deadband,
        heartbeat=args.heartbeat,
    )
    return await poller.run(duration=args.duration, count=args.count, writer=writer)


class _EnrichingNdjsonWriter(NdjsonWriter):
    """NDJSON writer that merges per-frame transport metadata into each line."""

    def __init__(self, stream: Any, extra: dict[str, Any]) -> None:
        super().__init__(stream)
        self._extra = extra

    def write(self, frame: Any) -> None:
        """Serialize *frame* plus the extra metadata as one JSON line."""

        def clean(value: Any) -> Any:
            if isinstance(value, float):
                return value if math.isfinite(value) else None
            if isinstance(value, dict):
                return {key: clean(item) for key, item in value.items()}
            if isinstance(value, (list, tuple)):
                return [clean(item) for item in value]
            return value

        payload = clean({**frame.to_dict(), **self._extra})
        self._stream.write(json.dumps(payload, separators=(",", ":"), allow_nan=False) + "\n")
        self.flush()


async def _run_watch(
    host: str | None,
    port: int,
    unit: int,
    timeout: float,
    tags: Sequence[Tag],
    args: argparse.Namespace,
    writer: FrameWriter,
    series: str = "auto",
    strict_series: bool = False,
    framer: str | None = None,
    *,
    serial_port: str | None = None,
    baudrate: int = 9600,
    bytesize: int | None = None,
    parity: str | None = None,
    stopbits: int = 1,
    handle_local_echo: bool = False,
) -> int:
    """Run the watch loop inside an :class:`AsyncDeltaPLC` context."""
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
        series=series,
        strict_series=strict_series,
        framer=framer,
    ) as plc:
        return await _watch(plc, tags, args, writer)


def _cmd_watch(args: argparse.Namespace) -> int:
    """Implement ``deltactl watch``."""
    parser: argparse.ArgumentParser = args._parser
    use_json = bool(getattr(args, "json", False))
    fmt = getattr(args, "format", None)
    if fmt is not None and fmt != "ndjson" and use_json:
        parser.error(f"--json cannot be combined with --format {fmt}")
    if fmt is None:
        fmt = "ndjson"

    duration = getattr(args, "duration", None)
    count = getattr(args, "count", None)
    if count is not None and count < 1:
        parser.error("--count must be at least 1")
    if duration is not None and duration < 0:
        parser.error("--duration must be non-negative")
    if args.interval < 0.05:
        parser.error(f"--interval must be at least 0.05, got {args.interval}")
    if args.deadband < 0:
        parser.error("--deadband must be non-negative")
    if args.heartbeat < 0:
        parser.error("--heartbeat must be non-negative")

    settings = _connection_settings(args, parser, required=False)
    configured_profile = get_profile(settings.series) if settings.series != "auto" else None

    dtype = getattr(args, "dtype", None)
    tag_texts = expand_tags(args.tags, profile=configured_profile)
    for text in tag_texts:
        _check_dtype_target(text, dtype, parser, profile=configured_profile)
    resolved = [
        make_tag(
            text,
            dtype=DType(dtype) if dtype is not None else None,
            profile=configured_profile,
        )
        for text in tag_texts
    ]

    seen_names: set[str] = set()
    tags: list[Tag] = []
    for tag in resolved:
        if tag.name not in seen_names:
            seen_names.add(tag.name)
            tags.append(tag)

    _require_transport(settings, parser)

    names = [tag.name for tag in tags]
    writer: FrameWriter
    if fmt == "ndjson":
        if settings.transport == "serial":
            writer = _EnrichingNdjsonWriter(
                sys.stdout,
                {
                    "transport": "serial",
                    "serial_port": settings.serial_port,
                    "baudrate": settings.baudrate,
                    "bytesize": settings.bytesize,
                    "parity": settings.parity,
                    "stopbits": settings.stopbits,
                    "framer": settings.framer,
                },
            )
        else:
            writer = NdjsonWriter(sys.stdout)
    elif fmt == "csv":
        if hasattr(sys.stdout, "reconfigure"):
            with contextlib.suppress(AttributeError, io.UnsupportedOperation):
                sys.stdout.reconfigure(newline="")
        writer = CsvWriter(sys.stdout, names)
    else:
        writer = TableWriter(sys.stdout, names)

    try:
        asyncio.run(
            _run_watch(
                settings.host,
                settings.port,
                settings.unit,
                settings.timeout,
                tags,
                args,
                writer,
                series=settings.series,
                strict_series=settings.strict_series,
                framer=settings.framer,
                serial_port=settings.serial_port,
                baudrate=settings.baudrate,
                bytesize=settings.bytesize,
                parity=settings.parity,
                stopbits=settings.stopbits,
                handle_local_echo=settings.handle_local_echo,
            )
        )
        return 0
    except KeyboardInterrupt:
        return 130
    finally:
        with contextlib.suppress(OSError, ValueError):
            writer.flush()
            writer.close()
        if hasattr(sys.stdout, "reconfigure"):
            with contextlib.suppress(AttributeError, io.UnsupportedOperation):
                sys.stdout.reconfigure(newline=None)


# -- doctor ----------------------------------------------------------------


def _cmd_doctor(args: argparse.Namespace) -> int:
    """Implement ``deltactl doctor``."""
    parser: argparse.ArgumentParser = args._parser
    if getattr(args, "strict_series", False):
        parser.error("--strict-series cannot be used with doctor; use --strict instead")
    settings = _connection_settings(args, parser, required=False)
    strict = bool(getattr(args, "strict", False))
    scan = getattr(args, "scan", None)
    if settings.transport == "serial" and scan is not None:
        parser.error("--scan cannot be used with --serial-port (serial COM transport)")
    use_json = bool(getattr(args, "json", False))

    report = asyncio.run(
        run_doctor(
            settings.host,
            port=settings.port,
            serial_port=settings.serial_port,
            baudrate=settings.baudrate,
            bytesize=settings.bytesize,
            parity=settings.parity,
            stopbits=settings.stopbits,
            handle_local_echo=settings.handle_local_echo,
            unit=settings.unit,
            scan=scan,
            strict=strict,
            timeout=settings.timeout,
            series=settings.series,
            framer=settings.framer,
        )
    )
    if use_json:
        print(json.dumps(report.to_dict()))
    else:
        _emit_doctor(report)
    return report.exit_code(strict=strict)


def _emit_doctor(report: DoctorReport) -> None:
    """Print doctor diagnostic report as a fixed-width ASCII table."""
    print(f"{'STATUS':<8}{'CHECK':<12}{'DETAIL'}")
    for check in report.checks:
        print(f"{check.status:<8}{check.name:<12}{check.detail}")
    if report.target is None and report.network is not None:
        _emit_adapter_table(report.network)
    print(f"verdict: {report.verdict}")
    if report.hints:
        print("hints:")
        for hint in report.hints:
            print(f"  {hint}")


def _emit_adapter_table(network: dict[str, Any]) -> None:
    """Render the passive-mode adapter inventory used by doctor."""
    adapters = network.get("adapters")
    if not isinstance(adapters, list) or not adapters:
        return
    headers = ("ADAPTER", "STATUS", "MEDIA", "IPV4", "DHCP", "DEFAULT", "NOTE")
    rows: list[tuple[str, ...]] = []
    for adapter in adapters:
        if not isinstance(adapter, dict):
            continue
        media = str(adapter.get("raw_media_type") or adapter.get("media") or "?")
        ipv4 = ", ".join(str(value) for value in adapter.get("ipv4") or []) or "-"
        dhcp_value = adapter.get("dhcp_enabled")
        dhcp = "yes" if dhcp_value is True else "no" if dhcp_value is False else "?"
        default = "yes" if adapter.get("default_route") else ""
        notes: list[str] = []
        if adapter.get("status") != "up":
            notes.append("link down")
        if adapter.get("media") == "wired" and adapter.get("is_physical"):
            notes.append("wired")
        elif adapter.get("media") == "wireless":
            notes.append("wireless")
        elif adapter.get("media") == "virtual" or not adapter.get("is_physical"):
            notes.append("virtual")
        if adapter.get("default_route"):
            notes.append("default route")
        rows.append(
            (
                str(adapter.get("name") or "?"),
                str(adapter.get("status") or "?"),
                media,
                ipv4,
                dhcp,
                default,
                ", ".join(notes),
            )
        )
    if not rows:
        return
    widths = [len(header) for header in headers]
    for row in rows:
        for index, value in enumerate(row):
            widths[index] = max(widths[index], len(value))
    print("Adapters:")
    print("  ".join(header.ljust(widths[index]) for index, header in enumerate(headers)))
    for row in rows:
        print("  ".join(value.ljust(widths[index]) for index, value in enumerate(row)))


# -- net-setup -------------------------------------------------------------


def _emit_net_setup_plan(plan: Any, use_json: bool, *, dry_run: bool) -> None:
    """Print a plan as JSON or human-readable text."""
    if use_json:
        print(json.dumps({"dry_run": dry_run, "plan": plan.to_dict()}))
        return
    print(format_plan(plan))
    if dry_run:
        print("Dry run: no network settings were changed.")


def _emit_net_setup_result(result: Any, use_json: bool) -> None:
    """Print an apply/restore result as JSON or text."""
    if use_json:
        print(json.dumps(result.to_dict()))
        return
    label = "PASS" if result.ok else "FAIL"
    print(f"{label}: {result.message}")
    verification = getattr(result, "verification", None)
    if isinstance(verification, dict):
        for check in verification.get("checks", []):
            if isinstance(check, dict):
                print(
                    f"  {check.get('status', '?'):<8}{check.get('name', '?'):<12}"
                    f"{check.get('detail', '')}"
                )
    commands = getattr(result, "commands", ())
    if commands:
        print("commands:")
        for command in commands:
            print(f"  {command}")


def _confirm(prompt: str) -> bool:
    """Ask a yes/no question; EOF and anything but y/yes mean no."""
    try:
        answer = input(prompt)
    except EOFError:
        return False
    return answer.strip().lower() in {"y", "yes"}


def _cmd_net_setup(args: argparse.Namespace) -> int:
    """Implement ``deltactl net-setup`` (TCP/Ethernet only)."""
    parser: argparse.ArgumentParser = args._parser
    if _clean_setting(getattr(args, "serial_port", None)) is not None:
        parser.error("--serial-port cannot be used with net-setup (TCP/Ethernet only)")
    settings = _connection_settings(args, parser, required=False)
    if settings.transport == "serial":
        parser.error("--serial-port cannot be used with net-setup (TCP/Ethernet only)")
    host, port, unit, timeout = settings.host, settings.port, settings.unit, settings.timeout
    use_json = bool(getattr(args, "json", False))
    dry_run = bool(getattr(args, "dry_run", False))
    yes = bool(getattr(args, "yes", False))
    restore = bool(getattr(args, "restore", False))
    interface = getattr(args, "interface", None)
    prefix = int(getattr(args, "prefix", 24))

    if not 1 <= prefix <= 30:
        parser.error(f"--prefix must be between 1 and 30, got {prefix}")
    if restore:
        if not dry_run and not yes:
            if use_json:
                parser.error("--json requires --yes (or --dry-run) with --restore")
            if not sys.stdin.isatty():
                parser.error("restore confirmation requires a TTY; re-run with --yes")
            if not _confirm("Restore the most recent network change? [y/N] "):
                print("aborted")
                return 0
        restore_result = restore_last_fix(interface, dry_run=dry_run)
        _emit_net_setup_result(restore_result, use_json)
        return 0 if restore_result.ok else 1

    if not host:
        parser.error("--host is required (or set DELTA_PLC_HOST)")

    target = resolve_target(host)
    snapshot = safe_collect_network_snapshot()
    if interface and not snapshot.error:
        names = [adapter.name for adapter in snapshot.adapters]
        if not any(name.casefold() == interface.casefold() for name in names):
            parser.error(
                f"--interface {interface!r} not found; available: {', '.join(names) or 'none'}"
            )
    address = getattr(args, "address", None)
    if address:
        try:
            address_ip = ipaddress.IPv4Address(address)
        except ValueError:
            parser.error(f"--address {address!r} is not an IPv4 address")
        target_network = ipaddress.IPv4Network(f"{target}/{prefix}", strict=False)
        if address_ip not in target_network:
            parser.error(f"--address {address_ip} is not in {target_network}")

    try:
        already_reachable = asyncio.run(plc_already_reachable(target, port, timeout))
    except Exception:  # noqa: BLE001 - an unreachable target is the normal setup case
        already_reachable = False
    if already_reachable:
        if use_json:
            print(
                json.dumps(
                    {
                        "ok": True,
                        "status": "already_reachable",
                        "message": (
                            f"PLC {target}:{port} is already reachable; "
                            "no host network change needed"
                        ),
                    }
                )
            )
        else:
            print(f"PLC {target}:{port} is already reachable; no host network change needed")
        return 0

    if not dry_run and not yes:
        if use_json:
            parser.error("--json requires --yes (or --dry-run)")
        if not sys.stdin.isatty():
            parser.error("confirmation requires a TTY; re-run with --yes")

    plan = build_fix_plan(
        target,
        port=port,
        unit=unit,
        timeout=timeout,
        snapshot=snapshot,
        interface=interface,
        address=address,
        prefix=prefix,
        persist=bool(getattr(args, "persist", False)),
        runtime_only=bool(getattr(args, "runtime_only", False)),
    )
    if dry_run:
        _emit_net_setup_plan(plan, use_json, dry_run=True)
        return 0

    if not use_json:
        _emit_net_setup_plan(plan, False, dry_run=False)
    if not yes and not _confirm("Apply? [y/N] "):
        print("aborted")
        return 0

    result = asyncio.run(
        apply_fix_plan(
            plan,
            rollback_on_failure=bool(getattr(args, "rollback_on_failure", False)),
        )
    )
    _emit_net_setup_result(result, use_json)
    return 0 if result.ok else 1


# -- mock ------------------------------------------------------------------


def _cmd_mock(args: argparse.Namespace) -> int:
    """Implement ``deltactl mock``."""
    parser: argparse.ArgumentParser = args._parser
    framer = _resolve_framer_setting(args, parser)
    host, port = args.listen if isinstance(args.listen, tuple) else _parse_listen(args.listen)
    seed = None
    if getattr(args, "seed", None) is not None:
        with open(args.seed, "r", encoding="utf-8") as f:
            seed = json.load(f)
        if not isinstance(seed, dict):
            raise DeltaValueError("--seed file must contain a JSON object")

    logging.getLogger("pymodbus").setLevel(logging.WARNING)

    server = MockServer(
        host=host,
        port=port,
        max_clients=args.max_clients,
        seed=seed,
        fault_code=args.fault_code,
        plc_stop=args.plc_stop,
        fixed_scan_ms=args.fixed_scan_ms,
        live_scan=args.live_scan,
        framer=framer,
    )
    try:
        server.start()
        real_host, real_port = server.address
        print(f"listening on {real_host}:{real_port}", file=sys.stderr, flush=True)
        server.serve()
        return 0
    except KeyboardInterrupt:
        return 0
    finally:
        server.stop()


# -- config ----------------------------------------------------------------


def _cmd_config_set_series(args: argparse.Namespace) -> int:
    """Implement ``deltactl config set-series <series>``."""
    parser: argparse.ArgumentParser = args._parser
    try:
        profile = get_profile(args.series)
    except ValueError as exc:
        parser.error(str(exc))
    save_config({"series": profile.name})
    path = get_config_path()
    print(f"Saved default series '{profile.name}' to {path}")
    return 0


def _cmd_config_get_series(args: argparse.Namespace) -> int:
    """Implement ``deltactl config get-series``."""
    data = load_config()
    series = data.get("series")
    if series:
        print(series)
        return 0
    print("No series configured")
    return 1


def _cmd_config_show(args: argparse.Namespace) -> int:
    """Implement ``deltactl config show``."""
    path = get_config_path()
    data = load_config()
    print(f"Configuration file: {path}")
    print(json.dumps(data, indent=2))
    return 0


def _cmd_config_clear(args: argparse.Namespace) -> int:
    """Implement ``deltactl config clear``."""
    path = get_config_path()
    clear_config()
    print(f"Cleared configuration at {path}")
    return 0


# -- series-detect ---------------------------------------------------------


async def _run_series_detect(
    host: str | None,
    port: int,
    unit: int,
    timeout: float,
    args: argparse.Namespace,
    framer: str | None = None,
    *,
    serial_port: str | None = None,
    baudrate: int = 9600,
    bytesize: int | None = None,
    parity: str | None = None,
    stopbits: int = 1,
    handle_local_echo: bool = False,
) -> int:
    """Connect, probe D1001, and print / save detected model."""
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
        series="auto",
        framer=framer,
    ) as plc:
        detected = plc.detected_profile
        if detected is None:
            raise DeltaValueError("could not detect PLC model from D1001")
        raw = plc.detected_d1001
        fw_text = f" (firmware 0x{raw:04X})" if raw is not None else ""
        print(f"Detected model {detected.name}{fw_text}")
        if plc.transport == "serial":
            print(
                f"Serial port {plc.serial_port} "
                f"({plc.baudrate} baud, {plc.bytesize}{plc.parity}{plc.stopbits}, "
                f"framer={plc.framer})"
            )
        elif getattr(args, "json", False):
            print(json.dumps({"transport": "tcp", "host": plc.host, "port": plc.port}))
        if getattr(args, "save", False):
            save_config({"series": detected.name})
            print(f"Saved series '{detected.name}' to config")
        return 0


def _cmd_series_detect(args: argparse.Namespace) -> int:
    """Implement ``deltactl series-detect``."""
    parser: argparse.ArgumentParser = args._parser
    settings = _connection_settings(args, parser)
    try:
        return asyncio.run(
            _run_series_detect(
                settings.host,
                settings.port,
                settings.unit,
                settings.timeout,
                args,
                framer=settings.framer,
                serial_port=settings.serial_port,
                baudrate=settings.baudrate,
                bytesize=settings.bytesize,
                parity=settings.parity,
                stopbits=settings.stopbits,
                handle_local_echo=settings.handle_local_echo,
            )
        )
    except (DeltaPLCError, OSError, asyncio.TimeoutError) as exc:
        return _fail(exc, 1)


# -- shared output helpers -------------------------------------------------


def _format_value(value: Any) -> str:
    """Human formatting: booleans as lowercase ``true``/``false``."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _timestamp() -> str:
    """Local timezone-aware ISO-8601 timestamp with milliseconds."""
    return datetime.datetime.now().astimezone().isoformat(timespec="milliseconds")


if __name__ == "__main__":  # pragma: no cover - console-script convenience
    raise SystemExit(main())
