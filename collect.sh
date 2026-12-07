#!/bin/bash
# Fleet dashboard collector. Read-only, no sudo. Prints key=value lines for Linux or macOS.
# Usage: ssh host 'bash -s' < collect.sh      (or: bash collect.sh)
export LC_ALL=C
# non-interactive ssh shells lack Homebrew in PATH
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin"
emit() { printf '%s=%s\n' "$1" "$2"; }
num()  { case "$1" in ''|*[!0-9.]*) return 1;; esac; return 0; }
os=$(uname -s)
emit os "$os"
emit host "$(hostname -s 2>/dev/null || hostname)"
emit ts "$(date +%s)"
emit kernel "$(uname -r)"

############################ Linux ############################
if [ "$os" = Linux ]; then
  emit cpu_model "$(awk -F: '/model name/{gsub(/^ +/,"",$2);print $2;exit}' /proc/cpuinfo)"
  emit cpu_cores "$(nproc)"

  # --- first sample (CPU, Intel GPU idle residency, NPU busy time) ---
  c1=$(head -1 /proc/stat); t1=$(date +%s%N)
  gpu_idle1=""; gpu_idle_file=""
  for f in /sys/class/drm/card*/device/tile0/gt0/gtidle/idle_residency_ms /sys/class/drm/card*/gt/gt0/rc6_residency_ms /sys/class/drm/card*/power/rc6_residency_ms; do
    [ -r "$f" ] && { gpu_idle_file=$f; gpu_idle1=$(cat "$f" 2>/dev/null); break; }
  done
  npu_dir=""; npu1=""
  for a in /sys/class/accel/accel*/device; do [ -r "$a/npu_busy_time_us" ] && { npu_dir=$a; npu1=$(cat "$a/npu_busy_time_us" 2>/dev/null); break; }; done

  # --- nvidia-smi (no wait needed) ---
  nv=""
  if command -v nvidia-smi >/dev/null 2>&1; then
    nv=$(timeout 5 nvidia-smi --query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu --format=csv,noheader,nounits 2>/dev/null | head -1)
  fi

  sleep 1
  c2=$(head -1 /proc/stat); t2=$(date +%s%N)
  el_ms=$(( (t2 - t1) / 1000000 )); [ "$el_ms" -lt 1 ] && el_ms=1

  # CPU % from /proc/stat delta
  cpu=$(printf '%s\n%s\n' "$c1" "$c2" | awk 'NR==1{for(i=2;i<=NF;i++)a[i]=$i} NR==2{for(i=2;i<=NF;i++)b[i]=$i; ta=0;tb=0; for(i=2;i<=9;i++){ta+=a[i];tb+=b[i]}; ia=a[5]+a[6]; ib=b[5]+b[6]; dt=tb-ta; di=ib-ia; if(dt>0)printf "%.1f",100*(dt-di)/dt}')
  [ -n "$cpu" ] && emit cpu_pct "$cpu"
  emit load "$(cut -d' ' -f1-3 /proc/loadavg)"

  # CPU temperature
  best=""
  for h in /sys/class/hwmon/hwmon*; do
    n=$(cat "$h/name" 2>/dev/null)
    case "$n" in coretemp|k10temp|zenpower|cpu_thermal|cpu-thermal) ;; *) continue;; esac
    pkg=""; mx=""
    for f in "$h"/temp*_input; do
      [ -r "$f" ] || continue
      v=$(cat "$f" 2>/dev/null) || continue
      l=$(cat "${f%_input}_label" 2>/dev/null)
      case "$l" in "Package id"*|Tctl|Tdie) pkg=$v;; esac
      if [ -z "$mx" ] || [ "$v" -gt "$mx" ]; then mx=$v; fi
    done
    t=${pkg:-$mx}; [ -n "$t" ] && { best=$t; break; }
  done
  if [ -z "$best" ]; then
    for z in /sys/class/thermal/thermal_zone*; do
      case "$(cat "$z/type" 2>/dev/null)" in x86_pkg_temp|cpu*|soc*) best=$(cat "$z/temp" 2>/dev/null); break;; esac
    done
  fi
  [ -n "$best" ] && emit cpu_temp_c "$(awk -v v="$best" 'BEGIN{printf "%.0f", v/1000}')"

  # GPU: nvidia > amdgpu > intel (xe/i915) > other (temp only)
  gpu_done=""
  if [ -n "$nv" ]; then
    IFS=',' read -r g_name g_util g_used g_total g_temp <<< "$nv"
    emit gpu_name "$(echo $g_name)"; emit gpu_pct "$(echo $g_util)"
    emit gpu_mem_used_mb "$(echo $g_used)"; emit gpu_mem_total_mb "$(echo $g_total)"
    emit gpu_temp_c "$(echo $g_temp)"; gpu_done=1
  fi
  if [ -z "$gpu_done" ]; then
    for c in /sys/class/drm/card?; do
      d=$c/device; drv=$(basename "$(readlink "$d/driver" 2>/dev/null)" 2>/dev/null)
      [ "$drv" = amdgpu ] || continue
      [ -r "$d/gpu_busy_percent" ] && emit gpu_pct "$(cat "$d/gpu_busy_percent")"
      [ -r "$d/mem_info_vram_used" ] && emit gpu_mem_used_mb "$(( $(cat "$d/mem_info_vram_used") / 1048576 ))"
      [ -r "$d/mem_info_vram_total" ] && emit gpu_mem_total_mb "$(( $(cat "$d/mem_info_vram_total") / 1048576 ))"
      for h in "$d"/hwmon/hwmon*; do [ -r "$h/temp1_input" ] && emit gpu_temp_c "$(( $(cat "$h/temp1_input") / 1000 ))" && break; done
      emit gpu_name "AMD GPU ($drv)"; gpu_done=1; break
    done
  fi
  if [ -z "$gpu_done" ]; then
    for c in /sys/class/drm/card?; do
      d=$c/device; drv=$(basename "$(readlink "$d/driver" 2>/dev/null)" 2>/dev/null)
      case "$drv" in xe|i915) ;; *) continue;; esac
      emit gpu_name "Intel integrated ($drv)"
      if [ -n "$gpu_idle_file" ] && num "$gpu_idle1"; then
        gi2=$(cat "$gpu_idle_file" 2>/dev/null)
        if num "$gi2"; then emit gpu_pct "$(awk -v i="$((gi2-gpu_idle1))" -v e="$el_ms" 'BEGIN{b=100-100*i/e; if(b<0)b=0; if(b>100)b=100; printf "%.1f", b}')"; fi
      fi
      for ff in "$d/tile0/gt0/freq0/act_freq" "$c/gt_act_freq_mhz" "$d/tile0/gt0/freq0/cur_freq"; do [ -r "$ff" ] && { emit gpu_freq_mhz "$(cat "$ff")"; break; }; done
      emit gpu_mem_shared 1; gpu_done=1; break
    done
  fi
  if [ -z "$gpu_done" ]; then   # nouveau / radeon / unknown: temperature only
    for c in /sys/class/drm/card?; do
      d=$c/device; drv=$(basename "$(readlink "$d/driver" 2>/dev/null)" 2>/dev/null); [ -n "$drv" ] || continue
      for h in "$d"/hwmon/hwmon*; do [ -r "$h/temp1_input" ] && emit gpu_temp_c "$(( $(cat "$h/temp1_input") / 1000 ))" && break; done
      emit gpu_name "GPU ($drv)"; gpu_done=1; break
    done
  fi

  # Second GPU (hybrid laptops): the integrated GPU next to an NVIDIA (or AMD) primary
  amd_present=""
  for c in /sys/class/drm/card?; do
    [ "$(basename "$(readlink "$c/device/driver" 2>/dev/null)" 2>/dev/null)" = amdgpu ] && amd_present=1
  done
  gpu2_done=""
  for c in /sys/class/drm/card?; do
    [ -n "$gpu2_done" ] && break
    d=$c/device; drv=$(basename "$(readlink "$d/driver" 2>/dev/null)" 2>/dev/null)
    case "$drv" in
      amdgpu)   # secondary only when NVIDIA is the primary
        [ -n "$nv" ] || continue
        [ -r "$d/gpu_busy_percent" ] && emit gpu2_pct "$(cat "$d/gpu_busy_percent")"
        [ -r "$d/mem_info_vram_used" ] && emit gpu2_mem_used_mb "$(( $(cat "$d/mem_info_vram_used") / 1048576 ))"
        [ -r "$d/mem_info_vram_total" ] && emit gpu2_mem_total_mb "$(( $(cat "$d/mem_info_vram_total") / 1048576 ))"
        for h in "$d"/hwmon/hwmon*; do [ -r "$h/temp1_input" ] && emit gpu2_temp_c "$(( $(cat "$h/temp1_input") / 1000 ))" && break; done
        emit gpu2_name "AMD integrated ($drv)"; gpu2_done=1 ;;
      xe|i915)  # secondary only when an NVIDIA or AMD GPU is the primary
        [ -n "$nv" ] || [ -n "$amd_present" ] || continue
        emit gpu2_name "Intel integrated ($drv)"
        if [ -n "$gpu_idle_file" ] && num "$gpu_idle1"; then
          gi2=$(cat "$gpu_idle_file" 2>/dev/null)
          if num "$gi2"; then emit gpu2_pct "$(awk -v i="$((gi2-gpu_idle1))" -v e="$el_ms" 'BEGIN{b=100-100*i/e; if(b<0)b=0; if(b>100)b=100; printf "%.1f", b}')"; fi
        fi
        for ff in "$d/tile0/gt0/freq0/act_freq" "$c/gt_act_freq_mhz" "$d/tile0/gt0/freq0/cur_freq"; do [ -r "$ff" ] && { emit gpu2_freq_mhz "$(cat "$ff")"; break; }; done
        emit gpu2_mem_shared 1; gpu2_done=1 ;;
    esac
  done

  # NPU
  if [ -n "$npu_dir" ] && num "$npu1"; then
    n2=$(cat "$npu_dir/npu_busy_time_us" 2>/dev/null)
    if num "$n2"; then emit npu_pct "$(awk -v b="$((n2-npu1))" -v e="$el_ms" 'BEGIN{p=100*b/(e*1000); if(p<0)p=0; if(p>100)p=100; printf "%.1f", p}')"; fi
    [ -r "$npu_dir/npu_current_frequency_mhz" ] && emit npu_freq_mhz "$(cat "$npu_dir/npu_current_frequency_mhz")"
    emit npu_name "Intel NPU"
  elif ls /sys/class/accel/accel* >/dev/null 2>&1; then
    emit npu_name "NPU present (no usage counter)"
  fi

  # Memory (kB -> bytes)
  mt=$(awk '/^MemTotal/{print $2}' /proc/meminfo); ma=$(awk '/^MemAvailable/{print $2}' /proc/meminfo)
  emit mem_total_mb "$((mt/1024))"; emit mem_used_mb "$(( (mt-ma)/1024 ))"
  st=$(awk '/^SwapTotal/{print $2}' /proc/meminfo); sf=$(awk '/^SwapFree/{print $2}' /proc/meminfo)
  emit swap_total_mb "$((st/1024))"; emit swap_used_mb "$(( (st-sf)/1024 ))"

  emit uptime_s "$(cut -d. -f1 /proc/uptime)"
  emit disk_root_pct "$(df -P / | awk 'NR==2{gsub("%","",$5);print $5}')"
  ts_ip=$( (tailscale ip -4 2>/dev/null || true) | head -1); [ -n "$ts_ip" ] && emit tailscale_ip "$ts_ip"
  if [ -f /var/run/reboot-required ]; then emit reboot_required 1; else emit reboot_required 0; fi

  sid=$(loginctl list-sessions --no-legend 2>/dev/null | awk '$4=="seat0"{print $1;exit}')
  if [ -n "$sid" ]; then
    emit session "$(loginctl show-session "$sid" -p Service -p Type --value 2>/dev/null | tr '\n' '/' | sed 's#/$##')"
  fi
  # power
  for p in /sys/class/power_supply/*; do
    [ -r "$p/type" ] || continue
    case "$(cat "$p/type")" in
      Mains) emit ac_online "$(cat "$p/online" 2>/dev/null)";;
      Battery) emit battery_pct "$(cat "$p/capacity" 2>/dev/null)"; emit battery_status "$(cat "$p/status" 2>/dev/null)";;
    esac
  done

############################ macOS ############################
elif [ "$os" = Darwin ]; then
  emit cpu_model "$(sysctl -n machdep.cpu.brand_string 2>/dev/null)"
  emit cpu_cores "$(sysctl -n hw.ncpu)"
  # CPU %: second sample of top (first is since boot)
  idle=$(top -l 2 -n 0 -s 1 2>/dev/null | awk '/CPU usage/{l=$0} END{print l}' | sed -n 's/.*[ ,]\([0-9.]*\)% idle.*/\1/p')
  [ -n "$idle" ] && emit cpu_pct "$(awk -v i="$idle" 'BEGIN{printf "%.1f", 100-i}')"
  emit load "$(sysctl -n vm.loadavg | tr -d '{}' | awk '{print $1,$2,$3}')"
  # Memory
  total=$(sysctl -n hw.memsize); ps=$(vm_stat | awk '/page size of/{print $8}'); [ -z "$ps" ] && ps=16384
  vm=$(vm_stat)
  pg() { echo "$vm" | awk -v k="$1" -F: '$1==k{gsub(/[ .]/,"",$2);print $2}'; }
  act=$(pg "Pages active"); wir=$(pg "Pages wired down"); cmp=$(pg "Pages occupied by compressor")
  used=$(( (${act:-0} + ${wir:-0} + ${cmp:-0}) * ps ))
  emit mem_total_mb "$((total/1048576))"; emit mem_used_mb "$((used/1048576))"
  sw=$(sysctl -n vm.swapusage 2>/dev/null)
  emit swap_total_mb "$(echo "$sw" | sed -n 's/.*total = \([0-9.]*\)M.*/\1/p' | cut -d. -f1)"
  emit swap_used_mb  "$(echo "$sw" | sed -n 's/.*used = \([0-9.]*\)M.*/\1/p' | cut -d. -f1)"
  # GPU (Apple GPU utilisation is readable without sudo; temperatures are not)
  gp=$(ioreg -r -d 1 -w0 -c IOAccelerator 2>/dev/null)
  gu=$(echo "$gp" | grep -o '"Device Utilization %"=[0-9]*' | head -1 | cut -d= -f2)
  [ -n "$gu" ] && emit gpu_pct "$gu"
  gm=$(echo "$gp" | grep -o '"In use system memory"=[0-9]*' | head -1 | cut -d= -f2)
  [ -n "$gm" ] && emit gpu_mem_used_mb "$((gm/1048576))"
  emit gpu_name "$(sysctl -n machdep.cpu.brand_string 2>/dev/null | sed 's/ *$//') GPU"
  emit gpu_mem_shared 1
  # Apple Silicon detection that also works when a parent process runs under Rosetta (uname -m would then say x86_64)
  arm=$(sysctl -n hw.optional.arm64 2>/dev/null || echo 0)
  emit arch "$(uname -m)"; emit rosetta "$(sysctl -n sysctl.proc_translated 2>/dev/null || echo 0)"
  chip=$(system_profiler SPHardwareDataType 2>/dev/null | awk -F': ' '/^ *Chip:/{print $2; exit}')
  [ -n "$chip" ] && emit chip "$chip"
  [ "$arm" = 1 ] && emit npu_name "Apple Neural Engine (no usage counter without sudo)"
  # Thermal pressure (temperature itself needs sudo powermetrics)
  th=$(pmset -g therm 2>/dev/null | awk '/CPU_Speed_Limit/{print $3}')
  [ -n "$th" ] && emit thermal_speed_limit "$th"
  # Optional: macmon (brew install macmon) reads Apple Silicon temperatures and Neural Engine power without sudo
  MM=$(command -v macmon || true)
  if [ -n "$MM" ]; then
    mj=$(perl -e 'alarm 10; exec @ARGV' "$MM" pipe -s 1 2>/dev/null | head -1)
    jv() { echo "$mj" | grep -o "\"$1\":[0-9.]*" | head -1 | cut -d: -f2; }
    v=$(jv cpu_temp_avg); [ -n "$v" ] && emit cpu_temp_c "$(awk -v x="$v" 'BEGIN{printf "%.0f", x}')"
    v=$(jv gpu_temp_avg); [ -n "$v" ] && emit gpu_temp_c "$(awk -v x="$v" 'BEGIN{printf "%.0f", x}')"
    v=$(jv ane_power);    [ -n "$v" ] && emit npu_power_w "$v"
    v=$(jv all_power);    [ -n "$v" ] && emit power_w "$v"
    v=$(echo "$mj" | grep -o '"gpu_usage":\[[0-9]*,[0-9.]*\]' | head -1 | sed 's/.*,\([0-9.]*\)\]/\1/')
    [ -n "$v" ] && emit gpu_pct_macmon "$(awk -v x="$v" 'BEGIN{printf "%.1f", x*100}')"
    [ -n "$mj" ] && emit macmon 1
  fi
  bt=$(sysctl -n kern.boottime | sed -n 's/.*{ sec = \([0-9]*\),.*/\1/p'); [ -n "$bt" ] && emit uptime_s "$(( $(date +%s) - bt ))"
  emit disk_root_pct "$(df -P / | awk 'NR==2{gsub("%","",$5);print $5}')"
  TS=$(command -v tailscale || ls /Applications/Tailscale.app/Contents/MacOS/Tailscale 2>/dev/null | head -1)
  [ -n "$TS" ] && { ti=$("$TS" ip -4 2>/dev/null | head -1); [ -n "$ti" ] && emit tailscale_ip "$ti"; }
  b=$(pmset -g batt 2>/dev/null)
  if echo "$b" | grep -q InternalBattery; then
    emit battery_pct "$(echo "$b" | grep -o '[0-9]*%' | head -1 | tr -d %)"
    echo "$b" | grep -q "AC Power" && emit ac_online 1 || emit ac_online 0
  fi
  emit session "console:$(stat -f%Su /dev/console 2>/dev/null)"
