#!/usr/bin/env bash
# Read-only Fibre Channel HBA, SCSI and Multipath diagnostics for Linux.
# Compatible with Bash 4.0+. The only files written are for the report.
set -u
set -o pipefail
export LC_ALL=C
umask 077
shopt -s nullglob

SYSFS=/sys
MODE=quick
COMMAND_TIMEOUT=10
REPORT_PATH=

usage() {
    cat <<'HELP'
Usage: bash qlogic_fc_diag.sh [--deep] [--timeout SECONDS] [--] [REPORT.txt]

By default, collect FC port and disk path information, multipathd's view
and recent kernel messages. Use --deep for full PCI, FC counters, SCSI,
block-device and multipath -ll output. Timeout is per command (1–300s,
default 10s). Existing reports are never overwritten.
HELP
}

die() {
    printf 'Error: %s\n' "$*" >&2
    exit 1
}

while (( $# )); do
    case $1 in
        --help|-h) usage; exit 0 ;;
        --deep) MODE=deep ;;
        --timeout)
            [[ ${2-} =~ ^[1-9][0-9]{0,2}$ ]] && (( $2 <= 300 )) ||
                die '--timeout requires an integer from 1 to 300'
            COMMAND_TIMEOUT=$2
            shift
            ;;
        --)
            shift
            break
            ;;
        -*) die "unknown option: $1" ;;
        *)
            [[ -z $REPORT_PATH && -n $1 ]] || die 'expected one report path'
            REPORT_PATH=$1
            ;;
    esac
    shift
