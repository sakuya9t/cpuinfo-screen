# RPi 1.6" CPUInfo Screen — modern driver

Revives the old **RPi CPUInfo Screen V4.0**: a Nokia-5110-style **84×48
monochrome LCD** with a **PCD8544** controller that sits on the GPIO header.
The original vendor software (Adafruit_Nokia_LCD + wiringPi, Python 2) no
longer builds/runs on current Raspberry Pi OS / Debian kernels. This is a
self-contained replacement using **lgpio** (GPIO character device — works on
Pi 3/4/5 and kernel 6.x) and **Pillow**.

## Hardware facts

- Controller: **PCD8544**, 84×48 pixels, monochrome, with backlight.
- Interface: **bit-banged over plain GPIO** — *not* hardware SPI. You do **not**
  need to enable SPI or reboot.
- Pin map (BCM), verified against the `rcdrones` and `MichelVos` project repos:

  | Signal | BCM | Header pin |
  |--------|-----|-----------|
  | CLK    | 17  | 11 |
  | DIN    | 18  | 12 |
  | D/C    | 27  | 13 |
  | CE     | 22  | 15 |
  | RST    | 23  | 16 |
  | BL (backlight) | 4 | 7 |

  The backlight only lights if the **BL jumper on the back of the board** is
  bridged; otherwise the panel is readable in daylight without it.

## Requirements

Already present on this system (Debian 13 / Python 3.13): `python3-lgpio`,
`python3-pil`. The `pi` user is in the `gpio` group, so **no sudo** is needed to
drive the screen. If you ever move this to a fresh install:

    sudo apt install -y python3-lgpio python3-pil

## Usage

    python3 cpuinfo_screen.py cycle             # ROTATE one big metric at a time
    python3 cpuinfo_screen.py stats             # all metrics on one screen (6 lines)
    python3 cpuinfo_screen.py test              # test pattern (verify wiring/contrast)
    python3 cpuinfo_screen.py clear             # blank the screen

Options: `--contrast 0xB0` (Vop; raise if faint, lower if too dark, try
0xA8–0xC8), `--interval` (cycle: seconds per page, default 5; stats: refresh,
default 2), `--font-size 9` (stats only), `--no-backlight`, `--rotate` (180°).

**`cycle`** (the default for the boot service) shows one full-screen page at a
time, each for `--interval` seconds, auto-sizing the value to fill the panel:

    HOST -> IP -> CPU (+bar) -> TEMP -> MEM (+bar) -> DISK FREE (+bar)
         -> UPTIME -> CLAUDE (5H + 1W, two bars) -> ...

The **IP** page shows `disconnected` when the Pi has no network address.

Add, remove or reorder the system pages by editing the `PAGES` list near the top
of `cpuinfo_screen.py`. **`stats`** instead packs the system metrics onto one
screen (no Claude page).

### Claude `/usage` page

One screen mirrors the `/usage` slash command: two gauges — percent of your
**5-hour** window and your **weekly** limit — each with a fill bar. Data comes
from `GET /api/oauth/usage` on `api.anthropic.com`, authenticated with the OAuth
token already stored in `~/.claude/.credentials.json` (read-only; the token is
never logged). It is fetched in a background thread and cached for 5 minutes, so
the display never stalls on the network; on failure it retries every 30s and the
screen shows **`usage unavailable`**. Disable with `--no-usage`.

**Caveat for a headless box:** the script *reads* the current access token but
never refreshes it. The token is kept fresh automatically whenever Claude Code
runs on this Pi. If the Pi runs for a long time with no Claude Code activity,
the token expires and the Claude pages show `...` until it is refreshed (run
`claude` once, or re-login). Ask if you want auto-refresh added (it would need
to write to the credentials file, so it's opt-in).

## Auto-start on boot (systemd)

Run the installer — it works on **any** device and user, not just `pi` on
Raspberry Pi OS. It auto-detects the invoking user/group, this repo's path, the
`python3` interpreter, and the group that owns `/dev/gpiochip*` (so the service
drives the screen without sudo):

    ./install.sh                 # install, enable and start (prompts for sudo)

`cpuinfo-screen.service.in` is a template; the installer renders it to
`/etc/systemd/system/cpuinfo-screen.service`. Useful options:

    ./install.sh --user alice            # run the service as a different user
    ./install.sh --interval 3            # seconds per page (default 5)
    ./install.sh --no-start              # enable on boot but don't start now
    ./install.sh -- --rotate --contrast 0xB8   # extra args for `cycle`
    ./install.sh --uninstall             # stop, disable and remove the service

Check / control:

    systemctl status cpuinfo-screen.service
    sudo systemctl stop cpuinfo-screen.service     # stops and blanks the screen
    journalctl -u cpuinfo-screen.service -f

## Customising what's shown

Edit `cmd_stats()` in `cpuinfo_screen.py`. It builds a Pillow image on an
84×48 1-bit canvas — draw any text/graphics with `PIL.ImageDraw` and call
`lcd.show(img)`. White (non-zero) pixels become lit (dark) dots on the LCD.