fi
# Extended read-only telemetry; optional Python stdlib helper, no dependencies or sudo.
PYTHON=$(command -v python3 || true)
if [ -n "$PYTHON" ]; then
  FLEET_MACMON="${mj:-}" "$PYTHON" - <<'FLEETPY'
import glob, json, os, platform, re, shutil, subprocess, time

def emit(k, v):
    if v is not None:
        print(k + '=' + (json.dumps(v, separators=(',', ':')) if isinstance(v, (list, dict)) else str(v)))

def read(p):
    try:
        with open(p) as f: return f.read().strip()
    except (OSError, ValueError): return ''

def run(cmd, timeout=3):
    try: return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.TimeoutExpired): return ''

linux = platform.system() == 'Linux'
emit('extended_telemetry', 1)
# Executable names only; deliberately omit command-line arguments and environment variables.
cmd = ['ps', '-eo', 'pid=,pcpu=,rss=,etimes=,comm='] if linux else ['ps', '-axo', 'pid=,pcpu=,rss=,etime=,comm=']
processes = []
for line in run(cmd).splitlines():
    fields = line.strip().split(None, 4)
    if len(fields) != 5: continue
    try:
        pid, cpu, rss = int(fields[0]), float(fields[1]), int(fields[2]) / 1024
        elapsed = fields[3]
        if linux: seconds = int(elapsed)
        else:
            day, _, clock = elapsed.rpartition('-')
            parts = [int(x) for x in clock.split(':')]
            seconds = (int(day) * 86400 if day else 0) + sum(v * 60**i for i, v in enumerate(reversed(parts)))
        processes.append(dict(pid=pid, name=os.path.basename(fields[4]), cpu_pct=cpu, rss_mb=round(rss, 1), runtime_s=seconds))
    except (ValueError, IndexError): continue
