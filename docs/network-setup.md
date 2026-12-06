# Direct Ethernet setup for a Delta PLC

`deltactl net-setup` fixes the common bench situation where a PLC is connected directly to a
PC Ethernet port, there is no DHCP server on that cable, and the PC therefore sends PLC traffic
out its Wi-Fi default route instead of the wired link.

The command is link-driven: it chooses a **physical wired adapter with carrier**, never the
default-route/Wi-Fi adapter. Route lookup is only used by `doctor` to explain where packets
currently go.

## Diagnose first

```bash
deltactl doctor
deltactl doctor --host 192.168.1.5
deltactl doctor --host 192.168.1.5 --json
```

Passive `doctor` prints an adapter table (status, media, IPv4, DHCP, default-route flag). Active
`doctor` adds interface/address/ICMP/TCP 502/ARP/Modbus/model checks. It is read-only.

## Plan

```bash
deltactl net-setup --host 192.168.1.5 --dry-run
deltactl net-setup --host 192.168.1.5 --dry-run --json
```

The plan shows the selected adapter, current IPv4/DHCP state, the address that will be assigned
(usually `192.168.1.250/24`), the backend, and any warnings. `--dry-run` never mutates anything.

Useful overrides:

| Option | Meaning |
|---|---|
| `--interface NAME` | Select the physical adapter explicitly (validated against the inventory) |
| `--address IP` | Use a specific host address instead of the computed free address |
| `--prefix N` | Subnet prefix, default `24` |
| `--persist` | Linux/NetworkManager: keep the dedicated profile across reboots |
| `--runtime-only` | Linux: use `ip addr` even when NetworkManager manages the port |

## Apply

```bash
deltactl net-setup --host 192.168.1.5
deltactl net-setup --host 192.168.1.5 --yes
```

The command snapshots the adapter first, then applies:

- **Windows:** `netsh interface ipv4 set address ... source=static ... gateway=none` through UAC.
  This disables DHCP on that adapter.
- **Linux/NetworkManager:** a dedicated `deltactl-plc-<interface>` profile with
  `ipv4.method manual`, `ipv4.never-default yes`, and `ipv6.method ignore`.
- **Linux/iproute2:** `ip addr replace <address>/<prefix> dev <interface>` (runtime only).

No gateway or DNS server is added to the PLC link.

After applying, `net-setup` verifies the address, pings the PLC, connects to TCP 502, and runs the
same read-only Modbus/model diagnostics as `doctor`. It never writes PLC registers or changes the
PLC's IP, station, or model.

If verification fails, the address is kept for debugging and the exact restore command is shown.
Use `--rollback-on-failure` to restore automatically.

## Restore

```bash
deltactl net-setup --restore
deltactl net-setup --restore --dry-run
```

The most recent change is recorded in `config.json` under `network_fixes`:

- Windows: re-enable DHCP and renew, or restore the recorded static addresses/gateway/DNS.
- NetworkManager: delete the dedicated profile and reactivate the previous profile.
- iproute2: delete only the address that was added.

Restore is idempotent: with no recorded change it reports that there is nothing to restore and
exits `0`.

## Safety invariants

- Never change the PLC's IP, station ID, model, or registers.
- Never assign the PLC's own address to the PC.
- Never auto-select wireless, virtual, loopback, disconnected, or default-route adapters.
- Never overwrite existing addresses/gateway/DNS without snapshotting them.
- Never use `shell=True`; interface names are validated against the OS inventory.
- Dry-run is the default review path; applying requires a confirmation or `--yes`.
- If the PLC is already reachable, do nothing and exit `0`.

## Exit codes

| Code | Meaning |
|---:|---|
| `0` | Success, already reachable, or dry-run |
| `1` | Operational failure: no candidate, apply failed, elevation unavailable, verification failed |
| `2` | Usage error or ambiguous adapter selection |
