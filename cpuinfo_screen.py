#!/usr/bin/env python3
"""
Driver + CPU-info dashboard for the "RPi CPUInfo Screen V4.0"
(Nokia-5110-style 84x48 monochrome LCD, PCD8544 controller).

The original vendor software (Adafruit_Nokia_LCD + wiringPi, Python 2) no longer
works on modern kernels. This is a self-contained replacement using lgpio
(GPIO character device, works on Pi 3/4/5 + kernel 6.x) and Pillow.

The board is bit-banged over plain GPIO (NOT hardware SPI). BCM pin map,
confirmed against both the rcdrones and MichelVos project repos:

    signal   BCM   header pin
    ------   ---   ----------
    CLK      17    11
    DIN      18    12
    D/C      27    13
    CE       22    15
    RST      23    16
    BL        4     7   (backlight; only lit if the rear BL jumper is bridged)

Usage:
    python3 cpuinfo_screen.py cycle     # rotate one big metric at a time (ad style)
    python3 cpuinfo_screen.py stats     # all metrics on one screen (6 small lines)
    python3 cpuinfo_screen.py test      # draw a test pattern (verify wiring/contrast)
    python3 cpuinfo_screen.py clear     # blank the screen and exit
Options:
    --contrast N   PCD8544 Vop byte (0x80|Vop). Default 0xB0. Raise if faint,
                   lower if all-black. Try 0xA8..0xC8.
    --interval S   cycle: seconds per page (default 5); stats: refresh (default 2)
    --font-size N  stats line font size (default 9)
    --no-backlight leave the BL pin low
    --rotate       flip 180 degrees
"""
import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request

import lgpio
from PIL import Image, ImageDraw, ImageFont

# ---- pin map (BCM) ----
CLK, DIN, DC, CE, RST, BL = 17, 18, 27, 22, 23, 4
WIDTH, HEIGHT = 84, 48


