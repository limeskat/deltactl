# Delta DVP PLC Driver & CLI (deltactl)

A production-ready, cross-platform Python library and bench CLI for Delta DVP PLCs over Modbus TCP and serial RS-232/RS-485 COM ports.

Tested against physical **Delta DVP-12SE** hardware and designed for SCADA/HMI backends (FastAPI, WebSockets, PyQt, Tkinter) and automation bench diagnostics.

---

## Features

- **Symbolic Addressing:** Full support for `D`, `M`, `X`, `Y` registers, step relays `S`, timers `T` (`.c` contact bit / `.v` value), counters `C` (16-bit `C0–C199` and 32-bit slot counters `C200–C254`), octal I/O indices (`X0–X377`, `Y0–Y377`), and bit-of-word syntax (`D100.3`).
- **Data Types & Delta CDAB Byte Order:** 16-bit (`u16`, `i16`) and 32-bit (`i32`, `u32`, `f32`) typed access using Delta's low-word-first (CDAB) register order.
- **Strict Write Safety:** Read-only `X` inputs (`FC02`), write refusal on `T`/`C`/`S` devices by policy, full-span guards on critical registers (`D1000–D1002`, `D1010–D1012`, `D1067`, `M1000–M1003`, `M1067`), fail-fast writes, socket closure on write timeouts, and atomic client-side read-modify-write for bit-of-word updates.
- **Hardware-Aware Planning:** Automatic coalescing and chunking conforming to Delta's 100-register / 256-bit PDU limits, split memory block boundaries (`D4095/D4096`, `M1535/M1536`), and single-PDU reads for 32-bit counters.
- **Multi-Series Hardware Profiles:** Full support for all 8 commercial Delta DVP series (ES/EX/SS, SA/SX/SC, EH2/SV, EH3/SV2, ES2/EX2, SS2, SA2/SX2, SE) mapped to 5 canonical hardware memory profiles. Automatic hardware model detection via `D1001`, strict mismatch safety gates (`--strict-series`), and persistent configuration.
- **Telemetry Poller:** Multi-tag polling with coalescing, deadband filtering, report-by-exception (RBE), configurable heartbeat snapshots, and NDJSON/CSV streaming.
- **Bench Diagnostic CLI (`deltactl`):** Register reads, writes, live watching, passive/active network link diagnostics (`deltactl doctor`), direct-Ethernet host setup (`deltactl net-setup`), and an accurate local mock simulator (`deltactl mock`).
- **Modbus Framers:** Standard Modbus TCP (`framer="socket"`, the default) plus Modbus ASCII-over-TCP (`framer="ascii"`) for the WPLSoft `DVPSimulator` bench transport — see [Modbus ASCII-over-TCP](#modbus-ascii-over-tcp-framerascii-dvpsimulator) below.
- **Serial COM Ports (RS-232/RS-485):** Native serial support via a COM port (`serial_port="COM3"`), with the Delta DVP factory default Modbus ASCII 9600 7E1 or Modbus RTU (typically 8N1) — see [Serial COM ports](#serial-com-ports-rs-232--rs-485) below.

---

## Installation

Requires **Python ≥ 3.10** and pins `pymodbus>=3.16.1,<4` (Modbus datastore and client API stability) plus `pyserial>=3.5` (serial/COM port support).

```bash
# Clone the repository
git clone https://github.com/limeskat/deltactl.git
cd deltactl

# Install in editable mode with development dependencies
pip install -e ".[dev]"
```

Verify installation:

```bash
deltactl --version
```

---

## 60-Second Quickstart

### 1. Asynchronous Client (`AsyncDeltaPLC`)

```python
import asyncio
from deltactl import AsyncDeltaPLC


async def main():
    # series="auto" (default) queries D1001 to detect the PLC model automatically.
    # An explicit series or alias can also be passed (e.g. series="SS2").
    # framer="socket" (default) is standard Modbus TCP; use framer="ascii" only
    # to talk to the WPLSoft DVPSimulator over TCP (development/bench transport).
    async with AsyncDeltaPLC("192.168.1.5", port=502, unit=1, series="auto") as plc:
        # Read watchdog setpoint (D1000) and CPU RUN state (M1000)
        wdt = await plc.read("D1000")
        running = await plc.read("M1000")
        print(f"Watchdog: {wdt} ms, CPU running: {running}")

        # Typed 32-bit float read & write
        temp = await plc.read_f32("D200")
        await plc.write_f32("D9000", 23.5)


asyncio.run(main())
```

### 2. Synchronous Client (`DeltaPLC`)

```python
from deltactl import DeltaPLC

# framer="socket" is the default; framer="ascii" targets DVPSimulator (bench only).
with DeltaPLC("192.168.1.5", port=502, unit=1) as plc:
    val = plc.read("D100")
    plc.write("D9000", 42)
    print(f"D100={val}, D9000 updated")
```

### 3. Bench CLI (`deltactl`)

```bash
# Read registers (single, multiple, typed)
deltactl read D1000 M1000 X0 Y0 --host 192.168.1.5
deltactl read D100:f32 D104:i32 --host 192.168.1.5
deltactl read D0 --count 8 --host 192.168.1.5

# Write registers (single, 32-bit float, bit-of-word, dry-run inspection)
deltactl write D9000 1234 --host 192.168.1.5
deltactl write --dtype f32 D9000 -12.5 --host 192.168.1.5
deltactl write D100.3 true --host 192.168.1.5
deltactl write D9000 42 --dry-run --host 192.168.1.5

# Stream telemetry with deadband and change detection
deltactl watch D1000 D1010 M1000 --on-change --deadband 0.5 --format ndjson --host 192.168.1.5

# Detect hardware model over Modbus TCP
deltactl series-detect --host 192.168.1.5

# Save detected hardware profile to persistent config file
deltactl series-detect --host 192.168.1.5 --save

# Read with explicit profile or strict safety checking
deltactl read D0 --series SS2 --strict-series --host 192.168.1.5

# Modbus ASCII-over-TCP against WPLSoft DVPSimulator (bench transport, see below)
deltactl read D1000 --host 127.0.0.1 --port 10000 --framer ascii
deltactl series-detect --host 127.0.0.1 --port 10000 --framer ascii
deltactl doctor --host 127.0.0.1 --port 10000 --framer ascii

# Serial RS-232/RS-485 COM port (Delta factory default: ASCII 9600 7E1; see below)
deltactl read D1000 --serial-port COM3
deltactl read D1000 --serial-port COM3 --framer rtu --baudrate 9600 --bytesize 8 --parity N --stopbits 1
deltactl doctor --serial-port COM3
deltactl series-detect --serial-port COM3 --framer rtu
```

```python
from deltactl import DeltaPLC

# Serial COM port: Delta DVP factory COM default is Modbus ASCII 9600 7E1.
# Specify serial_port instead of host (they are mutually exclusive).
with DeltaPLC(serial_port="COM3") as plc:  # framer="ascii", 9600 7E1 by default
    print(plc.read("D1000"))

# Modbus RTU over serial (typically 8N1):
with DeltaPLC(serial_port="COM3", framer="rtu") as plc:
    plc.write("D9000", 42)
```

---

## Modbus ASCII-over-TCP (`framer="ascii"`, DVPSimulator)

`deltactl` supports two Modbus TCP framers, selected with the `framer` parameter /
`--framer` CLI flag (also `DELTA_PLC_FRAMER` or a `"framer"` config-file key, flag >
env > config > default):

| `framer` | Meaning |
|---|---|
| `"socket"` (default) | Standard Modbus TCP (MBAP framing) — real DVP PLCs and `deltactl mock` by default. |
| `"ascii"` | Modbus ASCII-over-TCP, as spoken by the WPLSoft `DVPSimulator` (e.g. `127.0.0.1:10000`). **Development/bench transport only — not a production mode.** |

```python
from deltactl import DeltaPLC

# Talk to a running DVPSimulator instance; deltactl only connects to it.
with DeltaPLC("127.0.0.1", port=10000, framer="ascii") as plc:
    print(plc.read("D1000"))
```

```bash
deltactl read D1000 --host 127.0.0.1 --port 10000 --framer ascii
DELTA_PLC_FRAMER=ascii deltactl read D1000 --host 127.0.0.1 --port 10000
deltactl mock --listen 127.0.0.1:10000 --framer ascii   # ASCII-framed mock server
```

Notes:

- `"ascii"` is a **development/bench transport** for `DVPSimulator`, not a production
  mode; production PLCs use the default `"socket"` framer. The client and server
  framers must match, otherwise requests time out.
- Simulator lifecycle (start, download, stop, any 60 s cap) stays in
  WPLSoft/MCP tooling — `deltactl` only connects to an already-running simulator.
- Any `framer` value other than `"socket"`/`"ascii"` is rejected for TCP
  (`DeltaValueError` in Python, exit code 2 from the CLI). The normalized value is
  exposed as `AsyncDeltaPLC.framer` / `DeltaPLC.framer` / `MockServer.framer`.

---

## Serial COM Ports (RS-232 / RS-485)

`deltactl` also talks to a DVP over a physical serial COM port (USB-RS-232 or
USB/PCI RS-485 adapter) using `pyserial`. Specify `serial_port` **instead of**
`host` — the two are mutually exclusive in the Python API and on the CLI
(specify exactly one transport).

The Delta DVP factory-default COM protocol is **Modbus ASCII at 9600 baud,
7 data bits, even parity, 1 stop bit (7E1)**, so a serial client with no
explicit framer defaults to ASCII. Modbus RTU setups commonly use 9600 8N1.

| Parameter | Default (serial) | Notes |
|---|---|---|
| `framer` | `"ascii"` (7E1) | `"rtu"` for Modbus RTU (8N1); `"socket"` is TCP-only and rejected for serial |
| `baudrate` | `9600` | Integer > 0 |
| `bytesize` | `7` for ASCII, `8` for RTU | `7` or `8` |
| `parity` | `"E"` for ASCII, `"N"` for RTU | `"N"`, `"E"`, or `"O"` (case-insensitive) |
| `stopbits` | `1` | `1` or `2` |
| `handle_local_echo` | `False` | Set `--local-echo`/`True` when your RS-232 dongle echoes transmitted bytes back |

```python
import asyncio
from deltactl import AsyncDeltaPLC, DeltaPLC


# Async, factory-default ASCII 7E1:
async def main():
    async with AsyncDeltaPLC(serial_port="COM3") as plc:
        print(plc.transport, plc.framer, plc.bytesize, plc.parity)  # serial ascii 7 E
        print(await plc.read("D1000"))


asyncio.run(main())

# Sync, Modbus RTU 8N1 on /dev/ttyUSB0 (Linux/macOS):
with DeltaPLC(serial_port="/dev/ttyUSB0", framer="rtu", baudrate=9600) as plc:
    plc.write("D9000", 42)
    print(plc.read("D9000"))
```

CLI flags mirror the Python parameters (`--port`/`DELTA_PLC_PORT` stays the TCP
port and is never reused for serial):

```bash
deltactl read D1000 --serial-port COM3
deltactl read D1000 --serial-port COM3 --framer rtu --baudrate 19200 --bytesize 8 --parity N --stopbits 1
deltactl write D9000 42 --serial-port COM3 --local-echo
deltactl watch D1000 --count 1 --serial-port COM3 --framer rtu --json
deltactl series-detect --serial-port COM3
deltactl doctor --serial-port COM3 --framer rtu
# RS-485 note: --scan (TCP subnet scan) and net-setup are Ethernet-only and
# reject --serial-port.
```

Transport precedence: an explicit `--host` or `--serial-port` flag wins over
env/config values for the other transport; setting both env vars
(`DELTA_PLC_HOST` + `DELTA_PLC_SERIAL_PORT`) or both config keys is an error.
Serial JSON output includes `"transport": "serial"` and `"serial_port"` (and
the serial settings) instead of TCP `host`/`port`. `doctor` in serial mode
skips the Ethernet checks, verifies the COM port, then probes the PLC with
serial troubleshooting hints (port busy/WPLSoft open, baudrate, 7E1 vs 8N1,
RS-485 wiring, unit ID) on failure; passive `doctor` also enumerates available
COM ports in a `serial_ports` check.

---

## Address Map Table

| Device | Notation / Address Range | Wire Modbus Address | FC Read | FC Write | Notes |
|---|---|---|---|---|---|
| **D** (Data Registers) | `D0–D4095` (Block 1)<br>`D4096–D11999` (Block 2) | `0x1000 + n`<br>`0x9000 + (n - 4096)` | 03 (Holding) | 06 (Single) / 16 (Multiple) | 16-bit words. D4095/D4096 split block boundary is never crossed by multi-register or 32-bit access. |
| **M** (Internal Relays) | `M0–M1535` (Block 1)<br>`M1536–M4095` (Block 2) | `0x0800 + n`<br>`0xB000 + (n - 1536)` | 01 (Coil) | 05 (Single) / 15 (Multiple) | Booleans. M1535/M1536 split block boundary is never merged into a single PDU. |
| **X** (Discrete Inputs) | `X0–X377` (octal) | `0x0400 + oct2dec(n)` | 02 (Discrete) | *None (Read-Only)* | Physical inputs. Read via **FC02 only** (`FC01` returns exception 02). Writes are rejected client-side. |
| **Y** (Discrete Outputs) | `Y0–Y377` (octal) | `0x0500 + oct2dec(n)` | 01 (Coil) | 05 (Single) / 15 (Multiple) | Physical outputs. **`Y0–Y377` is writable**. |
| **S** (Step Relays) | `S0–S1023` | `0x0000 + n` | 01 (Coil) | *None (Read-Only by policy)* | Booleans. Step relays. The driver refuses writes by policy (hardware writability per the manual; raises `ReadOnlyAddressError`). |
| **T** (Timers) | `T0.c–T255.c` (Contact)<br>`T0.v–T255.v` (Current Value) | `0x0600 + n` | 01 (Coil, `.c`)<br>03 (Holding, `.v`) | *None (Read-Only by policy)* | Contacts (`.c`) are booleans; current values (`.v`) are 16-bit words (`u16`). Timer values are raw counts (time base per timer specification in the manual). The driver refuses writes by policy (hardware writability per the manual; raises `ReadOnlyAddressError`). |
| **C** (Counters) | `C0.c–C254.c` (Contact)<br>`C0.v–C199.v` (16-bit Value)<br>`C200.v–C254.v` (32-bit Value) | `0x0E00 + n` (C0–C199)<br>`0x0EC8 + (n - 200)` (C200–C254) | 01 (Coil, `.c`)<br>03 (Holding, `.v`) | *None (Read-Only by policy)* | Contacts (`.c`) are booleans; 16-bit counter values default to `u16`. 32-bit counter values (`C200.v–C254.v`) default to `i32` in Delta CDAB format. 32-bit counters are read one PDU at a time (never coalesced into multi-value chunks). C200.v–C254.v slot addressing is mock-tested and HIL-unverified as of this release. The driver refuses writes by policy (hardware writability per the manual; raises `ReadOnlyAddressError`). |
| **Bit-of-word** | `D<n>.<bit>` (bit: 0..15) | Read `0x1000 + n` | 03 (Holding) | 06 (Single) | Read-modify-write on D register under transport lock. |

*Note: String/ASCII registers are out of scope for v0.1. The table above reflects the full-range `SE_EH3_SV2` profile. Register ceilings, interior gaps (e.g. `D600–D999` on `ES_EX_SS`), and octal I/O limits vary by active hardware profile. See [Multi-Series Support & Hardware Profiles](#multi-series-support--hardware-profiles) below.*

---

## Multi-Series Support & Hardware Profiles

Delta DVP PLCs encompass 8 commercial series documented in Delta manual `580.html` (*LYNN.CHEN, "Device Range"*): **ES/EX/SS**, **SA/SX/SC**, **EH2/SV**, **EH3/SV2**, **ES2/EX2**, **SS2**, **SA2/SX2**, and **SE**.

Analyzing their physical addressing boundaries reveals that these 8 commercial series collapse into **exactly 5 distinct canonical hardware profiles**:

```mermaid
flowchart TD
    C1["ES / EX / SS"] --> P1["<b>ES_EX_SS</b><br/>Small / Legacy"]
    C2["SA / SX / SC"] --> P2["<b>SA_SX_SC</b><br/>5k words"]
    C3["EH2 / SV<br/>ES2 / EX2<br/>SA2 / SX2"] --> P3["<b>ES2_EX2</b><br/>10k words"]
    C4["EH3 / SV2<br/>SE"] --> P4["<b>SE_EH3_SV2</b><br/>12k words"]
    C5["SS2"] --> P5["<b>SS2</b><br/>5k words"]

    classDef series fill:#e8f0fe,stroke:#4285f4,color:#111
    classDef profile fill:#e6f4ea,stroke:#34a853,color:#111
    class C1,C2,C3,C4,C5 series
    class P1,P2,P3,P4,P5 profile
```

### 1. Canonical Profile Specifications

| Canonical Profile Name | Architecture | Data Registers (D) | Internal Relays (M) | Discrete I/O (X / Y) | D/M Split Boundaries |
|---|---|---|---|---|---|
| `SE_EH3_SV2` | 12k Architecture | `D0–D11999` (12,000 words) | `M0–M4095` (4,096 bits) | `X0–X377`<br>`Y0–Y377` (256 octal points) | `D4095/D4096`<br>`M1535/M1536` |
| `ES2_EX2` | 10k Architecture | `D0–D9999` (10,000 words) | `M0–M4095` (4,096 bits) | `X0–X377`<br>`Y0–Y377` (256 octal points) | `D4095/D4096`<br>`M1535/M1536` |
| `SS2` | 5k Architecture | `D0–D4999` (5,000 words) | `M0–M4095` (4,096 bits) | `X0–X377`<br>`Y0–Y377` (256 octal points) | `D4095/D4096`<br>`M1535/M1536` |
| `SA_SX_SC` | 5k Architecture | `D0–D4999` (5,000 words) | `M0–M4095` (4,096 bits) | `X0–X177`<br>`Y0–Y177` (128 octal points) | `D4095/D4096`<br>`M1535/M1536` |
| `ES_EX_SS` | Small / Legacy Architecture | `D0–D599` & `D1000–D1311`<br>*(Interior gap `D600–D999` unmapped)* | `M0–M1279` (1,280 bits) | `X0–X177`<br>`Y0–Y177` (128 octal points) | *None* (single block) |

#### Key Architectural Details:
- **Discontinuous Memory on `ES_EX_SS`:** First-generation micro units (`ES`, `EX`, `SS`) contain an unmapped interior hardware gap from `D600` to `D999`. Accessing any register in `D600–D999` or beyond `D1311` raises `AddressRangeError` client-side before any packet is sent. Multi-register spans that touch this gap are likewise blocked before I/O.
- **I/O Capacity:** `SA_SX_SC` and `ES_EX_SS` support up to `X177`/`Y177` (128 points, octal indices 0..177, decimal 0..127). The other profiles support up to `X377`/`Y377` (256 points, octal indices 0..377, decimal 0..255).
- **Split Memory Boundaries:** For profiles with large memory spaces, addresses above `D4095` switch to wire base `0x9000` (`D4096` = `0x9000`), and addresses above `M1535` switch to wire base `0xB000` (`M1536` = `0xB000`). The request planner automatically chunks queries to avoid crossing these physical boundaries. In `ES_EX_SS`, all valid registers reside in wire block 0, so no D/M split boundary exists.

**API migration (0.3.0):** `SeriesProfile` is now `SeriesProfile(name, aliases, devices)`; the old `d_ranges`, `d_split_boundary`, `m_ranges`, `m_split_boundary`, `x_max_octal`, `y_max_octal`, `guarded_d`, and `guarded_m` attributes are removed. Read limits via `profile.devices[Device.D].views[View.WORD].segments`.

### 2. Commercial Model Alias Mapping

You can supply either a canonical profile name or any commercial model alias to `--series`, `deltactl config set-series`, or the Python client `series` parameter:

| Canonical Profile | Covered MPU Models and Aliases |
|---|---|
| `SE_EH3_SV2` | `SE`, `12SE`, `28SE`, `DVP_12SE`, `DVP_28SE`, `EH3`, `DVP_EH3`, `SV2`, `28SV2`, `DVP_28SV2`, `DVP_SE` |
| `ES2_EX2` | `ES2`, `EX2`, `DVP_ES2`, `DVP_EX2`, `SA2`, `12SA2`, `DVP_12SA2`, `SX2`, `20SX2`, `DVP_20SX2`, `EH2`, `DVP_EH2`, `SV`, `28SV`, `DVP_28SV` |
| `SS2` | `SS2`, `14SS2`, `DVP_SS2`, `DVP_14SS2` |
| `SA_SX_SC` | `SA`, `DVP_SA`, `SX`, `DVP_SX`, `SC`, `DVP_SC` |
| `ES_EX_SS` | `ES`, `DVP_ES`, `EX`, `DVP_EX`, `SS`, `DVP_SS` |

**Alias Normalization Rules:**
- Strips surrounding whitespace, capitalizes, and replaces hyphens with underscores (`dvp-14ss2` → `DVP_14SS2`).
- Strips leading `DVP_` or `DVP` prefixes (`DVP_28SV2` → `28SV2`).
- Strict generation hygiene: `SS` → `ES_EX_SS`, while `SS2` → `SS2`; `ES` → `ES_EX_SS`, while `ES2` → `ES2_EX2`.
- Any unmapped series name raises `DeltaValueError` (or causes CLI commands to exit with code 2).

### 3. Automatic Hardware Detection via `D1001`

Delta DVP PLCs store model identification and firmware revision in special data register `D1001` (`0x13E9`):
- **Upper Byte `(val >> 8) & 0xFF`:** Model identifier code.
- **Lower Byte `val & 0xFF`:** Firmware revision (e.g. `0x21` = v2.1).

| Upper Byte | Model Description | Canonical Profile | Provenance |
|---|---|---|---|
| `0x7C` | DVP-12SE / DVP-28SE | `SE_EH3_SV2` | Bench Hardware-Verified (returns `0x7C21`) |
| `0x70` | DVP-ES2 / DVP-EX2 | `ES2_EX2` | Delta Application Manual |
| `0x72` | DVP-14SS2 | `SS2` | Delta Application Manual |
| `0x74` | DVP-12SA2 | `ES2_EX2` | Delta Application Manual |
| `0x76` | DVP-20SX2 | `ES2_EX2` | Delta Application Manual |
| `0x62` | DVP-EH3 | `SE_EH3_SV2` | Delta Application Manual |
| `0x66` | DVP-28SV2 | `SE_EH3_SV2` | Delta Application Manual |
| `0x60` | DVP-EH2 | `ES2_EX2` | Delta Application Manual |
| `0x64` | DVP-28SV | `ES2_EX2` | Delta Application Manual |
| `0x50` | DVP-ES | `ES_EX_SS` | Delta Application Manual |
| `0x52` | DVP-SS | `ES_EX_SS` | Delta Application Manual |
| `0x54` | DVP-SA | `SA_SX_SC` | Delta Application Manual |
| `0x58` | DVP-SX | `SA_SX_SC` | Delta Application Manual |
| `0x5A` | DVP-SC | `SA_SX_SC` | Delta Application Manual |

**Serialized Detection (Zero Race Conditions):**
When `series="auto"` (the default), `deltactl` queries register `D1001` under an internal mutex lock during connection before dispatching any user read or write requests. The detected profile is cached on the client (`client.detected_profile`).

### 4. Safety Gate: Strict Series Checking (`--strict-series`)

To protect field PLCs from unintended commands or improper addressing:

- **Strict Mode (`--strict-series` / `strict_series=True`):**
  - If a configured series does not match the connected hardware profile, connection is aborted immediately and raises `ModelMismatchError`.
  - **Zero user payload frames are sent** (only the single `0x13E9` probe frame was transmitted to hardware).
  - If network communication fails during detection, it raises `ModelDetectionError`.
  - If `D1001` returns an unrecognized model code, it raises `UnknownModelCodeError`.
- **Non-Strict Mode (Default):**
  - If a mismatch occurs, `deltactl` logs a warning and clamps address validation to the **mathematical intersection** of the configured and detected profiles:
    - `Valid D = configured.devices[D] ∩ detected.devices[D]`, likewise M, X, Y
    - Segments merge only when they share the same wire mapping
    - `Writable = configured.writable ∧ detected.writable`
    - `Guards = configured.guards ∪ detected.guards`
  - Under no circumstance are out-of-bounds Modbus frames transmitted to the PLC.

### 5. Resolution Precedence Hierarchy

`deltactl` resolves the active series following this strict precedence order:
1. **CLI Flag:** `--series <NAME>` (e.g. `deltactl read D0 --series SS2`)
2. **Environment Variable:** `DELTA_PLC_SERIES`
3. **Persistent Config File:** `series` in `config.json`
4. **Auto-Detection / Fallback:** Probed dynamically from `D1001` on connect (fallback `SE_EH3_SV2` if offline / dry-run).

### 6. Persistent Configuration (`deltactl config` & `deltactl series-detect`)

You can persist connection and profile preferences to disk, avoiding repetitive CLI flags.

**Config File Location:**
- **Linux / macOS:** `$XDG_CONFIG_HOME/deltactl/config.json` (fallback `~/.config/deltactl/config.json`)
- **Windows:** `%APPDATA%\deltactl\config.json`

**CLI Commands:**

```bash
# 1. Detect PLC hardware model over the network
deltactl series-detect --host 192.168.1.5

# 2. Detect and persist the detected series directly to config.json
deltactl series-detect --host 192.168.1.5 --save

# 3. Explicitly set the series profile in persistent configuration
deltactl config set-series SS2

# 4. View the currently configured series
deltactl config get-series

# 5. Display all saved settings and the config file path
deltactl config show

# 6. Clear/delete the persistent configuration file
deltactl config clear
```

---

## Data Types & Delta CDAB Byte Order

Delta DVP PLCs store 32-bit values in **CDAB word order** (least-significant 16-bit word at lower address, most-significant 16-bit word at higher address). In `pymodbus`, this corresponds to `word_order="little"`.

| DType | Bit Width | Registers | Range / Format | Example Value | Register Words `[reg0, reg1]` |
|---|---|---|---|---|---|
| `u16` | 16 | 1 | `0..65535` (default for D) | `42` | `[0x002A]` |
| `i16` | 16 | 1 | `-32768..32767` | `-1` | `[0xFFFF]` |
| `u32` | 32 | 2 | `0..4294967295` (CDAB) | `0xDEADBEEF` | `[0xBEEF, 0xDEAD]` |
| `i32` | 32 | 2 | `-2147483648..2147483647` (CDAB) | `0x12345678` | `[0x5678, 0x1234]` |
| `f32` | 32 | 2 | IEEE 754 single-precision (CDAB) | `12.5`<br>`-12.5` | `[0x0000, 0x4148]`<br>`[0x0000, 0xC148]` |

### Specifying Data Types

You can specify data types inline on any D tag or via the `--dtype` CLI flag:
- **Inline Tag Syntax:** `deltactl read D100:f32 D104:i32`
- **CLI Flag:** `deltactl read D100 --dtype f32` or `deltactl write --dtype f32 D200 -12.5`

---

## Write Safety & System Guards

To prevent accidental hardware lockups, watchdog timeouts, and machine disruption, the driver enforces strict write safety rules:

1. **Full-Span Guarded Registers & Read-Only Policies:**
   - **X Inputs:** `X0–X377` are physical inputs; all writes raise `ReadOnlyAddressError` client-side before any network packet is dispatched.
   - **T, C, and S Devices:** Writes to Timers (`T`), Counters (`C`), and Step relays (`S`) are refused by driver policy (raises `ReadOnlyAddressError` client-side before I/O; hardware writability per the manual).
   - **System Special Relays:** `M1000–M1003` (RUN status/system flags) and `M1067` (program error flag) are guarded against writes.
   - **System Special Registers:** `D1000–D1002` (watchdog setpoint, firmware ID, capacity), `D1010–D1012` (scan time measurements), and `D1067` (error fault code) are guarded against writes.
   - **Span-Aware Rejection:** A multi-register or 32-bit write whose span overlaps any guarded register (e.g. writing a 2-register `f32` to `D999`) is rejected client-side before I/O.
2. **Fail-Fast Writes:**
   - Writes fail-fast by default (`write_retries=0`). Unlike reads, writing is not idempotently retried on timeout, avoiding duplicate actuation commands.
3. **Socket Closure on Write Timeout:**
   - If a write times out or encounters a network reset, the driver immediately closes the underlying TCP connection to prevent stale command pipelining in the PLC's TCP stack.
4. **Persistent Connection Policy:**
   - Delta DVP Ethernet interfaces (DVP-12SE / DVPEN01) support only 2 to 4 simultaneous TCP sockets. Each client instance maintains exactly one persistent socket.
5. **Read Retries:**
   - Read requests default to 2 retries with exponential backoff before surfacing an error.
6. **Bit-of-Word Read-Modify-Write:**
   - Delta PLCs do not support Modbus FC22 mask write. Writing `D<n>.<bit>` executes an atomic read-modify-write under the client's internal mutex lock.

---

## Hardware Notes (Delta DVP-12SE Bench Measurements)

- **PDU Caps:** Delta DVP firmware enforces strict packet caps:
  - Max **100 registers** per FC03 request (requesting 101 returns Modbus Exception 03).
  - Max **256 bits** per FC01/FC02 request (requesting 257 returns Modbus Exception 03).
  The driver's request planner automatically chunks large ranges into PDU-compliant blocks.
- **Split-Block Boundaries:**
  - `D0–D4095` and `D4096–D11999` are non-contiguous internal blocks. The planner never coalesces across the `D4095`/`D4096` boundary. Writing or reading a 32-bit value at `D4095` raises `BlockBoundaryError`.
  - `M0–M1535` and `M1536–M4095` are likewise kept in distinct request chunks.
- **32-Bit Counters (`C200–C254`):** Delta 32-bit counters occupy a single register slot on the wire but store 32-bit values in CDAB format. 32-bit counters are read one PDU at a time (they are never coalesced with adjacent registers into a multi-register PDU). C200.v–C254.v slot addressing is mock-tested and HIL-unverified as of this release.
- **Timer Values (`T0.v–T255.v`):** Timer values are raw counts. The actual elapsed time depends on the timer's hardware time base (e.g. 100 ms, 10 ms, or 1 ms as specified in the Delta manual).
- **Watchdog, Station & Scan Registers:**
  - `D1000`: Watchdog Timer (WDT) setpoint in **1 ms** units (factory default 200 ms).
  - `D1001`: Hardware and firmware identifier (e.g. `0x7C21` where `0x7C` = SE model and `0x21` = v2.1). This value is **informational only** and is not flagged as an error by `doctor`.
  - `D1010 / D1011 / D1012`: Current, minimum, and maximum scan times measured in **0.1 ms** units (e.g. a value of 4 means 0.4 ms).
  - `D1121`: PLC communication station address / Slave ID (default `1`).
- **PLC Ethernet Stack Wedging & WPLSoft:**
  - The Delta DVP Ethernet stack can occasionally hang if flooded or left in half-open states, requiring a physical power cycle of the PLC.
  - If **WPLSoft** is connected or holding an online monitoring session, it may consume the available socket slots. Close WPLSoft before diagnosing driver connectivity issues.

---

## Network Diagnostics (`deltactl doctor`)

The `doctor` command provides non-intrusive network and PLC health diagnostics. It is
**strictly read-only**: it may be used to find the problem, but it never changes host
network settings.

```bash
# Passive mode (no host required): inventory, IP subnets, and ARP/neighbour cache
deltactl doctor

# Active check against a PLC
deltactl doctor --host 192.168.1.5
# Output:
# STATUS  CHECK       DETAIL
# PASS    interface   Ethernet is up (wired); current route: Ethernet
# PASS    address     Target 192.168.1.5 within local subnet (source IP 192.168.1.250)
# PASS    icmp        3/3 replies, avg 0.25 ms
# PASS    tcp502      Connected to 192.168.1.5:502 in 0.51 ms
# PASS    arp         Found Delta PLC: 192.168.1.5 5c-8d-e5-20-96-27 dynamic
# PASS    modbus      Read 10 diagnostic tags in 2.99 ms
# PASS    plc         RUN mode, station ID 1, no faults, scan max 1.3 ms / WDT 200 ms
# PASS    model       Detected model SE_EH3_SV2 (firmware 0x7C21)
# verdict: PASS

# Output machine-readable JSON (includes the adapter inventory)
deltactl doctor --host 192.168.1.5 --json

# Strict mode: treat PLC warnings (e.g. M1067 set, scan time >= 80% WDT) as errors (exit code 1)
deltactl doctor --host 192.168.1.5 --strict

# Discover active PLCs across a subnet (opt-in concurrency probe)
deltactl doctor --scan 192.168.1.0/24

# Serial COM port check (skips Ethernet checks; enumerates COM ports in passive mode)
deltactl doctor --serial-port COM3
deltactl doctor --serial-port COM3 --framer rtu --baudrate 9600 --bytesize 8 --parity N
deltactl doctor   # passive: also lists available serial/COM ports
```

### Subnet Alignment Hints

`doctor` selects the PLC link from **physical adapter inventory and carrier state**, not
from the route lookup. `Find-NetRoute` / `ip route get` is used only to report where packets
currently go; for an off-subnet PLC that is usually the Wi-Fi default route, which is
exactly the wrong adapter to configure.

When the target is outside every local IPv4 subnet, `doctor` suggests:

- **The fix command:** `deltactl net-setup --host 192.168.1.5 --interface "Ethernet"`
- **Windows manual equivalent:** `netsh interface ipv4 set address name="Ethernet" static 192.168.1.250 255.255.255.0 gateway=none`
- **Linux manual equivalent:** a dedicated `nmcli` profile with `ipv4.never-default yes`, or
  `sudo ip addr replace 192.168.1.250/24 dev eth0` for an unmanaged port.

Hints never select wireless, virtual, disconnected, loopback, or default-route adapters
automatically. `doctor` **never executes these commands**; use `deltactl net-setup` for the
snapshotted, verified, reversible workflow.

---

## Direct Ethernet Setup (`deltactl net-setup`)

Use `net-setup` when a Delta PLC is connected directly to a PC Ethernet port and there is no
DHCP server on that cable. The command inventories physical wired adapters, chooses a free
address in the PLC's subnet (default `.250/24`), prints a plan, snapshots the old adapter
state, applies the change with UAC/`sudo` when needed, and verifies the PLC with read-only
probes. It never writes PLC registers or changes the PLC's IP/station.

```bash
# Show the plan without changing anything (no elevation)
deltactl net-setup --host 192.168.1.5 --dry-run

# Apply with a confirmation prompt
deltactl net-setup --host 192.168.1.5

# Automation / non-interactive
deltactl net-setup --host 192.168.1.5 --yes

# Override automatic selection
deltactl net-setup --host 192.168.1.5 --interface "Ethernet" --address 192.168.1.250

# Restore the adapter's previous DHCP/static configuration
deltactl net-setup --restore

# Machine-readable plan/result
deltactl net-setup --host 192.168.1.5 --dry-run --json
```

Behavior and safety:

- If TCP 502 is already reachable, it exits `0` without making a change.
- Windows uses a static address; **DHCP on that adapter is disabled** (the plan says so).
  `--restore` re-enables DHCP and renews, or restores the recorded static addresses/gateway/DNS.
- Linux/NetworkManager creates a dedicated `deltactl-plc-<interface>` profile with
  `ipv4.never-default yes`; autoconnect is off unless `--persist` is passed. Unmanaged ports
  use a runtime-only `ip addr replace`.
- No gateway or DNS server is added to the PLC link.
- Every applied change is recorded in `config.json` under `network_fixes`; `--restore` removes
  only the recorded change.
- Ambiguous or missing wired adapters stop with a clear error instead of guessing. A wireless
  adapter is never selected automatically.
- Exit codes: `0` success/no-op/dry-run, `1` operational/elevation/verification failure,
  `2` usage error or ambiguous adapter selection.

See [`docs/network-setup.md`](docs/network-setup.md) for the full Windows/Linux workflow.

---

## Hardware-Faithful Mock Server (`deltactl mock`)

For local testing, CI, and offline development, the built-in mock server replicates hardware-verified DVP behavior:

```bash
# Start mock on port 5020
deltactl mock --listen 127.0.0.1:5020

# Seed specific register values
deltactl mock --listen 127.0.0.1:5020 --seed D100=42 M0=true

# Simulate a fault code and CPU STOP state
deltactl mock --listen 127.0.0.1:5020 --fault-code 5 --plc-stop

# Enable dynamic scan time simulation (triangular wave on D1010-D1012)
deltactl mock --listen 127.0.0.1:5020 --live-scan
```

The mock strictly enforces:
- Maximum 4 concurrent client connections.
- 100-register and 256-bit PDU limits (returns Modbus Exception 03 on overflow).
- Read-only protection on `X0–X377` and system guards on `D1000–D1002`, `D1010–D1012`, `D1067`, `M1000–M1003`, `M1067`.
- FC02 requirement for `X` inputs (FC01 returns Exception 02).

---

## Hardware-in-the-Loop (HIL) Testing

The test suite includes dedicated hardware-in-the-loop tests under `tests/hil/test_hil.py`.

By default, HIL tests are skipped cleanly in CI and local mock runs. To run against a live PLC:

```bash
# Read-only tests against bench unit
export DELTA_PLC_HIL_HOST="192.168.1.5"
export DELTA_PLC_HIL_UNIT="1"
pytest tests/hil -v

# Opt into scratch writes (confined strictly to D9000–D9010 and M900–M910)
export DELTA_PLC_HIL_WRITES="1"
pytest tests/hil -v
```

HIL write tests will **never** touch inputs, outputs (`Y`), or system control registers.

---

## Environment Variables

| Variable | Description | Default |
|---|---|---|
| `DELTA_PLC_HOST` | Target PLC IP address or hostname | *(None, required for network commands)* |
| `DELTA_PLC_PORT` | Modbus TCP port | `502` |
| `DELTA_PLC_UNIT` | Modbus Unit ID / Slave ID | `1` |
| `DELTA_PLC_TIMEOUT` | Network socket timeout in seconds | `2.0` |
| `DELTA_PLC_SERIES` | Target PLC hardware profile name or alias | `auto` |
| `DELTA_PLC_FRAMER` | Modbus framer: `socket` (TCP default), `ascii` (DVPSimulator bench transport; serial default), or `rtu` (serial only) | `socket` (TCP) / `ascii` (serial) |
| `DELTA_PLC_SERIAL_PORT` | Serial COM port (e.g. `COM3`, `/dev/ttyUSB0`); selects serial transport instead of `DELTA_PLC_HOST` | *(Unset)* |
| `DELTA_PLC_BAUDRATE` | Serial baud rate | `9600` |
| `DELTA_PLC_BYTESIZE` | Serial data bits (`7` or `8`) | Framer default (ASCII `7`, RTU `8`) |
| `DELTA_PLC_PARITY` | Serial parity (`N`/`E`/`O`) | Framer default (ASCII `E`, RTU `N`) |
| `DELTA_PLC_STOPBITS` | Serial stop bits (`1` or `2`) | `1` |
| `DELTA_PLC_LOCAL_ECHO` | Discard serial local echo from the dongle (`true`/`1`/flag) | `false` |
| `DELTA_PLC_HIL_HOST` | Host address for HIL test execution | *(Unset: HIL tests skipped)* |
| `DELTA_PLC_HIL_UNIT` | Unit ID for HIL test execution | `1` |
| `DELTA_PLC_HIL_WRITES` | Set to `1` to enable scratch writes in HIL tests | `0` (disabled) |

CLI flags (e.g. `--host`, `--port`, `--series`, `--framer`) always take precedence over environment variables, which take precedence over the config file (`"framer"` key for `DELTA_PLC_FRAMER`).

---

## Troubleshooting

- **`ModelMismatchError: configured series '...' does not match detected hardware '...'`:**
  - Occurs when running in strict mode (`--strict-series` / `strict_series=True`) and the connected hardware returns a different model identifier in `D1001`. Update your series configuration (`deltactl config set-series <detected>`), specify `--series <detected>`, or omit `--strict-series` to allow safe mathematical intersection clamping.
- **`AddressRangeError: D... is outside valid range`:**
  - The requested register does not exist on the active hardware profile (for example, interior gap `D600–D999` or `D1312+` on `ES_EX_SS`, or `D5000+` on `SS2`). Check the target profile's valid ranges or run `deltactl series-detect` to inspect the connected PLC.
- **`Connection refused` / `Cannot connect to host:502`:**
  - Verify physical cabling and link LED.
  - Check whether another client or WPLSoft session has occupied all 2–4 socket slots.
  - Run `deltactl doctor --host <IP>` to check interface, ICMP, and port availability.
  - Run `deltactl doctor --scan <CIDR>` if the PLC IP address may have changed.
- **`Timeout during write` / `Socket closed`:**
  - The driver closes the socket on write timeouts to avoid executing buffered stale writes. Ensure network latency is stable and the PLC cycle time is normal.
- **`ReadOnlyAddressError: X0 is read-only`:**
  - `X` addresses correspond to physical PLC inputs and cannot be written via Modbus. Write to internal relays (`M`) or physical outputs (`Y`) instead.
- **`ReadOnlyAddressError: T0.v / S0 / C0.c is read-only`:**
  - Writes to Timers (`T`), Counters (`C`), and Step relays (`S`) are refused by driver policy (hardware writability per the manual).
- **`DeltaAddressError: D1000 is guarded against writes`:**
  - System registers (`D1000–D1002`, `D1010–D1012`, `D1067`, `M1000–M1003`, `M1067`) are write-protected by driver policy to safeguard PLC operation.
- **Subnet Mismatch / direct PLC cable:**
  - If the PC is on `192.168.0.x` and the PLC is on `192.168.1.5`, run
    `deltactl doctor --host 192.168.1.5` to confirm the physical wired adapter, then
    `deltactl net-setup --host 192.168.1.5 --dry-run` to review the fix and
    `deltactl net-setup --host 192.168.1.5` to apply it.
  - Do not configure the Wi-Fi adapter just because it carries the default route; use the
    wired link shown by `doctor`.
- **PLC Stops Answering Entirely:**
  - Delta DVP Ethernet stacks may crash when subjected to malformed raw packets or socket exhaustion. Power-cycle the PLC unit.
- **Serial/COM port errors (`could not connect to COM3`, timeouts):**
  - Confirm the port exists (`deltactl doctor` enumerates COM ports; `doctor --serial-port COM3` verifies one) and is not held by WPLSoft/ISPSoft or another serial monitor — close them and retry.
  - Match the PLC COM settings: factory default is Modbus ASCII 9600 7E1; RTU setups commonly use 9600 8N1. A framer/settings mismatch times out silently.
  - For RS-485, check TX/RX polarity, common/shield grounding, termination and biasing, and the PLC station/unit ID.
  - If a USB dongle echoes its own transmissions, retry with `handle_local_echo=True` / `--local-echo`.
  - `pyserial is required...`: install with `pip install "pyserial>=3.5"`.

---

## License

MIT License. See `LICENSE` for details.
