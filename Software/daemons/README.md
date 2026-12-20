# Switchberry Daemons & Makefile Control

This directory contains the **systemd services** that bring up Switchberry’s timing + switch + PTP stack, plus a **Makefile** that installs and controls the whole set.

---

## Boot / runtime service chain

`switchberry-phy-recovery.service` checks the native CM4 Ethernet PHY after the
hardware sanity check and before NetworkManager or timing setup. If PHY attach
fails, it tries a live reattach first. Before networking starts, it also tries
one rebind if `eth0` has a higher clock number and index 0 is free. PTP daemons
open the clock for `eth0` after recovery, even if its number is still higher.

```mermaid
sequenceDiagram
    participant Sanity as Hardware sanity check
    participant Recovery as CM4 PHY recovery
    participant Network as NetworkManager
    participant Apply as apply-timing.service
    participant Init as full-init.service
    participant Monitor as dpll-monitor.service
    participant Role as ptp-role.service
    participant PTP as PTP Daemons

    Sanity->>Recovery: Check or reattach the CM4 PHY
    Recovery->>Network: Start networking
    Network->>Apply: Program 8A34004 (DPLL)
    Apply->>Init: Initialize Switch (KSZ9567)
    Init->>Monitor: Start DPLL Monitor
    Init->>Role: Determine PTP Role
    Role->>PTP: Launch ptp4l / ts2phc
```

1. **Init DPLL + board multiplexers**
   - **Service:** `switchberry-apply-timing.service`
   - **Runs:** `/usr/local/sbin/apply_timing.py -c /etc/startup-dpll.json`
   - **What it does:** Programs the 8A34004 ClockMatrix runtime config and configures board muxes so PPS/clock signals are routed as intended.

2. **Init switch defaults (Transparent Clock enabled, SyncE output disabled by default)**
   - **Service:** `switchberry-full-init.service`
   - **Runs:** `/usr/local/sbin/full_init.sh`
   - **What it does:** Initializes the KSZ9567 into a known-good default state (typically TC mode with hardware forwarding). SyncE output is not enabled here by default.

3. **DPLL monitor / relock workaround**
   - **Service:** `switchberry-dpll-monitor.service`
   - **Runs:** `/usr/local/sbin/fastlock_1pps_fix.sh`
   - **What it does:** Monitors DPLL lock state and intervenes to force relock in edge cases (e.g. channels unlocking). This may coincide with brief relocks/phase jumps on PPS outputs.

4. **GNSS access plumbing (optional / image-dependent; “needs to be done” on some images)**
   - **Services:** `gpsd.service`, `gpspipe-socat.service`
   - **What it does:** Exposes GNSS/NMEA to other programs via gpsd and a simple relay.
   - **Note:** `gpsd.service` is often OS-provided and may not exist on every image.

5. **PTP role orchestration**
   - **Service:** `switchberry-ptp-role.service`
   - **Runs:** `/usr/local/sbin/switchberry-ptp-role.sh`
   - **What it does:** Starts the correct PTP daemons based on your configured role.

6. **Role-specific services started by `switchberry-ptp-role.sh`**
   - **Grandmaster (GM):**
     - `ts2phc-switchberry.service` — disciplines the CM4 Ethernet PHC from the timing chain
     - `ptp4l-switchberry-gm.service` — runs ptp4l as a GM
     - `switchberry-phc2sys.service` — syncs system clock from PHC (gated on ts2phc convergence)
     - `switchberry-chrony.service` — serves NTP from the CM4 system clock (gated on ts2phc convergence, GM+GPS only)
   - **Client:**
     - `ptp4l-switchberry-client.service` — runs ptp4l as a client (often unicast; user supplies GM IP in config)
	 - `switchberry-cm4-pps-monitor.service` — ensures PPS output from CM4 only when ptp4l is running and locked
     - `switchberry-phc2sys.service` — syncs system clock from PHC (gated on ptp4l lock quality)

7. **System clock and NTP features**
    - **phc2sys guard** (`switchberry_phc2sys_guard.sh`): Supervises `phc2sys` to copy PHC → `CLOCK_REALTIME`.
      In GM mode, gates on ts2phc status. In CLIENT mode, gates on ptp4l being locked (s2 + tight offsets).
      Stops phc2sys when upstream is lost, restarts when recovered.
    - **chrony guard** (`switchberry_chrony_guard.sh`) supervises `chronyd` for serving the CM4 system clock over NTP.
      Only runs in GM+GPS mode. Gates on ts2phc convergence (PHC has GPS-accurate time).
      Stops chrony when GPS/DPLL is lost so stale time is never served.

---

## Key config

For a direct CM4 PHY PPS measurement on V6, select the **CM4_PPS debug
output** for User SMA3 in the configuration wizard. In the JSON it is the
`SMA2` entry with `"direction": "CM4_PPS"`. Use PTP `CLIENT` mode and
set `cm4.used_as_source` to `false`, since User SMA3 and the DPLL share
the CM4 PPS mux. The normal CM4 PPS monitor enables the output after PTP
locks. For a direct Ethernet bench link, select `L2` PTP transport.

- **Timing config (used at boot):** `/etc/startup-dpll.json`  
  Consumed by `switchberry-apply-timing.service` via `apply_timing.py`.

---

## Makefile usage

This repo ships a `Makefile` that installs systemd units + helper scripts + config files, and provides convenient `systemctl`/`journalctl` wrappers to start/stop/check the Switchberry stack.