class PCD8544:
    def __init__(self, contrast=0xB0, backlight=True, rotate=False):
        self.rotate = rotate
        self.h = lgpio.gpiochip_open(0)
        for p in (CLK, DIN, DC, CE, RST):
            lgpio.gpio_claim_output(self.h, p, 0)
        lgpio.gpio_claim_output(self.h, BL, 1 if backlight else 0)
        lgpio.gpio_write(self.h, CE, 1)  # idle high (deselected)
        # hardware reset pulse
        lgpio.gpio_write(self.h, RST, 0)
        time.sleep(0.02)
        lgpio.gpio_write(self.h, RST, 1)
        time.sleep(0.02)
        # init: extended set -> Vop, temp coeff, bias -> basic set -> normal display
        for c in (0x21, contrast & 0xFF, 0x04, 0x14, 0x20, 0x0C):
            self._cmd(c)
        self.clear()

    # --- low level ---
    def _shift(self, val):
        w = lgpio.gpio_write
        h = self.h
        for i in range(7, -1, -1):
            w(h, DIN, (val >> i) & 1)
            w(h, CLK, 1)
            w(h, CLK, 0)

    def _cmd(self, val):
        lgpio.gpio_write(self.h, DC, 0)
        lgpio.gpio_write(self.h, CE, 0)
        self._shift(val)
        lgpio.gpio_write(self.h, CE, 1)

    def _pos(self, x, y):
        self._cmd(0x40 | (y & 0x07))
        self._cmd(0x80 | (x & 0x7F))

    def clear(self):
        self._pos(0, 0)
        lgpio.gpio_write(self.h, DC, 1)
        lgpio.gpio_write(self.h, CE, 0)
        for _ in range(WIDTH * HEIGHT // 8):
            self._shift(0)
        lgpio.gpio_write(self.h, CE, 1)

    def show(self, image):
        """Blit an 84x48 PIL image. White (non-zero) pixels = LCD dots ON (dark)."""
        img = image.convert("1")
        if self.rotate:
            img = img.transpose(Image.ROTATE_180)
        px = img.load()
        self._pos(0, 0)
        lgpio.gpio_write(self.h, DC, 1)
        lgpio.gpio_write(self.h, CE, 0)
        w = lgpio.gpio_write
        h = self.h
        for bank in range(HEIGHT // 8):
            base = bank * 8
            for x in range(WIDTH):
                b = 0
                for bit in range(8):
                    if px[x, base + bit]:
                        b |= 1 << bit
                for i in range(7, -1, -1):
                    w(h, DIN, (b >> i) & 1)
                    w(h, CLK, 1)
                    w(h, CLK, 0)
        w(h, CE, 1)

    def backlight(self, on):
        lgpio.gpio_write(self.h, BL, 1 if on else 0)

    def close(self):
        try:
            lgpio.gpiochip_close(self.h)
        except Exception:
            pass


# ---- rendering helpers ----
def load_font(size=8):
    for path in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ):
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                pass
    return ImageFont.load_default()


def new_canvas():
    img = Image.new("1", (WIDTH, HEIGHT), 0)  # 0 = off (light)
    d = ImageDraw.Draw(img)
    d.fontmode = "1"  # force FreeType 1-bit rendering: crisp, no antialiasing.
    # Without this, small vector glyphs are antialiased then thresholded, which
    # merges thin strokes (e.g. the three verticals of "m" fuse together).
    return img, d


# ---- stats gathering ----
def read_cpu_times():
    with open("/proc/stat") as f:
        parts = f.readline().split()[1:]
    vals = list(map(int, parts))
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
    return sum(vals), idle


def cpu_percent(prev):
    total, idle = read_cpu_times()
    dt = total - prev[0]
    di = idle - prev[1]
    pct = 0.0 if dt <= 0 else 100.0 * (dt - di) / dt
    return max(0.0, min(100.0, pct)), (total, idle)


def cpu_temp():
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            return int(f.read()) / 1000.0
    except Exception:
        return None


def mem_info():
    info = {}
    with open("/proc/meminfo") as f:
        for line in f:
            k, v, *_ = line.replace(":", "").split()
            info[k] = int(v)  # kB
    total = info.get("MemTotal", 0) // 1024
    avail = info.get("MemAvailable", info.get("MemFree", 0)) // 1024
    return total - avail, total  # used_MB, total_MB


def disk_info(path="/"):
    st = os.statvfs(path)
    total = st.f_blocks * st.f_frsize
    free = st.f_bavail * st.f_frsize
    return total - free, total  # used, total (bytes)


def human_bytes(n):
    n = float(n)
    if n >= 1024 ** 3:
        return f"{n / 1024 ** 3:.1f}G"
    if n >= 1024 ** 2:
        return f"{n / 1024 ** 2:.0f}M"
    return f"{n / 1024:.0f}K"


def uptime_str():
    with open("/proc/uptime") as f:
        secs = int(float(f.read().split()[0]))
    d, r = divmod(secs, 86400)
    h, r = divmod(r, 3600)
    m, _ = divmod(r, 60)
    if d:
        return f"{d}d{h}h"
    if h:
        return f"{h}h{m}m"
    return f"{m}m"


def ip_addr():
    try:
        out = subprocess.check_output(["hostname", "-I"], text=True).split()
        if out:
            return out[0]
    except Exception:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.168.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "disconnected"


# ---- Claude /usage quota (same data as the `/usage` command) ----
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
CRED_PATH = os.path.expanduser("~/.claude/.credentials.json")


def _fetch_usage(timeout=8):
    with open(CRED_PATH) as f:
        oauth = json.load(f)["claudeAiOauth"]
    tok = oauth.get("accessToken")
    exp = oauth.get("expiresAt", 0)
    if not tok:
        raise RuntimeError("no token")
    if exp and exp / 1000.0 < time.time():
        raise RuntimeError("token expired")
    req = urllib.request.Request(USAGE_URL, headers={
        "Authorization": f"Bearer {tok}",
        "anthropic-beta": "oauth-2025-04-20",
        "anthropic-version": "2023-06-01",
        "User-Agent": "claude-code/2.1.202",
        "Accept": "application/json",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def start_usage_refresher(cache, ttl=300):
    """Refresh `cache` in a daemon thread so the display loop never blocks on I/O."""
    def loop():
        while True:
            try:
                cache["data"] = _fetch_usage()
                cache["err"] = None
                wait = ttl
            except Exception as e:  # network/auth/expiry -> drop data, retry soon
                cache["data"] = None
                cache["err"] = str(e)
                wait = 30
            cache["ts"] = time.time()
            time.sleep(wait)
    threading.Thread(target=loop, daemon=True).start()


def render_usage_screen(session, weekly):
    """One screen: CLAUDE title + two labeled gauges (5-hour and weekly)."""
    img, d = new_canvas()
    d.text((0, -1), "CLAUDE", font=load_font(11), fill=1)
    d.line((0, 11, WIDTH - 1, 11), fill=1)
    lf = load_font(10)
    for name, pct, ty, by0 in (("5H", session, 13, 25), ("1W", weekly, 32, 42)):
        val = f"{pct:.0f}%" if pct is not None else "--"
        d.text((0, ty), name, font=lf, fill=1)
        d.text((WIDTH - lf.getbbox(val)[2], ty), val, font=lf, fill=1)
        d.rectangle((0, by0, WIDTH - 1, by0 + 5), outline=1)  # gauge frame
        fw = int((WIDTH - 4) * max(0.0, min(1.0, (pct or 0) / 100.0)))
        if fw > 0:
            d.rectangle((2, by0 + 1, 2 + fw, by0 + 4), fill=1)
    return img


def usage_pages(cache):
    """One combined Claude usage screen, or an 'usage unavailable' page."""
    data = cache.get("data")
    if not data:
        loading = cache.get("ts", 0) == 0
        return [("USAGE", "..." if loading else "unavailable", None)]
    session = (data.get("five_hour") or {}).get("utilization")
    weekly = (data.get("seven_day") or {}).get("utilization")
    return [render_usage_screen(session, weekly)]


# ---- full-screen "scrolling ad" pages ----
# Each page: (label, value_fn(stats)->str, bar_fn(stats)->0..1 or None)
PAGES = [
    ("HOST",   lambda s: s["host"],                              None),
    ("IP",     lambda s: s["ip"],                                None),
    ("CPU",    lambda s: f"{s['cpu']:.0f}%",                     lambda s: s["cpu"] / 100),
    ("TEMP",   lambda s: (f"{s['temp']:.0f}°C" if s["temp"] is not None else "--"), None),
    ("MEM",    lambda s: f"{s['used']}/{s['tot']}M",             lambda s: s["mempct"] / 100),
    ("DISK FREE", lambda s: s["disk_free"],                      lambda s: s["disk_freefrac"]),
    ("UPTIME", lambda s: s["up"],                                None),
]
BIG_SIZES = (34, 30, 28, 26, 24, 22, 20, 18, 16, 14, 12, 11, 10, 9)


def fit_font(text, max_w, sizes=BIG_SIZES):
    """Largest font from `sizes` whose ink width fits in max_w."""
    for s in sizes:
        f = load_font(s)
        if f.getbbox(text)[2] <= max_w:
            return f
    return load_font(sizes[-1])


def render_page(label, value, bar=None):
    img, d = new_canvas()
    lf = load_font(11)
    d.text((0, -1), label, font=lf, fill=1)
    ly = lf.getbbox(label)[3]
    d.line((0, ly + 1, WIDTH - 1, ly + 1), fill=1)  # underline the label
    top = ly + 3
    bot = (HEIGHT - 8) if bar is not None else HEIGHT
    vf = fit_font(value, WIDTH - 2)
    bb = vf.getbbox(value)  # (x0, y0, x1, y1) ink bounds
    vw, vh = bb[2] - bb[0], bb[3] - bb[1]
    vx = (WIDTH - vw) // 2 - bb[0]
    vy = top + ((bot - top) - vh) // 2 - bb[1]
    d.text((vx, vy), value, font=vf, fill=1)
    if bar is not None:
        y0, y1 = HEIGHT - 7, HEIGHT - 1
        d.rectangle((0, y0, WIDTH - 1, y1), outline=1)
        fw = int((WIDTH - 3) * max(0.0, min(1.0, bar)))
        if fw > 0:
            d.rectangle((2, y0 + 2, 2 + fw, y1 - 2), fill=1)
    return img


def gather_stats(host, prev):
    pct, prev = cpu_percent(prev)
    t = cpu_temp()
    used, tot = mem_info()
    dused, dtot = disk_info("/")
    dfree = dtot - dused
    stats = {
        "host": host, "ip": ip_addr(), "cpu": pct, "temp": t,
        "used": used, "tot": tot,
        "mempct": (100.0 * used / tot) if tot else 0.0,
        "disk_free": human_bytes(dfree),
        "disk_freefrac": (dfree / dtot) if dtot else 0.0,
        "up": uptime_str(),
    }
    return stats, prev


def cmd_cycle(lcd, interval, usage=True):
    host = socket.gethostname()[:14]
    prev = read_cpu_times()
    time.sleep(0.2)
    ucache = {"data": None, "ts": 0.0, "err": None}
    if usage:
        start_usage_refresher(ucache)
    idx = 0
    while True:
        stats, prev = gather_stats(host, prev)
        pages = [(lbl, vf(stats), (bf(stats) if bf else None)) for lbl, vf, bf in PAGES]
        if usage:
            pages += usage_pages(ucache)  # a pre-rendered Image or a (label, value, bar) tuple
        p = pages[idx % len(pages)]
        lcd.show(p if isinstance(p, Image.Image) else render_page(*p))
        idx += 1
        time.sleep(max(0.5, interval))


# ---- commands ----
def cmd_test(lcd):
    img, d = new_canvas()
    d.rectangle((0, 0, WIDTH - 1, HEIGHT - 1), outline=1)
    f = load_font(8)
    d.text((4, 3), "CPUInfo", font=f, fill=1)
    d.text((4, 13), "PCD8544", font=f, fill=1)
    d.text((4, 23), "84 x 48 OK", font=load_font(7), fill=1)
    for x in range(0, WIDTH, 2):  # dotted rule to gauge contrast
        d.point((x, 34), fill=1)
    d.rectangle((4, 38, 40, 45), fill=1)  # solid block
    d.rectangle((44, 38, 79, 45), outline=1)  # hollow block
    lcd.show(img)
    print("Test pattern sent. You should see a border, 'CPUInfo / PCD8544', a")
    print("dotted line, and a filled + hollow box. Adjust --contrast if faint/black.")


def cmd_stats(lcd, interval, font_size=9):
    host = socket.gethostname()[:14]
    f = load_font(font_size)
    prev = read_cpu_times()
    time.sleep(0.2)
    pitch = HEIGHT // 6  # 6 evenly spaced lines
    while True:
        pct, prev = cpu_percent(prev)
        t = cpu_temp()
        used, tot = mem_info()
        lines = [
            host,
            ip_addr(),
            f"CPU  {pct:.0f}%",
            f"Temp {t:.0f}C" if t is not None else "Temp --",
            f"Mem {used}/{tot}M",
            f"Up {uptime_str()}",
        ]
        img, d = new_canvas()
        for i, s in enumerate(lines):
            d.text((0, i * pitch - 2), s, font=f, fill=1)
        lcd.show(img)
        time.sleep(max(0.5, interval))


def main():
    ap = argparse.ArgumentParser(description="RPi CPUInfo Screen (PCD8544) driver")
    ap.add_argument("mode", choices=["cycle", "stats", "test", "clear"])
    ap.add_argument("--contrast", type=lambda x: int(x, 0), default=0xB0)
    ap.add_argument("--interval", type=float, default=None,
                    help="seconds per page (cycle) / refresh (stats); default 5 / 2")
    ap.add_argument("--font-size", type=int, default=9)
    ap.add_argument("--no-usage", action="store_true", help="cycle: skip Claude /usage pages")
    ap.add_argument("--no-backlight", action="store_true")
    ap.add_argument("--rotate", action="store_true")
    args = ap.parse_args()

    # let `systemctl stop` / kill blank the screen cleanly
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))

    interval = args.interval if args.interval is not None else (5.0 if args.mode == "cycle" else 2.0)

    lcd = PCD8544(contrast=args.contrast, backlight=not args.no_backlight, rotate=args.rotate)
    try:
        if args.mode == "test":
            cmd_test(lcd)
        elif args.mode == "clear":
            lcd.clear()
            print("Screen cleared.")
        elif args.mode == "cycle":
            print(f"Cycling pages every {interval:g}s. Ctrl-C to stop.")
            cmd_cycle(lcd, interval, usage=not args.no_usage)
        else:
            print("Live dashboard running. Ctrl-C to stop.")
            cmd_stats(lcd, interval, args.font_size)
    except KeyboardInterrupt:
        lcd.clear()
        print("\nStopped, screen cleared.")
    finally:
        lcd.close()


if __name__ == "__main__":
    main()
