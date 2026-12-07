#!/usr/bin/env python3
"""Read-only SSH fleet monitoring, with persistent minute history (stdlib only)."""
import argparse
import collections
import http.server
import hashlib
import ipaddress
import json
import math
import os
import re
import socket
import socketserver
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

HERE = Path(__file__).resolve().parent
RETENTION = 8 * 86400
RANGES = {'1h': 3600, '24h': 86400, '7d': 604800}
NUMERIC_SKIP = {'host', 'os', 'kernel', 'cpu_model', 'gpu_name', 'gpu2_name', 'npu_name', 'load',
                'tailscale_ip', 'session', 'battery_status', 'boot_id', 'memory_pressure',
                'mem_available_basis', 'process_cpu_basis'}
HISTORY_METRICS = ('cpu', 'gpu', 'mem', 'cpu_temp', 'gpu_temp', 'available_mb', 'swap_mb', 'swap_in_mb_s', 'swap_out_mb_s', 'disk_read_mb_s', 'disk_write_mb_s')
JSON_FIELDS = {'processes', 'volumes', 'cpu_per_core', 'gpu_processes', 'accelerator_backends'}
DEFAULT_THRESHOLDS = {'temperature_warn_c': 80, 'temperature_critical_c': 90,
                      'memory_warn_pct': 85, 'memory_critical_pct': 95,
                      'disk_warn_pct': 85, 'disk_critical_pct': 95,
                      'swap_rate_warn_mb_s': 1, 'iowait_warn_pct': 15}


def parse(text):
    out = {}
    for line in text.splitlines():
        if '=' not in line:
            continue
        k, v = (s.strip() for s in line.split('=', 1))
        if k.endswith('_json'):
            if k[:-5] in JSON_FIELDS:
                try:
                    obj = json.loads(v)
                    if isinstance(obj, list):
                        out[k[:-5]] = obj
                except (ValueError, TypeError):
                    pass
        elif k in NUMERIC_SKIP:
            out[k] = v
        else:
            try:
                n = float(v) if '.' in v else int(v)
                if math.isfinite(n):
                    out[k] = n
            except ValueError:
                if not k.endswith(('_pct','_mb','_mhz','_c','_s','_w','_total')):
                    out[k] = v
    return out


def number(v):
    return isinstance(v, (int, float)) and math.isfinite(v)


def memory_pct(d):
    return 100 * d['mem_used_mb'] / d['mem_total_mb'] if d.get('mem_total_mb') and number(d.get('mem_used_mb')) else None


def history_point(d, now):
    p = {'ts': now, 'cpu': d.get('cpu_pct'), 'gpu': d.get('gpu_pct'), 'mem': memory_pct(d),
         'cpu_temp': d.get('cpu_temp_c'), 'gpu_temp': d.get('gpu_temp_c'),
         'available_mb': d.get('mem_available_mb'), 'swap_mb': d.get('swap_used_mb'),
         'swap_in_mb_s': d.get('swap_in_mb_s'), 'swap_out_mb_s': d.get('swap_out_mb_s'),
         'disk_read_mb_s': d.get('disk_read_mb_s'), 'disk_write_mb_s': d.get('disk_write_mb_s'),
         'volumes': [{k: v.get(k) for k in ('device', 'mount', 'used_mb', 'free_mb')} for v in d.get('volumes', [])]}
    p['_counts'] = {}
    for k in HISTORY_METRICS:
        p[k + '_peak'] = p[k]
        p['_counts'][k] = 1 if number(p[k]) else 0
    return p


