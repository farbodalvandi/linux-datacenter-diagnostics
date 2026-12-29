# Linux Datacenter Diagnostics

Read-only diagnostic utilities for Linux systems in enterprise datacenter environments.

## Tools

### 1. QLogic Fibre Channel HBA diagnostics

`scripts/qlogic_fc_diag.sh` collects general QLogic Fibre Channel adapter and Linux storage-path information, including:

- OS, kernel, PCI and HBA details
- FC host WWPN/WWNN, link state and speed
- FC/SCSI sysfs statistics
- QLogic `qla2xxx` driver metadata and parameters
- SCSI devices, multipath views and relevant kernel messages

Run:

```bash
chmod 750 scripts/qlogic_fc_diag.sh
sudo ./scripts/qlogic_fc_diag.sh
```

Optionally specify an output file:

```bash
sudo ./scripts/qlogic_fc_diag.sh /var/tmp/fc-diagnostics.txt
```

### 2. QLogic SCSI Abort / Root Cause Analysis

`scripts/qlogic_abort_rca.sh` is a more focused collector for investigating QLogic `qla2xxx` SCSI command aborts, abort failures, command timeouts, adapter resets and related Fibre Channel or PCIe events.

It gathers and correlates evidence from:

- OS, kernel, boot and QLogic driver/firmware metadata
- PCI device details and driver binding
- FC host identity, link state, speed and HBA attributes
- FC remote-port (target) state and timeout attributes
- SCSI device state, command timeout and queue depth
- FC/SCSI host statistics (current cumulative counters)
- SCSI inventory and multipath maps/paths
- Kernel journal messages for abort, timeout, link, remote-port, FPIN/RSCN, adapter and PCIe/AER events
- QLogic `qla2xxx` module parameters and available crash/pstore context

The report includes event counts and initial investigation guidance. Treat these as correlation hints, not an automatic definitive root-cause determination. An abort may be a SCSI error-recovery action triggered by an earlier I/O stall; the abort message itself is not necessarily the initiating fault.

Run with the default 24-hour kernel-log lookback:

```bash
chmod 750 scripts/qlogic_abort_rca.sh
sudo ./scripts/qlogic_abort_rca.sh
```

Specify an output filename and a different journal lookback window (hours):

```bash
sudo ./scripts/qlogic_abort_rca.sh /var/tmp/qlogic-abort-rca.txt 72
```

Arguments:

| Argument | Required | Default | Description |
|---|---:|---|---|
| `output-file` | No | Host- and timestamp-based filename in the current directory | Diagnostic report path |
| `journal-hours` | No | `24` | Number of hours of kernel journal messages to inspect; must be a positive integer |

If `journalctl` is unavailable, the script falls back to `dmesg`. The dmesg ring buffer may not cover the requested time window.

### 3. HPE iLO diagnostics

[`scripts/hpe_ilo_diag.py`](scripts/hpe_ilo_diag.py) uses Redfish to report server and chassis health, fans, temperatures, power supplies, firmware inventory and recent Integrated Management Log (IML) events.

```bash
python3 scripts/hpe_ilo_diag.py ilo.example.com -u monitor -o ilo-report.json
```

Use `--log-limit 25` to keep the 25 most recent IML entries, or `--log-limit 0` to skip IML.

### 4. Dell PowerStore diagnostics

[`scripts/dell_powerstore_diag.py`](scripts/dell_powerstore_diag.py) reports appliances, hardware components and active alerts. It also lists volumes and their mappings to hosts or host groups, including volume WWNs and LUN IDs.

```bash
python3 scripts/dell_powerstore_diag.py powerstore.example.com -u monitor -o powerstore-report.json
```

Use `--health-only` for hardware and alerts. Both Python tools use the standard library, prompt for the device password, verify HTTPS certificates, and accept `--ca-file` for an internal CA. Use `--help` for automation and output options. Both have been tested against simulated HTTPS APIs. Live equipment validation is pending.

## Optional tools

Depending on the script and the sections required:

- `lspci` (`pciutils`)
- `modinfo` and `lsmod` (`kmod`)
- `lsscsi`
- `multipath` / `multipathd` (`device-mapper-multipath`)
- `journalctl` (systemd)
- `systool` (`sysfsutils`, where used)

Missing optional tools or unavailable sysfs attributes may cause individual sections to be skipped or reported as unavailable.

## Investigation notes

For SCSI abort incidents, correlate timestamps across the full I/O path:

1. Linux application and filesystem symptoms
2. SCSI command timeout and device state
3. Multipath path state and path-group transitions
4. HBA/driver messages and FC host statistics
5. FC remote-port and fabric link events
6. Switch port, zoning and fabric telemetry
7. Storage-array front-end port, target and LUN events

Useful patterns to distinguish include:

- **One target/LUN affected:** investigate the target port, LUN, array workload and path-specific fabric.
- **Multiple targets on one HBA affected:** investigate the HBA, PCIe slot, driver/firmware and shared fabric path.
- **SCSI timeout followed by abort:** investigate the original I/O stall; the abort may be recovery rather than the root cause.
- **Abort failure, ISP abort or PCI-register disconnect:** correlate with adapter/firmware messages, PCIe/AER events and vendor diagnostics.

The scripts cannot see all switch- or array-side conditions. Match host timestamps with Brocade/Cisco fabric and storage-array logs before concluding root cause.

## Safety

Both scripts are intended for diagnostic collection. They do **not** reset HBA/FC statistics, reset links or adapters, rescan SCSI hosts or LUNs, change multipath configuration, or modify driver parameters or system configuration.

Run with `sudo`/root for the broadest read access. Review reports before sharing them externally: they may contain hostnames, WWPNs, WWNNs, serial numbers, device identifiers, LUN information and storage topology.

## Compatibility

Intended for common Oracle Linux and RHEL-family systems using the Linux `qla2xxx` driver. Available sysfs attributes, journal fields and command output vary by distribution, kernel, driver, HBA generation and firmware. Missing counters or attributes do not, by themselves, indicate a fault.