### Quick commands

```bash
# Show available targets
make

# Install everything, reload systemd, and enable default boot services
sudo make install

# Start/stop the full stack (in dependency-aware order)
make start
make stop

# Restart the full stack 
make restart

# Status + logs
make status
make logs S=switchberry-ptp-role.service

# Uninstall everything
sudo make uninstall 

```

---

## Web configuration and applying changes

The web dashboard's **Configuration** tab edits GPS, PTP, CM4, SyncE, Ethernet,
and User SMA settings using the same validation as `sb-config.sh`. **Save
settings** writes `/etc/startup-dpll.json` for the next boot. To apply the saved
settings immediately, confirm the interruption and select **Restart Switchberry**.
This reboots the appliance and runs the normal systemd startup sequence. PPS,
PTP, SSH and the dashboard will be interrupted. If the Ethernet address changes,
reconnect at the new address after boot. Dashboard users can save and restart
without signing in.

PTP changes saved through the web editor mark the generated PTP configuration
for updating at startup. Saves that leave the PTP settings alone do not change
how existing ptp4l files are managed. On a web-managed profile, startup leaves
the generated file alone until its saved PTP settings change.

## GPS antenna cable delay

The Configuration tab shows the saved antenna delay and the receiver readback
verified by timing startup, when available. Enter a measured delay in
nanoseconds and choose **Save settings**.

You can also use `sb-config.sh` or set `gps.cable_delay_ns` in
`/etc/startup-dpll.json`. For a measured 197 ns delay, set `"cable_delay_ns": 197`
inside the `gps` object. Leave the form field blank, omit the JSON field, or use
`null` to leave the receiver's setting as configured.

On u-blox receivers with the Gen 9 configuration interface (such as the
NEO-M9N and ZED-F9T), timing startup uses `ubxtool` from `gpsd-clients` to set
`CFG-TP-ANT_CABLEDELAY` through gpsd. It writes the RAM layer and reads the
value back before the timing services start. Look for the readback or a
warning in `journalctl -b -u switchberry-apply-timing`.

## External PPS at startup

When the timing configuration includes a channel 6 reference, external 1 PPS
on User SMA3 or User SMA4 stays disconnected at the SMA multiplexer and muted
at the ClockMatrix until ten consecutive samples show channel 6 locked with
phase error within 100 ns. Once the output starts, it continues through
holdover. The grandmaster's internal Q11 feed to the CM4 stays available for
time-of-day synchronization.

## GPS grandmaster leap-second data

`ts2phc` uses `/usr/share/zoneinfo/leap-seconds.list` from Debian's `tzdata`
package to convert GPS-provided UTC to TAI. An expired list prevents the GPS
grandmaster from synchronizing. Before cloning an image, update the package and
check the expiry date:

```bash
sudo apt update
sudo apt install --only-upgrade tzdata
expiry=$(awk '$1 == "#@" {print $2}' /usr/share/zoneinfo/leap-seconds.list)
date -u -d "@$((expiry - 2208988800))"
```

If APT reports that repository signatures are not yet valid, check the system
clock against a valid GPS fix before retrying. After reboot, check that
`ts2phc-switchberry.service` converges in NMEA mode.

## Testing NTP

When Switchberry is running as a **GM with GPS**, it serves NTP on the standard port (UDP 123).
To verify from another device on the same network:

### Linux
```bash
# One-shot query (shows offset, delay, stratum)
ntpdate -q <switchberry-ip>

# If ntpdate is not installed:
sudo apt install ntpdate
```

### macOS
```bash
# Built-in sntp utility
sntp <switchberry-ip>
```

### Windows (PowerShell)
```powershell
# Built-in w32tm utility
w32tm /stripchart /computer:<switchberry-ip> /samples:3
```

### Expected output
- **Stratum 1** — the CM4 system clock is synchronized through the GPS-disciplined hardware clock
- **Offset** near zero (a few milliseconds is normal over Ethernet)

> **Note:** `chrony` must be installed on the Switchberry image (`sudo apt install chrony`).
> The stock `chronyd.service` is automatically disabled by `sb-reinstall.sh` to avoid port conflicts.

### GPS loss and recovery

In GPS grandmaster mode, `ts2phc` uses the GPS timing reference to discipline the
Ethernet hardware clock. `phc2sys` uses that clock to sync the CM4 system clock.
Switchberry's Chrony service serves NTP from the CM4 system clock. In the
default configuration, PTP and NTP stop serving when `ts2phc` loses sync and
resume when it recovers. The SMA PPS output can continue on the oscillator
and drift during that interval.

A ZED-F9T can regain a 3D position fix before its timing output returns. In a
Switchberry V6 bench test, the ClockMatrix reported loss of signal on the
receiver PPS input after the fix returned with the Galileo time grid selected.
With the GPS time grid selected before a 68-second controlled receiver pause,
the receiver PPS returned automatically after about 21 seconds. TimeHAT regained
stable stratum-1 NTP after about 72 seconds and PTP lock after about 87 seconds.
These times are measured from receiver resume. The time grid selects the timescale
for the receiver's pulse. Constellation selection is configured separately.

If NTP does not return after a receiver outage, use the timing guards' journal
to check whether the ClockMatrix and hardware clock have regained sync:

```bash
sudo journalctl -b -u switchberry-dpll-monitor -u ts2phc-switchberry \
  -u switchberry-phc2sys -u switchberry-chrony
```
