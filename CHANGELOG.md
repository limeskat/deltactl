# Changelog

All notable changes to `deltactl` are documented here. The project is pre-1.0;
minor releases may contain breaking API changes, which are called out explicitly.

## [0.5.0] - 2026-12-15

### Added

- Serial COM port (RS-232/RS-485) transport via `pyserial>=3.5`. `AsyncDeltaPLC` and
  `DeltaPLC` accept `serial_port` instead of `host` (mutually exclusive), plus `baudrate`
  (default 9600), `bytesize`, `parity`, `stopbits`, and `handle_local_echo`. Serial defaults
  match the Delta DVP factory COM protocol: Modbus ASCII at 9600 7E1; `framer="rtu"`
  defaults to 8N1.
- Serial CLI flags (`--serial-port`, `--baudrate`, `--bytesize`, `--parity`, `--stopbits`,
  `--local-echo`) and environment variables (`DELTA_PLC_SERIAL_PORT`, `DELTA_PLC_BAUDRATE`,
  `DELTA_PLC_BYTESIZE`, `DELTA_PLC_PARITY`, `DELTA_PLC_STOPBITS`, `DELTA_PLC_LOCAL_ECHO`)
  wired through `read`, `write`, `watch`, `doctor`, and `series-detect`. `--port` /
  `DELTA_PLC_PORT` remains the TCP port. Serial JSON output reports `"transport": "serial"`
  and `"serial_port"` instead of `host`/`port`. `doctor --scan` and `net-setup` remain
  Ethernet-only and reject `--serial-port`.
- `doctor --serial-port`: skips Ethernet checks, verifies the COM port (URLs such as
  `socket://` skip the registry check), probes the PLC with the serial settings, and emits
  serial troubleshooting hints (port busy/WPLSoft open, baudrate, 7E1 vs 8N1, RS-485
  wiring, unit ID) on failure. Passive `doctor` adds a `serial_ports` enumeration check.
- Modbus ASCII-over-TCP framer (`framer="ascii"` / `--framer ascii`) for the WPLSoft
  `DVPSimulator` over TCP, including `deltactl mock --framer ascii`.

### Changed

- `resolve_framer(framer, *, transport="tcp")` validates framers per transport:
  `socket`/`ascii` for TCP and `ascii`/`rtu` for serial; mismatches raise
  `DeltaValueError` (exit code 2 in the CLI). Connection and not-connected errors now
  report the endpoint (`COM3` or `host:port`) rather than `None:502` for serial clients.
- Missing `pyserial` at runtime is mapped to `DeltaConnectionError` with an actionable
  install message.

## [0.4.0] - 2026-12-06

### Added

- `deltactl net-setup`: link-driven direct-Ethernet setup for a PLC with no DHCP server.
  It plans the change, snapshots the adapter, applies it through Windows UAC or Linux
  `sudo`/NetworkManager, verifies the PLC with read-only probes, records the change in
  `config.json`, and supports `--restore`, `--dry-run`, `--json`, `--persist`, and
  `--runtime-only`.
- Shared Windows/Linux adapter inventory (`net_inventory`) using one PowerShell snapshot on
  Windows and sysfs/`ip -j`/`nmcli` on Linux. Candidate selection is based on physical media
  and carrier, never the default-route adapter.
- `doctor` now prints a passive adapter table, includes the adapter inventory in JSON, runs an
  active ARP/neighbour check, and selects hint interfaces from the physical link candidate.

### Changed

- Subnet hints now point to `deltactl net-setup` and use platform-accurate commands. Windows
  hints use `netsh ... set address ... static` rather than the misleading `add address`
  (which disables DHCP silently).
- Passive `doctor` verdicts are computed from the real checks instead of being hard-coded to
  `PASS`; an adapter-inventory failure is reported as `WARN`.
- PowerShell/`ping`/`arp`/`nmcli` subprocesses receive `stdin=DEVNULL` and a longer timeout,
  avoiding cold-start and captured-stdin failures.

### Fixed

- `doctor` no longer suggests configuring the Wi-Fi adapter when the PLC is off-subnet and
  Wi-Fi carries the default route.
- TCP 502 failures always include exception type and errno instead of an empty message.
- Repeated APIPA subnets are deduplicated in passive output.

## [0.3.0] - 2026-11-05

### Added

- Read-only `S` (step relay), `T` (timer), and `C` (counter) support across all
  five canonical profiles.
- Explicit view grammar: `S0`, `T0.c` / `T0.v`, `C0.c` / `C0.v`; bare `T`/`C` is
  rejected so the contact and value views are never guessed.
- `T0.v` and `C0.v–C199.v` as `u16`; `C200.v–C254.v` as `i32` using one wire
  slot per counter and two CDAB registers, read one PDU per counter.
- Raw types `s`, `tc`, `tv`, `cc`, `cv`, and `raw_type_for(address)`.
- Hardware-faithful mock support and opt-in HIL cases for S/T/C, including the
  `0x0EC9` slot-addressing proof.
- `dvp_map` anchors, counts, and read ranges for S/T/C.

### Changed

- **Breaking (pre-1.0):** `SeriesProfile` is now
  `SeriesProfile(name, aliases, devices)`. The flat `d_ranges`,
  `d_split_boundary`, `m_ranges`, `m_split_boundary`, `x_max_octal`,
  `y_max_octal`, `guarded_d`, and `guarded_m` fields are removed. Profiles are
  no longer hashable. Use `profile.devices[Device.D].views[View.WORD].segments`
  (and the equivalent views) instead of the removed attributes.
- `wire_for` and `block_for` take a keyword-only `view`; `function_code_for`
  takes an optional `view` and requires one for `T`/`C`.
- D/M/X/Y addressing is pinned by a differential harness to the 0.2.0 behaviour.

### Fixed

- `read_planned` validates tagless groups and rejects slot-straddling groups
  client-side, before any PDU is sent.
- X/Y range errors display octal bounds again.
- Profile intersection preserves duplicate-key segments and keeps an empty
  intersection empty.
- The mock tolerates both pymodbus 3.16.1 and 3.16.2 request-handler signatures.

### Notes

- T/C/S writes are refused by driver policy; hardware writability is per the
  Delta manual.
- `C200.v–C254.v` slot addressing is mock-tested and HIL-unverified as of this
  release.

## [0.2.0] - 2026-10-31

### Added

- Multi-series hardware profiles and `D1001` model detection.
- Benches-faithful mock server, poller, watch mode, and `doctor` diagnostics.
- Typed 16/32-bit access with Delta CDAB word order and write guards.

### Changed

- Renamed the project to `deltactl`.
