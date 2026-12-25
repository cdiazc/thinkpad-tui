# thinkpad-tui

A terminal panel for controlling a ThinkPad L490 running Arch Linux. It is a single Python file.

![System tab: brightness, volume, CPU profile, battery, busiest programs, processor and fan](screenshots/system.png)

## What it does

| Tab | What it is for |
| --- | --- |
| **1 System** | Brightness, volume, CPU profile, fan, battery, busiest programs and processor |
| **2 Bluetooth** | Paired devices and search for new ones |
| **3 Wi-Fi** | Saved networks and search for new ones |
| **4 Desktop** | Wallpaper in labwc, with a preview and optionally a different picture per monitor |

The Desktop tab only appears in a graphical session, and for now it only works with labwc.

![Desktop tab: list of pictures and wallpaper preview](screenshots/desktop.png)

_Screenshots taken on a test desktop with sample values._

## Installation

Install the dependencies:

```sh
sudo pacman -S --needed python brightnessctl wireplumber bluez bluez-utils networkmanager
```

Optional:

| Package | What it is for |
| --- | --- |
| `swaybg` | Setting the wallpaper from the Desktop tab |
| `python-pillow` | Previewing pictures before choosing them (`imagemagick` or `ffmpeg` also work) |
| `power-profiles-daemon` | Changing the CPU profile without sudo |

Then, from the repository folder:

```sh
./thinkpad-tui.py
```

The terminal must be at least 46×16.

## Keys

| Key | Action |
| --- | --- |
| `Tab` or `1` to `4` | Change tab |
| `↑` `↓` | Select |
| `←` `→` | Adjust, change section or choose monitor |
| `Enter` | Connect, or choose a picture in Desktop |
| `m` | Mute |
| `p` | Turn Bluetooth or Wi-Fi on or off |
| `r` | Search for devices or networks |
| `v` | In Desktop, switch the preview between blocks and letters |
| `q` | Quit |

## Fan

Fan control is disabled by default on Linux. To enable it, run this and reboot:

```sh
echo "options thinkpad_acpi fan_control=1" | sudo tee /etc/modprobe.d/thinkpad_acpi.conf
```

Changing the level asks for sudo. If the CPU reaches 85 °C with a low manual level, the panel tries to put the fan back on automatic. This protection only works while the panel is open.

## Top CPU

The line under the battery shows the three programs using the most processor, adding up all the processes of each one. The percentages are of the whole processor, like **Usage**, and refresh every 3 seconds while the System tab is open.

It is a hint about what is draining the battery, not a measurement: the screen, the graphics chip and the Wi-Fi also use power and are not counted.

## Wallpaper

The chosen wallpaper is saved in `~/.config/thinkpad-tui/fondo.sh`. The panel adds a line to labwc's `autostart` to set it again at login.

## Settings

These are passed as environment variables:

| Variable | What it changes |
| --- | --- |
| `BTUI_STEP` | Adjustment step, in %. Default: 5 |
| `BTUI_BACKLIGHT` | Display whose brightness is controlled, for example `intel_backlight`. Detected automatically by default |

## Versions

Each version is a commit whose message starts with its number (`v005`, `v006`…) and sums up what changed.
