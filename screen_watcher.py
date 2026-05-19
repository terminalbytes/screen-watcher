#!/usr/bin/env python3
"""
screen_watcher.py
=================

Single-process macOS launchd agent that wires the Mac's screen-lock state and
Claude Code's local token usage to two physical outputs:

  1. A TP-Link Kasa smart power strip / smart plug, via the `python-kasa` CLI.
     Outlets named in KASA_OUTLET_NAMES are turned OFF on screen lock and
     ON on screen unlock. Typical setup: one outlet for a desk lamp, one for
     a 9V supply feeding an Arduino + L298N + DC motor rig (so killing the
     outlet is also a hardware fail-safe for the motor).

  2. An Arduino sketch (motor_control_pwm.ino) speaking a tiny serial protocol
     at 115200 baud. Speed commands `SPEED=0..10\n` map Claude Code token
     activity to PWM duty cycles.

Activity model: exponentially-decaying level `L`. Each new token adds 1 to L;
L decays continuously with half-life ACTIVITY_HALF_LIFE_SECONDS. Bursts push L
up immediately, idle periods bleed it down smoothly. L is bucketed into SPEED
0..10 via LEVEL_THRESHOLDS.

Companion repo: https://github.com/terminalbytes/arduino-motor-control-pwm
Background / blog post: https://terminalbytes.com/arduino-claude-code-activity-meter/

Configuration is read from environment variables at startup. See `.env.example`.
"""
import glob
import json
import os
import subprocess
import sys
import time

import serial
from Foundation import NSDistributedNotificationCenter, NSObject, NSTimer
from PyObjCTools import AppHelper

DIR = os.path.dirname(os.path.abspath(__file__))

# --- Kasa configuration ------------------------------------------------------
# Path to the python-kasa CLI binary. Defaults to the venv bundled next to this
# script. Override with the KASA_CLI env var if you installed kasa system-wide.
KASA = os.environ.get("KASA_CLI", os.path.join(DIR, "venv", "bin", "kasa"))

# Static LAN IP of the Kasa device. python-kasa can also discover by alias,
# but a static IP avoids the discovery roundtrip and is more reliable.
HOST = os.environ.get("KASA_HOST", "192.168.1.100")

# Comma-separated outlet names on the Kasa device. Multi-outlet strips
# (HS300 etc.) expose each outlet as a named child; single-outlet plugs (HS103
# etc.) ignore --name. Set to a single name for a single-outlet plug.
KASA_OUTLET_NAMES = [
    s.strip()
    for s in os.environ.get("KASA_OUTLET_NAMES", "Standing Lamp,Fidget").split(",")
    if s.strip()
]

# --- Motor (Arduino) configuration ------------------------------------------
# Serial device for the Arduino. `ls /dev/cu.usbmodem*` after plugging it in.
MOTOR_PORT = os.environ.get("MOTOR_PORT", "/dev/cu.usbmodem8401")
MOTOR_BAUD = int(os.environ.get("MOTOR_BAUD", "115200"))
_motor_ser = None

# --- Activity-to-speed mapping ----------------------------------------------
# Claude Code token usage drives motor SPEED via an exponentially-decaying
# activity level L. Each new token adds 1 to L; L decays continuously with
# half-life ACTIVITY_HALF_LIFE_SECONDS. Bursts ramp the motor up immediately;
# idle periods ramp it down smoothly.
POLL_SECONDS = float(os.environ.get("POLL_SECONDS", "1.0"))
ACTIVITY_HALF_LIFE_SECONDS = float(os.environ.get("ACTIVITY_HALF_LIFE_SECONDS", "30.0"))
ACTIVITY_DECAY_PER_SEC = 0.5 ** (1.0 / ACTIVITY_HALF_LIFE_SECONDS)
ACTIVITY_FLOOR = int(os.environ.get("ACTIVITY_FLOOR", "5000"))  # below this, SPEED = 0
CLAUDE_PROJECTS_DIR = os.path.expanduser(
    os.environ.get("CLAUDE_PROJECTS_DIR", "~/.claude/projects")
)
TOKEN_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)
# (max activity level, SPEED). Anything above the last threshold -> SPEED 10.
# Numbers are tuned for the author's usage patterns; expect to recalibrate.
LEVEL_THRESHOLDS = [
    (20_000, 1),
    (40_000, 2),
    (60_000, 3),
    (100_000, 4),
    (200_000, 5),
    (500_000, 6),
    (1_500_000, 7),
    (4_000_000, 8),
    (8_000_000, 9),
]

_locked = False
_last_speed_sent = None

# Activity-level state for the decay-based mapping.
_activity_level = 0.0
_last_poll_time = None  # time.monotonic() of last desired_speed_from_activity() call
_file_state = {}  # path -> (last_offset, inode); tracks per-file read position


def log(msg):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def run_kasa(action):
    if not KASA_OUTLET_NAMES:
        return
    for child in KASA_OUTLET_NAMES:
        log(f"running: {action} -> {child}")
        try:
            result = subprocess.run(
                [KASA, "--host", HOST, "device", action, "--name", child],
                timeout=20,
                capture_output=True,
                text=True,
            )
            if result.returncode != 0:
                log(f"kasa failed (rc={result.returncode}): {result.stderr.strip()}")
            else:
                log(f"kasa ok: {result.stdout.strip().splitlines()[-1] if result.stdout else ''}")
        except Exception as e:
            log(f"kasa exception: {e}")


def get_motor_serial():
    global _motor_ser
    if _motor_ser is not None and _motor_ser.is_open:
        return _motor_ser
    try:
        _motor_ser = serial.Serial(MOTOR_PORT, MOTOR_BAUD, timeout=1)
        time.sleep(2)  # let bootloader settle after DTR reset
        log(f"motor serial opened: {MOTOR_PORT}")
        return _motor_ser
    except Exception as e:
        log(f"motor serial open failed: {e}")
        _motor_ser = None
        return None


