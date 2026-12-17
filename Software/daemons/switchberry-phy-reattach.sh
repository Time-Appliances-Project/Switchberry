#!/usr/bin/env bash
set -euo pipefail

device=fd580000.ethernet
driver=/sys/bus/platform/drivers/bcmgenet
phy=/sys/class/net/eth0/phydev
overlay=switchberry-cm4-phy-alt
overlay_source=/usr/local/lib/switchberry/$overlay.dts

prefer_ptp0=no
if [[ ${1:-} == --prefer-ptp0 ]]; then
    [[ -e $phy && ! -e /sys/class/ptp/ptp0 ]] || exit 0
    caps=$(ethtool -T eth0)
    grep -Eq '^PTP Hardware Clock: [1-9][0-9]*$' <<< "$caps" || exit 0
    prefer_ptp0=yes
else
    # Leave an existing attachment alone during failed-probe recovery.
    [[ ! -e $phy ]] || exit 0
fi
[[ -L $driver/$device ]] || exit 1

bus=
for candidate in /sys/class/mdio_bus/unimac-mdio-*; do
    [[ -e $candidate ]] || continue
    case $(realpath -- "$candidate") in
        */"$device"/*) bus=${candidate##*/}; break ;;
    esac
done
[[ -n $bus ]] || exit 1

is_cm4_phy() {
    local id_high id_low
    id_high=$(timeout 2 mdio "$bus" phy "$1" raw 2 2>/dev/null) || return 1
    [[ "$id_high" == 0x600d ]] || return 1
    id_low=$(timeout 2 mdio "$bus" phy "$1" raw 3 2>/dev/null) || return 1
    [[ "$id_low" == 0x84a2 ]]
}

apply_overlay=no
if [[ $prefer_ptp0 == yes ]]; then
    # Keep the working PHY address and any overlay already in effect.
    [[ $(<"$phy/phy_id") == 0x600d84a2 ]] || exit 1
    attached=$(basename -- "$(readlink -f -- "$phy")")
    case "$attached" in
        "$bus:00") address=0 ;;
        "$bus:02") address=2 ;;
        *) exit 1 ;;
    esac
elif is_cm4_phy 0; then
    address=0
elif is_cm4_phy 2; then
    address=2
    apply_overlay=yes
    workdir=${RUNTIME_DIRECTORY:?Run this script from switchberry-phy-recovery.service}
    dtc -@ -I dts -O dtb -o "$workdir/$overlay.dtbo" "$overlay_source"
else
    echo "No matching Broadcom PHY answered on the native bus at address 0 or 2."
    exit 1
fi

timing_units=(
    switchberry-cm4-pps-monitor.service
    switchberry-chrony.service
    switchberry-phc2sys.service
    ptp4l-switchberry-client.service
    ptp4l-switchberry-gm.service
    ts2phc-switchberry.service
)
active_units=()
for unit in "${timing_units[@]}"; do
    if systemctl is-active --quiet "$unit"; then
        active_units+=("$unit")
    fi
done

overlay_applied=no
rebind_started=no
recovered=no
finish_rebind() {
    local rc=$?
    trap - EXIT
    if [[ $rebind_started == yes && $recovered == no ]]; then
        if [[ $overlay_applied == yes ]]; then
            if [[ -L $driver/$device ]]; then
                printf '%s\n' "$device" > "$driver/unbind" || rc=1
            fi
            dtoverlay -r "$overlay" || rc=1
        fi
        if [[ ! -L $driver/$device ]]; then
            printf '%s\n' "$device" > "$driver/bind" || rc=1
        fi
        if [[ $prefer_ptp0 == yes ]]; then
            ip link set dev eth0 up || rc=1
        fi
    fi
    if (( ${#active_units[@]} )); then
        # The recovery unit orders these services after itself at boot.
        systemctl --no-block start "${active_units[@]}" || rc=1
    fi
    exit "$rc"
}

if [[ $prefer_ptp0 == yes ]]; then
    echo "Re-registering the eth0 hardware clock once to try for /dev/ptp0."
else
    [[ ! -e $phy ]] || exit 0
    echo "Found the native Broadcom PHY at MDIO address $address. Reattaching eth0."
fi
trap finish_rebind EXIT
trap 'exit 1' INT TERM
if (( ${#active_units[@]} )); then
    # A process can retain its old PHC descriptor even when eth0 is gone.
    systemctl stop "${active_units[@]}"
fi
if [[ $prefer_ptp0 == no && -e $phy ]]; then exit 0; fi
if [[ $prefer_ptp0 == yes && -e /sys/class/ptp/ptp0 ]]; then exit 0; fi
rebind_started=yes
printf '%s\n' "$device" > "$driver/unbind"
if [[ $apply_overlay == yes ]]; then
    dtoverlay -d "$workdir" "$overlay"
    overlay_applied=yes
fi
printf '%s\n' "$device" > "$driver/bind"
ip link set dev eth0 up

expected=$(printf '%s:%02x' "$bus" "$address")
[[ $(basename -- "$(readlink -f -- "$phy")") == "$expected" ]]
[[ $(<"$phy/phy_id") == 0x600d84a2 ]]
caps=$(ethtool -T eth0)
clock=$(sed -nE 's/^PTP Hardware Clock: ([0-9]+)$/\1/p' <<< "$caps")
[[ -n $clock ]]

recovered=yes
echo "eth0 attached to $expected with hardware timestamping on /dev/ptp$clock."
