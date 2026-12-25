#!/usr/bin/env python3
"""
thinkpad-tui — panel en terminal para el ThinkPad L490 con Arch Linux.

Pestañas
  1 Sistema    brillo · volumen · perfil de CPU · ventilador · batería · procesador
  2 Bluetooth  dispositivos memorizados y búsqueda de nuevos   (bluetoothctl)
  3 Wi-Fi      redes guardadas y búsqueda de nuevas            (NetworkManager)
  4 Desktop    fondo de pantalla en labwc; solo sale con interfaz gráfica  (swaybg)

Dependencias:  brightnessctl  wireplumber  bluez  bluez-utils  networkmanager
Desktop:       swaybg
Opcional:      power-profiles-daemon   → perfil de CPU sin sudo
               python-pillow (o imagemagick, o ffmpeg)   → ver las fotos antes de elegir

El fondo se guarda en ~/.config/thinkpad-tui/fondo.sh, y una línea en el
autostart de labwc lo vuelve a poner al iniciar sesión. Con varios monitores,
←→ elige si la foto es para todos o solo para uno.

Ventilador: thinkpad_acpi trae el control apagado. Para activarlo:
    echo "options thinkpad_acpi fan_control=1" | sudo tee /etc/modprobe.d/thinkpad_acpi.conf
y reinicia. Cambiar el nivel pide sudo. Si la CPU llega a 85 °C con un nivel
manual bajo, el panel intenta devolver el ventilador a «auto».

Teclas:  Tab / 1 2 3 4 pestaña   ↑↓ elegir   ←→ ajustar o sección   Enter conectar
         m silenciar   p encender/apagar   r buscar   q salir
         en Desktop: v cambia la vista previa entre bloques y letras
Entorno: BTUI_STEP=5 (paso en %)   BTUI_BACKLIGHT=intel_backlight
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
import socket
import struct
import subprocess
import sys
import threading
import time

STEP = int(os.environ.get("BTUI_STEP", "5"))
BRIGHT_MIN = 1            # nunca a 0 %: en el L490 eso apaga el panel
FAN_SAFE_TEMP = 85        # °C a partir de los que se fuerza el ventilador a auto
TABS = ("Sistema", "Bluetooth", "Wi-Fi", "Desktop")

G = dict(full="█", empty="█", empty_nc="░", spark="▁▂▃▄▅▆▇█", sig="▂▄▆█",
         spin="⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏", sel="▶", logo="◆", bolt="↯", dot="·", sep="─",
         on="●", off="○", bullet="•", box="┌┐└┘─│", ud="↑↓", lr="←→")
ASCII_G = dict(full="#", empty="-", empty_nc="-", spark="_.-=#", sig=".oO#",
               spin="|/-\\", sel=">", logo="*", bolt="+", dot="-", sep="-",
               on="*", off="o", bullet="*", box="++++-|", ud="^v", lr="<>")

ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


# ---------------------------------------------------------------- utilidades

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
    """Quita caracteres de control (un SSID raro no debe romper la pantalla)."""
    return "".join(c if c.isprintable() else "?" for c in text)


def step_choice(opts, cur, delta):
    i = opts.index(cur) if cur in opts else (-1 if delta > 0 else len(opts))
    j = max(0, min(len(opts) - 1, i + delta))
    return None if j == i else opts[j]


# ---------------------------------------------------------------- brillo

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
            return "no hay pantalla con brillo ajustable"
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
                err = "instala brightnessctl:  sudo pacman -S brightnessctl"
        self.read()
        return err


# ---------------------------------------------------------------- volumen

class Volume:
    def __init__(self):
        if shutil.which("wpctl"):
            self.kind, self.desc = "wpctl", "PipeWire · salida por defecto"
        elif shutil.which("pactl"):
            self.kind, self.desc = "pactl", "PulseAudio · salida por defecto"
        else:
            self.kind, self.desc = None, "instala wireplumber (wpctl)"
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
            return "sin control de volumen: sudo pacman -S wireplumber"
        self.read()
        return None if ok(p) else first_err(p)

    def toggle_mute(self):
        if self.kind == "wpctl":
            p = run("wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "toggle")
        elif self.kind == "pactl":
            p = run("pactl", "set-sink-mute", "@DEFAULT_SINK@", "toggle")
        else:
            return "sin control de volumen"
        self.read()
        return None if ok(p) else first_err(p)


# ---------------------------------------------------------------- batería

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
        if typ == "Battery" and read_str(p + "/scope") != "Device":   # fuera ratones, etc.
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
        if en is None:                       # baterías que informan en µAh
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


# ---------------------------------------------------------------- procesador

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
        name = "procesador"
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


# ---------------------------------------------------------------- escritura root

def write_sysfs(files, value, suspend):
    """Escribe en sysfs/proc; sin permiso usa sudo tee.
    suspend=None → sudo -n (sin preguntar, para acciones automáticas)."""
    try:
        for f in files:
            with open(f, "w") as fh:
                fh.write(value)
        return None
    except PermissionError:
        pass
    except OSError as e:
        return f"no se pudo escribir: {e.strerror}"
    if not shutil.which("sudo"):
        return "sin permisos: ejecuta como root"
    if suspend is None:
        p = run("sudo", "-n", "tee", *files, input=value)
        return None if ok(p) else "sin permisos (sudo pide contraseña)"
    try:
        with suspend():
            p = subprocess.run(["sudo", "tee", *files], input=value, text=True,
                               stdout=subprocess.DEVNULL)
    except KeyboardInterrupt:
        return "cancelado"
    except OSError as e:
        return str(e)
    return None if p.returncode == 0 else "sudo falló o se canceló"


# ---------------------------------------------------------------- ventilador

FAN_HINT = "control del ventilador desactivado: activa fan_control=1 (mira la cabecera del script)"


class Fan:
    PATH = "/proc/acpi/ibm/fan"
    OPTIONS = ["auto", "1", "2", "3", "4", "5", "6", "7", "full-speed"]
    LABELS = {"auto": "auto", "full-speed": "máx"}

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
        self.controllable = "commands:" in txt      # solo aparece con fan_control=1

    def set(self, level, suspend):
        if not self.controllable:
            return FAN_HINT
        err = write_sysfs([self.PATH], f"level {level}", suspend)
        self.read()
        return err


# ---------------------------------------------------------------- perfil CPU

ORDER = ["power-saver", "low-power", "power", "quiet", "cool", "powersave",
         "balance_power", "balanced", "balance_performance",
         "balanced-performance", "schedutil", "ondemand", "conservative",
         "userspace", "performance"]

LABELS = {
    "power-saver": "ahorro", "low-power": "ahorro", "quiet": "silencio",
    "cool": "frío", "balanced": "equilibrado", "balanced-performance": "eq+",
    "performance": "rendimiento",
    "power": "ahorro máx", "balance_power": "ahorro",
    "balance_performance": "equilibrado",
}


def order_key(o):
    return ORDER.index(o) if o in ORDER else len(ORDER) // 2


class PPD:
    desc = "vía power-profiles-daemon"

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
        return Sysfs("vía platform_profile (ACPI) · pide sudo", [pp],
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
            return Sysfs(f"vía {drv} EPP · pide sudo", epp, av, pre)

    if gov:
        av = (read_str(cpu + "/cpu0/cpufreq/scaling_available_governors") or "").split()
        if av:
            return Sysfs(f"vía {drv} governor · pide sudo", gov, sorted(av, key=order_key))
    return None


# ---------------------------------------------------------------- Bluetooth

BT_DEV = re.compile(r"^Device\s+([0-9A-Fa-f:]{17})[ \t]*(.*)$", re.M)
BT_KINDS = {
    "audio-headset": "auriculares", "audio-headphones": "auriculares",
    "audio-card": "altavoz", "input-mouse": "ratón", "input-keyboard": "teclado",
    "input-gaming": "mando", "input-tablet": "tableta", "phone": "móvil",
    "computer": "ordenador", "video-display": "pantalla",
    "multimedia-player": "reproductor",
}
BT_ERRORS = (
    ("page-timeout", "no responde: ¿está encendido y cerca?"),
    ("not available", "no está disponible: ¿encendido y cerca?"),
    ("authenticationfailed", "no se pudo emparejar (¿pide un PIN?)"),
    ("authenticationcanceled", "emparejamiento cancelado"),
    ("authenticationrejected", "el dispositivo rechazó el emparejamiento"),
    ("blocked", "bloqueado por rfkill"),
    ("not ready", "el Bluetooth está apagado"),
    ("profile-unavailable", "sin perfil compatible (¿falta wireplumber?)"),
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
        self.error = None if self.available else "instala bluez-utils:  sudo pacman -S bluez bluez-utils"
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
            self.error, self.powered = "bluetooth no responde:  sudo systemctl enable --now bluetooth", None
            return
        if "Controller" not in show:
            self.error, self.powered = "no se encuentra el adaptador Bluetooth", None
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
                            battery=int(bat.group(1)) if bat else None)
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
                hidden += 1             # sin nombre: casi siempre balizas BLE
                continue
            found.append(dict(mac=mac, name=name))
        found.sort(key=lambda d: d["name"].lower())
        self.paired, self.found, self.hidden = items, found, hidden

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
            return "bluetoothctl no respondió (tiempo agotado)"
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
    ("secrets were required", "contraseña incorrecta"),
    ("property is invalid", "contraseña no válida (mínimo 8 caracteres)"),
    ("no network with ssid", "la red ya no está a la vista"),
    ("not authorized", "sin permisos (polkit)"),
    ("insufficient privileges", "sin permisos (polkit)"),
    ("timeout", "tiempo agotado"),
)


def nm_fields(line):
    """Separa una línea de `nmcli -t` respetando los ':' escapados."""
    return [clean(p.replace("\\:", ":").replace("\\\\", "\\"))
            for p in re.split(r"(?<!\\):", line)]


class Wifi:
    def __init__(self):
        self.available = bool(shutil.which("nmcli"))
        self.error = None if self.available else "instala NetworkManager:  sudo pacman -S networkmanager"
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
            self.error = "NetworkManager no responde:  sudo systemctl enable --now NetworkManager"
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
            return "nmcli no respondió (tiempo agotado)"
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

    def set_radio(self, on):
        if on and shutil.which("rfkill"):
            run("rfkill", "unblock", "wifi")
        return self._result(self._nm("radio", "wifi", "on" if on else "off"))


# ---------------------------------------------------------------- colores

HAS_COLOR = False
HAS256 = False
DEFAULT_BG = -1
_pairs = {}

THEME = {            # (256 colores, 8 colores)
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


# ---------------------------------------------------------------- dibujo: piezas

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


# ---------------------------------------------------------------- pestaña Sistema

def system_rows(h):
    return 4 if h >= 23 else 3          # la fila del ventilador solo si cabe


def draw_system(scr, s, h, w):
    xl, xb, barw, xp = geometry(w)
    hint = C("dim")

    def label(y, i, text):
        sel = i == s.sel
        put(scr, y, 2, G["sel"] if sel else " ", C("accent") | curses.A_BOLD)
        put(scr, y, xl, text, (C("accent") | curses.A_BOLD) if sel else C("text"))

    # brillo
    y = 2
    label(y, 0, "Brillo")
    if s.bl.pct is None:
        put(scr, y, xb, "no disponible", hint)
        put(scr, y + 1, xb, "no hay nada en /sys/class/backlight", hint)
    else:
        pal = palette("bright")
        bar(scr, y, xb, barw, s.bl.pct, pal)
        put(scr, y, xp, f"{s.bl.pct:3d}%", color(pal[-1]) | curses.A_BOLD)
        put(scr, y + 1, xb, s.bl.name, hint)

    # volumen
    y = 5
    label(y, 1, "Volumen")
    if s.vol.pct is None:
        put(scr, y, xb, "no disponible", hint)
    else:
        pal = palette("vol")
        bar(scr, y, xb, barw, s.vol.pct, pal, solid=C("dim") if s.vol.muted else None)
        if s.vol.muted:
            put(scr, y, xp, "MUTE", C("red") | curses.A_BOLD)
        else:
            put(scr, y, xp, f"{s.vol.pct:3d}%", color(pal[-1]) | curses.A_BOLD)
    put(scr, y + 1, xb, s.vol.desc, hint)

    # perfil de CPU
    y = 8
    label(y, 2, "CPU")
    pr = s.prof
    if not pr or not pr.options:
        put(scr, y, xb, "sin control", hint)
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

    # batería
    put(scr, 11, 2, G["sep"] * (w - 4), C("empty"))
    y = 12
    put(scr, y, xl, "Batería", C("text"))
    b = s.bat
    if not b:
        put(scr, y, xb, "no se detecta batería", hint)
    else:
        lvl = "green" if b["pct"] >= 50 or b["status"] == "Charging" else "yellow" if b["pct"] >= 20 else "red"
        battr = C(lvl)
        bar(scr, y, xb, barw, b["pct"], None, solid=battr)
        put(scr, y, xp, f"{b['pct']:3d}%", battr | curses.A_BOLD)
        st = {"Charging": (f"{G['bolt']} cargando", "green"),
              "Discharging": ("descargando", "yellow" if b["pct"] >= 20 else "red"),
              "Full": ("llena", "green"),
              "Not charging": ("en pausa", "cyan")}.get(b["status"], (b["status"].lower(), "dim"))
        put(scr, y, xp + 6, st[0], C(st[1]))

        parts = []
        if b["watts"]:
            parts.append(f"{b['watts']:.1f} W")
        if b["hours"] is not None and b["hours"] < 48:
            parts.append(("quedan " if b["status"] == "Discharging" else "llena en ")
                         + fmt_hours(b["hours"]))
        if b["health"]:
            parts.append(f"salud {b['health']}%")
        parts.append("enchufado" if b["ac"] else "a batería")
        put(scr, y + 1, xb, f" {G['dot']} ".join(parts), hint)

    if h < 23:
        return

    # procesador
    cpu = s.cpu
    put(scr, 14, 2, G["sep"] * (w - 4), C("empty"))
    put(scr, 15, xl, "Procesador", C("text"))
    x = xb + put(scr, 15, xb, cpu.model, C("text") | curses.A_BOLD)
    cores = f"{cpu.cores} núcleos / " if cpu.cores else ""
    put(scr, 15, x, f"  {cores}{cpu.threads} hilos", hint)

    put(scr, 16, xl, "Uso", hint)
    if cpu.usage is None:
        put(scr, 16, xb, "midiendo…", hint)
    else:
        pal = palette("prof")
        bar(scr, 16, xb, barw, cpu.usage, pal)
        lvl = pal[min(len(pal) - 1, cpu.usage * len(pal) // 101)]
        put(scr, 16, xp, f"{cpu.usage:3d}%", color(lvl) | curses.A_BOLD)

    put(scr, 17, xl, "Frecuencia", hint)
    put(scr, 18, xl, "Por hilo", hint)
    if not cpu.freqs or not cpu.fmax:
        put(scr, 17, xb, "no disponible", hint)
    else:
        pal = palette("freq")
        avg = sum(cpu.freqs) / len(cpu.freqs)
        bar(scr, 17, xb, barw, 100 * avg / cpu.fmax, pal)
        x = xp + put(scr, 17, xp, f"{avg / 1e6:.1f} GHz", color(pal[-1]) | curses.A_BOLD)
        put(scr, 17, x + 1, f"máx {cpu.fmax / 1e6:.1f}", hint)
        sp = G["spark"]
        for i, f in enumerate(cpu.freqs):
            r = min(1.0, f / cpu.fmax)
            put(scr, 18, xb + 2 * i, sp[round(r * (len(sp) - 1))],
                color(pal[round(r * (len(pal) - 1))]))

    put(scr, 19, xl, "Temp.", hint)
    if cpu.temp is None:
        put(scr, 19, xb, "sin sensor", hint)
    else:
        t = cpu.temp
        tattr = C("green" if t < 60 else "yellow" if t < 80 else "red")
        bar(scr, 19, xb, barw, (t - 30) * 100 / 70, None, solid=tattr)
        put(scr, 19, xp, f"{t:.0f} °C", tattr | curses.A_BOLD)

    # ventilador (control)
    y = 20
    label(y, 3, "Ventilador")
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
            x += put(scr, y, x + 1, f"(nivel {fan.level})", C("yellow")) + 1
    elif rpm is None:
        put(scr, y, x, "no disponible", hint)
    if rpm is not None:
        x += 1 + put(scr, y, x + 1, f"{rpm} rpm" if rpm else "parado", hint)
    if fan.present and not fan.controllable:
        put(scr, y, x + 1, "· solo lectura", hint)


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
        report(s, s.bl.set(s.bl.pct + delta * STEP) if s.bl.pct is not None else "brillo no disponible")
    elif s.sel == 1:
        report(s, s.vol.set(s.vol.pct + delta * STEP) if s.vol.pct is not None else "volumen no disponible")
    elif s.sel == 2:
        if not s.prof or not s.prof.options:
            report(s, "sin control de perfil:  sudo pacman -S power-profiles-daemon")
        else:
            new = step_choice(s.prof.options, s.prof.cur, delta)
            if new:
                report(s, s.prof.set(new, suspend))
    elif s.sel == 3:
        if not s.fan.present:
            report(s, "no hay /proc/acpi/ibm/fan (¿módulo thinkpad_acpi?)")
        elif not s.fan.controllable:
            report(s, FAN_HINT)
        else:
            new = step_choice(Fan.OPTIONS, s.fan.level, delta)
            if new:
                report(s, s.fan.set(new, suspend))


# ---------------------------------------------------------------- pestañas de red

def cur_index(v, items, keyf):
    """Mantiene la selección por clave aunque la lista se reordene."""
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
        draw_header(scr, "Bluetooth", [(f"{spinner()} leyendo…", C("dim"))])
    else:
        on = bt.powered
        n_conn = sum(d["connected"] for d in bt.paired)
        parts = [(f"{G['on']} encendido" if on else f"{G['off']} apagado", C("green") if on else C("dim"))]
        if on and n_conn:
            parts.append((f"  {G['dot']} {n_conn} conectado{'s' if n_conn > 1 else ''}", C("dim")))
        draw_header(scr, "Bluetooth", parts)

    extra = None
    if v["section"] == 1:
        if bt.scanning:
            extra = (f"{spinner()} buscando…", C("cyan"))
        elif bt.hidden:
            extra = (f"+{bt.hidden} sin nombre ocultos", C("dim"))
    draw_sections(scr, [f"Memorizados ({len(bt.paired)})", "Buscar nuevos"], v["section"], extra)

    items = bt_items(s)
    sel = cur_index(v, items, lambda d: d["mac"])
    col_status, col_bat, col_kind = w - 14, w - 20, w - 33
    namew = max(8, col_kind - 5)

    def render(y, d, is_sel):
        put(scr, y, 4, d["name"][:namew], (C("accent") | curses.A_BOLD) if is_sel else C("text"))
        if d.get("kind"):
            put(scr, y, col_kind, d["kind"][:12], C("dim"))
        if d.get("battery") is not None:
            b = d["battery"]
            put(scr, y, col_bat, f"{b:3d}%", C("green" if b >= 50 else "yellow" if b >= 20 else "red"))
        if d.get("connected"):
            put(scr, y, col_status, f"{G['on']} conectado", C("green") | curses.A_BOLD)
        elif is_sel:
            put(scr, y, col_status, "Enter: conectar" if v["section"] == 0 else "Enter: emparejar", C("dim"))

    if bt.powered is False:
        empty = "Bluetooth apagado · pulsa p para encenderlo"
    elif v["section"] == 0:
        empty = "No hay dispositivos memorizados · usa «Buscar nuevos» (→)"
    elif bt.scanning:
        empty = "Buscando dispositivos… pon el tuyo en modo emparejamiento"
    else:
        empty = "No se ha encontrado nada · pulsa r para buscar otra vez"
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
        draw_header(scr, "Wi-Fi", [(f"{spinner()} leyendo…", C("dim"))])
    elif not wf.enabled:
        draw_header(scr, "Wi-Fi", [(f"{G['off']} desactivado", C("dim"))])
    else:
        parts = [(f"{G['on']} activado", C("green"))]
        if wf.active:
            parts.append((f"  {G['dot']} ", C("dim")))
            parts.append((wf.active, C("text") | curses.A_BOLD))
            if wf.ip:
                parts.append((f"  {G['dot']} {wf.ip}", C("dim")))
        else:
            parts.append((f"  {G['dot']} sin conexión", C("dim")))
        draw_header(scr, "Wi-Fi", parts)

    extra = (f"{spinner()} buscando…", C("cyan")) if v["section"] == 1 and wf.scanning else None
    draw_sections(scr, [f"Guardadas ({len(wf.saved)})", "Buscar nuevas"], v["section"], extra)

    items = wifi_items(s)
    sel = cur_index(v, items, wifi_key(s))
    col_status, col_sec = w - 14, w - 27
    namew = max(8, col_sec - 11)

    def render(y, d, is_sel):
        signal_bars(scr, y, 4, d.get("signal"))
        name = d.get("name") or d.get("ssid")
        put(scr, y, 9, name[:namew], (C("accent") | curses.A_BOLD) if is_sel else C("text"))
        sec = d.get("security")
        if sec:
            put(scr, y, col_sec, sec[:12], C("dim"))
        elif v["section"] == 1:
            put(scr, y, col_sec, "abierta", C("yellow"))
        if d.get("active"):
            put(scr, y, col_status, f"{G['on']} conectado", C("green") | curses.A_BOLD)
        elif v["section"] == 0 and d.get("signal") is None:
            put(scr, y, col_status, "no visible", C("dim"))
        elif is_sel:
            put(scr, y, col_status, "Enter: conectar", C("dim"))

    if wf.enabled is False:
        empty = "Wi-Fi desactivado · pulsa p para activarlo"
    elif v["section"] == 0:
        empty = "No hay redes guardadas · usa «Buscar nuevas» (→)"
    elif wf.scanning:
        empty = "Buscando redes…"
    else:
        empty = "No se ve ninguna red nueva · pulsa r para buscar otra vez"
    draw_list(scr, h, items, sel, render, empty if not wf.error else "")


def enter_section(s, tab):
    """Al entrar en «Buscar nuevos» empieza a buscar solo."""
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
                    report(s, "enciende el Bluetooth con p")
                else:
                    s.bt.start_scan()
            elif not s.wifi.scanning:
                threading.Thread(target=safe(s.wifi.rescan), daemon=True).start()
        s.t_net = 0
    elif ch == "p":
        if obj.error:
            report(s, obj.error)
        elif tab == 1:
            on = not s.bt.powered
            start_task(s, "Encendiendo Bluetooth…" if on else "Apagando Bluetooth…",
                       lambda: s.bt.set_power(on), s.bt.refresh,
                       "Bluetooth encendido" if on else "Bluetooth apagado")
        else:
            on = not s.wifi.enabled
            start_task(s, "Activando Wi-Fi…" if on else "Desactivando Wi-Fi…",
                       lambda: s.wifi.set_radio(on), s.wifi.refresh,
                       "Wi-Fi activado" if on else "Wi-Fi desactivado")
    elif ch in ("\n", "\r", curses.KEY_ENTER) and items:
        d = items[cur_index(v, items, keyf)]
        if tab == 1:
            enter_bt(s, d)
        else:
            enter_wifi(s, d)


def enter_bt(s, d):
    bt = s.bt
    if not bt.powered:
        report(s, "enciende el Bluetooth con p")
    elif s.view[1]["section"] == 0:
        if d["connected"]:
            start_task(s, f"Desconectando {d['name']}…", lambda: bt.disconnect(d["mac"]),
                       bt.refresh, f"{d['name']} desconectado")
        else:
            start_task(s, f"Conectando a {d['name']}…", lambda: bt.connect(d["mac"]),
                       bt.refresh, f"conectado a {d['name']}")
    else:
        def done():
            bt.refresh()
            if any(p["mac"] == d["mac"] for p in bt.paired):
                v = s.view[1]
                v["section"], v["key"][0] = 0, d["mac"]
        start_task(s, f"Emparejando con {d['name']}…", lambda: bt.pair(d["mac"]),
                   done, f"{d['name']} emparejado y conectado")


def enter_wifi(s, d):
    wf = s.wifi
    if not wf.enabled:
        report(s, "activa el Wi-Fi con p")
    elif s.view[2]["section"] == 0:
        if d["active"]:
            start_task(s, f"Desconectando de {d['name']}…", lambda: wf.disconnect(d["uuid"]),
                       wf.refresh, f"desconectado de {d['name']}")
        else:
            start_task(s, f"Conectando a {d['name']}…", lambda: wf.connect_saved(d["uuid"]),
                       wf.refresh, f"conectado a {d['name']}")
    elif "802.1X" in d["security"]:
        report(s, "las redes empresariales (802.1X) no están soportadas aquí")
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
    start_task(s, f"Conectando a {ssid}…", lambda: wf.connect_new(ssid, password),
               done, f"conectado a {ssid}")


# ---------------------------------------------------------------- contraseña

def draw_modal(scr, s, h, w):
    m = s.modal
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
    put(scr, by + 1, bx + 2, f"Contraseña de «{m['ssid']}»"[:bw - 4], C("accent") | curses.A_BOLD)
    shown = m["buf"] if m["show"] else G["bullet"] * len(m["buf"])
    room = bw - 6
    field = (shown + "_")[-room:]
    put(scr, by + 3, bx + 2, "> ", C("dim"))
    put(scr, by + 3, bx + 4, field.ljust(room), C("text") | curses.A_BOLD)
    put(scr, by + 5, bx + 2, "Enter conectar · Tab mostrar · Esc cancelar"[:bw - 4], C("dim"))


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


# ---------------------------------------------------------------- escritorio

CONF_HOME = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
APP_DIR = os.path.join(CONF_HOME, "thinkpad-tui")
IMG_EXT = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".avif", ".jxl")
OTHER_BG = ("awww-daemon", "swww-daemon", "hyprpaper", "wpaperd", "mpvpaper", "pcmanfm")


def has_gui():
    """¿Hay una sesión gráfica viva a la que podamos cambiarle el fondo?"""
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
    """(pid, nombre, argumentos) de los procesos de este usuario."""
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
    """Último valor de una opción: -i X, -iX, --image X o --image=X."""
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
    """Monitores conectados: [{name, model, ident, res}], en orden.
    Se lo pregunta a labwc por su socket, así no hace falta instalar wlr-randr."""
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

            send(1, 1, struct.pack("=I", 2))        # get_registry → objeto 2
            send(1, 0, struct.pack("=I", 3))        # sync → 3: fin de la lista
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
                if obj == 1 and op == 0:            # error de protocolo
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
            d["model"] = "pantalla del portátil"
        elif d["model"] == "Unknown":
            d["model"] = ""
    return sorted((d for d in outs.values() if d["name"]),      # la del portátil, primero
                  key=lambda d: (d["model"] != "pantalla del portátil", d["name"]))


def swaybg_conf(args):
    """Lo que muestra un swaybg: {salida: [imagen, color]}; «*» es cualquier otra."""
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


FONDO_SH = """#!/bin/sh
# Generado por thinkpad-tui: pone el fondo de pantalla en labwc con swaybg.
# Se reescribe cada vez que eliges un fondo; no hace falta editarlo.
# datos: {data}
modo=$1
log="${{XDG_RUNTIME_DIR:-/tmp}}/thinkpad-tui-swaybg.log"