_motor_recv_buf = ""


def drain_motor_serial():
    """Non-blocking: read any available bytes, log complete lines."""
    global _motor_ser, _motor_recv_buf
    if _motor_ser is None or not _motor_ser.is_open:
        return
    try:
        if _motor_ser.in_waiting:
            data = _motor_ser.read(_motor_ser.in_waiting).decode(errors="replace")
            _motor_recv_buf += data
            while "\n" in _motor_recv_buf:
                line, _motor_recv_buf = _motor_recv_buf.split("\n", 1)
                line = line.rstrip("\r").strip()
                if line:
                    log(f"motor <- {line}")
    except Exception as e:
        log(f"motor read error: {e}")
        _motor_recv_buf = ""


def run_motor(cmd):
    global _motor_ser
    s = get_motor_serial()
    if s is None:
        return
    try:
        s.write((cmd + "\n").encode())
        log(f"motor -> {cmd}")
        time.sleep(0.05)  # let the sketch respond before we drain
        drain_motor_serial()
    except Exception as e:
        log(f"motor write error: {e}")
        try:
            s.close()
        except Exception:
            pass
        _motor_ser = None


def _scan_new_tokens():
    """Read newly-appended bytes from every JSONL since last call. Returns total
    tokens across the new entries. Tracks per-file offsets so we don't reread
    history. On first encounter of a file, seeds the offset to current size
    (treats existing content as already-seen)."""
    new_tokens = 0
    for path in glob.iglob(
        os.path.join(CLAUDE_PROJECTS_DIR, "**", "*.jsonl"), recursive=True
    ):
        try:
            st = os.stat(path)
        except OSError:
            continue

        prev = _file_state.get(path)
        if prev is None:
            # First time seeing this file. Don't count its existing content.
            _file_state[path] = (st.st_size, st.st_ino)
            continue
        prev_off, prev_inode = prev

        if st.st_ino != prev_inode:
            # File rotated/replaced. Read from start.
            prev_off = 0

        if st.st_size < prev_off:
            # File truncated. Reset.
            prev_off = 0

        if st.st_size == prev_off:
            _file_state[path] = (prev_off, st.st_ino)
            continue

        try:
            with open(path, "rb") as f:
                f.seek(prev_off)
                buf = f.read()
        except OSError:
            continue

        # Process whole lines only; if the last line is partial, leave it for
        # the next poll.
        last_nl = buf.rfind(b"\n")
        if last_nl == -1:
            _file_state[path] = (prev_off, st.st_ino)
            continue
        complete = buf[: last_nl + 1]

        for line in complete.split(b"\n"):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                continue
            usage = (rec.get("message") or {}).get("usage") or {}
            for k in TOKEN_KEYS:
                v = usage.get(k)
                if isinstance(v, int):
                    new_tokens += v

        _file_state[path] = (prev_off + last_nl + 1, st.st_ino)

    return new_tokens


def desired_speed_from_activity():
    """Decay the running level, fold in any new tokens, return (speed, level, new)."""
    global _activity_level, _last_poll_time
    now = time.monotonic()
    if _last_poll_time is not None:
        dt = max(0.0, now - _last_poll_time)
        _activity_level *= ACTIVITY_DECAY_PER_SEC ** dt
    _last_poll_time = now

    new_tokens = _scan_new_tokens()
    _activity_level += new_tokens

    # Idle floor: motor off when there's no recent activity.
    if _activity_level < ACTIVITY_FLOOR:
        return 0, _activity_level, new_tokens
    for threshold, speed in LEVEL_THRESHOLDS:
        if _activity_level <= threshold:
            return speed, _activity_level, new_tokens
    return 10, _activity_level, new_tokens


def push_speed_from_activity():
    global _last_speed_sent
    drain_motor_serial()  # capture async messages (brake completion, etc.) since last poll
    if _locked:
        return
    s, level, new_tokens = desired_speed_from_activity()
    speed_changed = s != _last_speed_sent
    # Log when something interesting happened: new tokens arrived, or speed changed.
    # Quiet polls (just decay, no change) are skipped to keep the log readable.
    if new_tokens > 0 or speed_changed:
        log(f"L={int(level):,} (+{new_tokens:,} new) -> SPEED={s}")
    if not speed_changed:
        return
    run_motor(f"SPEED={s}")
    _last_speed_sent = s


class Listener(NSObject):
    def onLock_(self, _):
        global _locked, _last_speed_sent
        log("event: screenIsLocked")
        _locked = True
        run_kasa("off")
        run_motor("SPEED=0")
        _last_speed_sent = 0

    def onUnlock_(self, _):
        global _locked
        log("event: screenIsUnlocked")
        _locked = False
        run_kasa("on")
        push_speed_from_activity()

    def onPoll_(self, _):
        push_speed_from_activity()


def main():
    log("screen_watcher starting")
    log(f"config: kasa_host={HOST} outlets={KASA_OUTLET_NAMES} motor_port={MOTOR_PORT}")
    listener = Listener.alloc().init()
    nc = NSDistributedNotificationCenter.defaultCenter()
    nc.addObserver_selector_name_object_(
        listener, b"onLock:", "com.apple.screenIsLocked", None
    )
    nc.addObserver_selector_name_object_(
        listener, b"onUnlock:", "com.apple.screenIsUnlocked", None
    )
    NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
        POLL_SECONDS, listener, b"onPoll:", None, True
    )
    push_speed_from_activity()  # sync motor on startup (no new tokens yet, so SPEED=0)
    AppHelper.runConsoleEventLoop()


if __name__ == "__main__":
    main()