selected = {p['pid']: p for p in sorted(processes, key=lambda x:x['cpu_pct'], reverse=True)[:5] + sorted(processes, key=lambda x:x['rss_mb'], reverse=True)[:5]}
emit('processes_json', sorted(selected.values(), key=lambda x:x['cpu_pct'], reverse=True))
emit('process_count', len(processes))
emit('process_cpu_basis', 'lifetime average; 100% = one core' if linux else 'ps sample; 100% = one core')
# Local data volumes. APFS volumes can share capacity: never sum their free space.
volumes = []
mount_info={}
for line in run(['mount']).splitlines():
    m=re.match(r'^(.+?) on (.+?) (?:type \S+ )?\((.+)\)$',line)
    if m:
        opts=[x.strip() for x in m[3].split(',')]
        mount_info[m[2]]={'read_only':'read-only' in opts or 'ro' in opts, 'shared_capacity':not linux and 'apfs' in opts}
for line in run(['df', '-kP']).splitlines()[1:]:
    f = line.split(None, 5)
    if len(f) != 6: continue
    dev, size, used, free, percent, mount = f
    if not (dev.startswith('/dev/') or mount == '/') or mount.startswith(('/snap/', '/dev/', '/run/')): continue
    if not linux and mount.startswith('/System/Volumes/') and mount != '/System/Volumes/Data': continue
    try:
        volumes.append(dict(device=dev, mount=mount, total_mb=round(int(size)/1024, 1), used_mb=round(int(used)/1024, 1), free_mb=round(int(free)/1024, 1), pct=int(percent.rstrip('%')), **mount_info.get(mount, {'read_only':False,'shared_capacity':False})))
    except ValueError: pass