done
if (( $# )); then
    [[ $# -eq 1 && -z $REPORT_PATH && -n $1 ]] || die 'expected one report path'
    REPORT_PATH=$1
fi

have() { command -v "$1" >/dev/null 2>&1; }
section() { printf '\n===== %s =====\n' "$1"; }
# Older coreutils (including 8.4) supports -s but lacks --kill-after.
bounded() { timeout -s KILL "$COMMAND_TIMEOUT" "$@"; }

command_status() {
    case $1 in
        124|137) printf '[Timed out or killed, exit %s]\n' "$1" ;;
        *) printf '[Command failed, exit %s]\n' "$1" ;;
    esac
}

run() {
    local status=0
    printf '\n$'
    printf ' %q' "$@"
    printf '\n'
    bounded "$@" || status=$?
    if (( status )); then command_status "$status"; fi
    return "$status"
}

run_optional() {
    if have "$1"; then
        run "$@" || :
    else
        printf '[Skipped: %s unavailable]\n' "$1"
    fi
}

# Single-line sysfs attributes. VALUE is shared by the immediate callers.
read_attr() {
    VALUE=
    [[ -r $1 ]] || return 1
    { IFS= read -r VALUE < "$1" || [[ -n $VALUE ]]; } 2>/dev/null
}

show_attr() {
    if read_attr "$1"; then printf '%s: %s\n' "${1##*/}" "$VALUE"; fi
}

collect_pci() {
    local inventory status=0
    section 'Fibre Channel PCI controllers'
    if ! have lspci; then
        printf '[Skipped: lspci unavailable]\n'
        return
    fi

    inventory=$(bounded lspci -nnk 2>&1) || status=$?
    if (( status )); then
        printf '%s\n' "$inventory"
        command_status "$status"
    elif [[ $MODE == deep ]]; then
        printf '%s\n' "$inventory"
    else
        awk '
            /^[^[:space:]]/ {
                fc = (tolower($0) ~ /fibre channel/ || $0 ~ /\[0c04\]/)
                if (fc) found = 1
            }
            fc { print }
            END { if (!found) print "No Fibre Channel PCI controllers listed." }
        ' <<< "$inventory"
    fi
}

collect_fc_hosts() {
    local host host_name attr
    section 'FC host adapters'
    if [[ -z ${FC_HOSTS[0]-} ]]; then
        printf 'No FC hosts were visible in sysfs.\n'
        return
    fi
    for host in "${FC_HOSTS[@]}"; do
        [[ -d $host ]] || continue
        host_name=${host##*/}
        printf '\n--- %s ---\n' "$host_name"
        for attr in port_name node_name port_id port_type port_state speed supported_speeds symbolic_name fabric_name; do
            show_attr "$host/$attr"
        done
        show_attr "$SYSFS/class/scsi_host/$host_name/proc_name"
        show_attr "$SYSFS/class/scsi_host/$host_name/fw_version"
    done
}

# Use an existing DM map when available. Convert standard SCSI designators
# to their scsi_id form so matching sysfs and DM identifiers deduplicate.
read_wwid() {
    local device=$1 block=$2 holder
    WWID=
    for holder in "$SYSFS/class/block/$block"/holders/dm-*/dm/uuid; do
        if read_attr "$holder" && [[ $VALUE == mpath-?* ]]; then
            WWID=${VALUE#mpath-}
            return
        fi
    done
    if read_attr "$device/wwid"; then
        case $VALUE in
            naa.?*) WWID=3${VALUE#naa.} ;;
            eui.?*) WWID=2${VALUE#eui.} ;;
            *) WWID=$VALUE ;;
        esac
    fi
}

collect_fc_paths() {
    local scsi hctl host_name device block block_name target_wwpn key host
    local -A host_wwpn=() paths=() identified=() unidentified=() seen=()

    section 'FC disk paths by initiator and target'
    if [[ -z ${FC_HOSTS[0]-} ]]; then
        printf 'No FC hosts to map.\n'
        return
    fi
    for host in "${FC_HOSTS[@]}"; do
        host_name=${host##*/}
        read_attr "$host/port_name" || VALUE=unknown
        host_wwpn[$host_name]=$VALUE
    done

    printf '%-8s %-19s %-19s %-16s %-14s %s\n' \
        HOST INITIATOR_WWPN TARGET_WWPN H:C:T:L BLOCK WWID
    for scsi in "$SYSFS/class/scsi_device/"*; do
        hctl=${scsi##*/}
        [[ $hctl =~ ^[0-9]+:[0-9]+:[0-9]+:[0-9]+$ ]] || continue
        host_name=host${hctl%%:*}
        [[ -n ${host_wwpn[$host_name]-} ]] || continue
        device=$scsi/device
        read_attr "$device/type" && [[ $VALUE == 0 ]] || continue
        # Older kernels may expose block:sdX links instead of block/sdX.
        block_name=
        for block in "$device"/block/* "$device"/block:*; do
            [[ -e $block ]] || continue
            block_name=${block##*/}
            block_name=${block_name#block:}
            break
        done
        [[ -n $block_name ]] || continue
        read_attr "$SYSFS/class/fc_transport/target${hctl%:*}/port_name" || VALUE=unknown
        target_wwpn=$VALUE
        read_wwid "$device" "$block_name"
        printf '%-8s %-19s %-19s %-16s %-14s %s\n' \
            "$host_name" "${host_wwpn[$host_name]}" "$target_wwpn" "$hctl" "$block_name" "${WWID:-unknown}"

        paths[$host_name]=$(( ${paths[$host_name]:-0} + 1 ))
        if [[ -z $WWID ]]; then
            unidentified[$host_name]=$(( ${unidentified[$host_name]:-0} + 1 ))
            continue
        fi
        key=$host_name/$WWID
        if [[ ! ${seen[$key]-} ]]; then
            seen[$key]=1
            identified[$host_name]=$(( ${identified[$host_name]:-0} + 1 ))
        fi
    done

    printf '\nCounts include visible SCSI disks. Unique LUNs are counted by reported WWID per host.\n'
    printf '%-8s %10s %13s %16s\n' HOST DISK_PATHS UNIQUE_LUNS NO_WWID_PATHS
    for host in "${FC_HOSTS[@]}"; do
        host_name=${host##*/}
        printf '%-8s %10d %13d %16d\n' "$host_name" "${paths[$host_name]:-0}" \
            "${identified[$host_name]:-0}" "${unidentified[$host_name]:-0}"
    done
}

collect_multipath() {
    section 'Device Mapper Multipath'
    run_optional multipathd '-kshow maps'
    run_optional multipathd '-kshow paths'
    if [[ $MODE == deep ]]; then run_optional multipath -ll; fi
}

collect_kernel_log() {
    local -a status
    local pattern='qla2xxx|scsi|fibre|fc |rport|abort|timeout|reset|link down|link up|I/O error|offline|FPIN|DID_'
    section 'Recent kernel messages related to FC / QLogic / SCSI'
    if have journalctl; then
        printf 'Source: kernel journal, current boot, last 2 hours\n'
        bounded journalctl -k -b -q --no-pager --since '2 hours ago' |
            grep -iE "$pattern" | tail -n 250
        status=( "${PIPESTATUS[@]}" )
        if (( status[0] == 0 )); then
            if (( status[1] == 1 )); then printf 'No matching kernel messages.\n'; fi
            return
        fi
        command_status "${status[0]}"
    fi
    if have dmesg; then
        printf 'Source: kernel ring buffer\n'
        bounded dmesg | grep -iE "$pattern" | tail -n 250
        status=( "${PIPESTATUS[@]}" )
        if (( status[0] )); then
            command_status "${status[0]}"
        elif (( status[1] == 1 )); then
            printf 'No matching kernel messages.\n'
        fi
    else
        printf '[Skipped: dmesg unavailable]\n'
    fi
}

collect_deep() {
    local host
    section 'FC and SCSI host statistics'
    for host in "$SYSFS"/class/fc_host/host* "$SYSFS"/class/scsi_host/host*; do
        [[ -d $host/statistics ]] || continue
        printf '\n--- %s ---\n' "$host/statistics"
        # One timeout per host protects the group of driver-backed reads.
        bounded bash -c '
            for counter do
                [[ ${counter##*/} != reset_statistics && -r $counter ]] || continue
                value=
                if { IFS= read -r value < "$counter" || [[ -n $value ]]; } 2>/dev/null; then
                    printf "%-34s %s\n" "${counter##*/}" "$value"
                else
                    printf "%-34s [Unavailable]\n" "${counter##*/}"
                fi
            done
        ' fc-statistics "$host"/statistics/* || command_status "$?"
    done
    section 'Loaded modules and full FC host attributes'
    run_optional lsmod
    run_optional systool -c fc_host -v
    section 'SCSI devices and block inventory'
    run_optional lsscsi -t -g
    if have lsblk; then
        run lsblk -o NAME,KNAME,TYPE,SIZE,FSTYPE,MOUNTPOINT,MODEL,SERIAL ||
            run_optional lsblk -o NAME,TYPE,SIZE
    else
        printf '[Skipped: lsblk unavailable]\n'
    fi
}

collect() {
    local release_file attr
    local -a FC_HOSTS=( "$SYSFS"/class/fc_host/host* )

    section 'Collection metadata'
    printf 'Host: %s\nDate: %s\nMode: %s\nCommand timeout: %ss\n' \
        "$HOST_NAME" "$(date '+%Y-%m-%d %H:%M:%S %z')" "$MODE" "$COMMAND_TIMEOUT"
    run_optional uname -a
    run_optional id

    section 'Operating system'
    for release_file in /etc/os-release /etc/oracle-release /etc/redhat-release; do
        if [[ -r $release_file ]]; then
            cat -- "$release_file"
            break
        fi
    done

    collect_pci
    collect_fc_hosts
    collect_fc_paths
    collect_multipath
    collect_kernel_log

    section 'QLogic driver metadata and module parameters'
    run_optional modinfo qla2xxx
    if [[ $MODE == deep ]]; then
        run_optional rpm -q kernel kernel-uek
        for attr in "$SYSFS"/module/qla2xxx/parameters/*; do show_attr "$attr"; done
        collect_deep
    fi

    section 'Collection completed'
    printf 'Output file: %s\n' "$REPORT_PATH"
}

have timeout || die 'coreutils timeout is required'
HOST_NAME=$(uname -n 2>/dev/null) || HOST_NAME=unknown
if [[ -z $REPORT_PATH ]]; then
    safe_host=${HOST_NAME//[^a-zA-Z0-9._-]/_}
    REPORT_PATH="qlogic_fc_diag_${safe_host}_$(date '+%Y%m%d_%H%M%S')_$$.txt"
fi
[[ ! -e $REPORT_PATH && ! -L $REPORT_PATH ]] || die "report already exists: $REPORT_PATH"

report_dir=.
if [[ $REPORT_PATH == */* ]]; then report_dir=${REPORT_PATH%/*}; fi
TEMP_REPORT=$(mktemp -- "${report_dir:-/}/.qlogic_fc_diag.XXXXXXXX") ||
    die "could not open a report in ${report_dir:-/}"
trap 'rm -f -- "$TEMP_REPORT"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

if ! collect 2>&1 | cat > "$TEMP_REPORT"; then
    die "could not write report: $REPORT_PATH"
fi
# Publish the private report atomically. A concurrent report or symlink wins
# the name collision and is left in place.
ln -T -- "$TEMP_REPORT" "$REPORT_PATH" || die "could not publish report: $REPORT_PATH"
printf 'Diagnostic report written to: %s\n' "$REPORT_PATH"
