# Fleet Monitor

Live, read-only monitoring of Linux and macOS machines over existing SSH connections.

## Quick start

Requires Python 3.8+ and Bash on the dashboard host. Remote hosts need existing, non-interactive SSH
access. Python 3.8+ on each monitored host enables extended telemetry.

```sh
git clone https://github.com/debasishsahu4u/fleet_monitor.git
cd fleet_monitor
cp hosts.example.json hosts.json
python3 server.py
```

Open [http://127.0.0.1:8765/](http://127.0.0.1:8765/). The example monitors the local machine;
use **Settings** to add remote machines when ready.

The default listener is local to the dashboard host. Nothing is installed on remote machines. No sudo is used.
Python's standard library is the only server dependency; Python 3 on each host enables the extended
collector. Basic CPU/GPU/RAM metrics still work if remote Python is unavailable.

## Using the dashboard

- **Needs attention** groups failed/stale collections, temperatures, actual memory pressure,
  active swapping, high memory/VRAM usage, full writable disks, thermal limits, and pending reboots.
  GPU utilization alone is informational. Alert durations mean time continuously observed,
  not time since the underlying condition actually started.
- **Cards / Table** support search, status filters and sorting. Table headings toggle sort direction;
  the machine column stays pinned while scrolling. Both views preserve NPU power and maintenance info.
- **Inspect a machine** for available memory and its definition, cache, swap rates, per-volume free
  capacity, growth estimates, clocks, per-core load, I/O wait, disk throughput, process names/PIDs,
  resident memory and process runtime, connection timing, missed intervals and recent events.
- **History** offers 1h / 24h / 7d ranges. SQLite retains eight days of minute means and peaks,
  including CPU/GPU/RAM, temperatures, swap activity and disk throughput. Long views aggregate points;
  gaps are not filled. History begins at installation and survives server restarts.
- **Placement** compares headroom, accelerator hardware/interfaces, roles, and running process counts.
  It is an aid to choosing a host, not a scheduler or resource reservation.

## Managing computers in Settings

Open **Settings** in the dashboard header, enter a unique computer name, choose a connection type,
and fill in the SSH destination for a remote computer. Display label, role, and IP address are optional.
Select **Add computer** to save it and start polling immediately; a server restart is not required.
The configured-computers list shows the connection state and collection errors.

- **Edit** opens a computer's current name, SSH destination, connection type, label, role, and IP.
  Select **Save changes** to apply edits immediately. Renaming and metadata edits preserve history;
  changing the SSH destination or switching local/remote collection resets live readings until a
  new collection completes. **Cancel editing** discards the form changes.
- **Remove** asks for confirmation before removing a computer from the active fleet and stopping
  further polling. An in-flight reading is discarded. Saved history stays in the SQLite database;
  adding a computer again creates a fresh monitor so its data is not mixed with a previous device.
- **Refresh computers** reloads the settings list. Conflicting edits from another tab are rejected
  instead of overwriting newer settings. Cancel and reopen an edit after a conflict.

Computers saved through Settings receive an internal `monitor_id` in the local configuration.
It keeps history attached to the same monitor across renames; leave this value unchanged.

The local computer can be added once. Remote hosts need working SSH authentication from the dashboard
machine before they can report metrics. Passwords and private keys are never entered into or stored
by this UI. Settings are restricted to the same localhost dashboard by default. Direct Tailscale
settings access is opt-in as described below.

## Configuration

`hosts.json` contains SSH aliases, fallback Tailscale IPs, labels, and optional roles:

```json
{
  "interval": 10,
  "hosts": [
    {"name": "local", "local": true, "label": "This machine", "role": "Development"},
    {"name": "compute", "ssh": "compute", "label": "Remote compute host", "role": "Inference"}
  ]
}
```

`ssh` can be a hostname or an alias in your existing SSH configuration. The optional `ip` is a fallback
Tailscale address and enables TCP connection timing to port 22. Check access with `ssh -o BatchMode=yes compute true`.
Authentication stays in your existing SSH setup: do not copy private keys into this project.
`hosts.json`, SSH key files, and collected telemetry are excluded from Git.

Existing hosts default to `Unassigned`; roles are deliberately not inferred from private workloads.
Optional top-level `thresholds` overrides the defaults:

```json
"thresholds": {
  "temperature_warn_c": 80,
  "temperature_critical_c": 90,
  "memory_warn_pct": 85,
  "memory_critical_pct": 95,
  "disk_warn_pct": 85,
  "disk_critical_pct": 95,
  "swap_rate_warn_mb_s": 1,
  "iowait_warn_pct": 15
}
```

Computers added, edited, or removed through Settings apply immediately. Restart the server after manually editing configuration. `interval` is the collection period in seconds.
`--config PATH`, `--port N`, `--bind ADDRESS`, and `--db PATH` are supported.
The default history file is `data/history.sqlite3` (local to this dashboard, not sent anywhere).
The launch agent can be restarted with `launchctl kickstart -k gui/$(id -u)/com.fleet.dashboard`.

## Direct access over Tailscale

Bind to the dashboard host's Tailscale IP to serve it directly to the tailnet. To also enable
computer Settings for Tailscale peers, opt in explicitly:

```sh
python3 server.py --bind YOUR_TAILSCALE_IP --port 8766 --allow-tailscale-settings
```

Open `http://YOUR_TAILSCALE_IP:8766/` from a device on your tailnet. Use the same IP in the URL
that the server is bound to. This binds only to that Tailscale address, rather than all network
interfaces; no SSH tunnel is needed. The flag is rejected for wildcard, LAN, or localhost binds.
Settings requests must come from a Tailscale IP and match the configured host, port, and browser
origin. Cross-origin requests remain blocked. Existing Tailscale access rules govern who can
reach the port; anyone allowed to reach it can view metrics and manage computers when this flag
is enabled. There is no separate application password.

For a systemd user service, set its `ExecStart` to that command and restart the service. Keep
`Restart=on-failure` so it retries if the Tailscale address is not ready during startup.

## Optional macOS autostart

On macOS, install the user launch agent to start the dashboard at login:

```sh
bash install-autostart.sh
# Preview the generated launch agent without installing:
DRY_RUN=1 bash install-autostart.sh
# Remove the launch agent:
bash install-autostart.sh uninstall
```

Apple Silicon temperature, NPU power, and frequency readings use `macmon` if it is already installed.
Available metrics vary by hardware, drivers, OS, and collector permissions.

## Project files

| File | Purpose |
| --- | --- |
| `server.py` | SSH polling, derived metrics, alerts, SQLite history, and HTTP API |
| `collect.sh` | Read-only Linux/macOS telemetry collector |
| `index.html` | Dashboard, host inspection, history charts, and placement view |
| `hosts.example.json` | Safe starter configuration; copy to `hosts.json` |
| `install-autostart.sh` | Optional macOS launch agent setup |
| `tests/` | Automated monitoring, configuration validation, and settings API tests |

## Metric definitions and limitations

- Linux available RAM is `MemAvailable`; macOS available RAM estimates free + inactive + speculative
  pages. These definitions differ. macOS pressure uses the kernel's reported pressure level;
  Linux pressure shows the percentage of time stalled on memory over the last ten seconds.
- Swap allocated is not evidence of current swapping. Rates use consecutive samples with the same
  boot identity; resets and long collection gaps are excluded.
- Linux per-process CPU from `ps` is a lifetime average. macOS reports its `ps` CPU sample. 100% is
  one core; a process can exceed 100%. Only executable names are collected, never command arguments
  or environment variables. These are processes, not scheduler job/queue metadata.
- NVIDIA compute processes can report their GPU memory. Per-process GPU activity on Apple/AMD/Intel
  is not inferred. Shared GPU RAM is not added to system RAM. Discrete VRAM utilization is a capacity
  proxy; shared-memory devices use system memory pressure instead.
- Clock frequencies and per-core activity on Apple Silicon use existing `macmon` output when exposed;
  Linux uses readable sysfs/procfs counters. Unsupported sensors show `Unavailable`.
- Intel iGPU package temperature is explicitly labeled as shared with the CPU sensor.
- Disk capacity includes data volumes. Read-only mounted images are displayed but never trigger
  capacity warnings. APFS volumes can share a container: never sum free space across those volumes.
- Disk depletion uses change in free space over 30 minutes to 24 hours. An estimate is shown only when
  free space is declining faster than 1 MB/h; the rate is an extrapolation, not a guaranteed forecast.
  More history must accumulate before live growth estimates appear.
- Disk throughput sums physical device counters (Linux) or block-storage-driver counters (macOS),
  not per-volume application I/O. Thermal counter increments can include sibling-core counters;
  they are not a count of unique throttling events. Unsupported thermal sensors remain unavailable.
- TCP timing measures a TCP handshake to the configured IP's port 22, not ICMP RTT or application
  latency. Collection duration includes SSH and collector runtime. Failed collection does not prove
  the machine itself is powered off. Missed intervals are estimated from the last successful sample.
- Restarts are detected by boot identity changes between observations. Shutdown causes are not exposed.
- Device interfaces do not guarantee installed CUDA/ROCm/Metal application compatibility.

## Validation

```sh
python3 -m unittest discover -s tests -v
bash -n collect.sh
```

API: `/api/status`, `/api/history?host=NAME&range=1h` (also `24h` and `7d`). Unknown hosts/ranges return
HTTP 400. APIs and static pages are served without browser caching.

## Data and access

The server binds to `127.0.0.1` by default and has no built-in authentication or TLS. It serves host
metrics and process names to anyone who can reach its listener. Use authenticated access and network
restrictions before exposing it beyond localhost. The collector reads telemetry without installing
remote agents, changing remote settings, or requesting sudo. SQLite history stays on the dashboard host.

Settings API (trusted same-origin clients: localhost by default, optionally Tailscale peers): `GET /api/hosts`, `POST /api/hosts`,
`PUT /api/hosts/NAME`, and `DELETE /api/hosts/NAME`. Read the computer's `revision` from the settings
list and send it as the `If-Match` header for edits and removals. Missing revisions return HTTP 428;
stale revisions or external configuration changes return HTTP 409. The settings API never returns
arbitrary configuration fields or SSH authentication material.