emit('volumes_json', volumes)
if linux:
    info = dict(re.findall(r'^(\w+):\s+(\d+)', read('/proc/meminfo'), re.M))
    for key, name in [('MemAvailable','mem_available_mb'), ('Cached','mem_cached_mb')]:
        if key in info: emit(name, round(int(info[key])/1024, 1))
    emit('mem_available_basis', 'MemAvailable')
    vm = dict(re.findall(r'^(\w+)\s+(\d+)', read('/proc/vmstat'), re.M))
    for key, name in [('pswpin','swap_in_bytes_total'), ('pswpout','swap_out_bytes_total')]:
        if key in vm: emit(name, int(vm[key])*os.sysconf('SC_PAGE_SIZE'))
    pressure = re.search(r'^some avg10=([\d.]+)', read('/proc/pressure/memory'), re.M)
    if pressure: emit('memory_stall_pct', float(pressure[1]))
    def cpus():
        return {f[0]: [int(x) for x in f[1:9]] for line in read('/proc/stat').splitlines() if (f:=line.split()) and re.fullmatch(r'cpu\d*', f[0])}
    a=cpus(); time.sleep(.2); b=cpus(); per_core=[]
    for name in sorted(b, key=lambda k: -1 if k=='cpu' else int(k[3:])):
        if name not in a: continue
        delta=[y-x for x,y in zip(a[name],b[name])]; total=sum(delta)
        if total <= 0 or min(delta)<0: continue
        if name=='cpu': emit('cpu_iowait_pct', round(100*delta[4]/total,1))
        else: per_core.append(round(100*(total-delta[3]-delta[4])/total,1))
    emit('cpu_per_core_json', per_core)
    freq=[]
    for f in glob.glob('/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq'):
        try: freq.append(float(read(f))/1000)
        except ValueError: pass
    if freq: emit('cpu_freq_mhz', round(sum(freq)/len(freq)))
    counts=[]
    for f in glob.glob('/sys/devices/system/cpu/cpu[0-9]*/thermal_throttle/core_throttle_count'):
        try: counts.append(int(read(f)))
        except ValueError: pass
    if counts: emit('thermal_throttle_total', sum(counts))
    disks={os.path.basename(d) for d in glob.glob('/sys/block/*') if not os.path.basename(d).startswith(('loop','ram','dm-','md','zram'))}
    rd=wr=0; found=False
    for line in read('/proc/diskstats').splitlines():
        f=line.split()
        if len(f)>9 and f[2] in disks:
            rd+=int(f[5])*512; wr+=int(f[9])*512; found=True
    if found: emit('disk_read_bytes_total',rd); emit('disk_write_bytes_total',wr)
    emit('boot_id', read('/proc/sys/kernel/random/boot_id'))