# Una línea por monitor; «*» es cualquiera que no tenga foto propia.
set --
{lines}
[ $# -gt 0 ] || exit 3

setsid swaybg "$@" >/dev/null 2>"$log" &
new=$!
sleep 1
if ! kill -0 "$new" 2>/dev/null; then exit 4; fi
if [ "$modo" != inicio ] && grep -q "Failed to load" "$log"; then kill "$new"; exit 5; fi

# El nuevo ya se ve: fuera los anteriores, que si no se quedan debajo.
quitar_otros() {{
    for p in $(pgrep -u "$(id -u)" -x swaybg); do
        [ "$p" = "$new" ] || kill "$p" 2>/dev/null
    done
}}
quitar_otros
# Al iniciar sesión, otro swaybg del autostart puede arrancar algo más tarde.
if [ "$modo" = inicio ]; then sleep 3; quitar_otros; fi
exit 0
"""


class Desktop:
    SCRIPT = os.path.join(APP_DIR, "fondo.sh")
    MARK = "# thinkpad-tui: fondo de pantalla"

    def __init__(self):
        self.present = has_gui()
        self.labwc = "labwc" in os.environ.get("XDG_CURRENT_DESKTOP", "").lower() \
            or bool(os.environ.get("LABWC_PID"))
        self.name = "labwc" if self.labwc else \
            os.environ.get("XDG_CURRENT_DESKTOP") or "escritorio sin identificar"
        self.loaded = self.refreshing = False
        self.outputs, self.conf, self.other = [], {}, None
        self.persistent = False

    # --- qué fondo hay ahora

    def refresh(self):
        outputs = wayland_outputs()
        names = {o["ident"]: o["name"] for o in outputs if o["ident"]}
        conf, other, bgs = {}, None, []
        for pid, name, args in my_procs():
            if name == "swaybg":
                bgs.append((pid, args))
            elif name in OTHER_BG and (name != "pcmanfm" or "--desktop" in args):
                other = name
        for pid, args in sorted(bgs):           # el más nuevo tapa a los demás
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
        # Puede faltar alguno guardado si su foto no estaba (p. ej. un USB sin montar).
        self.persistent = bool(live) and live.items() <= self._saved().items() and self._hooked()
        self.outputs, self.conf, self.other = outputs, conf, other
        self.loaded = True

    def shown(self, out=None):
        """(imagen, color) que se ve en un monitor."""
        if out is None and self.outputs:
            out = self.outputs[0]["name"]
        return self.conf.get(out) or self.conf.get("*") or (None, None)

    def _saved(self):
        txt = self._read(self.SCRIPT)
        try:
            m = re.search(r"^# datos: (.*)$", txt, re.M)
            if m:
                return dict(json.loads(m.group(1)))
            m = re.search(r"^img=(.*?)^log=", txt, re.M | re.S)      # guardado por la v006
            return {"*": shlex.split(m.group(1))[0]} if m else {}
        except (ValueError, IndexError):
            return {}

    # --- autostart de labwc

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
        """Añade una sola línea al autostart, sin tocar lo que ya tenga.
        Va al principio: si algo del final se queda en primer plano, la nuestra ya corrió."""
        if self._hooked():
            return None
        path = self.autostart()
        q = shlex.quote(self.SCRIPT)
        block = f"{self.MARK}\n[ -x {q} ] && {q} inicio &\n"
        existed = os.path.exists(path)
        old = self._read(path)
        if existed:
            shutil.copy2(path, path + ".antes-de-thinkpad-tui")
        else:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            # labwc solo lee el primer autostart: si hay uno del sistema, que siga corriendo.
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
        with open(path, "w", errors="surrogateescape") as f:   # respeta enlaces de dotfiles
            f.write(new)
        return path

    # --- poner el fondo

    def _write_script(self, text):
        os.makedirs(APP_DIR, exist_ok=True)
        tmp = self.SCRIPT + ".tmp"
        with open(tmp, "w", errors="surrogateescape") as f:
            f.write(text)
        os.chmod(tmp, 0o755)
        os.replace(tmp, self.SCRIPT)

    def problem(self):
        if not self.labwc:
            return f"de momento solo sé poner el fondo en labwc (esto es {self.name})"
        if not shutil.which("swaybg"):
            return "falta swaybg:  sudo pacman -S swaybg"
        return None

    def _new_conf(self, image, out):
        """Qué queda en cada monitor al poner la foto en uno (out) o en todos (None)."""
        if out is None and len(self.outputs) > 1:
            return {"*": image}
        # Lo guardado incluye los monitores ahora desconectados: no hay que perderlos.
        conf = self._saved() if self.persistent else {o: i for o, (i, _) in self.conf.items() if i}
        if out is None:                     # un solo monitor
            only = self.outputs[0]["name"] if self.outputs else None
            out = only if only in conf else "*"
        conf[out] = image
        return conf

    def set(self, image, out=None):
        """Devuelve (error, aviso)."""
        err = self.problem()
        if err:
            return err, None
        if not os.path.isfile(image):
            return "la imagen ya no existe", None
        self.refresh()
        before = self._read(self.SCRIPT)
        conf = self._new_conf(image, out)
        lines = "\n".join(f'[ -f {q} ] && set -- "$@" -o {shlex.quote(o)} -m fill -i {q}'
                          for o, q in ((o, shlex.quote(i)) for o, i in sorted(conf.items())))
        self._write_script(FONDO_SH.format(data=json.dumps(conf), lines=lines))
        p = run("sh", self.SCRIPT, timeout=15)
        if not ok(p):
            if before:
                self._write_script(before)
            else:
                os.unlink(self.SCRIPT)
            code = p.returncode if p else None
            if code == 5:
                hint = ": puede faltar webp-pixbuf-loader" if image.lower().endswith(".webp") else ""
                return f"swaybg no sabe abrir esta imagen{hint}", None
            return ("swaybg no ha podido arrancar" if code == 4 else "no se pudo poner el fondo"), None
        try:
            added = self._hook()
        except OSError as e:
            return f"fondo puesto, pero no se guardará: {tilde(self.autostart())}: {e.strerror}", None
        return None, f"añadida una línea a {tilde(added)}" if added else None


# ---------------------------------------------------------------- vista previa

def decode_image(path, size=240):
    """Miniatura (ancho, alto, bytes RGB), con lo que haya instalado; None si no se puede."""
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
    except Exception:                   # sin Pillow, o formato que no conoce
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
            with open(path, "rb") as f:     # por stdin: ningún nombre raro se interpreta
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
    """Reduce la miniatura a cols×rows píxeles promediando cada zona."""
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
    """Carga miniaturas en segundo plano; si bajas rápido por la lista, solo hace la última."""

    def __init__(self):
        self.cache, self.want = {}, None
        self.event = threading.Event()
        self.mode_file = os.path.join(APP_DIR, "vista")
        self.letters = read_str(self.mode_file) == "letras"
        threading.Thread(target=self._work, daemon=True).start()

    def toggle(self):
        self.letters = not self.letters
        try:
            os.makedirs(APP_DIR, exist_ok=True)
            with open(self.mode_file, "w") as f:
                f.write("letras" if self.letters else "bloques")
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
        """→ (clave, estado, miniatura); estado: ok, cargando, error, falta"""
        try:
            key = (path, os.stat(path).st_mtime_ns)
        except OSError:
            return None, "falta", None
        if key in self.cache:
            t = self.cache[key]
            return key, "ok" if t else "error", t
        if self.want != key:
            self.want = key
            self.event.set()
        return key, "cargando", None

    @property
    def loading(self):
        return self.want is not None and self.want not in self.cache


RAMP = " .:-=+*#%@"


def draw_preview(scr, s, path, y, x, cols, rows):
    """Dibuja la foto dentro de cols×rows celdas. Devuelve las filas ocupadas."""
    if cols < 6 or rows < 3:
        return 0
    key, state, thumb = s.prev.get(path)
    if state != "ok":
        text = {"cargando": f"{spinner()} cargando…", "falta": "la imagen ya no existe",
                "error": "no se puede previsualizar" if can_decode()
                else "para ver fotos:  sudo pacman -S python-pillow"}[state]
        put(scr, y, x, text[:cols], C("dim" if state == "cargando" else "yellow"))
        return 1
    w, h, _ = thumb
    k = min(cols / w, rows * 2 / h)         # una celda es el doble de alta que de ancha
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
                if HAS256:                  # la letra ya da el brillo; el color, más vivo
                    f = (255 / max(1, *p)) ** 0.6
                    attr = color(rgb256([min(255, int(v * f)) for v in p]))
                put(scr, y + r, x + c, RAMP[min(9, int(lum * 10))], attr)
        return pr
    # curses solo admite 256 parejas de colores, muy pocas para dos colores por celda.
    # Él pinta una versión simple y, tras refrescar, paint_overlay la repasa a todo color.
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


# ---------------------------------------------------------------- pestaña Desktop

def pictures_dir():
    txt = read_str(os.path.join(CONF_HOME, "user-dirs.dirs")) or ""
    m = re.search(r'^XDG_PICTURES_DIR="(.+)"', txt, re.M)
    home = os.path.expanduser("~")
    for d in ([m.group(1).replace("$HOME", home)] if m else []) + \
            [os.path.join(home, n) for n in ("Imágenes", "Pictures")]:
        if os.path.isdir(d):
            return d
    return home


def list_dir(path, hidden):
    dirs, files = [], []
    with os.scandir(path) as it:
        for e in it:
            if e.name.startswith(".") and not hidden:
                continue
            try:
                if e.is_dir():
                    dirs.append(dict(name=e.name, path=e.path, dir=True))
                elif e.name.lower().endswith(IMG_EXT):
                    files.append(dict(name=e.name, path=e.path, dir=False, size=e.stat().st_size))
            except OSError:
                continue
    for l in (dirs, files):
        l.sort(key=lambda d: [int(t) if t.isdigit() else t           # foto2 antes que foto10
                              for t in re.split(r"([0-9]+)", d["name"].casefold())])
    up = [] if path == "/" else [dict(name="..", path=os.path.dirname(path), dir=True)]
    return up + dirs + files, len(files)


def goto(s, path, select=None):
    pk = s.picker or dict(hidden=False)
    try:
        items, n = list_dir(path, pk["hidden"])
    except OSError as e:
        report(s, f"no se puede abrir {clean(tilde(path))}: {e.strerror}")
        return
    sel = next((i for i, d in enumerate(items) if d["path"] == select and d["name"] != ".."), None)
    if sel is None:                         # directo a la primera foto, si hay
        sel = next((i for i, d in enumerate(items) if not d["dir"]), 0)
    pk.update(path=path, items=items, n=n, sel=sel)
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
    """Opciones de ←→: None es «todos». Con un solo monitor no hay nada que elegir."""
    names = [o["name"] for o in s.desk.outputs]
    opts = [None] + names if len(names) > 1 else [None]
    if s.mon not in opts:                   # lo han desconectado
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
        parts.append((f"  {G['on']} se mantiene al reiniciar", C("green")))
    elif d.loaded and any(i for i, _ in d.conf.values()):
        parts.append((f"  {G['off']} no lo ha puesto este panel", C("dim")))
    draw_header(scr, "Fondo de pantalla", parts)
    if d.other:
        put(scr, 3, 4, f"{d.other} está en marcha y puede taparlo", C("yellow"))
    if not d.loaded:
        put(scr, 4, 4, f"{spinner()} leyendo…", C("dim"))
        return
    y = 4
    if len(opts) > 1:
        o = next((o for o in d.outputs if o["name"] == s.mon), None)
        info = f" {G['dot']} ".join(t for t in (o["model"], o["res"]) if t) if o else ""
        draw_sections(scr, ["Todos"] + [clean(n) for n in opts[1:]], opts.index(s.mon), (info, C("dim")))
        y = 6
        if s.mon is None and len({d.shown(n) for n in opts[1:]}) > 1:
            draw_tiles(scr, s, opts[1:], y, h, w)
            return
    image, solid = d.shown(s.mon)
    if not image:
        if solid:
            put(scr, y, 4, f"{G['off']} Sin imagen: color liso {clean(solid)}", C("yellow"))
        else:
            put(scr, y, 4, f"{G['off']} No hay ningún fondo puesto", C("yellow") | curses.A_BOLD)
        put(scr, y + 2, 4, d.problem() or "Pulsa Enter para elegir una foto", C("dim"))
        return
    folder, name = os.path.split(image)
    x = 4 + put(scr, y, 4, clean(name)[:w - 6], C("text") | curses.A_BOLD)
    put(scr, y, x + 2, clean(tilde(folder)), C("dim"))
    draw_preview(scr, s, image, y + 2, 4, w - 8, h - y - 5)


def draw_tiles(scr, s, names, y, h, w):
    """Un monitor al lado de otro, cada uno con su foto."""
    cw = (w - 8) // len(names)
    for i, n in enumerate(names):
        x, room = 4 + i * cw, cw - 2
        image, solid = s.desk.shown(n)
        put(scr, y, x, clean(n)[:room], C("accent") | curses.A_BOLD)
        what = clean(os.path.basename(image)) if image else f"color {clean(solid)}" if solid else "sin fondo"
        put(scr, y + 1, x, what[:room], C("text" if image else "yellow"))
        if image:
            draw_preview(scr, s, image, y + 3, x, room, h - y - 6)


def draw_picker(scr, s, h, w):
    pk = s.picker
    items, sel = pk["items"], pk["sel"]
    where = clean(tilde(pk["path"]))
    room = w - 26 - (len(s.mon or "todos") + 6 if len(monitors(s)) > 1 else 0)
    if len(where) > room:
        where = "…" + where[-(room - 1):]
    cur = s.desk.shown(s.mon)[0]
    dest = "" if len(monitors(s)) < 2 else f" para {clean(s.mon)}" if s.mon else " para todos"
    draw_header(scr, "Elegir foto" + dest, [(where, C("text"))])
    lw = max(22, min(44, w * 2 // 5))
    n = pk["n"]
    put(scr, 3, 4, f"{n} foto{'' if n == 1 else 's'} aquí" if n else "no hay fotos en esta carpeta", C("dim"))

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
    if not items:
        return
    it = items[sel]
    px, pw = lw + 2, w - lw - 4
    if it["dir"]:
        put(scr, y0, px, ("Enter: subir una carpeta" if it["name"] == ".." else "Enter: abrir carpeta")[:pw],
            C("dim"))
    else:
        used = draw_preview(scr, s, it["path"], y0, px, pw, rows - 2)
        put(scr, y0 + used + 1, px, f"{it['size'] / 1e6:.1f} MB"[:pw], C("dim"))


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
    items, page = pk["items"], max(1, h - 9)
    it = items[pk["sel"]] if items else None
    moves = {curses.KEY_UP: -1, "k": -1, curses.KEY_DOWN: 1, "j": 1, curses.KEY_PPAGE: -page,
             curses.KEY_NPAGE: page, curses.KEY_HOME: -len(items), curses.KEY_END: len(items)}
    if ch in moves:
        pk["sel"] = max(0, min(len(items) - 1, pk["sel"] + moves[ch]))
    elif ch == "\x1b":
        s.picker = None
    elif ch in (curses.KEY_LEFT, "h", curses.KEY_BACKSPACE, "\x7f", "\b"):
        if pk["path"] != "/":
            goto(s, os.path.dirname(pk["path"]), pk["path"])
    elif ch == ".":
        pk["hidden"] = not pk["hidden"]
        goto(s, pk["path"], it and it["path"])
    elif it and it["dir"]:
        if enter or ch in (curses.KEY_RIGHT, "l"):
            goto(s, it["path"], pk["path"])
    elif it and enter:
        choose_wallpaper(s, it)


def choose_wallpaper(s, it):
    name, mon = clean(it["name"]), s.mon

    def work():
        err, note = s.desk.set(it["path"], mon)
        if not err:
            s.last_dir, s.picker = os.path.dirname(it["path"]), None
            s.note = f"fondo puesto{' en ' + clean(mon) if mon else ''}: {name}" if not note else f"fondo puesto; {note}"
        return err

    def done():
        s.desk.refresh()
        if s.note:
            report(s, None, s.note, secs=8)
            s.note = None
    start_task(s, f"Poniendo {name}…", work, done)


# ---------------------------------------------------------------- tareas y mensajes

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


def start_task(s, text, fn, then=None, ok_text=None):
    """Lanza una operación lenta (conectar, emparejar…) sin congelar la interfaz."""
    if s.busy:
        report(s, "espera, hay una operación en curso")
        return
    s.busy = text

    def work():
        try:
            err = fn()
        except Exception as e:          # que un fallo raro no tire el hilo
            err = f"error: {e}"
        if then:
            safe(then)()
        s.busy = None
        report(s, err, ok_text)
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
    report(s, f"¡{t:.0f} °C! " + ("pon el ventilador en auto" if err else "ventilador devuelto a auto"),
           secs=8)


@contextlib.contextmanager
def suspended(scr):
    curses.def_prog_mode()
    curses.endwin()
    print("\n  Esta acción necesita permisos de root (sudo).\n", flush=True)
    try:
        yield
    finally:
        curses.reset_prog_mode()
        scr.clear()
        scr.refresh()


# ---------------------------------------------------------------- bucle

def draw(scr, s):
    s.overlay = []
    scr.erase()
    h, w = scr.getmaxyx()
    if w < 46 or h < 16:
        put(scr, 0, 0, "Ventana pequeña: mín. 46×16")
        scr.refresh()
        paint_overlay(s)
        return

    # título con pestañas
    ta = title_attr()
    put(scr, 0, 0, " " * (w - 1), ta)
    x = 1 + put(scr, 0, 1, G["logo"] + " ", ta)
    for i, name in enumerate(TABS[:s.ntabs]):
        lab = f" {i + 1} {name} " if w >= 54 or i == s.tab else f" {i + 1} "
        x += put(scr, 0, x, lab, title_attr(i == s.tab)) + 1
    right = time.strftime("%H:%M")
    if s.bat:
        right = f"{s.bat['pct']}%{' ' + G['bolt'] if s.bat['ac'] else ''}   {right}"
    if x + len(right) + 3 < w:
        put(scr, 0, w - 2 - len(right), right, ta)

    (draw_system, draw_bt, draw_wifi, draw_desktop)[s.tab](scr, s, h, w)

    # mensaje / operación en curso
    if s.busy:
        put(scr, h - 2, 2, f"{spinner()} {s.busy}", C("cyan") | curses.A_BOLD)
    elif s.msg:
        put(scr, h - 2, 2, s.msg, (C("green") if s.msg_ok else C("red")) | curses.A_BOLD)

    if s.modal:
        draw_modal(scr, s, h, w)
        help_bar(scr, h, (("Enter", "conectar"), ("Tab", "mostrar"), ("Esc", "cancelar")))
    elif s.tab == 0:
        help_bar(scr, h, (("Tab", "pestaña"), (G["ud"], "elegir"), (G["lr"], "ajustar"),
                          ("m", "silenciar"), ("q", "salir")))
    elif s.tab == 3 and s.picker:
        help_bar(scr, h, ((G["ud"], "elegir"), ("Enter", "poner/abrir"), (G["lr"][0], "subir"),
                          ("v", "vista"), (".", "ocultos"), ("Esc", "volver")))
    elif s.tab == 3:
        pick = ((G["lr"], "monitor"),) if len(monitors(s)) > 1 else ()
        help_bar(scr, h, (("Tab", "pestaña"), *pick, ("Enter", "elegir foto"), ("v", "vista"),
                          ("q", "salir")))
    else:
        help_bar(scr, h, (("Tab", "pestaña"), (G["lr"], "sección"), (G["ud"], "elegir"),
                          ("Enter", "conectar"), ("p", "on/off"), ("r", "buscar"), ("q", "salir")))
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
    s.tab = s.sel = 0
    s.view = {t: dict(section=0, idx=[0, 0], key=[None, None]) for t in (1, 2)}
    s.desk = Desktop()
    s.ntabs = 4 if s.desk.present else 3
    s.prev = Previews() if s.desk.present else None
    s.picker = s.last_dir = s.note = None
    s.overlay, s.pix, s.painted, s.mon = [], {}, None, None
    s.modal = s.busy = None
    s.msg, s.msg_ok, s.msg_until = "", False, 0.0
    s.fan_guard = 0.0
    refresh_system(s)
    if s.prof:
        s.prof.read()
    t_fast = time.time() + 1
    t_slow = t_fast + 4
    s.t_net = 0.0

    try:
        while True:
            now = time.time()
            if now >= t_fast:
                refresh_system(s)
                fan_guard(s)
                t_fast = now + 1
            if now >= t_slow:
                if s.prof:
                    s.prof.read()
                t_slow = now + 5
            if s.tab and now >= s.t_net:
                start_refresh((s.bt, s.wifi, s.desk)[s.tab - 1])
                s.t_net = now + (1 if s.tab == 1 and s.bt.scanning else 2)
            if s.msg and now > s.msg_until:
                s.msg = ""

            draw(scr, s)
            animating = s.busy or s.bt.scanning or s.wifi.scanning or \
                (s.tab == 1 and s.bt.powered is None) or (s.tab == 2 and s.wifi.enabled is None) or \
                (s.tab == 3 and (s.prev.loading or not s.desk.loaded))
            scr.timeout(100 if animating else 500)
            try:
                ch = scr.get_wch()
            except curses.error:
                continue

            s.painted = None                # tras una tecla o un cambio de tamaño, repasar la foto
            h, _ = scr.getmaxyx()
            if s.modal:
                keys_modal(s, ch)
            elif ch in ("q", "Q"):
                break
            elif ch in ("\t", curses.KEY_BTAB, *"1234"[:s.ntabs]):
                if ch == "\t":
                    s.tab = (s.tab + 1) % s.ntabs
                elif ch == curses.KEY_BTAB:
                    s.tab = (s.tab - 1) % s.ntabs
                else:
                    s.tab = int(ch) - 1
                s.t_net = 0
                if s.tab in (1, 2):
                    enter_section(s, s.tab)
            elif s.tab == 0:
                keys_system(scr, s, ch, h)
            elif s.tab == 3:
                keys_desktop(scr, s, ch, h)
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
