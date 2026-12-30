#!/usr/bin/env python3
"""
thinkpad-tui — terminal panel for the ThinkPad L490 running Arch Linux.

Tabs
  1 System     brightness · volume · CPU profile · fan · battery · busiest programs · processor
  2 Bluetooth  paired devices and search for new ones   (bluetoothctl)
  3 Wi-Fi      saved networks and search for new ones   (NetworkManager)
  4 Desktop    wallpaper in labwc; only shown in a graphical session  (swaybg)
  5 Session    log out, power off, reboot and suspend, always asking first  (systemd)
  6 Storage    connected disks, their used and free space, and their files  (lsblk, udisks2)
The line under the tabs says which programs are using the microphone or the camera,
and the battery of the connected Bluetooth devices.

Dependencies:  brightnessctl  wireplumber  bluez  bluez-utils  networkmanager
Desktop:       swaybg
Session:       swaylock                → lock the screen before suspending
Storage:       udisks2                 → open and eject disks that are not mounted
               xdg-utils               → open files with their usual program
Optional:      power-profiles-daemon   → CPU profile without sudo
               qrencode                → share a Wi-Fi network as a QR code
               python-pillow (or imagemagick, or ffmpeg)   → preview pictures before choosing

The wallpaper is saved in ~/.config/thinkpad-tui/fondo.sh, and a line in labwc's
autostart sets it again at login. With several monitors, ←→ chooses whether the
picture is for all of them or just one. It can also be a folder: then fondo.sh stays
in the background and shows a different picture from it each day, panel open or not.

Fan: thinkpad_acpi ships with fan control disabled. To enable it:
    echo "options thinkpad_acpi fan_control=1" | sudo tee /etc/modprobe.d/thinkpad_acpi.conf
and reboot. Changing the level asks for sudo. If the CPU reaches 85 °C with a low
manual level, the panel tries to put the fan back on "auto".

Keys:  Tab / 1 to 6 tab   ↑↓ select   ←→ adjust or section   Enter connect
       m mute   p on/off   r search   q quit
       in Wi-Fi: s shares a saved network as a QR code
       in Desktop, choosing a picture: d uses the whole folder, one picture a day
       in Desktop and Storage: v switches the preview between blocks and letters
       in Storage: Enter opens the disk or the file, e ejects the disk
Environment: BTUI_STEP=5 (step in %)   BTUI_BACKLIGHT=intel_backlight
"""

import contextlib
import curses
import glob
import json
import locale
import os
import re
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

STEP = int(os.environ.get("BTUI_STEP", "5"))
BRIGHT_MIN = 1            # never 0 %: on the L490 that turns the panel off
FAN_SAFE_TEMP = 85        # °C from which the fan is forced back to auto
TABS = ("System", "Bluetooth", "Wi-Fi", "Desktop", "Session", "Storage")

G = dict(full="█", empty="█", empty_nc="░", spark="▁▂▃▄▅▆▇█", sig="▂▄▆█",
         spin="⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏", sel="▶", logo="◆", bolt="↯", dot="·", sep="─",
         on="●", off="○", bullet="•", box="┌┐└┘─│", ud="↑↓", lr="←→")
ASCII_G = dict(full="#", empty="-", empty_nc="-", spark="_.-=#", sig=".oO#",
               spin="|/-\\", sel=">", logo="*", bolt="+", dot="-", sep="-",
               on="*", off="o", bullet="*", box="++++-|", ud="^v", lr="<>")

ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


# ---------------------------------------------------------------- utilities

def run(*cmd, timeout=5, input=None):
    io = dict(input=input) if input is not None else dict(stdin=subprocess.DEVNULL)
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **io)
    except (OSError, subprocess.TimeoutExpired):
        return None


def ok(p):
    return p is not None and p.returncode == 0


def first_err(p, default="error"):
    if p is None:
        return default
    lines = (p.stderr or p.stdout or "").strip().splitlines()
    return (lines[0] if lines else default)[:80]