else:
    try:
        mm=json.loads(os.environ.get('FLEET_MACMON') or '{}')
    except ValueError:
        mm={}
    cores=[c for tier in mm.get('cpu_tiers',[]) for c in tier.get('cores',[])]
    if not cores:
        cores=mm.get('ecpu_cores',[])+mm.get('pcpu_cores',[])
    if cores:
        emit('cpu_per_core_json',[round(c['active_ratio']*100,1) if isinstance(c.get('active_ratio'),(int,float)) else None for c in cores])
        freqs=[c['freq_mhz'] for c in cores if isinstance(c.get('freq_mhz'),(int,float))]
        if freqs: emit('cpu_freq_mhz',round(sum(freqs)/len(freqs)))
    if isinstance(mm.get('gpu_freq_mhz'),(int,float)): emit('gpu_freq_mhz',mm['gpu_freq_mhz'])
    if isinstance(mm.get('gpu_active_ratio'),(int,float)) and 0 <= mm['gpu_active_ratio'] <= 1:
        emit('gpu_pct',round(mm['gpu_active_ratio']*100,1))
        emit('gpu_util_source','macmon active ratio')
    if isinstance(mm.get('gpu_mem_in_use'),(int,float)):
        emit('gpu_mem_used_mb',round(mm['gpu_mem_in_use']/1048576))
    vm=run(['vm_stat']); page=re.search(r'page size of (\d+)',vm); page=int(page[1]) if page else 16384
    counts={k:int(v) for k,v in re.findall(r'^([^:]+):\s+(\d+)\.', vm, re.M)}
    emit('mem_available_mb',round(sum(counts.get(k,0) for k in ['Pages free','Pages inactive','Pages speculative'])*page/1048576,1))
    emit('mem_available_basis','free + inactive + speculative estimate')
    emit('mem_cached_mb',round(counts.get('File-backed pages',0)*page/1048576,1))
    for k,n in [('Swapins','swap_in_bytes_total'),('Swapouts','swap_out_bytes_total')]:
        if k in counts: emit(n,counts[k]*page)
    level=run(['sysctl','-n','kern.memorystatus_vm_pressure_level']).strip()
    if level in ('1','2','4'): emit('memory_pressure',{'1':'normal','2':'warning','4':'critical'}[level])
    emit('boot_id',run(['sysctl','-n','kern.boottime']).strip())
    freq=run(['sysctl','-n','hw.cpufrequency']).strip()
    if freq.isdigit() and not cores: emit('cpu_freq_mhz',round(int(freq)/1000000))
    stats=run(['ioreg','-r','-c','IOBlockStorageDriver','-w0'])
    for label,name in [('Bytes (Read)','disk_read_bytes_total'),('Bytes (Write)','disk_write_bytes_total')]:
        values=re.findall('"'+re.escape(label)+r'"=(\d+)',stats)
        if values: emit(name,sum(map(int,values)))