class Store:
    def __init__(self, path):
        self.lock = threading.RLock()
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        os.chmod(path, 0o600)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS samples (host TEXT, bucket INTEGER, payload TEXT NOT NULL, PRIMARY KEY(host,bucket));
            CREATE TABLE IF NOT EXISTS latest (host TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, host TEXT, ts REAL, kind TEXT, message TEXT);
            CREATE INDEX IF NOT EXISTS events_host_ts ON events(host,ts);
        ''')
        self.db.commit()
        self.last_prune = 0

    def load(self, name):
        with self.lock:
            row = self.db.execute('SELECT payload FROM latest WHERE host=?', (name,)).fetchone()
        try:
            return json.loads(row[0]) if row else {}
        except ValueError:
            return {}

    def record(self, name, state, now, success):
        with self.lock:
            if success:
                point = history_point(state['data'], now)
                bucket = int(now // 60)
                row = self.db.execute('SELECT payload FROM samples WHERE host=? AND bucket=?', (name, bucket)).fetchone()
                if row:
                    previous = json.loads(row[0])
                    for k in HISTORY_METRICS:
                        nums = [x for x in (point[k], previous.get(k + '_peak')) if number(x)]
                        point[k + '_peak'] = max(nums) if nums else None
                        count = previous.get('_counts', {}).get(k, 1 if number(previous.get(k)) else 0)
                        if number(point[k]):
                            point[k] = (point[k] + (previous[k] * count if count else 0)) / (count + 1)
                            point['_counts'][k] = count + 1
                        else:
                            point[k] = previous.get(k)
                            point['_counts'][k] = count
                self.db.execute('INSERT OR REPLACE INTO samples VALUES (?,?,?)', (name, bucket, json.dumps(point)))
            self.db.execute('INSERT OR REPLACE INTO latest VALUES (?,?)',
                            (name, json.dumps({k: v for k, v in state.items() if k != 'hist'})))
            if now - self.last_prune > 3600:
                self.db.execute('DELETE FROM samples WHERE bucket<?', (int((now - RETENTION) // 60),))
                self.db.execute('DELETE FROM events WHERE ts<?', (now - RETENTION,))
                self.last_prune = now
            self.db.commit()

    def event(self, host, now, kind, message):
        with self.lock:
            self.db.execute('INSERT INTO events(host,ts,kind,message) VALUES (?,?,?,?)', (host, now, kind, message))
            self.db.commit()

    def events(self, host):
        with self.lock:
            return [dict(ts=r[0], kind=r[1], message=r[2]) for r in self.db.execute(
                'SELECT ts,kind,message FROM events WHERE host=? ORDER BY ts DESC LIMIT 12', (host,))]

    def history(self, host, seconds, now=None):
        now = now or time.time()
        with self.lock:
            return [json.loads(r[0]) for r in self.db.execute(
                'SELECT payload FROM samples WHERE host=? AND bucket>=? ORDER BY bucket', (host, int((now - seconds) // 60)))]

    def disk_baseline(self, host, now):
        with self.lock:
            row = self.db.execute('SELECT payload FROM samples WHERE host=? AND bucket BETWEEN ? AND ? ORDER BY bucket LIMIT 1',
                                  (host, int((now - 86400) // 60), int((now - 1800) // 60))).fetchone()
            return json.loads(row[0]) if row else None


def enrich(data, previous, now, store=None, name=''):
    """Derive rates only from consecutive successful samples with monotonic counters."""
    old = previous.get('data', {})
    dt = now - (previous.get('last_ok') or now)
    same_boot = bool(data.get('boot_id')) and data.get('boot_id') == old.get('boot_id')
    for src, dst in [('swap_in_bytes_total', 'swap_in_mb_s'), ('swap_out_bytes_total', 'swap_out_mb_s'),
                     ('disk_read_bytes_total', 'disk_read_mb_s'), ('disk_write_bytes_total', 'disk_write_mb_s')]:
        if same_boot and 0 < dt <= 120 and number(data.get(src)) and number(old.get(src)) and data[src] >= old[src]:
            data[dst] = round((data[src] - old[src]) / dt / 1048576, 3)
    if same_boot and number(data.get('thermal_throttle_total')) and number(old.get('thermal_throttle_total')):
        delta = data['thermal_throttle_total'] - old['thermal_throttle_total']
        if delta >= 0:
            data['thermal_throttle_delta'] = delta
    baseline = store.disk_baseline(name, now) if store else None
    if baseline and now - baseline['ts'] >= 1800:
        by_volume = {(v.get('device'), v.get('mount')): v for v in baseline.get('volumes', [])}
        for v in data.get('volumes', []):
            old_v = by_volume.get((v.get('device'), v.get('mount')))
            if not v.get('read_only') and old_v and number(old_v.get('free_mb')) and number(v.get('free_mb')):
                rate = (old_v['free_mb'] - v['free_mb']) / ((now - baseline['ts']) / 3600)
                v['growth_mb_h'] = round(rate, 2)
                v['growth_window_s'] = round(now - baseline['ts'])
                if rate > 1 and number(v.get('free_mb')):
                    v['days_to_full'] = round(v['free_mb'] / rate / 24, 1)
    return data


def alerts_for(s, now, interval, thresholds=None):
    th = {**DEFAULT_THRESHOLDS, **(thresholds or {})}
    d, alerts = s.get('data', {}), []
    def add(key, severity, text):
        alerts.append(dict(key=key, severity=severity, message=text))
    age = now - (s.get('last_ok') or now)
    if s.get('ok') is False:
        add('offline', 'critical', 'Collection failed: ' + (s.get('error') or 'no response'))
    elif s.get('ok') is None or not s.get('last_ok'):
        add('waiting', 'info', 'Waiting for first collection')
    elif age > max(45, interval * 3):
        add('stale', 'warning', f'Telemetry stale ({round(age)}s)')
    # Old readings remain visible, but do not generate fresh resource alerts.
    if s.get('ok') is not True or age > max(45, interval * 3):
        return alerts
    for key, label in [('cpu_temp_c', 'CPU'), ('gpu_temp_c', 'GPU')]:
        val = d.get(key)
        if number(val) and val >= th['temperature_warn_c']:
            add(key, 'critical' if val >= th['temperature_critical_c'] else 'warning', f'{label} temperature {val:.0f}°C')
    mem = memory_pct(d)
    if d.get('memory_pressure') in ('warning', 'critical'):
        add('pressure', d['memory_pressure'], 'Memory pressure: ' + d['memory_pressure'])
    elif number(d.get('memory_stall_pct')) and d['memory_stall_pct'] >= 1:
        add('pressure', 'warning', f"Memory stalls {d['memory_stall_pct']:.1f}% (10s)")
    if mem is not None and mem >= th['memory_warn_pct']:
        add('memory', 'critical' if mem >= th['memory_critical_pct'] else 'warning', f'Memory used {mem:.0f}%')
    swap = sum(d.get(k, 0) for k in ('swap_in_mb_s', 'swap_out_mb_s'))
    if swap >= th['swap_rate_warn_mb_s']:
        add('swap', 'warning', f'Active swapping {swap:.1f} MB/s')
    for v in d.get('volumes', []):
        if v.get('read_only'):
            continue
        if number(v.get('pct')) and v['pct'] >= th['disk_warn_pct']:
            add('disk:' + v['mount'], 'critical' if v['pct'] >= th['disk_critical_pct'] else 'warning', f"{v['mount']} {v['pct']}% full")
        elif number(v.get('days_to_full')) and v['days_to_full'] <= 7:
            add('growth:' + v['mount'], 'warning', f"{v['mount']} estimated full in {v['days_to_full']:.1f}d")
    if number(d.get('cpu_iowait_pct')) and d['cpu_iowait_pct'] >= th['iowait_warn_pct']:
        add('iowait', 'warning', f"I/O wait {d['cpu_iowait_pct']:.0f}%")
    if d.get('thermal_throttle_delta', 0) > 0 or (number(d.get('thermal_speed_limit')) and d['thermal_speed_limit'] < 100):
        add('throttling', 'warning', 'Thermal limiting reported')
    if d.get('gpu_mem_total_mb') and number(d.get('gpu_mem_used_mb')):
        vram = 100 * d['gpu_mem_used_mb'] / d['gpu_mem_total_mb']
        if vram >= 90:
            add('vram', 'critical' if vram >= 98 else 'warning', f'GPU memory used {vram:.0f}%')
    if d.get('reboot_required'):
        add('reboot', 'warning', 'Reboot pending')
    if number(d.get('gpu_pct')) and d['gpu_pct'] >= 95:
        add('gpu_busy', 'info', f"GPU busy ({d['gpu_pct']:.0f}%)")
    if not number(d.get('cpu_temp_c')):
        add('temperature_missing', 'info', 'CPU temperature unavailable')
    return alerts


def public_host(s, now, interval, thresholds):
    h = {k: v for k, v in s.items() if k not in ('alert_since', 'hist', 'monitor_id')}
    h['hist'] = {k: list(v) for k, v in s.get('hist', {}).items()}
    h['age_s'] = round(now - s['last_ok'], 1) if s.get('last_ok') else None
    h['missed_samples'] = max(0, int((h['age_s'] or 0) // interval) - 1)
    h['status'] = 'offline' if s.get('ok') is False else 'waiting' if s.get('ok') is None else 'stale' if (h['age_s'] or 0) > max(45, interval * 3) else 'online'
    h['alerts'] = alerts_for(s, now, interval, thresholds)
    for a in h['alerts']:
        a['since'] = s.get('alert_since', {}).get(a['key'], s.get('last_ok', now) + max(45,interval*3) if a['key']=='stale' else now)
    return h


class Poller(threading.Thread):
    def __init__(self, cfg, state, lock, interval, collector, cm_dir, store, thresholds):
        super().__init__(daemon=True)
        self.cfg, self.state, self.lock = cfg, state, lock
        self.interval, self.collector, self.cm_dir, self.store, self.thresholds = interval, collector, cm_dir, store, thresholds
        self.entry = state[cfg['name']]
        self.stop_event = threading.Event()

    def stop(self):
        self.stop_event.set()

    def run_once(self):
        start = time.time()
        cmd = ['bash', str(self.collector)]
        try:
            if self.cfg.get('local'):
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=40)
            else:
                cmd = ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=6', '-o', 'ServerAliveInterval=5',
                       '-o', 'ServerAliveCountMax=2', '-o', 'ControlMaster=auto',
                       '-o', f'ControlPath={self.cm_dir}/cm-fleet-%C', '-o', 'ControlPersist=120',
                       self.cfg.get('ssh', self.cfg['name']), 'bash -s']
                with open(self.collector, 'rb') as stdin:
                    r = subprocess.run(cmd, stdin=stdin, capture_output=True, text=True, timeout=40)
            data = parse(r.stdout)
            if r.returncode or not data.get('done'):
                err = (r.stderr.strip().splitlines() or [f'exit code {r.returncode}'])[-1]
                return None, err[:160], time.time() - start
            return data, None, time.time() - start
        except subprocess.TimeoutExpired:
            return None, 'timed out', time.time() - start
        except Exception as e:
            return None, str(e)[:160], time.time() - start

    def run(self):
        if self.stop_event.wait(self.cfg.get('_stagger', 0)):
            return
        while not self.stop_event.is_set():
            started = time.time()
            data, err, took = self.run_once()
            connect_ms = None
            if not self.stop_event.is_set() and not self.cfg.get('local') and self.cfg.get('ip'):
                t = time.monotonic()
                try:
                    with socket.create_connection((self.cfg['ip'], 22), timeout=1.5):
                        connect_ms = round((time.monotonic() - t) * 1000, 1)
                except OSError:
                    pass
            now = time.time()
            with self.lock:
                if self.stop_event.is_set() or self.state.get(self.cfg['name']) is not self.entry:
                    return  # Discard results from removed or replaced collectors.
                s = self.entry
                key = s.get('monitor_id', s['name'])
                if data:
                    old_boot = s.get('data', {}).get('boot_id')
                    if old_boot and data.get('boot_id') and old_boot != data['boot_id']:
                        self.store.event(key, now, 'restart', 'Restart detected; cause not exposed by collector')
                    if s.get('ok') is False:
                        self.store.event(key, now, 'recovered', 'Collection recovered')
                    data = enrich(data, s, now, self.store, key)
                    s.update(ok=True, error=None, last_ok=now, data=data, consecutive_failures=0)
                    for k, v in [('cpu', data.get('cpu_pct')), ('mem', memory_pct(data)), ('gpu', data.get('gpu_pct'))]:
                        s['hist'][k].append(v)
                else:
                    if s.get('ok') is not False:
                        self.store.event(key, now, 'failure', err)
                    s.update(ok=False, error=err, consecutive_failures=s.get('consecutive_failures', 0) + 1,
                             failed_collections=s.get('failed_collections', 0) + 1)
                s.update(last_attempt=now, took_s=round(took, 2), connect_ms=connect_ms,
                         collections=s.get('collections', 0) + 1)
                old_since = s.get('alert_since', {})
                active = alerts_for(s, now, self.interval, self.thresholds)
                previous_alerts = s.get('active_alerts', {})
                current_alerts = {a['key']: a for a in active if a['severity'] in ('warning', 'critical')}
                for key, alert in current_alerts.items():
                    if key not in previous_alerts or alert['severity'] != previous_alerts[key]['severity']:
                        self.store.event(key, now, 'alert', alert['severity'].capitalize() + ': ' + alert['message'])
                for key, alert in previous_alerts.items():
                    if key not in current_alerts:
                        self.store.event(key, now, 'resolved', 'Cleared: ' + alert['message'] + ' (observed ' + str(round(now-old_since.get(key,now))) + 's)')
                s['active_alerts'] = current_alerts
                s['alert_since'] = {a['key']: old_since.get(a['key'], now) for a in active}
                s['events'] = self.store.events(key)
                try:
                    self.store.record(key, s, now, data is not None)
                except sqlite3.Error as exc:
                    s['storage_error'] = str(exc)
                else:
                    s.pop('storage_error', None)
            self.stop_event.wait(max(1, self.interval - (time.time() - started)))


def validate_computer(payload, existing):
    if not isinstance(payload, dict):
        raise ValueError('Enter the computer details as a JSON object.')
    unknown = set(payload) - {'name', 'label', 'role', 'ssh', 'ip', 'local'}
    if unknown:
        raise ValueError('Only computer details are accepted; credentials are not stored here.')
    fields = {}
    for key in ('name', 'label', 'role', 'ssh', 'ip'):
        value = payload.get(key, '')
        if not isinstance(value, str):
            raise ValueError(key + ' must be text.')
        fields[key] = value.strip()
    name = fields['name']
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', name):
        raise ValueError('Use 1–64 letters, numbers, dots, underscores or hyphens for the computer name; start with a letter or number.')
    if any(h['name'].casefold() == name.casefold() for h in existing):
        raise ValueError('A computer with this name already exists. Choose a unique name.')
    if len(fields['label']) > 120 or len(fields['role']) > 80:
        raise ValueError('Keep the label under 121 characters and the role under 81 characters.')
    if type(payload.get('local', False)) is not bool:
        raise ValueError('Choose either this computer or a remote SSH computer.')
    local = payload.get('local', False)
    if local and any(h.get('local') for h in existing):
        raise ValueError('This computer is already configured for local collection.')
    ssh = fields['ssh']
    if not local and not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.@:\[\]-]{0,253}', ssh):
        raise ValueError('Enter an SSH alias, hostname or user@hostname, without spaces, passwords or SSH options.')
    if fields['ip']:
        try:
            ipaddress.ip_address(fields['ip'])
        except ValueError:
            raise ValueError('Enter a valid IPv4 or IPv6 address, or leave the IP field empty.') from None
    result = {'name': name, 'label': fields['label'] or name, 'role': fields['role'] or 'Unassigned'}
    if local:
        result['local'] = True
    else:
        result['ssh'] = ssh
    if fields['ip']:
        result['ip'] = fields['ip']
    return result


def computer_revision(computer):
    return hashlib.sha256(json.dumps(computer, sort_keys=True).encode()).hexdigest()


def settings_computer(computer):
    # Never return arbitrary configuration keys or authentication material.
    result = {k: computer[k] for k in ('name', 'label', 'role', 'ssh', 'ip', 'local') if k in computer}
    result['revision'] = computer_revision(computer)
    return result


def write_config(path, config):
    """Replace configuration atomically with owner-only permissions."""
    path = Path(path)
    text = json.dumps(config, indent=2) + '\n'
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                         prefix='.hosts.', suffix='.tmp', delete=False) as f:
            temporary = Path(f.name)
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, path)
    finally:
        if temporary and temporary.exists():
            temporary.unlink()
    return text


TAILSCALE_NETWORKS = (ipaddress.ip_network('100.64.0.0/10'), ipaddress.ip_network('fd7a:115c:a1e0::/48'))


def is_tailscale_ip(address):
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return any(ip in network for network in TAILSCALE_NETWORKS)


def settings_request_allowed(client_address, host, origin, fetch_site, server_port,
                             bind_address, allow_tailscale=False):
    """Keep settings same-origin; direct tailnet access must be explicitly enabled."""
    if fetch_site == 'cross-site' or (origin is not None and origin != 'http://' + host):
        return False
    try:
        peer = ipaddress.ip_address(client_address)
        target = urlsplit('//' + host)
        port = target.port if target.port is not None else 80
        if (port != server_port or target.username is not None or target.password is not None
                or target.path or target.query or target.fragment):
            return False
        if peer.is_loopback and target.hostname in ('localhost', '127.0.0.1', '::1'):
            return True
        return bool(allow_tailscale and is_tailscale_ip(bind_address) and is_tailscale_ip(client_address)
                    and target.hostname == str(ipaddress.ip_address(bind_address)))
    except ValueError:
        return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--config', default=str(HERE / 'hosts.json'))
    ap.add_argument('--port', type=int, default=8765)
    ap.add_argument('--bind', default='127.0.0.1')
    ap.add_argument('--db', default=str(HERE / 'data/history.sqlite3'))
    ap.add_argument('--allow-tailscale-settings', action='store_true',
                    help='Allow same-origin settings from Tailscale peers when bound to a Tailscale IP')
    args = ap.parse_args()
    if args.allow_tailscale_settings and not is_tailscale_ip(args.bind):
        ap.error('--allow-tailscale-settings requires --bind with a specific Tailscale IP address')
    config_path = Path(args.config).resolve()
    config_text = config_path.read_text()
    cfg = json.loads(config_text)
    interval = max(2, int(cfg.get('interval', 10)))
    thresholds = {**DEFAULT_THRESHOLDS, **cfg.get('thresholds', {})}
    store = Store(args.db)
    cm_dir = os.path.expanduser('~/.ssh')
    lock, state, pollers = threading.Lock(), {}, {}
    def start_host(h, stagger=0, previous=None, reset=False):
        name, key = h['name'], h.get('monitor_id', h['name'])
        s = dict(ok=None, error=None, last_ok=None, data={}, collections=0, failed_collections=0)
        s.update(previous if previous is not None else store.load(key))
        if reset:
            s.update(ok=None, error=None, last_ok=None, data={}, collections=0, failed_collections=0,
                     consecutive_failures=0, alert_since={}, active_alerts={}, connect_ms=None, took_s=None)
        status = s.get('ok') if previous is not None and not reset else None
        s.update(name=name, monitor_id=key, label=h.get('label', ''), ip=h.get('ip', ''), role=h.get('role', 'Unassigned'),
                 local=bool(h.get('local')), ok=status,
                 hist={k: collections.deque(maxlen=90) for k in ('cpu', 'mem', 'gpu')})
        if not reset:
            if previous is not None:
                for k in s['hist']:
                    s['hist'][k].extend(previous.get('hist', {}).get(k, []))
            else:
                for point in store.history(key, 900):
                    for k in s['hist']:
                        s['hist'][k].append(point.get(k))
        s['events'] = store.events(key)
        state[name] = s
        poll_config = {**h, '_stagger': stagger}
        pollers[name] = Poller(poll_config, state, lock, interval, HERE / 'collect.sh', cm_dir, store, thresholds)
        pollers[name].start()

    for i, h in enumerate(cfg['hosts']):
        start_host(h, i * .4)

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send_body(self, code, body, ctype='application/json'):
            self.send_response(code)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def trusted_settings_request(self):
            allowed = settings_request_allowed(
                self.client_address[0], self.headers.get('Host', ''), self.headers.get('Origin'),
                self.headers.get('Sec-Fetch-Site'), self.server.server_port,
                args.bind, args.allow_tailscale_settings)
            if not allowed:
                self.send_body(403, b'{"error":"Computer settings require a trusted client and the configured dashboard address and origin."}')
            return allowed

        def do_POST(self):
            self.change_computer('POST')

        def do_PUT(self):
            self.change_computer('PUT')

        def do_DELETE(self):
            self.change_computer('DELETE')

        def change_computer(self, method):
            nonlocal config_text
            path = urlsplit(self.path).path
            name = unquote(path[len('/api/hosts/'):]) if path.startswith('/api/hosts/') else ''
            if (method == 'POST' and path != '/api/hosts') or (method != 'POST' and not name):
                self.send_body(404, b'{"error":"not found"}')
                return
            if not self.trusted_settings_request():
                return
            if self.headers.get_content_type() != 'application/json':
                self.send_body(415, b'{"error":"Send computer details as application/json."}')
                return
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if length < 0 or length > 16384 or (length == 0 and method != 'DELETE'):
                    raise ValueError('Computer details must be between 1 byte and 16 KB.')
                payload = json.loads(self.rfile.read(length)) if length else {}
                with lock:
                    old = next((h for h in cfg['hosts'] if h['name'] == name), None)
                    if method != 'POST':
                        if old is None:
                            self.send_body(404, b'{"error":"This computer is no longer configured. Refresh the computer list."}')
                            return
                        revision = self.headers.get('If-Match', '').strip('"')
                        if not revision:
                            self.send_body(428, b'{"error":"Refresh the computer list before editing or removing a computer."}')
                            return
                        if revision != computer_revision(old):
                            self.send_body(409, b'{"error":"This computer changed elsewhere. Cancel editing and open it again before saving or removing."}')
                            return
                    others = [h for h in cfg['hosts'] if h is not old]
                    if method != 'DELETE':
                        computer = validate_computer(payload, others)
                        computer['monitor_id'] = old.get('monitor_id', old['name']) if old else uuid.uuid4().hex
                    if config_path.read_text() != config_text:
                        self.send_body(409, b'{"error":"Configuration changed on disk. Restart the dashboard before changing computers."}')
                        return
                    if method == 'POST':
                        new_hosts = [*cfg['hosts'], computer]
                    elif method == 'PUT':
                        new_hosts = [computer if h is old else h for h in cfg['hosts']]
                    else:
                        new_hosts = others
                    config_text = write_config(config_path, {**cfg, 'hosts': new_hosts})
                    cfg['hosts'] = new_hosts
                    if method == 'DELETE':
                        pollers.pop(name).stop()
                        state.pop(name)
                        result = {'removed': name, 'message': 'Computer removed. Saved history is retained.'}
                    elif method == 'POST':
                        start_host(computer)
                        result = {'host': public_host(state[computer['name']], time.time(), interval, thresholds),
                                  'computer': settings_computer(computer), 'message': 'Computer saved. Collection is starting.'}
                    else:
                        same_target = (bool(old.get('local')) == bool(computer.get('local'))
                                       and (bool(old.get('local')) or old.get('ssh', name) == computer.get('ssh')))
                        if computer['name'] != name or not same_target or old.get('ip', '') != computer.get('ip', ''):
                            pollers.pop(name).stop()
                            previous = state.pop(name)
                            start_host(computer, previous=previous, reset=not same_target)
                        else:
                            state[name].update(label=computer['label'], role=computer['role'], monitor_id=computer['monitor_id'])
                        result = {'host': public_host(state[computer['name']], time.time(), interval, thresholds),
                                  'computer': settings_computer(computer), 'message': 'Computer updated.'}
                self.send_body(201 if method == 'POST' else 200, json.dumps(result).encode())
            except (ValueError, UnicodeDecodeError) as exc:
                self.send_body(400, json.dumps({'error': str(exc)}).encode())
            except OSError:
                self.send_body(503, b'{"error":"Could not save the computer configuration. Check file permissions and try again."}')

        def do_GET(self):
            url = urlsplit(self.path)
            if url.path == '/api/hosts':
                if not self.trusted_settings_request():
                    return
                with lock:
                    body = json.dumps({'hosts': [settings_computer(h) for h in cfg['hosts']]}).encode()
                self.send_body(200, body)
            elif url.path == '/api/status':
                now = time.time()
                with lock:
                    body = json.dumps(dict(generated=now, interval=interval, thresholds=thresholds,
                                           history_resolution_s=60, retention_days=8,
                                           hosts=[public_host(state[h['name']], now, interval, thresholds) for h in cfg['hosts']])).encode()
                self.send_body(200, body)
            elif url.path == '/api/history':
                q = parse_qs(url.query)
                name, span = q.get('host', [''])[0], q.get('range', ['1h'])[0]
                with lock:
                    monitored = state.get(name)
                    key = monitored.get('monitor_id', name) if monitored else None
                if key is None or span not in RANGES:
                    self.send_body(400, b'{"error":"Choose a configured host and range: 1h, 24h or 7d"}')
                    return
                now = time.time()
                points = store.history(key, RANGES[span], now)
                # Bound response to ~600 chart points, preserving peaks and gaps.
                step = max(60, RANGES[span] // 600)
                groups = {}
                for p in points:
                    groups.setdefault(int(p['ts'] // step), []).append(p)
                result = []
                for batch in groups.values():
                    p = dict(batch[-1])
                    for k in HISTORY_METRICS:
                        vals = [v[k] for v in batch if number(v.get(k))]
                        peaks = [v.get(k + '_peak', v.get(k)) for v in batch if number(v.get(k + '_peak', v.get(k)))]
                        p[k] = round(sum(vals)/len(vals), 2) if vals else None
                        p[k + '_peak'] = max(peaks) if peaks else None
                    result.append(p)
                self.send_body(200, json.dumps(dict(host=name, range=span, generated=now, resolution_s=step,
                                                     started=points[0]['ts'] if points else None, points=result)).encode())
            elif url.path in ('/', '/index.html'):
                self.send_body(200, (HERE / 'index.html').read_bytes(), 'text/html; charset=utf-8')
            else:
                self.send_body(404, b'{"error":"not found"}')

    class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    try:
        if ipaddress.ip_address(args.bind).version == 6:
            Server.address_family = socket.AF_INET6
    except ValueError:
        pass
    srv = Server((args.bind, args.port), Handler)
    print(f'Fleet dashboard on http://{args.bind}:{args.port} ({len(state)} machines, every {interval}s)', flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.server_close()


if __name__ == '__main__':
    main()
