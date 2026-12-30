# thinkpad-tui

A terminal panel for controlling a ThinkPad L490 running Arch Linux. It is a single Python file.

![System tab: brightness, volume, CPU profile, battery, busiest programs, processor and fan](screenshots/system.png)

## What it does

| Tab | What it is for |
| --- | --- |
| **1 System** | Brightness, volume, CPU profile, fan, battery, busiest programs and processor |
| **2 Bluetooth** | Paired devices, their battery, and search for new ones |
| **3 Wi-Fi** | Saved networks, sharing them as a QR code, and search for new ones |
| **4 Desktop** | Wallpaper in labwc, with a preview and optionally a different picture per monitor or per day |
| **5 Session** | Log out, power off, reboot and suspend, always asking first |
| **6 Storage** | Connected disks (internal, USB, SD cards, CD/DVD), their used, free and total space, their files, and safe ejecting |

The line under the tabs is the same in all of them. It says which programs are using the microphone or the camera, and the battery of the connected Bluetooth devices, with a warning at 20% or less.

The Desktop tab only appears in a graphical session, and for now it only works with labwc. Without it, Session is number 4 and Storage number 5.

![Desktop tab: list of pictures and wallpaper preview](screenshots/desktop.png)

![Wi-Fi network shared as a QR code](screenshots/wifi-qr.png)

![Session tab asking before powering off](screenshots/session.png)

![Storage tab: connected disks with their used, free and total space](screenshots/storage.png)

![Files of a USB disk, with the preview of a picture](screenshots/storage-files.png)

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
| `swaylock` | Locking the screen before suspending from the Session tab |
| `udisks2` | Opening disks that are not mounted yet, and ejecting them, from the Storage tab |
| `xdg-utils` | Opening files from the Storage tab with their usual program |
| `python-pillow` | Previewing pictures before choosing them (`imagemagick` or `ffmpeg` also work) |
| `qrencode` | Sharing a Wi-Fi network as a QR code |
| `power-profiles-daemon` | Changing the CPU profile without sudo |

Then, from the repository folder:

```sh
./thinkpad-tui.py
```

The terminal must be at least 46×16.

## Keys

| Key | Action |
| --- | --- |
| `Tab` or `1` to `6` | Change tab |
| `↑` `↓` | Select |
| `←` `→` | Adjust, change section or choose monitor |
| `Enter` | Connect, choose a picture in Desktop, choose an action in Session, or open a disk or a file in Storage |
| `m` | Mute |
| `p` | Turn Bluetooth or Wi-Fi on or off |
| `r` | Search for devices or networks |
| `s` | In Wi-Fi, share the selected saved network as a QR code |
| `d` | While choosing a picture in Desktop, use the whole folder: a different picture each day |
| `e` | In Storage, eject the selected disk safely |
| `.` | While browsing files, show the hidden ones |
| `v` | In Desktop and Storage, switch the preview between blocks and letters |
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

With `d`, a folder is used instead of a single picture, and a different one is shown each day, in order. It works with the panel closed: `fondo.sh` stays in the background and changes the picture at midnight, or within a minute of waking up if the laptop was asleep. Subfolders are not included. To stop it, choose a single picture. With several monitors, some can change every day while others keep a fixed picture.

## Microphone and camera

The notice is checked every 3 seconds while the panel is open. The microphone is followed through PipeWire, and programs that only record what is playing are not counted. For the camera, any program that has it open counts, even if it is not recording at that moment. Programs of other users cannot be seen.

## Sharing the Wi-Fi

The QR code contains the password, so anyone who sees it can join. It is only shown on request and closes after 2 minutes. `Tab` also shows the password as text. Enterprise networks (802.1X) cannot be shared this way.

## Session

Every action asks first, with **Cancel** selected: press `→` and `Enter` to go ahead.

Logging out closes labwc or, outside it, ends the current login session. Powering off, rebooting and suspending use `systemctl` and do not ask for a password; if a program or another logged-in user is blocking the action, nothing happens and the panel shows who.

Suspending locks the screen first with `swaylock`, using its own settings (`~/.config/swaylock/config`). If locking fails, it does not suspend. Without `swaylock`, or outside the graphical session, it still suspends, but the question warns that the screen will not be locked.

## Storage

`Enter` opens a disk in the same browser used to choose the wallpaper: pictures have a preview, and other files show their size and date. A disk that is not mounted is mounted first; the ones inside the laptop may ask for the password. `Enter` on a file opens it with its usual program.

In any tab, the panel says when a disk, card or disc is connected or removed, and warns if it was removed without ejecting. `e` ejects a removable disk: it saves what was pending, unmounts all its partitions and, if it is USB, turns it off. If it cannot, it says why and, when it can tell, which programs are using it (only programs of your own user can be seen). The disk the system runs from cannot be ejected.

Sizes use powers of 1000, like the ones printed on the disks. Encrypted disks have to be unlocked first. Phones and network folders are not listed.

## Bluetooth battery

It only appears for connected devices that report it; some never do.

## Settings

These are passed as environment variables:

| Variable | What it changes |
| --- | --- |
| `BTUI_STEP` | Adjustment step, in %. Default: 5 |
| `BTUI_BACKLIGHT` | Display whose brightness is controlled, for example `intel_backlight`. Detected automatically by default |

## Versions

Each version is a commit whose message starts with its number (`v005`, `v006`…) and sums up what changed.