if linux:
    for f in glob.glob('/sys/class/drm/card[0-9]*/device/pp_dpm_sclk'):
        m=re.search(r'(\d+)Mhz.*\*',read(f),re.I)
        if m: emit('gpu_freq_mhz',int(m[1])); break
    if shutil.which('nvidia-smi'):
        clock=run(['nvidia-smi','--query-gpu=clocks.current.graphics','--format=csv,noheader,nounits']).splitlines()
        if clock and clock[0].strip().isdigit(): emit('gpu_freq_mhz',int(clock[0].strip()))
backends=[]
if not linux: backends.append('Metal device' if platform.machine()=='arm64' or run(['sysctl','-n','hw.optional.arm64']).strip()=='1' else 'Intel GPU; runtime unverified')
if shutil.which('nvidia-smi'):
    backends.append('NVIDIA driver')
    apps=[]
    for line in run(['nvidia-smi','--query-compute-apps=pid,process_name,used_gpu_memory','--format=csv,noheader,nounits']).splitlines():
        f=[x.strip() for x in line.split(',')]
        if len(f)==3:
            try: apps.append(dict(pid=int(f[0]),name=os.path.basename(f[1]),gpu_mem_mb=float(f[2])))
            except ValueError: pass
    emit('gpu_processes_json',apps)
if os.path.exists('/dev/kfd'): backends.append('ROCm device interface')
if linux and glob.glob('/dev/dri/renderD*'): backends.append('DRM render device')
emit('accelerator_backends_json', backends)
FLEETPY
else
  emit extended_telemetry 0
fi
emit done 1