def read_str(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def read_int(path):
    try:
        return int(read_str(path))
    except (TypeError, ValueError):
        return None


def clamp(v, lo, hi):
    return max(lo, min(hi, int(round(v))))


def clean(text):
    """Strips control characters (an odd SSID must not break the screen)."""
    return "".join(c if c.isprintable() else "?" for c in text)


def step_choice(opts, cur, delta):
    i = opts.index(cur) if cur in opts else (-1 if delta > 0 else len(opts))
    j = max(0, min(len(opts) - 1, i + delta))
    return None if j == i else opts[j]


# ---------------------------------------------------------------- brightness

class Backlight:
    BASE = "/sys/class/backlight"

    def __init__(self):
        self.name = os.environ.get("BTUI_BACKLIGHT") or self._detect()
        self.pct = None

    def _detect(self):
        try:
            names = os.listdir(self.BASE)
        except OSError:
            return None
        names.sort(key=lambda n: (n.startswith("acpi_video"), n))
        return names[0] if names else None

    def _path(self, f):
        return os.path.join(self.BASE, self.name, f)

    def read(self):
        if not self.name:
            return
        cur, mx = read_int(self._path("brightness")), read_int(self._path("max_brightness"))
        self.pct = round(100 * cur / mx) if cur is not None and mx else None

    def set(self, pct):
        if not self.name:
            return "no display with adjustable brightness"
        pct = clamp(pct, BRIGHT_MIN, 100)
        err = None
        if shutil.which("brightnessctl"):
            p = run("brightnessctl", "-q", "-d", self.name, "set", f"{pct}%")
            if not ok(p):
                err = first_err(p)
        else:
            try:
                mx = read_int(self._path("max_brightness")) or 0
                with open(self._path("brightness"), "w") as f:
                    f.write(str(round(mx * pct / 100)))
            except OSError:
                err = "install brightnessctl:  sudo pacman -S brightnessctl"
        self.read()
        return err


# ---------------------------------------------------------------- volume

class Volume:
    def __init__(self):
        if shutil.which("wpctl"):
            self.kind, self.desc = "wpctl", "PipeWire · default output"
        elif shutil.which("pactl"):
            self.kind, self.desc = "pactl", "PulseAudio · default output"
        else:
            self.kind, self.desc = None, "install wireplumber (wpctl)"
        self.pct, self.muted = None, False

    def read(self):
        self.pct = None
        if self.kind == "wpctl":
            p = run("wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@")
            m = re.search(r"Volume:\s*([\d.]+)", p.stdout) if ok(p) else None
            if m:
                self.pct = round(float(m.group(1)) * 100)
                self.muted = "MUTED" in p.stdout
        elif self.kind == "pactl":
            p = run("pactl", "get-sink-volume", "@DEFAULT_SINK@")
            m = re.search(r"(\d+)%", p.stdout) if ok(p) else None
            if m:
                self.pct = int(m.group(1))
                q = run("pactl", "get-sink-mute", "@DEFAULT_SINK@")
                self.muted = ok(q) and "yes" in q.stdout

    def set(self, pct):
        pct = clamp(pct, 0, 100)
        if self.kind == "wpctl":
            p = run("wpctl", "set-volume", "-l", "1.0", "@DEFAULT_AUDIO_SINK@", f"{pct}%")
        elif self.kind == "pactl":
            p = run("pactl", "set-sink-volume", "@DEFAULT_SINK@", f"{pct}%")
        else:
            return "no volume control: sudo pacman -S wireplumber"
        self.read()
        return None if ok(p) else first_err(p)

    def toggle_mute(self):
        if self.kind == "wpctl":
            p = run("wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "toggle")
        elif self.kind == "pactl":
            p = run("pactl", "set-sink-mute", "@DEFAULT_SINK@", "toggle")
        else:
            return "no volume control"
        self.read()
        return None if ok(p) else first_err(p)


# ---------------------------------------------------------------- battery

def read_battery():
    base = "/sys/class/power_supply"
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return None
    bats, ac = [], None
    for n in names:
        p = os.path.join(base, n)
        typ = read_str(p + "/type")
        if typ == "Battery" and read_str(p + "/scope") != "Device":   # skip mice, etc.
            bats.append(p)
        elif typ == "Mains":
            ac = ac or read_str(p + "/online") == "1"
    if not bats:
        return None

    e_now = e_full = e_design = power = 0
    caps, states = [], []
    for p in bats:
        caps.append(read_int(p + "/capacity"))
        states.append(read_str(p + "/status") or "Unknown")
        en, ef, ed = (read_int(p + f) for f in ("/energy_now", "/energy_full", "/energy_full_design"))
        pw = read_int(p + "/power_now")
        if en is None:                       # batteries that report in µAh
            v = read_int(p + "/voltage_min_design") or read_int(p + "/voltage_now") or 0
            cn, cf, cd = (read_int(p + f) for f in ("/charge_now", "/charge_full", "/charge_full_design"))
            en, ef, ed = ((c or 0) * v // 1_000_000 for c in (cn, cf, cd))
            pw = (read_int(p + "/current_now") or 0) * (read_int(p + "/voltage_now") or 0) // 1_000_000
        e_now += en or 0
        e_full += ef or 0
        e_design += ed or 0
        power += abs(pw or 0)

    if len(bats) == 1 and caps[0] is not None:
        pct = caps[0]
    elif e_full:
        pct = round(100 * e_now / e_full)
    else:
        pct = round(sum(c or 0 for c in caps) / len(caps))

    if "Charging" in states:
        status = "Charging"
    elif "Discharging" in states:
        status = "Discharging"
    elif all(s == "Full" for s in states):
        status = "Full"
    else:
        status = states[0]

    hours = None
    if power > 0:
        if status == "Discharging":
            hours = e_now / power
        elif status == "Charging":
            hours = max(0, e_full - e_now) / power

    return dict(pct=clamp(pct, 0, 100), status=status, ac=bool(ac),
                watts=power / 1e6 if power else None, hours=hours,
                health=round(100 * e_full / e_design) if e_design else None)


# ---------------------------------------------------------------- processor

class CpuInfo:
    CPU = "/sys/devices/system/cpu"

    def __init__(self):
        self.model, self.cores = self._model()
        self.threads = os.cpu_count() or 1
        self.freq_files = sorted(
            glob.glob(self.CPU + "/cpu[0-9]*/cpufreq/scaling_cur_freq"),
            key=lambda p: int(re.search(r"cpu(\d+)/", p).group(1)))
        self.fmax = read_int(self.CPU + "/cpu0/cpufreq/cpuinfo_max_freq")
        self.temp_path, self.fan_path = self._sensors()
        self._prev = None
        self.usage = self.temp = self.fan = None
        self.freqs = []

    @staticmethod
    def _model():
        txt = read_str("/proc/cpuinfo") or ""
        m = re.search(r"^model name\s*:\s*(.+)$", txt, re.M)
        c = re.search(r"^cpu cores\s*:\s*(\d+)$", txt, re.M)
        name = "processor"
        if m:
            name = re.sub(r"\((?:R|TM)\)", "", m.group(1), flags=re.I)
            name = re.sub(r"\s*@.*$|\s+with\s.*$|\bCPU\b|\bProcessor\b", "", name)
            name = " ".join(name.split())
        return name, int(c.group(1)) if c else None

    @staticmethod
    def _sensors():
        temp = fallback = fan = None
        for d in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
            name = read_str(d + "/name")
            if name in ("coretemp", "k10temp", "zenpower") and not temp:
                temp = d + "/temp1_input"
                for lab in glob.glob(d + "/temp*_label"):
                    if read_str(lab) in ("Package id 0", "Tctl", "Tdie"):
                        temp = lab[:-len("label")] + "input"
                        break
            elif name == "thinkpad":
                if os.path.exists(d + "/fan1_input"):
                    fan = d + "/fan1_input"
                if os.path.exists(d + "/temp1_input"):
                    fallback = d + "/temp1_input"
        if not temp:
            for z in sorted(glob.glob("/sys/class/thermal/thermal_zone*")):
                if read_str(z + "/type") == "x86_pkg_temp":
                    temp = z + "/temp"
                    break
        return temp or fallback, fan

    def read(self):
        try:
            with open("/proc/stat") as f:
                vals = [int(x) for x in f.readline().split()[1:9]]
        except (OSError, ValueError):
            vals = None
        if vals and len(vals) >= 4:
            idle, total = vals[3] + (vals[4] if len(vals) > 4 else 0), sum(vals)
            if self._prev and total > self._prev[1]:
                di, dt = idle - self._prev[0], total - self._prev[1]
                self.usage = clamp(100 * (dt - di) / dt, 0, 100)
            self._prev = (idle, total)

        self.freqs = [f for f in (read_int(p) for p in self.freq_files) if f]
        if not self.freqs:
            mhz = re.findall(r"^cpu MHz\s*:\s*([\d.]+)", read_str("/proc/cpuinfo") or "", re.M)
            self.freqs = [int(float(x) * 1000) for x in mhz]
        if not self.fmax and self.freqs:
            self.fmax = max(self.freqs)

        t = read_int(self.temp_path) if self.temp_path else None
        self.temp = t / 1000 if t is not None else None
        self.fan = read_int(self.fan_path) if self.fan_path else None


# ---------------------------------------------------------------- busiest programs

INTERPRETER = re.compile(r"(python|perl|ruby|node|nodejs|electron|sh|bash|dash|zsh|fish)[\d.]*$")
SCRIPT_EXT = re.compile(r"\.(py|js|mjs|cjs|sh|pl|rb|asar)$")
VAGUE_NAMES = ("", ".", "app", "bin", "cli", "dist", "index", "main", "__main__", "resources")


def script_name(args):
    """Program an interpreter is running: 'python3 /opt/foo/main.py' → 'foo'."""
    for a in args[1:]:
        if a in ("-c", "-e"):               # code given on the command line: no file
            return None
        if a.startswith("-"):
            continue
        parts = a.split("/")
        while parts:
            name = SCRIPT_EXT.sub("", parts.pop())
            if name not in VAGUE_NAMES:
                return name
        return None
    return None


class TopApps:
    """Programs using the most CPU, adding up all the processes of each one.

    It is only a hint about battery use: the screen, the GPU and the radios are not
    counted, and neither are processes that start and end between two samples.
    """
    COUNT = 3
    EVERY = 3                 # seconds between samples
    STALE = 10                # after a longer gap (another tab, suspend) start over

    def __init__(self):
        self.top = None       # [(name, % of the whole processor)], None while measuring
        self.due = 0.0
        self._at, self._prev = None, {}
        self._capacity = os.sysconf("SC_CLK_TCK") * (os.cpu_count() or 1)   # ticks per second

    @staticmethod
    def _scan():
        """{pid: (start time, parent, is kernel thread, CPU ticks, short name)}"""
        procs = {}
        for pid in filter(str.isdigit, os.listdir("/proc")):
            try:
                with open(f"/proc/{pid}/stat", errors="replace") as f:
                    head, _, tail = f.read().rpartition(")")
            except OSError:                 # it has just ended
                continue
            v = tail.split()
            procs[int(pid)] = (v[19], int(v[1]), bool(int(v[6]) & 0x200000),
                               int(v[11]) + int(v[12]), head.partition("(")[2])
        return procs

    @classmethod
    def _name(cls, pid, procs):
        _, parent, kernel, _, comm = procs[pid]
        if kernel:
            return "kernel"
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                args = os.fsdecode(f.read()).split("\0")[:-1]
        except OSError:
            args = []
        try:
            exe = os.path.basename(os.readlink(f"/proc/{pid}/exe")).removesuffix(" (deleted)")
        except OSError:                     # another user's process; comm is cut at 15 letters
            exe = os.path.basename(args[0]) if args else ""
            if not exe.startswith(comm):
                exe = comm
        if INTERPRETER.match(exe):
            if parent in procs and any("--type=" in a for a in args):
                return cls._name(parent, procs)      # Electron helper: the app is its parent
            return script_name(args) or exe
        return exe

    def read(self):
        now = time.monotonic()
        if now < self.due:
            return
        procs = self._scan()
        elapsed = now - self._at if self._at is not None else None
        if elapsed is None or elapsed > self.STALE:
            self.top, self.due = None, now + 1
        else:
            used = {}
            for pid, (start, _, _, ticks, _) in procs.items():
                delta = ticks - self._prev.get((pid, start), 0)
                if delta > 0:
                    name = clean(self._name(pid, procs))
                    used[name] = used.get(name, 0) + delta
            pcts = [(n, 100 * d / (elapsed * self._capacity)) for n, d in used.items()]
            pcts = [(n, p) for n, p in pcts if p >= 0.05]        # the rest would show as 0.0 %
            self.top = sorted(pcts, key=lambda a: (-a[1], a[0]))[:self.COUNT]
            self.due = now + self.EVERY
        self._at = now
        self._prev = {(pid, p[0]): p[3] for pid, p in procs.items()}


# ---------------------------------------------------------------- microphone and camera

class InUse:
    """Programs that are using the microphone or the camera right now."""
    EVERY = 3                 # seconds between checks
    SERVERS = {"pipewire", "wireplumber", "pulseaudio"}      # they open the devices for others

    def __init__(self):
        self.mic, self.cam = [], []
        self.refreshing = False

    def refresh(self):
        mic, cam = self._pipewire()
        direct_mic, direct_cam = self._alsa_pids(), self._video_pids()
        if direct_mic or direct_cam:
            procs = TopApps._scan()
            for pids, names in ((direct_mic, mic), (direct_cam, cam)):
                names += [TopApps._name(p, procs) for p in pids if p in procs]
        self.mic, self.cam = self._unique(mic), self._unique(cam)

    @classmethod
    def _unique(cls, names):
        found = {}
        for n in names:
            if n not in cls.SERVERS:
                found.setdefault(n.casefold(), clean(n))
        return sorted(found.values(), key=str.casefold)

    @staticmethod
    def _pipewire():
        """Follows the live links from a microphone or camera to the program at the other end.
        Links from a speaker (recording what is playing) or a shared screen do not count."""
        p = run("pw-dump", timeout=4)
        try:
            objs = json.loads(p.stdout) if ok(p) else []
        except ValueError:
            objs = []
        nodes, links = {}, set()
        for o in objs:
            info = o.get("info") or {}
            if o.get("type") == "PipeWire:Interface:Node":
                nodes[o["id"]] = (info.get("state"), info.get("props") or {})
            elif o.get("type") == "PipeWire:Interface:Link":
                links.add((info.get("output-node-id"), info.get("input-node-id")))
        mic, cam = [], []
        for src, dst in links:
            if src not in nodes or dst not in nodes or nodes[dst][0] != "running":
                continue
            a, b = nodes[src][1], nodes[dst][1]
            if b.get("stream.monitor"):             # level meters, as in pavucontrol
                continue
            cls = a.get("media.class", "")
            if cls.startswith("Audio/Source"):
                names = mic
            elif cls.startswith("Video/Source") and a.get("device.api") in ("v4l2", "libcamera"):
                names = cam
            else:
                continue
            name = str(b.get("application.name") or b.get("application.process.binary")
                       or b.get("node.name") or "unknown program")
            m = re.fullmatch(r"PipeWire ALSA \[(.+)\]", name)
            names.append(m.group(1) if m else name.removesuffix(" input"))    # "Chromium input"
        return mic, cam

    @staticmethod
    def _alsa_pids():
        """Programs recording straight from the sound card, without PipeWire."""
        pids = set()
        for f in glob.glob("/proc/asound/card*/pcm*c/sub*/status"):
            txt = read_str(f) or ""
            m = re.search(r"^owner_pid\s*:\s*(\d+)", txt, re.M)
            if m and "RUNNING" in txt:
                # the kernel gives the thread; the program is its thread group
                g = re.search(r"^Tgid:\s*(\d+)", read_str(f"/proc/{m.group(1)}/status") or "", re.M)
                pids.add(int(g.group(1) if g else m.group(1)))
        return pids

    @staticmethod
    def _video_pids():
        """Programs with a camera open. Only this user's can be seen."""
        # Going through every open file is slow; the kernel counts how many hold the driver.
        # A camera whose driver does not say is taken as possibly open.
        if not any(read_int(f"/sys/class/video4linux/{os.path.basename(d)}/device/driver/module/refcnt") != 0
                   for d in glob.glob("/dev/video*")):
            return set()
        pids = set()
        for fd in glob.iglob("/proc/[0-9]*/fd/*"):
            try:
                if os.readlink(fd).startswith("/dev/video"):
                    pids.add(int(fd.split("/")[2]))
            except OSError:
                continue
        return pids


# ---------------------------------------------------------------- root writes

def write_sysfs(files, value, suspend):
    """Writes to sysfs/proc; without permission it uses sudo tee.
    suspend=None → sudo -n (no prompt, for automatic actions)."""
    try:
        for f in files:
            with open(f, "w") as fh:
                fh.write(value)
        return None
    except PermissionError:
        pass
    except OSError as e:
        return f"could not write: {e.strerror}"
    if not shutil.which("sudo"):
        return "no permission: run as root"
    if suspend is None:
        p = run("sudo", "-n", "tee", *files, input=value)
        return None if ok(p) else "no permission (sudo asks for a password)"
    try:
        with suspend():
            p = subprocess.run(["sudo", "tee", *files], input=value, text=True,
                               stdout=subprocess.DEVNULL)
    except KeyboardInterrupt:
        return "canceled"
    except OSError as e:
        return str(e)
    return None if p.returncode == 0 else "sudo failed or was canceled"


# ---------------------------------------------------------------- fan

FAN_HINT = "fan control disabled: enable fan_control=1 (see the top of the script)"


class Fan:
    PATH = "/proc/acpi/ibm/fan"
    OPTIONS = ["auto", "1", "2", "3", "4", "5", "6", "7", "full-speed"]
    LABELS = {"auto": "auto", "full-speed": "max"}

    def __init__(self):
        self.present = os.path.exists(self.PATH)
        self.level = self.speed = None
        self.controllable = False

    def read(self):
        txt = read_str(self.PATH) if self.present else None
        if not txt:
            return
        sp = re.search(r"^speed:\s*(\d+)", txt, re.M)
        lv = re.search(r"^level:\s*(\S+)", txt, re.M)
        self.speed = int(sp.group(1)) if sp else None
        lvl = lv.group(1) if lv else None
        self.level = "full-speed" if lvl == "disengaged" else lvl
        self.controllable = "commands:" in txt      # only present with fan_control=1

    def set(self, level, suspend):
        if not self.controllable:
            return FAN_HINT
        err = write_sysfs([self.PATH], f"level {level}", suspend)
        self.read()
        return err


# ---------------------------------------------------------------- CPU profile

ORDER = ["power-saver", "low-power", "power", "quiet", "cool", "powersave",
         "balance_power", "balanced", "balance_performance",
         "balanced-performance", "schedutil", "ondemand", "conservative",
         "userspace", "performance"]

LABELS = {
    "power-saver": "saver", "low-power": "saver", "quiet": "quiet",
    "cool": "cool", "balanced": "balanced", "balanced-performance": "bal+",
    "performance": "performance",
    "power": "max saver", "balance_power": "saver",
    "balance_performance": "balanced",
}


def order_key(o):
    return ORDER.index(o) if o in ORDER else len(ORDER) // 2


class PPD:
    desc = "via power-profiles-daemon"

    def __init__(self):
        p = run("powerprofilesctl", "list")
        found = re.findall(r"^\s*\*?\s*([A-Za-z][\w-]*):\s*$",
                           p.stdout if ok(p) else "", re.M)
        self.options = sorted(set(found), key=order_key)
        self.cur = None

    @staticmethod
    def available():
        return bool(shutil.which("powerprofilesctl")) and ok(run("powerprofilesctl", "get"))

    def read(self):
        p = run("powerprofilesctl", "get")
        self.cur = p.stdout.strip() if ok(p) else None

    def set(self, opt, suspend):
        p = run("powerprofilesctl", "set", opt)
        self.read()
        return None if ok(p) else first_err(p)


class Sysfs:
    def __init__(self, desc, files, options, pre=None):
        self.desc, self.files, self.options, self.pre = desc, files, options, pre
        self.cur = None

    def read(self):
        self.cur = read_str(self.files[0])

    def set(self, opt, suspend):
        err = self.pre(opt, suspend) if self.pre else None
        if not err:
            err = write_sysfs(self.files, opt, suspend)
        self.read()
        return err


def detect_profile():
    if PPD.available():
        return PPD()

    pp = "/sys/firmware/acpi/platform_profile"
    choices = read_str(pp + "_choices")
    if read_str(pp) and choices:
        return Sysfs("via platform_profile (ACPI) · asks for sudo", [pp],
                     sorted(choices.split(), key=order_key))

    cpu = "/sys/devices/system/cpu"
    drv = read_str(cpu + "/cpu0/cpufreq/scaling_driver") or "cpufreq"
    epp = sorted(glob.glob(cpu + "/cpu[0-9]*/cpufreq/energy_performance_preference"))
    gov = sorted(glob.glob(cpu + "/cpu[0-9]*/cpufreq/scaling_governor"))

    if epp:
        av = (read_str(os.path.dirname(epp[0]) + "/energy_performance_available_preferences") or "").split()
        av = sorted((a for a in av if a != "default"), key=order_key)
        if av:
            def pre(opt, suspend):
                if gov and opt != "performance" and read_str(gov[0]) == "performance":
                    return write_sysfs(gov, "powersave", suspend)
                return None
            return Sysfs(f"via {drv} EPP · asks for sudo", epp, av, pre)

    if gov:
        av = (read_str(cpu + "/cpu0/cpufreq/scaling_available_governors") or "").split()
        if av:
            return Sysfs(f"via {drv} governor · asks for sudo", gov, sorted(av, key=order_key))
    return None


# ---------------------------------------------------------------- Bluetooth

BT_DEV = re.compile(r"^Device\s+([0-9A-Fa-f:]{17})[ \t]*(.*)$", re.M)
BT_KINDS = {
    "audio-headset": "headphones", "audio-headphones": "headphones",
    "audio-card": "speaker", "input-mouse": "mouse", "input-keyboard": "keyboard",
    "input-gaming": "gamepad", "input-tablet": "tablet", "phone": "phone",
    "computer": "computer", "video-display": "display",
    "multimedia-player": "player",
}
BT_ERRORS = (
    ("page-timeout", "no response: is it on and nearby?"),
    ("not available", "not available: is it on and nearby?"),
    ("authenticationfailed", "could not pair (does it need a PIN?)"),
    ("authenticationcanceled", "pairing canceled"),
    ("authenticationrejected", "the device rejected the pairing"),
    ("blocked", "blocked by rfkill"),
    ("not ready", "Bluetooth is off"),
    ("profile-unavailable", "no compatible profile (is wireplumber missing?)"),
)


def bt_error(out):
    low = out.lower()
    for k, v in BT_ERRORS:
        if k in low:
            return v
    lines = [l.strip() for l in out.splitlines()
             if l.strip() and not l.startswith(("Attempting", "Agent", "[CHG]", "[NEW]", "[DEL]"))]
    return (lines[-1] if lines else "error")[:80]


class Bluetooth:
    def __init__(self):
        self.available = bool(shutil.which("bluetoothctl"))
        self.error = None if self.available else "install bluez-utils:  sudo pacman -S bluez bluez-utils"
        self.powered = None
        self.paired, self.found, self.hidden = [], [], 0
        self.refreshing = False
        self._info = {}
        self._scan = None

    def _ctl(self, *args, timeout=5):
        p = run("bluetoothctl", *args, timeout=timeout)
        return None if p is None else ANSI.sub("", (p.stdout or "") + (p.stderr or ""))

    def _devices(self, *filt):
        out = self._ctl("devices", *filt) or ""
        return [(m.upper(), clean(n.strip())) for m, n in BT_DEV.findall(out)]

    @property
    def scanning(self):
        return self._scan is not None and self._scan.poll() is None

    def refresh(self):
        if not self.available:
            return
        show = self._ctl("show", timeout=4)
        if show is None:
            self.error, self.powered = "bluetooth is not responding:  sudo systemctl enable --now bluetooth", None
            return
        if "Controller" not in show:
            self.error, self.powered = "no Bluetooth adapter found", None
            return
        self.error = None
        self.powered = bool(re.search(r"Powered:\s*yes", show))

        paired = self._devices("Paired")
        connected = {m for m, _ in self._devices("Connected")}
        items = []
        for mac, name in paired:
            info = self._info.get(mac)
            if info is None or mac in connected:
                txt = self._ctl("info", mac) or ""
                icon = re.search(r"Icon:\s*(\S+)", txt)
                bat = re.search(r"Battery Percentage:.*\((\d+)\)", txt)
                info = dict(kind=BT_KINDS.get(icon.group(1), "") if icon else "",
                            battery=int(bat.group(1)) if bat else self._kernel_battery(mac))
                self._info[mac] = info
            items.append(dict(mac=mac, name=name or mac, connected=mac in connected,
                              kind=info["kind"],
                              battery=info["battery"] if mac in connected else None))
        items.sort(key=lambda d: (not d["connected"], d["name"].lower()))

        known = {d["mac"] for d in items}
        found, hidden = [], 0
        for mac, name in self._devices():
            if mac in known:
                continue
            if not name or name.replace("-", ":").upper() == mac:
                hidden += 1             # unnamed: almost always BLE beacons
                continue
            found.append(dict(mac=mac, name=name))
        found.sort(key=lambda d: d["name"].lower())
        self.paired, self.found, self.hidden = items, found, hidden

    @staticmethod
    def _kernel_battery(mac):
        """Some mice and keyboards report it to the kernel and not to BlueZ."""
        for d in glob.glob(f"/sys/class/power_supply/*{mac.lower()}*"):
            pct = read_int(d + "/capacity")
            if pct is not None:
                return pct
        return None

    def batteries(self):
        """[(name, %)] of the connected devices that report it, lowest first."""
        if self.error or not self.powered:
            return []
        return sorted(((d["name"], d["battery"]) for d in self.paired if d["battery"] is not None),
                      key=lambda b: (b[1], b[0]))

    def start_scan(self, secs=20):
        if self.scanning or not self.powered:
            return
        try:
            self._scan = subprocess.Popen(
                ["bluetoothctl", "--timeout", str(secs), "scan", "on"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            self._scan = None

    def stop_scan(self):
        if self.scanning:
            self._scan.terminate()
            try:
                self._scan.wait(2)
            except subprocess.TimeoutExpired:
                self._scan.kill()

    @staticmethod
    def _result(out, ok_words):
        if out is None:
            return "bluetoothctl did not respond (timed out)"
        return None if any(w in out for w in ok_words) else bt_error(out)

    def connect(self, mac):
        return self._result(self._ctl("connect", mac, timeout=30), ("Connection successful",))

    def disconnect(self, mac):
        return self._result(self._ctl("disconnect", mac, timeout=15), ("Successful",))

    def pair(self, mac):
        self.stop_scan()
        out = self._ctl("--agent", "NoInputNoOutput", "pair", mac, timeout=45)
        err = self._result(out, ("Pairing successful", "AlreadyExists"))
        if err:
            return err
        self._ctl("trust", mac)
        self._info.pop(mac, None)
        return self.connect(mac)

    def set_power(self, on):
        if on and shutil.which("rfkill"):
            run("rfkill", "unblock", "bluetooth")
        return self._result(self._ctl("power", "on" if on else "off", timeout=8), ("succeeded",))


# ---------------------------------------------------------------- Wi-Fi

WIFI_ERRORS = (
    ("secrets were required", "wrong password"),
    ("property is invalid", "invalid password (at least 8 characters)"),
    ("no network with ssid", "the network is no longer in range"),
    ("not authorized", "no permission (polkit)"),
    ("insufficient privileges", "no permission (polkit)"),
    ("timeout", "timed out"),
)


def nm_fields(line):
    """Splits an `nmcli -t` line, honoring escaped ':'."""
    return [clean(p.replace("\\:", ":").replace("\\\\", "\\"))
            for p in re.split(r"(?<!\\):", line)]


def wifi_qr_text(ssid, kind, password="", hidden=False):
    """The text that phones understand as "join this network"."""
    esc = lambda v: re.sub(r'([\\;,:"])', r"\\\1", v)
    return f"WIFI:T:{kind};S:{esc(ssid)};" + (f"P:{esc(password)};" if password else "") \
        + ("H:true;" if hidden else "") + ";"


def qr_matrix(text):
    """QR code as rows of booleans (True = dark), without margin. None if it fails."""
    # Through stdin: as an argument, the password would show in the process list.
    p = run("qrencode", "-t", "ASCII", "-m", "0", "-l", "L", "-8", "-o", "-", input=text)
    if not ok(p):
        return None
    rows = [l for l in p.stdout.split("\n") if l]
    return [[c == "#" for c in l.ljust(2 * len(rows))[::2]] for l in rows] or None


class Wifi:
    def __init__(self):
        self.available = bool(shutil.which("nmcli"))
        self.error = None if self.available else "install NetworkManager:  sudo pacman -S networkmanager"
        self.enabled = self.iface = self.active = self.ip = None
        self.saved, self.found = [], []
        self.refreshing = self.scanning = False

    def _nm(self, *args, timeout=8):
        return run("nmcli", *args, timeout=timeout)

    def refresh(self):
        if not self.available:
            return
        p = self._nm("radio", "wifi")
        if not ok(p):
            self.error = "NetworkManager is not responding:  sudo systemctl enable --now NetworkManager"
            return
        self.error = None
        self.enabled = p.stdout.strip() == "enabled"

        iface = active = ip = None
        p = self._nm("-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device")
        for line in p.stdout.splitlines() if ok(p) else []:
            f = nm_fields(line)
            if len(f) >= 4 and f[1] == "wifi":
                iface, active = f[0], (f[3] if f[3] and f[3] != "--" else None)
                break
        if iface and active:
            p = self._nm("-g", "IP4.ADDRESS", "device", "show", iface)
            if ok(p) and p.stdout.strip():
                ip = p.stdout.strip().split("|")[0].strip().split("/")[0]

        nets = {}
        p = self._nm("-t", "-f", "IN-USE,SSID,SIGNAL,SECURITY", "device", "wifi", "list", "--rescan", "no")
        for line in p.stdout.splitlines() if ok(p) else []:
            f = nm_fields(line)
            if len(f) < 4 or not f[1]:
                continue
            sig = int(f[2]) if f[2].isdigit() else 0
            if f[1] not in nets or sig > nets[f[1]]["signal"]:
                nets[f[1]] = dict(ssid=f[1], signal=sig,
                                  security="" if f[3] in ("", "--") else f[3])

        saved = []
        p = self._nm("-t", "-f", "NAME,UUID,TYPE,ACTIVE", "connection", "show")
        for line in p.stdout.splitlines() if ok(p) else []:
            f = nm_fields(line)
            if len(f) >= 4 and f[2] in ("802-11-wireless", "wifi"):
                net = nets.get(f[0])
                saved.append(dict(name=f[0], uuid=f[1], active=f[3] == "yes",
                                  signal=net["signal"] if net else None,
                                  security=net["security"] if net else ""))
        saved.sort(key=lambda d: (not d["active"], d["signal"] is None,
                                  -(d["signal"] or 0), d["name"].lower()))
        names = {d["name"] for d in saved}
        self.iface, self.active, self.ip = iface, active, ip
        self.saved = saved
        self.found = sorted((n for n in nets.values() if n["ssid"] not in names),
                            key=lambda n: -n["signal"])

    def rescan(self):
        self.scanning = True
        try:
            self._nm("device", "wifi", "rescan", timeout=15)
            self.refresh()
        finally:
            self.scanning = False

    @staticmethod
    def _result(p):
        if p is None:
            return "nmcli did not respond (timed out)"
        if p.returncode == 0:
            return None
        low = ((p.stderr or "") + (p.stdout or "")).lower()
        for k, v in WIFI_ERRORS:
            if k in low:
                return v
        return first_err(p)

    def connect_saved(self, uuid):
        return self._result(self._nm("--wait", "30", "connection", "up", "uuid", uuid, timeout=40))

    def disconnect(self, uuid):
        return self._result(self._nm("connection", "down", "uuid", uuid, timeout=15))

    def connect_new(self, ssid, password=None):
        args = ["--wait", "30", "device", "wifi", "connect", ssid]
        if password:
            args += ["password", password]
        if self.iface:
            args += ["ifname", self.iface]
        return self._result(self._nm(*args, timeout=40))

    def share(self, uuid):
        """→ (error, {ssid, password, rows}) of a saved network, to show it as a QR code."""
        if not shutil.which("qrencode"):
            return "qrencode is missing:  sudo pacman -S qrencode", None
        sec = "802-11-wireless-security."
        p = self._nm("-s", "-t", "-m", "multiline", "-e", "no", "-f",
                     f"802-11-wireless.ssid,802-11-wireless.hidden,{sec}key-mgmt,{sec}psk,{sec}wep-key0",
                     "connection", "show", "uuid", uuid)
        if not ok(p):
            return self._result(p), None
        f = dict(l.split(":", 1) for l in p.stdout.split("\n") if ":" in l)
        ssid, mgmt = f.get("802-11-wireless.ssid", ""), f.get(sec + "key-mgmt", "")
        psk, wep = f.get(sec + "psk", ""), f.get(sec + "wep-key0", "")
        if mgmt in ("wpa-psk", "sae"):
            kind, password = "WPA", psk
        elif mgmt == "none":
            kind, password = "WEP", wep
        elif mgmt in ("", "owe"):
            kind, password = "nopass", ""
        else:
            return "enterprise networks (802.1X) cannot be shared with a QR code", None
        if kind != "nopass" and not password:
            return "NetworkManager did not give the password of this network", None
        rows = qr_matrix(wifi_qr_text(ssid, kind, password, f.get("802-11-wireless.hidden") == "yes"))
        if not rows:
            return "qrencode could not make the QR code", None
        return None, dict(ssid=clean(ssid), password=clean(password), rows=rows)

    def set_radio(self, on):
        if on and shutil.which("rfkill"):
            run("rfkill", "unblock", "wifi")
        return self._result(self._nm("radio", "wifi", "on" if on else "off"))


# ---------------------------------------------------------------- colors

HAS_COLOR = False
HAS256 = False
DEFAULT_BG = -1
_pairs = {}

THEME = {            # (256 colors, 8 colors)
    "accent": (213, curses.COLOR_MAGENTA),
    "text":   (252, curses.COLOR_WHITE),
    "dim":    (244, curses.COLOR_WHITE),
    "empty":  (237, curses.COLOR_WHITE),
    "green":  (114, curses.COLOR_GREEN),
    "yellow": (221, curses.COLOR_YELLOW),
    "red":    (203, curses.COLOR_RED),
    "cyan":   (117, curses.COLOR_CYAN),
}

PALETTES = {
    "bright": ([130, 136, 172, 178, 214, 220, 221, 227, 228, 229], [curses.COLOR_YELLOW]),
    "vol":    ([25, 26, 32, 33, 39, 45, 51, 87, 123, 159], [curses.COLOR_CYAN]),
    "prof":   ([114, 150, 186, 222, 216, 210, 203],
               [curses.COLOR_GREEN, curses.COLOR_YELLOW, curses.COLOR_RED]),
    "freq":   ([61, 62, 63, 99, 105, 141, 147, 177, 183, 219], [curses.COLOR_MAGENTA]),
}


def init_colors():
    global HAS_COLOR, HAS256, DEFAULT_BG
    if not curses.has_colors():
        return
    curses.start_color()
    try:
        curses.use_default_colors()
        DEFAULT_BG = -1
    except curses.error:
        DEFAULT_BG = curses.COLOR_BLACK
    HAS_COLOR = True
    HAS256 = curses.COLORS >= 256


def color(fg, bg=None):
    if not HAS_COLOR:
        return 0
    key = (fg, DEFAULT_BG if bg is None else bg)
    if key not in _pairs:
        n = len(_pairs) + 1
        if n >= min(256, curses.COLOR_PAIRS):
            return 0
        try:
            curses.init_pair(n, *key)
        except curses.error:
            return 0
        _pairs[key] = n
    return curses.color_pair(_pairs[key])


def C(name):
    c256, c8 = THEME[name]
    if HAS256:
        return color(c256)
    attr = color(c8)
    return attr | curses.A_DIM if name in ("dim", "empty") else attr


def palette(name):
    p256, p8 = PALETTES[name]
    return p256 if HAS256 else p8


def title_attr(active=False):
    if HAS256:
        c = color(62, 231) if active else color(231, 62)
    elif active:
        c = color(curses.COLOR_MAGENTA, curses.COLOR_WHITE)
    else:
        c = color(curses.COLOR_WHITE, curses.COLOR_MAGENTA)
    return c | curses.A_BOLD


def spinner():
    sp = G["spin"]
    return sp[int(time.time() * 10) % len(sp)]


# ---------------------------------------------------------------- drawing: parts

def put(scr, y, x, text, attr=0):
    h, w = scr.getmaxyx()
    if not (0 <= y < h and 0 <= x < w):
        return 0
    text = text[:max(0, w - x - 1)]
    try:
        scr.addstr(y, x, text, attr)
    except curses.error:
        pass
    return len(text)


def bar(scr, y, x, width, pct, pal, solid=None):
    filled = clamp(width * pct / 100, 0, width)
    empty = G["empty"] if HAS_COLOR else G["empty_nc"]
    for i in range(width):
        if i < filled:
            attr = solid if solid is not None else color(pal[min(len(pal) - 1, i * len(pal) // width)])
            put(scr, y, x + i, G["full"], attr)
        else:
            put(scr, y, x + i, empty, C("empty"))


def signal_bars(scr, y, x, signal):
    chars = G["sig"]
    if signal is None:
        n, col = 0, "empty"
    else:
        n = 4 if signal >= 75 else 3 if signal >= 50 else 2 if signal >= 25 else 1
        col = "green" if n >= 3 else "yellow" if n == 2 else "red"
    for i, ch in enumerate(chars):
        put(scr, y, x + i, ch, C(col) if i < n else C("empty"))


def fmt_hours(h):
    m = int(round(h * 60))
    return f"{m // 60} h {m % 60:02d} min"


def help_bar(scr, h, items):
    x = 1
    for k, d in items:
        x += put(scr, h - 1, x, f" {k} ", C("accent") | curses.A_REVERSE | curses.A_BOLD)
        x += put(scr, h - 1, x, f" {d}  ", C("dim"))


def geometry(w):
    xl = 4
    xb = xl + 11
    barw = max(10, min(50, w - xb - 16))
    return xl, xb, barw, xb + barw + 2


# ---------------------------------------------------------------- System tab

def system_rows(h):
    return 4 if h >= 23 else 3          # the fan row only if it fits


def draw_system(scr, s, h, w):
    xl, xb, barw, xp = geometry(w)
    hint = C("dim")

    def label(y, i, text):
        sel = i == s.sel
        put(scr, y, 2, G["sel"] if sel else " ", C("accent") | curses.A_BOLD)
        put(scr, y, xl, text, (C("accent") | curses.A_BOLD) if sel else C("text"))

    # brightness
    y = 2
    label(y, 0, "Brightness")
    if s.bl.pct is None:
        put(scr, y, xb, "not available", hint)
        put(scr, y + 1, xb, "nothing in /sys/class/backlight", hint)
    else:
        pal = palette("bright")
        bar(scr, y, xb, barw, s.bl.pct, pal)
        put(scr, y, xp, f"{s.bl.pct:3d}%", color(pal[-1]) | curses.A_BOLD)
        put(scr, y + 1, xb, s.bl.name, hint)

    # volume
    y = 5
    label(y, 1, "Volume")
    if s.vol.pct is None:
        put(scr, y, xb, "not available", hint)
    else:
        pal = palette("vol")
        bar(scr, y, xb, barw, s.vol.pct, pal, solid=C("dim") if s.vol.muted else None)
        if s.vol.muted:
            put(scr, y, xp, "MUTE", C("red") | curses.A_BOLD)
        else:
            put(scr, y, xp, f"{s.vol.pct:3d}%", color(pal[-1]) | curses.A_BOLD)
    put(scr, y + 1, xb, s.vol.desc, hint)

    # CPU profile
    y = 8
    label(y, 2, "CPU")
    pr = s.prof
    if not pr or not pr.options:
        put(scr, y, xb, "no control", hint)
        put(scr, y + 1, xb, "sudo pacman -S power-profiles-daemon", hint)
    else:
        pal, n, x = palette("prof"), len(pr.options), xb
        for i, o in enumerate(pr.options):
            c = pal[round(i * (len(pal) - 1) / (n - 1))] if n > 1 else pal[len(pal) // 2]
            txt = f" {LABELS.get(o, o)} "
            attr = color(c) | curses.A_REVERSE | curses.A_BOLD if o == pr.cur else hint
            x += put(scr, y, x, txt, attr) + 1
        if pr.cur and pr.cur not in pr.options:
            put(scr, y, x, f"({pr.cur})", hint)
        put(scr, y + 1, xb, pr.desc, hint)

    # battery
    put(scr, 10, 2, G["sep"] * (w - 4), C("empty"))
    y = 11
    put(scr, y, xl, "Battery", C("text"))
    b = s.bat
    if not b:
        put(scr, y, xb, "no battery detected", hint)
    else:
        lvl = "green" if b["pct"] >= 50 or b["status"] == "Charging" else "yellow" if b["pct"] >= 20 else "red"
        battr = C(lvl)
        bar(scr, y, xb, barw, b["pct"], None, solid=battr)
        put(scr, y, xp, f"{b['pct']:3d}%", battr | curses.A_BOLD)
        st = {"Charging": (f"{G['bolt']} charging", "green"),
              "Discharging": ("discharging", "yellow" if b["pct"] >= 20 else "red"),
              "Full": ("full", "green"),
              "Not charging": ("not charging", "cyan")}.get(b["status"], (b["status"].lower(), "dim"))
        put(scr, y, xp + 6, st[0], C(st[1]))

        parts = []
        if b["watts"]:
            parts.append(f"{b['watts']:.1f} W")
        if b["hours"] is not None and b["hours"] < 48:
            parts.append(fmt_hours(b["hours"])
                         + (" left" if b["status"] == "Discharging" else " to full"))
        if b["health"]:
            parts.append(f"health {b['health']}%")
        parts.append("plugged in" if b["ac"] else "on battery")
        put(scr, y + 1, xb, f" {G['dot']} ".join(parts), hint)

    # busiest programs
    y = 13
    put(scr, y, xl, "Top CPU", hint)
    if not s.apps.top:
        put(scr, y, xb, "measuring…" if s.apps.top is None else "nothing busy", hint)
    else:
        x = xb
        for i, (name, pct) in enumerate(s.apps.top):
            sep = f" {G['dot']} " if i else ""
            name, val = name[:16], f" {pct:.1f}%"
            if x + len(sep + name + val) > w - 1:       # whole entries only
                break
            x += put(scr, y, x, sep, hint)
            x += put(scr, y, x, name, C("text"))
            x += put(scr, y, x, val, hint)

    if h < 23:
        return

    # processor
    cpu = s.cpu
    put(scr, 14, 2, G["sep"] * (w - 4), C("empty"))
    put(scr, 15, xl, "Processor", C("text"))
    x = xb + put(scr, 15, xb, cpu.model, C("text") | curses.A_BOLD)
    cores = f"{cpu.cores} cores / " if cpu.cores else ""
    put(scr, 15, x, f"  {cores}{cpu.threads} threads", hint)

    put(scr, 16, xl, "Usage", hint)
    if cpu.usage is None:
        put(scr, 16, xb, "measuring…", hint)
    else:
        pal = palette("prof")
        bar(scr, 16, xb, barw, cpu.usage, pal)
        lvl = pal[min(len(pal) - 1, cpu.usage * len(pal) // 101)]
        put(scr, 16, xp, f"{cpu.usage:3d}%", color(lvl) | curses.A_BOLD)

    put(scr, 17, xl, "Frequency", hint)
    put(scr, 18, xl, "Per thread", hint)
    if not cpu.freqs or not cpu.fmax:
        put(scr, 17, xb, "not available", hint)
    else:
        pal = palette("freq")
        avg = sum(cpu.freqs) / len(cpu.freqs)
        bar(scr, 17, xb, barw, 100 * avg / cpu.fmax, pal)
        x = xp + put(scr, 17, xp, f"{avg / 1e6:.1f} GHz", color(pal[-1]) | curses.A_BOLD)
        put(scr, 17, x + 1, f"max {cpu.fmax / 1e6:.1f}", hint)
        sp = G["spark"]
        for i, f in enumerate(cpu.freqs):
            r = min(1.0, f / cpu.fmax)
            put(scr, 18, xb + 2 * i, sp[round(r * (len(sp) - 1))],
                color(pal[round(r * (len(pal) - 1))]))

    put(scr, 19, xl, "Temp.", hint)
    if cpu.temp is None:
        put(scr, 19, xb, "no sensor", hint)
    else:
        t = cpu.temp
        tattr = C("green" if t < 60 else "yellow" if t < 80 else "red")
        bar(scr, 19, xb, barw, (t - 30) * 100 / 70, None, solid=tattr)
        put(scr, 19, xp, f"{t:.0f} °C", tattr | curses.A_BOLD)

    # fan (control)
    y = 20
    label(y, 3, "Fan")
    fan = s.fan
    rpm = fan.speed if fan.speed is not None else cpu.fan
    x = xb
    if fan.present and fan.level:
        pal = palette("prof")
        for i, o in enumerate(Fan.OPTIONS):
            base = C("cyan") if o == "auto" else color(pal[round((i - 1) * (len(pal) - 1) / 7)])
            if o == fan.level:
                attr = base | curses.A_REVERSE | curses.A_BOLD
            else:
                attr = hint if fan.controllable else C("empty")
            x += put(scr, y, x, f" {Fan.LABELS.get(o, o)} ", attr)
        if fan.level not in Fan.OPTIONS:
            x += put(scr, y, x + 1, f"(level {fan.level})", C("yellow")) + 1
    elif rpm is None:
        put(scr, y, x, "not available", hint)
    if rpm is not None:
        x += 1 + put(scr, y, x + 1, f"{rpm} rpm" if rpm else "stopped", hint)
    if fan.present and not fan.controllable:
        put(scr, y, x + 1, "· read-only", hint)


def keys_system(scr, s, ch, h):
    rows = system_rows(h)
    s.sel = min(s.sel, rows - 1)
    if ch in (curses.KEY_UP, "k"):
        s.sel = (s.sel - 1) % rows
        return
    if ch in (curses.KEY_DOWN, "j"):
        s.sel = (s.sel + 1) % rows
        return
    if ch == "m":
        report(s, s.vol.toggle_mute())
        return
    delta = -1 if ch in (curses.KEY_LEFT, "h", "-") else 1 if ch in (curses.KEY_RIGHT, "l", "+", "=") else 0
    if not delta:
        return
    suspend = lambda: suspended(scr)
    if s.sel == 0:
        report(s, s.bl.set(s.bl.pct + delta * STEP) if s.bl.pct is not None else "brightness not available")
    elif s.sel == 1:
        report(s, s.vol.set(s.vol.pct + delta * STEP) if s.vol.pct is not None else "volume not available")
    elif s.sel == 2:
        if not s.prof or not s.prof.options:
            report(s, "no profile control:  sudo pacman -S power-profiles-daemon")
        else:
            new = step_choice(s.prof.options, s.prof.cur, delta)
            if new:
                report(s, s.prof.set(new, suspend))
    elif s.sel == 3:
        if not s.fan.present:
            report(s, "no /proc/acpi/ibm/fan (is thinkpad_acpi loaded?)")
        elif not s.fan.controllable:
            report(s, FAN_HINT)
        else:
            new = step_choice(Fan.OPTIONS, s.fan.level, delta)
            if new:
                report(s, s.fan.set(new, suspend))


# ---------------------------------------------------------------- network tabs

def cur_index(v, items, keyf):
    """Keeps the selection by key even if the list is reordered."""
    sec = v["section"]
    k = v["key"][sec]
    for i, it in enumerate(items):
        if keyf(it) == k:
            v["idx"][sec] = i
            return i
    i = max(0, min(v["idx"][sec], len(items) - 1))
    v["idx"][sec] = i
    v["key"][sec] = keyf(items[i]) if items else None
    return i


def move_sel(v, items, keyf, delta):
    if not items:
        return
    i = max(0, min(len(items) - 1, cur_index(v, items, keyf) + delta))
    v["idx"][v["section"]] = i
    v["key"][v["section"]] = keyf(items[i])


def draw_header(scr, title, parts):
    x = 4 + put(scr, 2, 4, title, C("accent") | curses.A_BOLD) + 2
    for text, attr in parts:
        x += put(scr, 2, x, text, attr)


def draw_sections(scr, labels, active, extra=None):
    x = 4
    for i, lab in enumerate(labels):
        attr = (C("accent") | curses.A_REVERSE | curses.A_BOLD) if i == active else C("dim")
        x += put(scr, 4, x, f" {lab} ", attr) + 2
    if extra:
        put(scr, 4, x, *extra)


def draw_list(scr, h, items, sel, render, empty_text):
    y0, y1 = 6, h - 3
    if not items:
        put(scr, y0, 4, empty_text, C("dim"))
        return
    rows = y1 - y0 + 1
    top = max(0, min(sel - rows // 2, len(items) - rows))
    for n, it in enumerate(items[top:top + rows]):
        i = top + n
        y = y0 + n
        is_sel = i == sel
        put(scr, y, 2, G["sel"] if is_sel else " ", C("accent") | curses.A_BOLD)
        render(y, it, is_sel)
    if top > 0:
        put(scr, y0, scr.getmaxyx()[1] - 3, "▲" if G["sel"] == "▶" else "^", C("dim"))
    if top + rows < len(items):
        put(scr, y1, scr.getmaxyx()[1] - 3, "▼" if G["sel"] == "▶" else "v", C("dim"))


def bt_items(s):
    v = s.view[1]
    return s.bt.paired if v["section"] == 0 else s.bt.found


def draw_bt(scr, s, h, w):
    bt, v = s.bt, s.view[1]
    if bt.error:
        draw_header(scr, "Bluetooth", [(bt.error, C("red"))])
    elif bt.powered is None:
        draw_header(scr, "Bluetooth", [(f"{spinner()} reading…", C("dim"))])
    else:
        on = bt.powered
        n_conn = sum(d["connected"] for d in bt.paired)
        parts = [(f"{G['on']} on" if on else f"{G['off']} off", C("green") if on else C("dim"))]
        if on and n_conn:
            parts.append((f"  {G['dot']} {n_conn} connected", C("dim")))
        draw_header(scr, "Bluetooth", parts)

    extra = None
    if v["section"] == 1:
        if bt.scanning:
            extra = (f"{spinner()} searching…", C("cyan"))
        elif bt.hidden:
            extra = (f"+{bt.hidden} unnamed hidden", C("dim"))
    draw_sections(scr, [f"Paired ({len(bt.paired)})", "Find new"], v["section"], extra)

    items = bt_items(s)
    sel = cur_index(v, items, lambda d: d["mac"])
    col_status, col_bat, col_kind = w - 15, w - 20, w - 33
    namew = max(8, col_kind - 5)

    def render(y, d, is_sel):
        put(scr, y, 4, d["name"][:namew], (C("accent") | curses.A_BOLD) if is_sel else C("text"))
        if d.get("kind"):
            put(scr, y, col_kind, d["kind"][:12], C("dim"))
        if d.get("battery") is not None:
            b = d["battery"]
            put(scr, y, col_bat, f"{b:3d}%", C("green" if b >= 50 else "yellow" if b >= 20 else "red"))
        if d.get("connected"):
            put(scr, y, col_status, f"{G['on']} connected", C("green") | curses.A_BOLD)
        elif is_sel:
            put(scr, y, col_status, "Enter: connect" if v["section"] == 0 else "Enter: pair", C("dim"))

    if bt.powered is False:
        empty = "Bluetooth is off · press p to turn it on"
    elif v["section"] == 0:
        empty = "No paired devices · use Find new (→)"
    elif bt.scanning:
        empty = "Searching for devices… put yours in pairing mode"
    else:
        empty = "Nothing found · press r to search again"
    draw_list(scr, h, items, sel, render, empty if not bt.error else "")


def wifi_items(s):
    return s.wifi.saved if s.view[2]["section"] == 0 else s.wifi.found


def wifi_key(s):
    return (lambda d: d["uuid"]) if s.view[2]["section"] == 0 else (lambda d: d["ssid"])


def draw_wifi(scr, s, h, w):
    wf, v = s.wifi, s.view[2]
    if wf.error:
        draw_header(scr, "Wi-Fi", [(wf.error, C("red"))])
    elif wf.enabled is None:
        draw_header(scr, "Wi-Fi", [(f"{spinner()} reading…", C("dim"))])
    elif not wf.enabled:
        draw_header(scr, "Wi-Fi", [(f"{G['off']} off", C("dim"))])
    else:
        parts = [(f"{G['on']} on", C("green"))]
        if wf.active:
            parts.append((f"  {G['dot']} ", C("dim")))
            parts.append((wf.active, C("text") | curses.A_BOLD))
            if wf.ip:
                parts.append((f"  {G['dot']} {wf.ip}", C("dim")))
        else:
            parts.append((f"  {G['dot']} not connected", C("dim")))
        draw_header(scr, "Wi-Fi", parts)

    extra = (f"{spinner()} searching…", C("cyan")) if v["section"] == 1 and wf.scanning else None
    draw_sections(scr, [f"Saved ({len(wf.saved)})", "Find new"], v["section"], extra)

    items = wifi_items(s)
    sel = cur_index(v, items, wifi_key(s))
    col_status, col_sec = w - 15, w - 27
    namew = max(8, col_sec - 11)

    def render(y, d, is_sel):
        signal_bars(scr, y, 4, d.get("signal"))
        name = d.get("name") or d.get("ssid")
        put(scr, y, 9, name[:namew], (C("accent") | curses.A_BOLD) if is_sel else C("text"))
        sec = d.get("security")
        if sec:
            put(scr, y, col_sec, sec[:12], C("dim"))
        elif v["section"] == 1:
            put(scr, y, col_sec, "open", C("yellow"))
        if d.get("active"):
            put(scr, y, col_status, f"{G['on']} connected", C("green") | curses.A_BOLD)
        elif v["section"] == 0 and d.get("signal") is None:
            put(scr, y, col_status, "out of range", C("dim"))
        elif is_sel:
            put(scr, y, col_status, "Enter: connect", C("dim"))

    if wf.enabled is False:
        empty = "Wi-Fi is off · press p to turn it on"
    elif v["section"] == 0:
        empty = "No saved networks · use Find new (→)"
    elif wf.scanning:
        empty = "Searching for networks…"
    else:
        empty = "No new networks in range · press r to search again"
    draw_list(scr, h, items, sel, render, empty if not wf.error else "")


def enter_section(s, tab):
    """Starts searching on its own when you open Find new."""
    if s.view[tab]["section"] != 1:
        return
    if tab == 1:
        s.bt.start_scan()
    elif not s.wifi.scanning and s.wifi.enabled:
        threading.Thread(target=safe(s.wifi.rescan), daemon=True).start()


def keys_net(scr, s, ch, h):
    tab = s.tab
    v = s.view[tab]
    if tab == 1:
        obj, items, keyf = s.bt, bt_items(s), (lambda d: d["mac"])
    else:
        obj, items, keyf = s.wifi, wifi_items(s), wifi_key(s)

    if ch in (curses.KEY_LEFT, "h") and v["section"] != 0:
        v["section"] = 0
    elif ch in (curses.KEY_RIGHT, "l") and v["section"] != 1:
        v["section"] = 1
        enter_section(s, tab)
    elif ch in (curses.KEY_UP, "k"):
        move_sel(v, items, keyf, -1)
    elif ch in (curses.KEY_DOWN, "j"):
        move_sel(v, items, keyf, 1)
    elif ch in (curses.KEY_PPAGE, curses.KEY_NPAGE):
        move_sel(v, items, keyf, -(h - 8) if ch == curses.KEY_PPAGE else h - 8)
    elif ch == "r":
        if v["section"] == 1:
            if tab == 1:
                if not s.bt.powered:
                    report(s, "turn Bluetooth on with p")
                else:
                    s.bt.start_scan()
            elif not s.wifi.scanning:
                threading.Thread(target=safe(s.wifi.rescan), daemon=True).start()
        s.t_net = 0
    elif ch == "s" and tab == 2:
        if v["section"] != 0:
            report(s, "only saved networks can be shared: connect to it first")
        elif items:
            share_wifi(s, items[cur_index(v, items, keyf)])
    elif ch == "p":
        if obj.error:
            report(s, obj.error)
        elif tab == 1:
            on = not s.bt.powered
            start_task(s, "Turning Bluetooth on…" if on else "Turning Bluetooth off…",
                       lambda: s.bt.set_power(on), s.bt.refresh,
                       "Bluetooth on" if on else "Bluetooth off")
        else:
            on = not s.wifi.enabled
            start_task(s, "Turning Wi-Fi on…" if on else "Turning Wi-Fi off…",
                       lambda: s.wifi.set_radio(on), s.wifi.refresh,
                       "Wi-Fi on" if on else "Wi-Fi off")
    elif ch in ("\n", "\r", curses.KEY_ENTER) and items:
        d = items[cur_index(v, items, keyf)]
        if tab == 1:
            enter_bt(s, d)
        else:
            enter_wifi(s, d)


def enter_bt(s, d):
    bt = s.bt
    if not bt.powered:
        report(s, "turn Bluetooth on with p")
    elif s.view[1]["section"] == 0:
        if d["connected"]:
            start_task(s, f"Disconnecting {d['name']}…", lambda: bt.disconnect(d["mac"]),
                       bt.refresh, f"{d['name']} disconnected")
        else:
            start_task(s, f"Connecting to {d['name']}…", lambda: bt.connect(d["mac"]),
                       bt.refresh, f"connected to {d['name']}")
    else:
        def done():
            bt.refresh()
            if any(p["mac"] == d["mac"] for p in bt.paired):
                v = s.view[1]
                v["section"], v["key"][0] = 0, d["mac"]
        start_task(s, f"Pairing with {d['name']}…", lambda: bt.pair(d["mac"]),
                   done, f"{d['name']} paired and connected")


def enter_wifi(s, d):
    wf = s.wifi
    if not wf.enabled:
        report(s, "turn Wi-Fi on with p")
    elif s.view[2]["section"] == 0:
        if d["active"]:
            start_task(s, f"Disconnecting from {d['name']}…", lambda: wf.disconnect(d["uuid"]),
                       wf.refresh, f"disconnected from {d['name']}")
        else:
            start_task(s, f"Connecting to {d['name']}…", lambda: wf.connect_saved(d["uuid"]),
                       wf.refresh, f"connected to {d['name']}")
    elif "802.1X" in d["security"]:
        report(s, "enterprise networks (802.1X) are not supported here")
    elif d["security"]:
        s.modal = dict(ssid=d["ssid"], buf="", show=False)
    else:
        connect_new_wifi(s, d["ssid"], None)


def connect_new_wifi(s, ssid, password):
    wf = s.wifi

    def done():
        wf.refresh()
        if any(x["name"] == ssid for x in wf.saved):
            s.view[2]["section"] = 0
    start_task(s, f"Connecting to {ssid}…", lambda: wf.connect_new(ssid, password),
               done, f"connected to {ssid}")


# ---------------------------------------------------------------- Wi-Fi as a QR code

QR_SECS = 120             # it closes on its own: anyone who sees it can join


def share_wifi(s, d):
    def work():
        err, qr = s.wifi.share(d["uuid"])
        if qr:
            s.qr = dict(qr, show=False, until=time.time() + QR_SECS)
        return err
    start_task(s, f"Preparing the QR code of {d['name']}…", work)


def draw_qr(scr, s, h, w):
    qr = s.qr
    rows, n = qr["rows"], len(qr["rows"])
    half = G["full"] == "█"                 # two modules per cell; without Unicode, two cells per module
    room = h - 3                            # from row 1 to the message line
    for margin in (4, 2):                   # 4 is the standard; phones also read it with 2
        size = n + 2 * margin
        th, tw = ((size + 1) // 2, size) if half else (size, 2 * size)
        if th <= room and tw <= w - 2:
            break
    else:
        put(scr, 3, 4, "The window is too small for the QR code", C("yellow") | curses.A_BOLD)
        put(scr, 4, 4, f"It needs at least {tw + 2}x{th + 3} and this is {w}x{h}", C("dim"))
        return

    def dark(r, c):
        r, c = r - margin, c - margin
        return 0 <= r < n and 0 <= c < n and rows[r][c]

    # Always black on white: many phones cannot read it inverted.
    paper = color(16, 231) if HAS256 else color(curses.COLOR_BLACK, curses.COLOR_WHITE)
    ink = color(231, 16) if HAS256 else color(curses.COLOR_WHITE, curses.COLOR_BLACK)
    if not HAS_COLOR:
        paper, ink = curses.A_REVERSE, 0
    for y in range(th):
        if half:
            line = "".join(" ▄▀█"[2 * dark(2 * y, c) + dark(2 * y + 1, c)] for c in range(size))
            put(scr, 1 + y, 2, line, paper)
        else:
            for c in range(size):
                put(scr, 1 + y, 2 + 2 * c, "  ", ink if dark(y, c) else paper)

    x = tw + 5
    tx = w - x - 2
    if tx < 20:
        return
    put(scr, 2, x, qr["ssid"][:tx], C("accent") | curses.A_BOLD)
    put(scr, 4, x, "Point a phone camera"[:tx], C("text"))
    put(scr, 5, x, "at it to join."[:tx], C("text"))
    if not qr["password"]:
        put(scr, 7, x, "Open network", C("yellow"))
        return
    put(scr, 7, x, "Password", C("dim"))
    if not qr["show"]:
        put(scr, 8, x, "Tab to show it", C("dim"))
        return
    pw = qr["password"]
    for i in range(0, len(pw), tx):
        put(scr, 8 + i // tx, x, pw[i:i + tx], C("text") | curses.A_BOLD)


def keys_qr(s, ch):
    if ch == "\t":
        s.qr["show"] = not s.qr["show"]
    elif ch in ("\x1b", "\n", "\r", curses.KEY_ENTER, "s", "q", "Q"):
        s.qr = None


# ---------------------------------------------------------------- password

def draw_box(scr, h, w):
    """Empty dialog with 5 lines inside. Returns its left column, top row and width."""
    bw = min(56, w - 4)
    bx, by = (w - bw) // 2, max(3, h // 2 - 4)
    tl, tr, bl, br, hz, vt = G["box"]
    border = C("accent") | curses.A_BOLD
    body = C("text")
    put(scr, by, bx, tl + hz * (bw - 2) + tr, border)
    for i in range(1, 6):
        put(scr, by + i, bx, vt, border)
        put(scr, by + i, bx + 1, " " * (bw - 2), body)
        put(scr, by + i, bx + bw - 1, vt, border)
    put(scr, by + 6, bx, bl + hz * (bw - 2) + br, border)
    return bx, by, bw


def draw_modal(scr, s, h, w):
    m = s.modal
    bx, by, bw = draw_box(scr, h, w)
    put(scr, by + 1, bx + 2, f"Password for {m['ssid']}"[:bw - 4], C("accent") | curses.A_BOLD)
    shown = m["buf"] if m["show"] else G["bullet"] * len(m["buf"])
    room = bw - 6
    field = (shown + "_")[-room:]
    put(scr, by + 3, bx + 2, "> ", C("dim"))
    put(scr, by + 3, bx + 4, field.ljust(room), C("text") | curses.A_BOLD)
    put(scr, by + 5, bx + 2, "Enter connect · Tab show · Esc cancel"[:bw - 4], C("dim"))


def keys_modal(s, ch):
    m = s.modal
    if ch == "\x1b":
        s.modal = None
    elif ch in ("\n", "\r", curses.KEY_ENTER):
        ssid, pw = m["ssid"], m["buf"]
        s.modal = None
        connect_new_wifi(s, ssid, pw)
    elif ch == "\t":
        m["show"] = not m["show"]
    elif ch in (curses.KEY_BACKSPACE, "\x7f", "\b"):
        m["buf"] = m["buf"][:-1]
    elif isinstance(ch, str) and ch.isprintable() and len(m["buf"]) < 63:
        m["buf"] += ch


# ---------------------------------------------------------------- desktop

CONF_HOME = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
APP_DIR = os.path.join(CONF_HOME, "thinkpad-tui")
IMG_EXT = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".avif", ".jxl")
VIEW_EXT = IMG_EXT + (".gif", ".tif", ".tiff")      # also previewed in Storage
OTHER_BG = ("awww-daemon", "swww-daemon", "hyprpaper", "wpaperd", "mpvpaper", "pcmanfm")


def has_gui():
    """Is there a live graphical session whose wallpaper we can change?"""
    if os.environ.get("SSH_CONNECTION") or os.environ.get("TERM") == "linux":
        return False
    wl = os.environ.get("WAYLAND_DISPLAY")
    if wl and os.path.exists(os.path.join(os.environ.get("XDG_RUNTIME_DIR", ""), wl)):
        return True
    m = re.match(r"(?:unix)?:(\d+)", os.environ.get("DISPLAY", ""))
    return bool(m) and os.path.exists(f"/tmp/.X11-unix/X{m.group(1)}")


def tilde(path):
    home = os.path.expanduser("~")
    return "~" + path[len(home):] if path == home or path.startswith(home + "/") else path


def my_procs():
    """(pid, name, arguments) of this user's processes."""
    for d in glob.glob("/proc/[0-9]*"):
        try:
            if os.stat(d).st_uid != os.getuid():
                continue
            with open(d + "/cmdline", "rb") as f:
                args = [os.fsdecode(a) for a in f.read().split(b"\0")[:-1]]
        except OSError:
            continue
        if args:
            yield int(d[6:]), os.path.basename(args[0]), args


def arg_value(args, short, long):
    """Last value of an option: -i X, -iX, --image X or --image=X."""
    val = None
    for i, a in enumerate(args):
        if a in (short, long):
            val = args[i + 1] if i + 1 < len(args) else val
        elif a.startswith(long + "="):
            val = a[len(long) + 1:]
        elif a.startswith(short) and not a.startswith("--"):
            val = a[2:]
    return val


def wayland_outputs():
    """Connected monitors: [{name, model, ident, res}], in order.
    It asks labwc over its socket, so wlr-randr is not needed."""
    path = os.path.join(os.environ.get("XDG_RUNTIME_DIR", ""), os.environ.get("WAYLAND_DISPLAY") or "wayland-0")

    def string(b, o):
        n = struct.unpack_from("=I", b, o)[0]
        return b[o + 4:o + 3 + n].decode("utf-8", "replace"), o + 4 + (n + 3) // 4 * 4

    outs, buf = {}, b""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sk:
            sk.settimeout(2)
            sk.connect(path)

            def send(obj, op, body):
                sk.sendall(struct.pack("=II", obj, (len(body) + 8) << 16 | op) + body)

            send(1, 1, struct.pack("=I", 2))        # get_registry → object 2
            send(1, 0, struct.pack("=I", 3))        # sync → 3: end of the list
            next_id = 4
            last = 3
            while True:
                while len(buf) < 8 or len(buf) < struct.unpack_from("=I", buf, 4)[0] >> 16:
                    data = sk.recv(65536)
                    if not data:
                        return []
                    buf += data
                obj, so = struct.unpack_from("=II", buf)
                op, size = so & 0xffff, so >> 16
                b, buf = buf[8:size], buf[size:]
                if obj == 1 and op == 0:            # protocol error
                    return []
                if obj == 2 and op == 0:            # global
                    gname = struct.unpack_from("=I", b)[0]
                    iface, o = string(b, 4)
                    ver = struct.unpack_from("=I", b, o)[0]
                    if iface == "wl_output" and ver >= 4:
                        s = iface.encode() + b"\0"
                        send(2, 0, struct.pack("=II", gname, len(s)) + s.ljust((len(s) + 3) // 4 * 4, b"\0")
                             + struct.pack("=II", 4, next_id))
                        outs[next_id] = dict(name="", model="", ident="", res="")
                        next_id += 1
                elif obj == last and op == 0:       # done
                    if last != 3 or not outs:
                        break
                    last = next_id
                    send(1, 0, struct.pack("=I", last))
                elif obj in outs:
                    d = outs[obj]
                    if op == 0:                     # geometry
                        _, o = string(b, 20)
                        d["model"] = clean(string(b, o)[0])
                    elif op == 1:                   # mode
                        fl, w, h = struct.unpack_from("=Iii", b)
                        if fl & 1:
                            d["res"] = f"{w}×{h}"
                    elif op == 4:
                        d["name"] = string(b, 0)[0]
                    elif op == 5:
                        d["ident"] = string(b, 0)[0].rpartition("(")[0].strip()
    except (OSError, struct.error):
        return []
    for d in outs.values():
        if d["name"].startswith(("eDP", "LVDS", "DSI")):
            d["model"] = "laptop screen"
        elif d["model"] == "Unknown":
            d["model"] = ""
    return sorted((d for d in outs.values() if d["name"]),      # the laptop's own, first
                  key=lambda d: (d["model"] != "laptop screen", d["name"]))


def swaybg_conf(args):
    """What a swaybg shows: {output: [image, color]}; "*" is any other output."""
    conf, out = {}, "*"
    it = iter(args[1:])
    for a in it:
        for short, long in (("-o", "--output"), ("-i", "--image"), ("-c", "--color"), ("-m", "--mode")):
            if a in (short, long):
                val = next(it, "")
            elif a.startswith(long + "="):
                val = a[len(long) + 1:]
            elif a.startswith(short) and not a.startswith("--"):
                val = a[2:]
            else:
                continue
            if short == "-o":
                out = val
            elif short != "-m":
                conf.setdefault(out, [None, None])[short == "-c"] = val
            break
    return conf


WALLPAPER_SH = """#!/bin/sh
# Generated by thinkpad-tui: sets the labwc wallpaper with swaybg.
# Rewritten every time you choose a wallpaper; no need to edit it.
# data: {data}
mode=$1
[ "$mode" = inicio ] && mode=start    # autostart line written by v006/v007
today=$(date +%F)

# Left running when there is a folder: at midnight (or on waking up after it) it starts
# over with the next picture. It ends as soon as its swaybg does.
if [ "$mode" = watch ]; then
    while [ "$(date +%F)" = "$3" ]; do
        sleep 60
        kill -0 "$2" 2>/dev/null || exit 0
    done
    unset TUI_SKIP
    exec "$0" start
fi

# Prints today's picture from a folder: they go in order, one a day, and then again.
pick() {{
    dir=$1
    set --
    for f in "$dir"*; do
        case $f in {patterns}) [ -f "$f" ] && set -- "$@" "$f" ;; esac
    done
    [ $# -gt 0 ] || return 1
    shift $(( ($(date -u -d "$today" +%s) / 86400 + ${{TUI_SKIP:-0}}) % $# ))
    printf '%s\n' "$1"
}}
log="${{XDG_RUNTIME_DIR:-/tmp}}/thinkpad-tui-swaybg.log"

# One line per monitor; "*" is any monitor without its own picture.
set --
{lines}
[ $# -gt 0 ] || exit 3

setsid swaybg "$@" >/dev/null 2>"$log" &
new=$!
sleep 1
if ! kill -0 "$new" 2>/dev/null; then exit 4; fi
# A folder may hold a picture that swaybg cannot open: try the following ones.
if [ {daily} = yes ] && [ "${{TUI_SKIP:-0}}" -lt 5 ] && grep -q "Failed to load" "$log"; then
    kill "$new"
    TUI_SKIP=$(( ${{TUI_SKIP:-0}} + 1 ))
    export TUI_SKIP
    exec "$0" "$mode"
fi
if [ "$mode" != start ] && grep -q "Failed to load" "$log"; then kill "$new"; exit 5; fi

# The new one is up: remove the old ones, or they stay underneath.
kill_others() {{
    for p in $(pgrep -u "$(id -u)" -x swaybg); do
        [ "$p" = "$new" ] || kill "$p" 2>/dev/null
    done
}}
kill_others
# At login, another swaybg from the autostart may start a little later.
if [ "$mode" = start ]; then sleep 3; kill_others; fi
if [ {daily} = yes ]; then setsid "$0" watch "$new" "$today" >/dev/null 2>&1 & fi
exit 0
"""


def wallpaper_script(conf):
    """conf: {output: picture, or folder if it ends in "/"}"""
    lines = []
    for out, path in sorted(conf.items()):
        o, q = shlex.quote(out), shlex.quote(path)
        if path.endswith("/"):
            lines.append(f'f=$(pick {q}) && set -- "$@" -o {o} -m fill -i "$f"')
        else:
            lines.append(f'[ -f {q} ] && set -- "$@" -o {o} -m fill -i {q}')
    patterns = "|".join("*" + "".join(f"[{c}{c.upper()}]" if c.isalpha() else c for c in ext)
                        for ext in IMG_EXT)
    return WALLPAPER_SH.format(data=json.dumps(conf), lines="\n".join(lines), patterns=patterns,
                               daily="yes" if any(p.endswith("/") for p in conf.values()) else "no")


class Desktop:
    SCRIPT = os.path.join(APP_DIR, "fondo.sh")     # name kept: autostarts from v006/v007 point here
    MARK = "# thinkpad-tui: wallpaper"

    def __init__(self):
        self.present = has_gui()
        self.labwc = "labwc" in os.environ.get("XDG_CURRENT_DESKTOP", "").lower() \
            or bool(os.environ.get("LABWC_PID"))
        self.name = "labwc" if self.labwc else \
            os.environ.get("XDG_CURRENT_DESKTOP") or "unidentified desktop"
        self.loaded = self.refreshing = False
        self.outputs, self.conf, self.other = [], {}, None
        self.persistent = False
        self.daily = {}                 # {output: folder} of those that change every day

    # --- current wallpaper

    def refresh(self):
        outputs = wayland_outputs()
        names = {o["ident"]: o["name"] for o in outputs if o["ident"]}
        conf, other, bgs = {}, None, []
        for pid, name, args in my_procs():
            if name == "swaybg":
                bgs.append((pid, args))
            elif name in OTHER_BG and (name != "pcmanfm" or "--desktop" in args):
                other = name
        for pid, args in sorted(bgs):           # the newest covers the others
            one = swaybg_conf(args)
            if "*" in one:
                conf = {}
            for out, (image, solid) in one.items():
                if image and not os.path.isabs(image):
                    try:
                        image = os.path.join(os.readlink(f"/proc/{pid}/cwd"), image)
                    except OSError:
                        pass
                conf[names.get(out, out)] = (image, solid)
        live = {o: i for o, (i, _) in conf.items() if i}
        # A saved one may be missing if its picture was not there (e.g. an unmounted USB drive).
        saved = self._saved()
        folders = {o: p for o, p in saved.items() if p.endswith("/")}
        self.persistent = bool(live) and self._hooked() and all(
            i == saved.get(o) or (o in folders and os.path.dirname(i) == os.path.dirname(folders[o]))
            for o, i in live.items())
        self.daily = folders if self.persistent else {}
        self.outputs, self.conf, self.other = outputs, conf, other
        self.loaded = True

    def shown(self, out=None):
        """(image, color) shown on a monitor."""
        if out is None and self.outputs:
            out = self.outputs[0]["name"]
        return self.conf.get(out) or self.conf.get("*") or (None, None)

    def folder(self, out=None):
        """Folder whose pictures take turns on a monitor, or None."""
        if out is None and self.outputs:
            out = self.outputs[0]["name"]
        return self.daily.get(out if out in self.conf else "*")

    def _saved(self):
        txt = self._read(self.SCRIPT)
        try:
            m = re.search(r"^# (?:data|datos): (.*)$", txt, re.M)      # "datos": v007
            if m:
                return dict(json.loads(m.group(1)))
            m = re.search(r"^img=(.*?)^log=", txt, re.M | re.S)      # saved by v006
            return {"*": shlex.split(m.group(1))[0]} if m else {}
        except (ValueError, IndexError):
            return {}

    # --- labwc autostart

    @staticmethod
    def _read(path):
        try:
            with open(path, errors="surrogateescape") as f:
                return f.read()
        except OSError:
            return ""

    def _labwc_args(self):
        pid = os.environ.get("LABWC_PID", "")
        for p, name, args in my_procs():
            if name == "labwc" and pid in ("", str(p)):
                return args
        return []

    def autostart(self):
        base = arg_value(self._labwc_args(), "-C", "--config-dir")
        return os.path.join(base or os.path.join(CONF_HOME, "labwc"), "autostart")

    def _hooked(self):
        return any(self.SCRIPT in l and not l.lstrip().startswith("#")
                   for l in self._read(self.autostart()).splitlines())

    def _hook(self):
        """Adds a single line to the autostart, leaving the rest untouched.
        It goes first: if something later stays in the foreground, ours has already run."""
        if self._hooked():
            return None
        path = self.autostart()
        q = shlex.quote(self.SCRIPT)
        block = f"{self.MARK}\n[ -x {q} ] && {q} start &\n"
        existed = os.path.exists(path)
        old = self._read(path)
        if existed:
            shutil.copy2(path, path + ".before-thinkpad-tui")
        else:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            # labwc only reads the first autostart: if there is a system one, keep it running.
            args = self._labwc_args()
            if not arg_value(args, "-C", "--config-dir") and not {"-m", "--merge-config"} & set(args):
                for d in (os.environ.get("XDG_CONFIG_DIRS") or "/etc/xdg").split(":"):
                    sysfile = os.path.join(d, "labwc", "autostart")
                    if os.path.exists(sysfile):
                        old = f"\n. {shlex.quote(sysfile)}\n"
                        break
        if old.startswith("#!"):
            first, _, rest = old.partition("\n")
            new = first + "\n" + block + rest
        else:
            new = block + old
        with open(path, "w", errors="surrogateescape") as f:   # keeps dotfile symlinks
            f.write(new)
        return path

    # --- set the wallpaper

    def _write_script(self, text):
        os.makedirs(APP_DIR, exist_ok=True)
        tmp = self.SCRIPT + ".tmp"
        with open(tmp, "w", errors="surrogateescape") as f:
            f.write(text)
        os.chmod(tmp, 0o755)
        os.replace(tmp, self.SCRIPT)

    def problem(self):
        if not self.labwc:
            return f"for now I can only set the wallpaper in labwc (this is {self.name})"
        if not shutil.which("swaybg"):
            return "swaybg is missing:  sudo pacman -S swaybg"
        return None

    def _new_conf(self, image, out):
        """What each monitor ends up with when setting the picture on one (out) or all (None)."""
        if out is None and len(self.outputs) > 1:
            return {"*": image}
        # The saved data includes monitors that are unplugged now: do not lose them.
        conf = self._saved() if self.persistent else {o: i for o, (i, _) in self.conf.items() if i}
        if out is None:                     # a single monitor
            only = self.outputs[0]["name"] if self.outputs else None
            out = only if only in conf else "*"
        conf[out] = image
        return conf

    def set(self, image, out=None):
        """image: a picture, or a folder ending in "/" to change every day. Returns (error, notice)."""
        err = self.problem()
        if err:
            return err, None
        if not (os.path.isdir if image.endswith("/") else os.path.isfile)(image):
            return f"the {'folder' if image.endswith('/') else 'image'} no longer exists", None
        self.refresh()
        before = self._read(self.SCRIPT)
        conf = self._new_conf(image, out)
        self._write_script(wallpaper_script(conf))
        p = run("sh", self.SCRIPT, timeout=15)
        if not ok(p):
            if before:
                self._write_script(before)
            else:
                os.unlink(self.SCRIPT)
            code = p.returncode if p else None
            if code == 5:
                hint = ": webp-pixbuf-loader may be missing" if image.lower().endswith(".webp") else ""
                return f"swaybg cannot open this image{hint}", None
            return ("swaybg could not start" if code == 4 else "could not set the wallpaper"), None
        try:
            added = self._hook()
        except OSError as e:
            return f"wallpaper set, but it will not be saved: {tilde(self.autostart())}: {e.strerror}", None
        return None, f"added a line to {tilde(added)}" if added else None


# ---------------------------------------------------------------- preview

def decode_image(path, size=240):
    """Thumbnail (width, height, RGB bytes) with whatever is installed; None if not possible."""
    try:
        from PIL import Image, ImageOps
        with Image.open(path) as im:
            im.draft("RGB", (size * 2, size * 2))
            im = ImageOps.exif_transpose(im)
            im.thumbnail((size, size))
            im = im.convert("RGBA")
            flat = Image.new("RGBA", im.size, (0, 0, 0, 255))
            flat.alpha_composite(im)
            return (*flat.size, flat.convert("RGB").tobytes())
    except Exception:                   # no Pillow, or a format it does not know
        pass
    magick = shutil.which("magick") or shutil.which("convert")
    cmds = []
    if magick:
        cmds.append([magick, "-[0]", "-auto-orient", "-thumbnail", f"{size}x{size}",
                     "-background", "black", "-flatten", "-depth", "8", "ppm:-"])
    if shutil.which("ffmpeg"):
        cmds.append(["ffmpeg", "-v", "error", "-i", "pipe:0", "-frames:v", "1", "-vf",
                     f"scale={size}:{size}:force_original_aspect_ratio=decrease",
                     "-f", "image2pipe", "-c:v", "ppm", "pipe:1"])
    for cmd in cmds:
        try:
            with open(path, "rb") as f:     # via stdin: no odd file name gets interpreted
                p = subprocess.run(cmd, stdin=f, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            continue
        m = re.match(rb"P6\s+(\d+)\s+(\d+)\s+255\s", p.stdout)
        if m:
            w, h = int(m.group(1)), int(m.group(2))
            data = p.stdout[m.end():]
            if w and h and len(data) >= w * h * 3:
                return w, h, data
    return None


def can_decode():
    try:
        import PIL.Image  # noqa: F401
        return True
    except ImportError:
        return any(map(shutil.which, ("magick", "convert", "ffmpeg")))


def resample(thumb, cols, rows):
    """Shrinks the thumbnail to cols×rows pixels, averaging each area."""
    w, h, d = thumb
    out = []
    for r in range(rows):
        y0 = r * h // rows
        y1 = max(y0 + 1, (r + 1) * h // rows)
        line = []
        for c in range(cols):
            x0 = c * w // cols
            x1 = max(x0 + 1, (c + 1) * w // cols)
            px = b"".join(d[(y * w + x0) * 3:(y * w + x1) * 3] for y in range(y0, y1))
            n = len(px) // 3
            line.append((sum(px[0::3]) // n, sum(px[1::3]) // n, sum(px[2::3]) // n))
        out.append(line)
    return out


def rgb256(c):
    r, g, b = c
    if max(c) - min(c) < 12:
        v = (r + g + b) // 3
        if 8 <= v <= 242:
            return 232 + min(23, (v - 3) // 10)
    q = [0 if v < 48 else 1 if v < 115 else (v - 35) // 40 for v in c]
    return 16 + 36 * q[0] + 6 * q[1] + q[2]


class Previews:
    """Loads thumbnails in the background; when scrolling fast, only the last one is made."""

    def __init__(self):
        self.cache, self.want = {}, None
        self.event = threading.Event()
        self.mode_file = os.path.join(APP_DIR, "vista")     # name kept from v006
        self.letters = read_str(self.mode_file) in ("letters", "letras")   # "letras": up to v007
        threading.Thread(target=self._work, daemon=True).start()

    def toggle(self):
        self.letters = not self.letters
        try:
            os.makedirs(APP_DIR, exist_ok=True)
            with open(self.mode_file, "w") as f:
                f.write("letters" if self.letters else "blocks")
        except OSError:
            pass

    def _work(self):
        while True:
            self.event.wait()
            self.event.clear()
            key = self.want
            if key and key not in self.cache:
                try:
                    thumb = decode_image(key[0])
                except Exception:
                    thumb = None
                if len(self.cache) > 60:
                    self.cache.pop(next(iter(self.cache)))
                self.cache[key] = thumb

    def get(self, path):
        """→ (key, state, thumbnail); state: ok, loading, error, missing"""
        try:
            key = (path, os.stat(path).st_mtime_ns)
        except OSError:
            return None, "missing", None
        if key in self.cache:
            t = self.cache[key]
            return key, "ok" if t else "error", t
        if self.want != key:
            self.want = key
            self.event.set()
        return key, "loading", None

    @property
    def loading(self):
        return self.want is not None and self.want not in self.cache


RAMP = " .:-=+*#%@"


def draw_preview(scr, s, path, y, x, cols, rows):
    """Draws the picture within cols×rows cells. Returns the rows used."""
    if cols < 6 or rows < 3:
        return 0
    key, state, thumb = s.prev.get(path)
    if state != "ok":
        text = {"loading": f"{spinner()} loading…", "missing": "the image no longer exists",
                "error": "cannot be previewed" if can_decode()
                else "to see pictures:  sudo pacman -S python-pillow"}[state]
        put(scr, y, x, text[:cols], C("dim" if state == "loading" else "yellow"))
        return 1
    w, h, _ = thumb
    k = min(cols / w, rows * 2 / h)         # a cell is twice as tall as it is wide
    pc, pr = max(1, int(w * k)), max(1, int(h * k) // 2)
    letters = s.prev.letters or not HAS256 or G["full"] != "█"
    full = (key, pc, pr, letters)
    if full not in s.pix:
        if len(s.pix) > 12:
            s.pix.clear()
        s.pix[full] = resample(thumb, pc, pr if letters else pr * 2)
    pix = s.pix[full]
    x += (cols - pc) // 2
    if letters:
        for r, line in enumerate(pix):
            for c, p in enumerate(line):
                lum = (p[0] * 299 + p[1] * 587 + p[2] * 114) / 255000
                attr = 0
                if HAS256:                  # the letter already gives the brightness; make the color more vivid
                    f = (255 / max(1, *p)) ** 0.6
                    attr = color(rgb256([min(255, int(v * f)) for v in p]))
                put(scr, y + r, x + c, RAMP[min(9, int(lum * 10))], attr)
        return pr
    # curses only allows 256 color pairs, too few for two colors per cell.
    # It paints a simple version and, after the refresh, paint_overlay redoes it in full color.
    true = os.environ.get("COLORTERM", "").lower() in ("truecolor", "24bit")

    def sgr(c, base):
        return f"{base};2;{c[0]};{c[1]};{c[2]}" if true else f"{base};5;{rgb256(c)}"
    out = []
    for r in range(pr):
        out.append(f"\x1b[{y + r + 1};{x + 1}H")
        for c in range(pc):
            a, b = pix[2 * r][c], pix[2 * r + 1][c]
            put(scr, y + r, x + c, "▀", color(rgb256(a)))
            out.append(f"\x1b[{sgr(a, 38)};{sgr(b, 48)}m▀")
    s.overlay.append(((full, y, x), "".join(out)))
    return pr


def paint_overlay(s):
    keys = [k for k, _ in s.overlay]
    if keys and s.painted != keys:
        data = ("\x1b7" + "".join(t for _, t in s.overlay) + "\x1b[0m\x1b8").encode()
        while data:
            data = data[os.write(1, data):]
    s.painted = keys


# ---------------------------------------------------------------- Desktop tab

def pictures_dir():
    txt = read_str(os.path.join(CONF_HOME, "user-dirs.dirs")) or ""
    m = re.search(r'^XDG_PICTURES_DIR="(.+)"', txt, re.M)
    home = os.path.expanduser("~")
    for d in ([m.group(1).replace("$HOME", home)] if m else []) + \
            [os.path.join(home, n) for n in ("Imágenes", "Pictures")]:
        if os.path.isdir(d):
            return d
    return home


def list_dir(path, hidden, everything=False):
    """Folders and pictures, or any file. Returns the list and how many are not folders."""
    dirs, files = [], []
    with os.scandir(path) as it:
        for e in it:
            if e.name.startswith(".") and not hidden:
                continue
            try:
                if e.is_dir():
                    dirs.append(dict(name=e.name, path=e.path, dir=True))
                elif not everything and e.name.lower().endswith(IMG_EXT):
                    files.append(dict(name=e.name, path=e.path, dir=False, size=e.stat().st_size))
                elif everything:
                    st = e.stat() if e.is_file() else None      # None: broken link, device, pipe…
                    files.append(dict(name=e.name, path=e.path, dir=False,
                                      size=st and st.st_size, time=st and st.st_mtime))
            except OSError:
                if everything:
                    files.append(dict(name=e.name, path=e.path, dir=False, size=None))
    for l in (dirs, files):
        l.sort(key=lambda d: [int(t) if t.isdigit() else t           # photo2 before photo10
                              for t in re.split(r"([0-9]+)", d["name"].casefold())])
    up = [] if path == "/" else [dict(name="..", path=os.path.dirname(path), dir=True)]
    return up + dirs + files, len(files)


def is_picture(it):
    return not it["dir"] and it["size"] is not None and it["name"].lower().endswith(VIEW_EXT)


def goto(s, path, select=None, pk=None):
    """Opens a folder in the wallpaper picker or in pk, the browser of the Storage tab."""
    browsing = pk is not None
    if not browsing:
        pk = s.picker or dict(hidden=False)
    try:
        items, n = list_dir(path, pk["hidden"], browsing)
    except OSError as e:
        report(s, f"cannot open {clean(tilde(path))}: {e.strerror}")
        return
    if browsing and path == "/":            # everywhere else list_dir adds it
        items.insert(0, dict(name="..", path="/", dir=True))
    sel = next((i for i, d in enumerate(items) if d["path"] == select and d["name"] != ".."), None)
    if sel is None:                         # straight to the first picture, if any
        sel = next((i for i, d in enumerate(items) if is_picture(d)), None)
    if sel is None:
        sel = 1 if browsing and len(items) > 1 else 0
    pk.update(path=path, items=items, n=n, sel=sel)
    if browsing:
        s.browse = pk
    else:
        s.picker = pk


def open_picker(s):
    err = s.desk.problem()
    if err:
        report(s, err, secs=8)
        return
    s.picker = None
    cur = s.desk.shown(s.mon)[0]
    if cur and os.path.isfile(cur):
        goto(s, os.path.dirname(cur), cur)
    if not s.picker:
        goto(s, s.last_dir if s.last_dir and os.path.isdir(s.last_dir) else pictures_dir())


def monitors(s):
    """Options for ←→: None is "all". With a single monitor there is nothing to choose."""
    names = [o["name"] for o in s.desk.outputs]
    opts = [None] + names if len(names) > 1 else [None]
    if s.mon not in opts:                   # it was unplugged
        s.mon = None
    return opts


def draw_desktop(scr, s, h, w):
    opts = monitors(s)
    if s.picker:
        draw_picker(scr, s, h, w)
        return
    d = s.desk
    parts = [(d.name, C("dim"))]
    if d.persistent:
        parts.append((f"  {G['on']} kept after reboot", C("green")))
    elif d.loaded and any(i for i, _ in d.conf.values()):
        parts.append((f"  {G['off']} not set by this panel", C("dim")))
    draw_header(scr, "Wallpaper", parts)
    if d.other:
        put(scr, 3, 4, f"{d.other} is running and may cover it", C("yellow"))
    if not d.loaded:
        put(scr, 4, 4, f"{spinner()} reading…", C("dim"))
        return
    y = 4
    if len(opts) > 1:
        o = next((o for o in d.outputs if o["name"] == s.mon), None)
        info = f" {G['dot']} ".join(t for t in (o["model"], o["res"]) if t) if o else ""
        draw_sections(scr, ["All"] + [clean(n) for n in opts[1:]], opts.index(s.mon), (info, C("dim")))
        y = 6
        if s.mon is None and len({d.shown(n) for n in opts[1:]}) > 1:
            draw_tiles(scr, s, opts[1:], y, h, w)
            return
    image, solid = d.shown(s.mon)
    if not image:
        if solid:
            put(scr, y, 4, f"{G['off']} No image: solid color {clean(solid)}", C("yellow"))
        else:
            put(scr, y, 4, f"{G['off']} No wallpaper set", C("yellow") | curses.A_BOLD)
        put(scr, y + 2, 4, d.problem() or "Press Enter to choose a picture", C("dim"))
        return
    folder, name = os.path.split(image)
    x = 4 + put(scr, y, 4, clean(name)[:w - 6], C("text") | curses.A_BOLD)
    x += 2 + put(scr, y, x + 2, clean(tilde(folder)), C("dim"))
    if d.folder(s.mon):
        put(scr, y + 1, 4, "Changes every day with the pictures in this folder", C("cyan"))
    draw_preview(scr, s, image, y + 2, 4, w - 8, h - y - 5)


def draw_tiles(scr, s, names, y, h, w):
    """Monitors side by side, each with its own picture."""
    cw = (w - 8) // len(names)
    for i, n in enumerate(names):
        x, room = 4 + i * cw, cw - 2
        image, solid = s.desk.shown(n)
        put(scr, y, x, clean(n)[:room], C("accent") | curses.A_BOLD)
        what = clean(os.path.basename(image)) if image else f"color {clean(solid)}" if solid else "no wallpaper"
        put(scr, y + 1, x, what[:room], C("text" if image else "yellow"))
        if s.desk.folder(n):
            put(scr, y + 2, x, "changes every day"[:room], C("cyan"))
        if image:
            draw_preview(scr, s, image, y + 3, x, room, h - y - 6)


def draw_picker(scr, s, h, w):
    pk = s.picker
    items, sel = pk["items"], pk["sel"]
    where = clean(tilde(pk["path"]))
    room = w - 26 - (len(s.mon or "all") + 6 if len(monitors(s)) > 1 else 0)
    if len(where) > room:
        where = "…" + where[-(room - 1):]
    cur = s.desk.shown(s.mon)[0]
    dest = "" if len(monitors(s)) < 2 else f" for {clean(s.mon)}" if s.mon else " for all"
    draw_header(scr, "Choose picture" + dest, [(where, C("text"))])
    n = pk["n"]
    put(scr, 3, 4, f"{n} picture{'' if n == 1 else 's'} here" if n else "no pictures in this folder", C("dim"))
    lw = draw_files(scr, items, sel, h, w, cur)
    if not items:
        return
    it = items[sel]
    y0, rows = 5, h - 8
    px, pw = lw + 2, w - lw - 4
    if it["dir"]:
        put(scr, y0, px, ("Enter: up one folder" if it["name"] == ".." else "Enter: open folder")[:pw],
            C("dim"))
        if it["name"] != "..":
            put(scr, y0 + 1, px, "d: a picture a day from it"[:pw], C("dim"))
    else:
        used = draw_preview(scr, s, it["path"], y0, px, pw, rows - 2)
        put(scr, y0 + used + 1, px, f"{it['size'] / 1e6:.1f} MB"[:pw], C("dim"))


def draw_files(scr, items, sel, h, w, cur=None):
    """The list on the left. Returns its width; the preview goes on its right."""
    lw = max(22, min(44, w * 2 // 5))
    y0, rows = 5, h - 8
    top = max(0, min(sel - rows // 2, len(items) - rows))
    for i, it in enumerate(items[top:top + rows], top):
        y, on = y0 + i - top, i == sel
        put(scr, y, 2, G["sel"] if on else " ", C("accent") | curses.A_BOLD)
        name = clean(it["name"]) + ("/" if it["dir"] else "")
        if len(name) > lw - 5:
            name = name[:lw - 6] + "…"
        attr = C("accent") | curses.A_BOLD if on else C("cyan" if it["dir"] else "text")
        if it["path"] == cur:
            put(scr, y, 3, G["on"], C("green"))
        put(scr, y, 5, name, attr)
    return lw


def keys_desktop(scr, s, ch, h):
    enter = ch in ("\n", "\r", curses.KEY_ENTER)
    if ch == "v":
        s.prev.toggle()
        return
    pk = s.picker
    if not pk:
        if enter:
            open_picker(s)
        elif ch == "r":
            s.t_net = 0
        elif ch in (curses.KEY_LEFT, "h", curses.KEY_RIGHT, "l"):
            opts = monitors(s)
            i = opts.index(s.mon) + (1 if ch in (curses.KEY_RIGHT, "l") else -1)
            s.mon = opts[max(0, min(len(opts) - 1, i))]
        return
    items = pk["items"]
    it = items[pk["sel"]] if items else None
    if move_files(pk, ch, h):
        pass
    elif ch == "\x1b":
        s.picker = None
    elif ch in (curses.KEY_LEFT, "h", curses.KEY_BACKSPACE, "\x7f", "\b"):
        if pk["path"] != "/":
            goto(s, os.path.dirname(pk["path"]), pk["path"])
    elif ch == ".":
        pk["hidden"] = not pk["hidden"]
        goto(s, pk["path"], it and it["path"])
    elif ch == "d":
        choose_daily(s, it["path"] if it and it["dir"] and it["name"] != ".." else pk["path"])
    elif it and it["dir"]:
        if enter or ch in (curses.KEY_RIGHT, "l"):
            goto(s, it["path"], pk["path"])
    elif it and enter:
        choose_wallpaper(s, it["path"], clean(it["name"]))


def move_files(pk, ch, h):
    items, page = pk["items"], max(1, h - 9)
    moves = {curses.KEY_UP: -1, "k": -1, curses.KEY_DOWN: 1, "j": 1, curses.KEY_PPAGE: -page,
             curses.KEY_NPAGE: page, curses.KEY_HOME: -len(items), curses.KEY_END: len(items)}
    if ch not in moves:
        return False
    pk["sel"] = max(0, min(len(items) - 1, pk["sel"] + moves[ch]))
    return True


def choose_daily(s, folder):
    """The selected folder or, on a picture, the one it is in."""
    try:
        n = list_dir(folder, False)[1]      # fondo.sh skips the hidden ones too
    except OSError as e:
        report(s, f"cannot open {clean(tilde(folder))}: {e.strerror}")
        return
    name = clean(tilde(folder))
    if n < 2:
        report(s, f"to change every day, {name} needs at least two pictures")
    else:
        choose_wallpaper(s, os.path.join(folder, ""), f"a picture a day from {name}")


def choose_wallpaper(s, path, name):
    mon = s.mon

    def work():
        err, note = s.desk.set(path, mon)
        if not err:
            s.last_dir, s.picker = os.path.dirname(path), None
            s.note = f"wallpaper set{' on ' + clean(mon) if mon else ''}: {name}" if not note else f"wallpaper set; {note}"
        return err

    def done():
        s.desk.refresh()
        if s.note:
            report(s, None, s.note, secs=8)
            s.note = None
    start_task(s, f"Setting {name}…", work, done)


# ---------------------------------------------------------------- session

UNSAVED = "Unsaved work will be lost."
SESSION = (          # (name, what it does, warning when confirming, message while doing it)
    ("Log out", "close this session", UNSAVED, "Logging out…"),
    ("Power off", "turn the laptop off", UNSAVED, "Powering off…"),
    ("Reboot", "restart the laptop", UNSAVED, "Rebooting…"),
    ("Suspend", "lock the screen and sleep", None, "Suspending…"),
)


def labwc_pid():
    """The labwc this panel runs in, or None."""
    if not has_gui():
        return None
    pids = [str(pid) for pid, name, _ in my_procs() if name == "labwc"]
    pid = os.environ.get("LABWC_PID")
    if pid in pids:
        return int(pid)
    return int(pids[0]) if len(pids) == 1 else None     # with several, do not guess


def log_out():
    pid = labwc_pid()
    if pid:
        try:
            os.kill(pid, signal.SIGTERM)                # same as labwc --exit
        except OSError as e:
            return f"could not close labwc: {e.strerror}"
        return None
    sid = os.environ.get("XDG_SESSION_ID")
    if not sid:
        return "cannot tell which session this is"
    p = run("loginctl", "--no-ask-password", "terminate-session", sid, timeout=15)
    return None if ok(p) else first_err(p, "loginctl did not answer")


def power(verb):
    """No password prompt: it would be drawn over the panel. If a program or another user
    is blocking it, systemctl refuses and says who."""
    p = run("systemctl", "--no-ask-password", "--check-inhibitors=yes", verb, timeout=15)
    return None if ok(p) else first_err(p, "systemctl did not answer")


def lock_plan():
    """(can the screen be locked before suspending?, what to say when confirming)"""
    if not has_gui():
        return False, "The screen will NOT be locked here."
    if not shutil.which("swaylock"):
        return False, "It will NOT lock: swaylock is missing."
    return True, "The screen will be locked."


def lock_screen():
    """Returns once the screen is locked. The errors go to a file, not a pipe: swaylock
    stays in the background with it open, and reading a pipe would wait for the unlock."""
    with tempfile.TemporaryFile("w+", errors="replace") as log:
        try:
            p = subprocess.run(["swaylock", "-f"], stdin=subprocess.DEVNULL,
                               stdout=log, stderr=log, timeout=15)
        except OSError as e:
            return e.strerror
        except subprocess.TimeoutExpired:
            return "swaylock did not answer"
        if p.returncode == 0:
            return None
        log.seek(0)
        lines = log.read().strip().splitlines()
        return clean(lines[-1])[:80] if lines else "swaylock failed"


def lock_and_suspend(lock):
    """If it was going to lock and cannot, it does not suspend."""
    err = lock_screen() if lock else None
    return f"not suspended, could not lock: {err}" if err else power("suspend")


def session_action(s, i, lock):
    work = (log_out, lambda: power("poweroff"), lambda: power("reboot"),
            lambda: lock_and_suspend(lock))[i]
    # An error may be left behind the lock screen: give time to unlock and read it.
    start_task(s, SESSION[i][3], work, secs=60 if lock else 8)


def draw_session(scr, s, h, w):
    draw_header(scr, "Session", ())
    for i, (name, what, _, _) in enumerate(SESSION):
        y, sel = 4 + 2 * i, i == s.ses_sel
        put(scr, y, 2, G["sel"] if sel else " ", C("accent") | curses.A_BOLD)
        put(scr, y, 4, name, (C("accent") | curses.A_BOLD) if sel else C("text"))
        put(scr, y, 15, what, C("dim"))


def keys_session(s, ch):
    if ch in (curses.KEY_UP, "k"):
        s.ses_sel = (s.ses_sel - 1) % len(SESSION)
    elif ch in (curses.KEY_DOWN, "j"):
        s.ses_sel = (s.ses_sel + 1) % len(SESSION)
    elif ch in ("\n", "\r", curses.KEY_ENTER):
        if s.busy:
            report(s, "wait, an operation is in progress")
        else:
            warning = SESSION[s.ses_sel][2]
            lock, warning = (False, warning) if warning else lock_plan()
            # Cancel first: Enter twice must not power off
            s.confirm = dict(action=s.ses_sel, yes=False, lock=lock, warning=warning)


def draw_confirm(scr, s, h, w):
    name, warning = SESSION[s.confirm["action"]][0], s.confirm["warning"]
    bx, by, bw = draw_box(scr, h, w)
    put(scr, by + 1, bx + 2, f"{name}?", C("accent") | curses.A_BOLD)
    put(scr, by + 3, bx + 2, warning[:bw - 4], C("text"))
    x = bx + 2
    for text, active in (("Cancel", not s.confirm["yes"]), (name, s.confirm["yes"])):
        attr = (C("accent") | curses.A_REVERSE | curses.A_BOLD) if active else C("dim")
        x += put(scr, by + 5, x, f" {text} ", attr) + 2


def keys_confirm(s, ch):
    c = s.confirm
    if ch in (curses.KEY_LEFT, "h"):
        c["yes"] = False
    elif ch in (curses.KEY_RIGHT, "l"):
        c["yes"] = True
    elif ch == "\t":
        c["yes"] = not c["yes"]
    elif ch in ("\x1b", "q", "Q"):
        s.confirm = None
    elif ch in ("\n", "\r", curses.KEY_ENTER):
        s.confirm = None
        if c["yes"]:
            session_action(s, c["action"], c["lock"])


# ---------------------------------------------------------------- Storage tab

LSBLK = "NAME,PATH,MAJ:MIN,TYPE,FSTYPE,UUID,LABEL,SIZE,MOUNTPOINTS,RM,TRAN,ROTA,MODEL,PARTTYPE"
NOT_FILES = ("swap", "LVM2_member", "linux_raid_member", "zfs_member")
EFI_PART = "c12a7328-f81f-11d2-ba4b-00a0c93ec93b"
SYSTEM_DIRS = ("/", "/boot", "/boot/efi", "/efi", "/home", "/usr", "/var")


def fmt_size(n):
    """Powers of 1000, like the size printed on the disks."""
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if n < 999.5 or unit == "TB":
            return f"{n:.1f} {unit}" if n < 9.95 and unit != "B" else f"{n:.0f} {unit}"
        n /= 1000


def mounted_at():
    """Folders where something is mounted right now."""
    out = set()
    for line in (read_str("/proc/self/mounts") or "").splitlines():
        out.add(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), line.split(" ")[1]))
    return out


def disc_inside(majmin):
    """What udev says about a CD/DVD drive: none, audio or data."""
    info = read_str(f"/run/udev/data/b{majmin}") or ""
    if "E:ID_CDROM_MEDIA=1" not in info:
        return "none"
    if "E:ID_CDROM_MEDIA_TRACK_COUNT_AUDIO=" in info and "TRACK_COUNT_DATA=" not in info:
        return "audio"
    return "data"


class Disks:
    """Everything with files that is connected: one entry per partition, mounted or not."""

    def __init__(self):
        self.refreshing = self.loaded = False
        self.items, self.error = [], None
        self.events, self.ejected = [], {}      # news to tell; when each disk was ejected
        self.known, self.waiting = None, set()
        self.lock = threading.Lock()

    def refresh(self):
        with self.lock:                         # the timer and a task may coincide
            self._refresh()

    def _refresh(self):
        p = run("lsblk", "--json", "--bytes", "--output", LSBLK)
        if ok(p):
            found = []
            for disk in json.loads(p.stdout)["blockdevices"]:
                self._walk(disk, disk, None, found)
            seen, mounted = set(), {d["uuid"] for d in found if d["mount"] and d["uuid"]}
            items = []
            for d in found:
                # a btrfs over several disks is only one; a RAID hangs from each of its disks
                if d["dev"] in seen or (not d["mount"] and d["uuid"] in mounted):
                    continue
                seen.add(d["dev"])
                items.append(d)
            items.sort(key=lambda d: (d["mount"] != "/", d["removable"]))
            self.items, self.error = items, None
            self._compare()
        else:
            self.error = first_err(p, "lsblk did not answer")
        self.loaded = True

    def _compare(self):
        """Notes which disks, cards or discs have come and gone since last time."""
        now = {}
        for d in self.items:
            if d["state"] not in ("no disc", "no card"):
                k = now.setdefault(d["disk"], dict(name=d["name"], mounted=False, blank=True))
                k["mounted"] |= bool(d["mount"]) and not d["rom"]
                k["blank"] &= d["state"] == "no format"
        if self.known is None:                  # the ones already there are not news
            self.known = now
            return
        for disk in [x for x in now if x not in self.known]:
            if now[disk]["blank"] and disk not in self.waiting:
                self.waiting.add(disk)          # just plugged in: its partitions may take a moment
                del now[disk]
                continue
            self.ejected.pop(disk, None)
            self.events.append((True, f"{now[disk]['name']} connected"))
        self.waiting &= {d["disk"] for d in self.items} - set(now)
        for disk, k in self.known.items():
            if disk in now or time.time() - self.ejected.get(disk, 0) < 15:
                continue                        # already said that it could be removed
            self.events.append((False, f"{k['name']} was removed without ejecting: check its latest files")
                               if k["mounted"] else (True, f"{k['name']} disconnected"))
        self.known = now

    def _walk(self, node, disk, crypt, found):
        kids, fs = node.get("children") or [], node["fstype"]
        mounts = [m for m in node["mountpoints"] or [] if m and m.startswith("/")]
        if fs == "crypto_LUKS" and kids:
            crypt = node["path"]
        for k in kids:
            self._walk(k, disk, crypt, found)
        rom, whole = node["type"] == "rom", node is disk
        if not mounts:
            if kids or fs in NOT_FILES or node["type"] == "loop" or node["name"].startswith("zram"):
                return
            if not (fs or rom or whole) or (node["parttype"] or "").lower() == EFI_PART:
                return                      # reserved partitions, nothing to see there
        state = "ready"
        if not mounts:
            state = "unmounted"
            if rom:
                state = {"none": "no disc", "audio": "audio CD"}.get(disc_inside(node["maj:min"]), state)
            elif not int(node["size"] or 0):
                state = "no card"
            elif fs == "crypto_LUKS":
                state = "locked"
            elif not fs:
                state = "no format"
        usb, card = disk["tran"] == "usb", disk["name"].startswith("mmcblk")
        kind = "CD/DVD" if rom else "USB" if usb else "SD card" if card else \
            "HDD" if disk["rota"] else "SSD"
        mount = min(mounts, key=len) if mounts else None
        model = clean((disk["model"] or "").strip())
        name = clean(node["label"] or "") or ("System" if mount == "/" else None) or \
            (clean(os.path.basename(mount)) if mount and not usb and not rom else None) or \
            model or f"{kind} disk"
        used = free = None
        total = int(node["size"] or 0)
        if mount:
            try:
                v = os.statvfs(mount)
                total, free = v.f_blocks * v.f_frsize, v.f_bavail * v.f_frsize
                used = (v.f_blocks - v.f_bfree) * v.f_frsize
            except OSError:
                pass
        found.append(dict(dev=node["path"], disk=disk["path"], uuid=node["uuid"], name=name, model=model,
                          kind=kind, mount=mount, mounts=mounts, state=state, rom=rom, crypt=crypt,
                          removable=bool(usb or rom or card or disk["rm"]),
                          total=total, used=used, free=free))


def disk_index(s):
    """Position of the selected disk, although others come and go."""
    items = s.disks.items
    i = next((i for i, d in enumerate(items) if d["dev"] == s.disk_sel), 0)
    s.disk_sel = items[i]["dev"] if items else None
    return i


def check_browse(s):
    """If the disk being browsed is unplugged or unmounted, back to the list."""
    b = s.browse
    if b and not (os.path.exists(b["dev"]) and b["root"] in mounted_at()):
        s.browse = None
        s.t_disk = 0
        if s.msg_ok or not s.msg:           # it may already say that it was removed
            report(s, f"{b['name']} is no longer available", secs=8)


def draw_storage(scr, s, h, w):
    if s.browse:
        draw_browse(scr, s, s.browse, h, w)
        return
    items = s.disks.items
    n = len(items)
    disks = len({d["disk"] for d in items})
    draw_header(scr, "Storage", [(f"{disks} disk{'' if disks == 1 else 's'}", C("dim"))] if n else ())
    if not n:
        text = f"{spinner()} reading…" if not s.disks.loaded else s.disks.error or "no disks found"
        put(scr, 4, 4, text, C("dim"))
        return
    sel = disk_index(s)
    fit = max(1, (h - 6) // 3)              # three rows each
    top = max(0, min(sel - fit // 2, n - fit))
    for i, d in enumerate(items[top:top + fit], top):
        y, on = 4 + 3 * (i - top), i == sel
        put(scr, y, 2, G["sel"] if on else " ", C("accent") | curses.A_BOLD)
        kind = d["kind"] + (f" {G['dot']} {d['model']}" if d["model"] not in ("", d["name"]) else "")
        x = 4 + put(scr, y, 4, d["name"][:w // 2], C("accent" if on else "text") | curses.A_BOLD) + 2
        x += put(scr, y, x, kind, C("cyan")) + 2
        if d["mount"]:
            x += put(scr, y, x, clean(tilde(d["mount"])), C("dim")) + 2
        if on and can_eject(s, d):
            put(scr, y, max(x, w - 18), "e: eject safely", C("accent"))
        draw_space(scr, d, y + 1, w)
    if top > 0:
        put(scr, 4, w - 3, "▲" if G["sel"] == "▶" else "^", C("dim"))
    if top + fit < n:
        put(scr, 4 + 3 * fit - 2, w - 3, "▼" if G["sel"] == "▶" else "v", C("dim"))


def draw_space(scr, d, y, w):
    if d["used"] is None:
        size, sep = fmt_size(d["total"]), f" {G['dot']} "
        text = {"unmounted": f"{size} in total{sep}Enter to see its space and files",
                "locked": f"{size} in total{sep}encrypted and locked",
                "no format": f"{size} in total{sep}no format this panel knows",
                "no disc": "no disc inside", "no card": "no card inside",
                "audio CD": "audio CD, it has no files"}.get(d["state"], "could not read its space")
        put(scr, y, 4, text, C("dim"))
        return
    text = f" {G['dot']} ".join((f"{fmt_size(d['used'])} used", f"{fmt_size(d['free'])} free",
                                 f"{fmt_size(d['total'])} total"))
    usable = d["used"] + d["free"]          # like df: without what is reserved for root
    pct = 100 * d["used"] / usable if usable else 0
    x, room = 4, min(30, w - len(text) - 13)
    if room >= 6:                           # in a narrow window, only the numbers
        name = "cyan" if d["rom"] else "red" if pct >= 90 else "yellow" if pct >= 75 else "green"
        bar(scr, y, x, room, pct, None, C(name))
        x += room + 1
        x += put(scr, y, x, f"{pct:3.0f}%", C(name) | curses.A_BOLD) + 2
    put(scr, y, x, text, C("text"))


def draw_browse(scr, s, b, h, w):
    items, sel = b["items"], b["sel"]
    where, room = clean(b["path"]), w - len(b["name"]) - 9
    if len(where) > room:
        where = "…" + where[-max(1, room - 1):]
    draw_header(scr, b["name"], [(where, C("text"))])
    dirs = sum(d["dir"] and d["name"] != ".." for d in items)
    put(scr, 3, 4, f"{dirs} folder{'' if dirs == 1 else 's'}, {b['n']} file{'' if b['n'] == 1 else 's'}",
        C("dim"))
    lw = draw_files(scr, items, sel, h, w)
    it = items[sel]
    y, px, pw = 5, lw + 2, w - lw - 4
    if it["dir"]:
        text = "Enter: open folder" if it["name"] != ".." else \
            "Enter: back to the disks" if b["path"] == b["root"] else "Enter: up one folder"
        put(scr, y, px, text[:pw], C("dim"))
        return
    if it["size"] is None:
        put(scr, y, px, "not a file that can be opened"[:pw], C("yellow"))
        return
    if is_picture(it):
        y += draw_preview(scr, s, it["path"], y, px, pw, h - 10) + 1
    else:
        name = clean(it["name"])            # whole: the list may have cut it
        for i in range(0, min(len(name), 3 * pw), pw):
            put(scr, y, px, name[i:i + pw], C("text") | curses.A_BOLD)
            y += 1
        y += 1
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(it["time"]))
    put(scr, y, px, f"{fmt_size(it['size'])} {G['dot']} {when}"[:pw], C("dim"))


def keys_storage(s, ch, h):
    if ch == "v":
        s.prev.toggle()
        return
    enter = ch in ("\n", "\r", curses.KEY_ENTER)
    b = s.browse
    if not b:
        items = s.disks.items
        if not items:
            return
        i = disk_index(s)
        if ch in (curses.KEY_UP, "k"):
            s.disk_sel = items[max(0, i - 1)]["dev"]
        elif ch in (curses.KEY_DOWN, "j"):
            s.disk_sel = items[min(len(items) - 1, i + 1)]["dev"]
        elif enter or ch in (curses.KEY_RIGHT, "l"):
            open_disk(s, items[i])
        elif ch == "e":
            eject(s, items[i])
        elif ch == "r":
            s.t_disk = 0
        return
    it = b["items"][b["sel"]]
    if ch == "e":
        d = next((d for d in s.disks.items if d["dev"] == b["dev"]), None)
        if d and not s.busy:
            s.browse, s.disk_sel = None, d["dev"]
            eject(s, d)
    elif move_files(b, ch, h):
        pass
    elif ch == "\x1b":
        s.browse = None
    elif ch in (curses.KEY_LEFT, "h", curses.KEY_BACKSPACE, "\x7f", "\b") or (enter and it["name"] == ".."):
        if b["path"] == b["root"]:
            s.browse = None
        else:
            goto(s, os.path.dirname(b["path"]), b["path"], b)
    elif ch == ".":
        b["hidden"] = not b["hidden"]
        goto(s, b["path"], it["path"], b)
    elif it["dir"]:
        if it["name"] != ".." and (enter or ch in (curses.KEY_RIGHT, "l")):
            goto(s, it["path"], None, b)
    elif enter:
        open_file(s, it)


def open_disk(s, d):
    why = {"locked": f"it is encrypted; unlock it first:  udisksctl unlock -b {d['dev']}",
           "no format": "it has no format this panel knows", "no disc": "there is no disc inside",
           "no card": "there is no card inside", "audio CD": "an audio CD has no files to show"}
    if d["state"] in why:
        report(s, why[d["state"]], secs=8)
        return
    if d["state"] == "unmounted" and not shutil.which("udisksctl"):
        report(s, "to open it:  sudo pacman -S udisks2", secs=8)
        return

    def work():
        if d["state"] == "unmounted":
            p = run("udisksctl", "mount", "-b", d["dev"], "--no-user-interaction", timeout=60)
            if not ok(p):
                err = first_err(p, "udisksctl did not answer")
                if "NotAuthorized" in (p.stderr if p else ""):
                    s.auth = d              # disks inside the laptop ask for the password
                    return None
                if "AlreadyMounted" not in p.stderr if p else True:
                    return f"could not open it: {err.split(': ')[-1]}"
        return browse_disk(s, d["dev"])
    start_task(s, f"Opening {d['name']}…", work)        # in the background: a CD takes its time


def browse_disk(s, dev):
    s.disks.refresh()
    d = next((d for d in s.disks.items if d["dev"] == dev), None)
    if not d or not d["mount"]:
        return "it could not be opened"
    goto(s, d["mount"], None, dict(hidden=False, root=d["mount"], dev=dev, name=d["name"]))
    return None


def mount_asking(scr, s):
    """udisksctl asks for the password itself, so the panel steps aside."""
    d, s.auth = s.auth, None
    with suspended(scr, f"Opening {d['name']} needs your password."):
        try:
            done = subprocess.run(["udisksctl", "mount", "-b", d["dev"]]).returncode == 0
        except (OSError, KeyboardInterrupt):
            done = False
    if done:
        start_task(s, f"Opening {d['name']}…", lambda: browse_disk(s, d["dev"]))
    else:
        report(s, f"{d['name']} was not opened")


def open_file(s, it):
    if it["size"] is None:
        report(s, "this is not a file that can be opened")
    elif not has_gui():
        report(s, "files can only be opened in the graphical session")
    elif not shutil.which("xdg-open"):
        report(s, "to open files:  sudo pacman -S xdg-utils", secs=8)
    else:
        def work():
            p = subprocess.Popen(["xdg-open", it["path"]], stdin=subprocess.DEVNULL, start_new_session=True,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:                            # it may last as long as the program it opens
                code = p.wait(timeout=2)
            except subprocess.TimeoutExpired:
                threading.Thread(target=p.wait, daemon=True).start()
                return None
            return f"no program could open {clean(it['name'])}" if code else None
        start_task(s, f"Opening {clean(it['name'])}…", work)


def can_eject(s, d):
    """Never the disk the system runs from, even if it is a USB one."""
    return d["removable"] and d["state"] != "no card" and not any(
        m in SYSTEM_DIRS for x in s.disks.items if x["disk"] == d["disk"] for m in x["mounts"])


def users_of(mounts):
    """Names of this user's programs with something open in those folders."""
    def inside(path):
        return any(path == m or path.startswith(m.rstrip("/") + "/") for m in mounts)
    names = []
    for pid, name, _ in my_procs():
        paths = []
        for link in (f"/proc/{pid}/cwd", *glob.glob(f"/proc/{pid}/fd/*")):
            with contextlib.suppress(OSError):
                paths.append(os.readlink(link))
        with contextlib.suppress(OSError), open(f"/proc/{pid}/maps", errors="replace") as f:
            paths += [p[5].rstrip("\n") for p in (line.split(None, 5) for line in f) if len(p) == 6]
        if any(map(inside, paths)):
            names.append(clean(name.lstrip("-")))       # login shells are called "-bash"
    return sorted(set(names))


def eject(s, d):
    """Unmounts everything on that disk, which saves what was pending, and turns it off if USB."""
    parts = [x for x in s.disks.items if x["disk"] == d["disk"]]
    if not can_eject(s, d):
        report(s, "there is no card inside" if d["state"] == "no card" else
               "this disk is part of the laptop: it cannot be ejected")
        return
    if not d["rom"] and not shutil.which("udisksctl"):
        report(s, "to eject it:  sudo pacman -S udisks2", secs=8)
        return

    def failed(p):
        s.disks.ejected.pop(d["disk"], None)
        return f"not ejected: {first_err(p, 'it did not answer').split(': ')[-1]}"

    def work():
        s.disks.ejected[d["disk"]] = time.time() + 120      # unmounting may be slow
        for x in parts:
            for _ in x["mounts"]:
                p = run("udisksctl", "unmount", "-b", x["dev"], "--no-user-interaction", timeout=120)
                if p and p.returncode and re.search("DeviceBusy|busy", p.stderr):
                    failed(p)
                    who = users_of(x["mounts"])
                    more = f" and {len(who) - 3} more" if len(who) > 3 else ""
                    return f"not ejected, in use by: {', '.join(who[:3])}{more}" if who else \
                        "not ejected: a program is using it"
                if not ok(p):
                    return failed(p)
            if x["crypt"]:
                p = run("udisksctl", "lock", "-b", x["crypt"], "--no-user-interaction", timeout=30)
                if not ok(p):
                    return failed(p)
        text = f"{d['name']}: you can remove it now"
        if d["rom"]:
            p = run("eject", d["dev"], timeout=30)
            if not ok(p):
                return failed(p)
            text = "disc ejected"
        elif d["kind"] == "USB":
            p = run("udisksctl", "power-off", "-b", d["disk"], "--no-user-interaction", timeout=30)
            if not ok(p):                   # everything is saved: only the power stays on
                text += " (it could not be turned off)"
        s.disks.ejected[d["disk"]] = time.time()
        s.disks.events.append((True, text))
        return None
    start_task(s, f"Ejecting {d['name']}, do not remove it yet…", work, s.disks.refresh)


# ---------------------------------------------------------------- tasks and messages

class State:
    pass


def report(s, err, ok_text=None, secs=4):
    if err:
        s.msg, s.msg_ok = err, False
    elif ok_text:
        s.msg, s.msg_ok = ok_text, True
    else:
        return
    s.msg_until = time.time() + secs


def safe(fn):
    def wrapper():
        try:
            fn()
        except Exception:
            pass
    return wrapper


def start_task(s, text, fn, then=None, ok_text=None, secs=4):
    """Runs a slow operation (connect, pair…) without freezing the interface."""
    if s.busy:
        report(s, "wait, an operation is in progress")
        return
    s.busy = text

    def work():
        try:
            err = fn()
        except Exception as e:          # an odd failure must not kill the thread
            err = f"error: {e}"
        if then:
            safe(then)()
        s.busy = None
        report(s, err, ok_text, secs)
    threading.Thread(target=work, daemon=True).start()


def start_refresh(obj):
    if obj.refreshing:
        return
    obj.refreshing = True

    def work():
        try:
            obj.refresh()
        except Exception:
            pass
        finally:
            obj.refreshing = False
    threading.Thread(target=work, daemon=True).start()


def fan_guard(s):
    f, t = s.fan, s.cpu.temp
    if not (f.controllable and f.level and f.level.isdigit() and int(f.level) < 7):
        return
    if t is None or t < FAN_SAFE_TEMP or time.time() < s.fan_guard:
        return
    s.fan_guard = time.time() + 30
    err = write_sysfs([Fan.PATH], "level auto", None)
    f.read()
    report(s, f"{t:.0f} °C! " + ("set the fan to auto" if err else "fan put back on auto"),
           secs=8)


@contextlib.contextmanager
def suspended(scr, why="This action needs root permissions (sudo)."):
    curses.def_prog_mode()
    curses.endwin()
    print(f"\n  {why}\n", flush=True)
    try:
        yield
    finally:
        curses.reset_prog_mode()
        scr.clear()
        scr.refresh()


# ---------------------------------------------------------------- notices line

BT_LOW = 20               # % from which a device's battery is a warning


def draw_notices(scr, s, w):
    """Row 1, in every tab: microphone and camera in use, and Bluetooth batteries."""
    parts = []
    for what, names in (("Microphone", s.use.mic), ("Camera", s.use.cam)):
        if names:
            more = f" +{len(names) - 2}" if len(names) > 2 else ""
            parts.append((f"{G['on']} {what}: {', '.join(names[:2])}{more}", C("red") | curses.A_BOLD))
    for name, pct in s.bt.batteries():
        low = pct <= BT_LOW
        parts.append((f"{name[:20]} {pct}%{' low battery' if low else ''}",
                      C("yellow") | curses.A_BOLD if low else C("dim")))
    x = 2
    for text, attr in parts:
        if x > 2 and x + len(text) > w - 2:         # whole or not at all
            continue
        x += put(scr, 1, x, text, attr) + 3


# ---------------------------------------------------------------- main loop

def draw(scr, s):
    s.overlay = []
    scr.erase()
    h, w = scr.getmaxyx()
    if w < 46 or h < 16:
        put(scr, 0, 0, "Window too small: min. 46×16")
        scr.refresh()
        paint_overlay(s)
        return

    # title with tabs
    ta = title_attr()
    put(scr, 0, 0, " " * (w - 1), ta)
    x = 1 + put(scr, 0, 1, G["logo"] + " ", ta)
    wide = w >= 11 + sum(len(TABS[t]) + 4 for t in s.tabs)
    for i, t in enumerate(s.tabs):
        lab = f" {i + 1} {TABS[t]} " if wide or t == s.tab else f" {i + 1} "
        x += put(scr, 0, x, lab, title_attr(t == s.tab)) + 1
    right = time.strftime("%H:%M")
    if s.bat:
        right = f"{s.bat['pct']}%{' ' + G['bolt'] if s.bat['ac'] else ''}   {right}"
    if x + len(right) + 3 < w:
        put(scr, 0, w - 2 - len(right), right, ta)

    if s.qr:
        draw_qr(scr, s, h, w)
    else:
        draw_notices(scr, s, w)
        (draw_system, draw_bt, draw_wifi, draw_desktop, draw_session, draw_storage)[s.tab](scr, s, h, w)

    # message / operation in progress
    if s.busy:
        put(scr, h - 2, 2, f"{spinner()} {s.busy}", C("cyan") | curses.A_BOLD)
    elif s.msg:
        put(scr, h - 2, 2, s.msg, (C("green") if s.msg_ok else C("red")) | curses.A_BOLD)

    if s.qr:
        help_bar(scr, h, (("Tab", "show password"), ("Esc", "close")) if s.qr["password"] else
                 (("Esc", "close"),))
    elif s.modal:
        draw_modal(scr, s, h, w)
        help_bar(scr, h, (("Enter", "connect"), ("Tab", "show"), ("Esc", "cancel")))
    elif s.confirm:
        draw_confirm(scr, s, h, w)
        help_bar(scr, h, ((G["lr"], "choose"), ("Enter", "accept"), ("Esc", "cancel")))
    elif s.tab == 4:
        help_bar(scr, h, (("Tab", "tab"), (G["ud"], "select"), ("Enter", "choose"), ("q", "quit")))
    elif s.tab == 5 and s.browse:
        help_bar(scr, h, ((G["ud"], "select"), ("Enter", "open"), (G["lr"][0], "up"),
                          ("v", "view"), (".", "hidden"), ("e", "eject"), ("Esc", "disks")))
    elif s.tab == 5:
        help_bar(scr, h, (("Tab", "tab"), (G["ud"], "select"), ("Enter", "open"), ("e", "eject"),
                          ("q", "quit")))
    elif s.tab == 0:
        help_bar(scr, h, (("Tab", "tab"), (G["ud"], "select"), (G["lr"], "adjust"),
                          ("m", "mute"), ("q", "quit")))
    elif s.tab == 3 and s.picker:
        help_bar(scr, h, ((G["ud"], "select"), ("Enter", "set"), ("d", "daily"), (G["lr"][0], "up"),
                          ("v", "view"), (".", "hidden"), ("Esc", "back")))
    elif s.tab == 3:
        pick = ((G["lr"], "monitor"),) if len(monitors(s)) > 1 else ()
        help_bar(scr, h, (("Tab", "tab"), *pick, ("Enter", "choose picture"), ("v", "view"),
                          ("q", "quit")))
    else:
        last = ("s", "QR") if s.tab == 2 and s.view[2]["section"] == 0 else ("r", "search")
        help_bar(scr, h, (("Tab", "tab"), (G["lr"], "section"), (G["ud"], "select"),
                          ("Enter", "connect"), ("p", "on/off"), last, ("q", "quit")))
    scr.refresh()
    paint_overlay(s)


def refresh_system(s):
    s.bl.read()
    s.vol.read()
    s.bat = read_battery()
    s.cpu.read()
    s.fan.read()


def main(scr):
    init_colors()
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    scr.keypad(True)

    s = State()
    s.bl, s.vol, s.prof = Backlight(), Volume(), detect_profile()
    s.cpu, s.fan, s.bt, s.wifi = CpuInfo(), Fan(), Bluetooth(), Wifi()
    s.apps = TopApps()
    s.tab = s.sel = s.ses_sel = 0
    s.view = {t: dict(section=0, idx=[0, 0], key=[None, None]) for t in (1, 2)}
    s.desk = Desktop()
    s.tabs = [t for t in range(len(TABS)) if t != 3 or s.desk.present]
    s.prev, s.disks = Previews(), Disks()
    s.disk_sel = s.browse = s.auth = None
    s.picker = s.last_dir = s.note = None
    s.overlay, s.pix, s.painted, s.mon = [], {}, None, None
    s.modal = s.busy = s.qr = s.confirm = None
    s.use = InUse()
    s.msg, s.msg_ok, s.msg_until = "", False, 0.0
    s.fan_guard = 0.0
    refresh_system(s)
    if s.prof:
        s.prof.read()
    t_fast = time.time() + 1
    t_slow = t_fast + 4
    s.t_net = s.t_disk = t_use = t_bt = 0.0

    try:
        while True:
            now = time.time()
            if now >= t_fast:
                refresh_system(s)
                fan_guard(s)
                t_fast = now + 1
            if s.tab == 0:
                s.apps.read()
            if now >= t_slow:
                if s.prof:
                    s.prof.read()
                t_slow = now + 5
            if s.tab in (1, 2, 3) and now >= s.t_net:
                start_refresh((s.bt, s.wifi, s.desk)[s.tab - 1])
                s.t_net = now + (1 if s.tab == 1 and s.bt.scanning else 2)
            if now >= s.t_disk:                 # in every tab, to tell when one is connected
                start_refresh(s.disks)
                s.t_disk = now + 2
            while s.disks.events:
                good, text = s.disks.events.pop(0)
                report(s, None if good else text, text, secs=10)
            if now >= t_use:
                start_refresh(s.use)
                t_use = now + InUse.EVERY
            if s.tab != 1 and now >= t_bt:      # in its own tab it is already refreshed
                start_refresh(s.bt)
                t_bt = now + 30
            if s.qr and now > s.qr["until"]:
                s.qr = None
            if s.msg and now > s.msg_until:
                s.msg = ""

            if s.auth and not s.busy:
                mount_asking(scr, s)
            check_browse(s)

            draw(scr, s)
            animating = s.busy or s.bt.scanning or s.wifi.scanning or \
                (s.tab == 1 and s.bt.powered is None) or (s.tab == 2 and s.wifi.enabled is None) or \
                (s.tab == 3 and (s.prev.loading or not s.desk.loaded)) or \
                (s.tab == 5 and (s.prev.loading or not s.disks.loaded))
            scr.timeout(100 if animating else 500)
            try:
                ch = scr.get_wch()
            except curses.error:
                continue

            s.painted = None                # after a key press or a resize, redraw the picture
            h, _ = scr.getmaxyx()
            if s.qr:
                keys_qr(s, ch)
            elif s.modal:
                keys_modal(s, ch)
            elif s.confirm:
                keys_confirm(s, ch)
            elif ch in ("q", "Q"):
                break
            elif ch in ("\t", curses.KEY_BTAB, *"123456"[:len(s.tabs)]):
                if ch in ("\t", curses.KEY_BTAB):
                    i = s.tabs.index(s.tab) + (1 if ch == "\t" else -1)
                    s.tab = s.tabs[i % len(s.tabs)]
                else:
                    s.tab = s.tabs[int(ch) - 1]
                s.t_net = 0
                if s.tab in (1, 2):
                    enter_section(s, s.tab)
            elif s.tab == 0:
                keys_system(scr, s, ch, h)
            elif s.tab == 3:
                keys_desktop(scr, s, ch, h)
            elif s.tab == 4:
                keys_session(s, ch)
            elif s.tab == 5:
                keys_storage(s, ch, h)
            else:
                keys_net(scr, s, ch, h)
    finally:
        s.bt.stop_scan()


def entry():
    os.environ.setdefault("ESCDELAY", "25")
    locale.setlocale(locale.LC_ALL, "")
    if locale.getpreferredencoding(False).lower().replace("-", "") != "utf8":
        G.update(ASCII_G)
    try:
        curses.wrapper(main)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(entry())
