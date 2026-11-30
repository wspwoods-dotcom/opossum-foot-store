#!/usr/bin/env python3
"""Opossum Foot — Play background-location demo video driver.

Runs INSIDE the android-emulator-runner step of the
play-demo-video workflow (.github/workflows/play-demo-video.yml).
Installs the signed release build (universal APK derived by
bundletool from the in-job AAB), walks the exact flow Google Play's
Permissions Declaration asks to see, and records the screen:

  onboarding (state pick, home-ground skip)
  -> map open
  -> tap the Track FAB
  -> the app's prominent disclosure sheet ("Route recording & your
     location" — the Build 56 sheet, approved verbatim 2026-11-24)
  -> Continue
  -> system location prompt -> "While using the app"
  -> track records, red line draws (emulator geo fixes walk a route
     on the Prairie County demo ground, 41.63 / -93.99)
  -> Settings -> Apps -> Opossum Foot -> Permissions -> Location ->
     "Allow all the time" (on camera; the track keeps recording in
     the background the whole time)
  -> back in the app, still recording
  -> Home button beat (app backgrounded, recording continues)
  -> Stop -> "Track finished" sheet -> "Save to mileage log"

Design rules:
  * stdlib only; every device action goes through adb.
  * UI targets are found by visible text / content-desc in
    uiautomator dumps (the app is a Capacitor WebView; its DOM text
    and aria-labels surface in the accessibility tree). Coordinate
    fallbacks exist only for the two icon FABs.
  * NOTHING location-related is granted before the disclosure:
    no pm grant, no "Use my location" during onboarding. The first
    location ask on camera is the one the disclosure guards.
  * A timestamped step log, a screenshot at every stage, and the
    raw uiautomator dump at every failure land in DEMO_OUT_DIR so
    a failed run is debuggable from the workflow artifact alone.
  * Exit 0 only if the core beats were captured: disclosure seen,
    track started, finish sheet seen, save tapped. The Settings
    "Allow all the time" walk falls back to `pm grant` if the UI
    walk fails — that fallback is logged in capital letters,
    because a grant that happened off-camera must not be passed
    off as an on-camera one when the video is reviewed.

Environment:
  DEMO_APK_PATH  path to the universal APK to install (required)
  DEMO_OUT_DIR   where video/screenshots/log land (default ./demo-output)
"""

import os
import re
import socket
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET

PKG = "com.opossumfoot.app"
MAIN_ACTIVITY = PKG + "/.MainActivity"
VIDEO_REMOTE = "/sdcard/of-bg-demo.mp4"
DUMP_REMOTE = "/sdcard/window_dump.xml"

# Prairie County demo ground (anonymous Dallas County farmland —
# the same fictional ground as files/prairie-county-demo-backup.json).
START_LAT, START_LNG = 41.6300, -93.9900
STEP_M = 14.0
FEED_S = 5.0

OUT_DIR = os.environ.get("DEMO_OUT_DIR", "./demo-output")
APK_PATH = os.environ.get("DEMO_APK_PATH", "")

T0 = time.time()
LOG_LINES = []
CORE = {"disclosure": False, "track_started": False,
        "finish_sheet": False, "saved": False, "settings_walk": False}


def log(msg):
    line = "[%6.1fs] %s" % (time.time() - T0, msg)
    print(line, flush=True)
    LOG_LINES.append(line)


def sh(args, timeout=120, check=False):
    """Run a command, return (rc, stdout+stderr text)."""
    try:
        p = subprocess.run(args, capture_output=True, text=True,
                           timeout=timeout)
        out = (p.stdout or "") + (p.stderr or "")
        if check and p.returncode != 0:
            log("CMD FAILED rc=%d: %s -> %s" % (p.returncode, " ".join(args), out.strip()[:400]))
        return p.returncode, out
    except subprocess.TimeoutExpired:
        log("CMD TIMEOUT: %s" % " ".join(args))
        return -1, ""


def adb(*args, timeout=120):
    return sh(["adb"] + list(args), timeout=timeout)


# ---------------------------------------------------------------- UI tree

def dump_tree(label=""):
    """Return the current uiautomator tree root, or None."""
    rc, _ = adb("shell", "uiautomator", "dump", DUMP_REMOTE, timeout=60)
    if rc != 0:
        return None
    rc, xml = adb("exec-out", "cat", DUMP_REMOTE, timeout=60)
    if rc != 0 or "<hierarchy" not in xml:
        return None
    if label:
        with open(os.path.join(OUT_DIR, "dump-%s.xml" % label), "w") as f:
            f.write(xml)
    xml = xml[xml.index("<?xml"):] if "<?xml" in xml else xml
    try:
        return ET.fromstring(xml)
    except ET.ParseError:
        return None


def nodes(root):
    if root is None:
        return []
    return list(root.iter("node"))


def bounds_center(node):
    m = re.findall(r"\d+", node.get("bounds", ""))
    if len(m) != 4:
        return None
    x1, y1, x2, y2 = (int(v) for v in m)
    return ((x1 + x2) // 2, (y1 + y2) // 2), (x2 - x1, y2 - y1)


def find(root, text=None, text_contains=None, desc_contains=None):
    """First node matching the given visible text / content-desc."""
    for n in nodes(root):
        t = n.get("text", "")
        d = n.get("content-desc", "")
        if text is not None and t == text:
            return n
        if text_contains is not None and text_contains in t:
            return n
        if desc_contains is not None and desc_contains in d:
            return n
    return None


def any_text(root, needle):
    return find(root, text_contains=needle) is not None


def tap_node(node, what):
    c = bounds_center(node)
    if not c:
        log("tap failed (no bounds): %s" % what)
        return False
    (x, y), _ = c
    adb("shell", "input", "tap", str(x), str(y), timeout=30)
    log("tapped %s at (%d,%d)" % (what, x, y))
    return True


def dismiss_anr_dialog(root):
    """A system '... isn't responding' dialog sits modal over
    everything (run #5: the Pixel Launcher itself ANR'd and the
    app never reached the screen behind it; every wait timed out
    against the dialog). Close the hung process so the screen
    clears; fall back to Wait only if there is no Close app."""
    if root is None:
        return False
    msg = find(root, text_contains="responding")
    if msg is None:
        return False
    for label in ("Close app", "Wait"):
        btn = find(root, text=label)
        if btn is not None:
            log("system ANR dialog (%r) - tapping %r"
                % (msg.get("text", "")[:60], label))
            tap_node(btn, "ANR %r button" % label)
            time.sleep(3)
            return True
    return False


def tap_text(text, timeout=20, contains=False, required=True, what=None):
    what = what or ("text %r" % text)
    end = time.time() + timeout
    while time.time() < end:
        root = dump_tree()
        n = find(root, text_contains=text) if contains else find(root, text=text)
        if n is not None:
            return tap_node(n, what)
        dismiss_anr_dialog(root)
        time.sleep(1.5)
    if required:
        dump_tree("fail-%s" % re.sub(r"\W+", "-", what)[:40])
        log("NOT FOUND (required): %s" % what)
    else:
        log("not found (optional): %s" % what)
    return False


def wait_for(needle, timeout=30, desc=False):
    end = time.time() + timeout
    while time.time() < end:
        root = dump_tree()
        n = find(root, desc_contains=needle) if desc else find(root, text_contains=needle)
        if n is not None:
            return True
        dismiss_anr_dialog(root)
        time.sleep(1.5)
    return False


def screenshot(name):
    path = os.path.join(OUT_DIR, name)
    try:
        p = subprocess.run(["adb", "exec-out", "screencap", "-p"],
                           capture_output=True, timeout=60)
        if p.returncode == 0 and p.stdout:
            with open(path, "wb") as f:
                f.write(p.stdout)
            log("screenshot %s" % name)
            return True
    except subprocess.TimeoutExpired:
        pass
    log("screenshot FAILED %s" % name)
    return False


def screen_size():
    _, out = adb("shell", "wm", "size", timeout=30)
    m = re.search(r"(\d+)x(\d+)", out)
    if m:
        return int(m.group(1)), int(m.group(2))
    return 1080, 2400


def tap_fab(desc, column_index, what):
    """Tap a map FAB by content-desc; fallback: the right-hand FAB
    column (58dp buttons stacked at the map's bottom-right), picked
    by its index from the top (0=Locate ... 5=Track)."""
    end = time.time() + 20
    while time.time() < end:
        root = dump_tree()
        n = find(root, desc_contains=desc)
        if n is not None:
            return tap_node(n, what)
        time.sleep(1.5)
    # Fallback: clickable squarish nodes hugging the right edge,
    # above the tab bar, sorted top to bottom.
    w, h = screen_size()
    root = dump_tree("fail-fab-%s" % re.sub(r"\W+", "-", what)[:30])
    cands = []
    for n in nodes(root):
        if n.get("clickable") != "true":
            continue
        c = bounds_center(n)
        if not c:
            continue
        (x, y), (bw, bh) = c
        if x > w * 0.85 and y < h * 0.93 and 60 < bw < 320 and 60 < bh < 320:
            cands.append((y, x))
    cands.sort()
    if len(cands) > column_index:
        y, x = cands[column_index]
        adb("shell", "input", "tap", str(x), str(y), timeout=30)
        log("tapped %s via FAB-column fallback #%d at (%d,%d)" % (what, column_index, x, y))
        return True
    log("FAB NOT FOUND: %s (desc %r, %d fallback candidates)" % (what, desc, len(cands)))
    return False


# ---------------------------------------------------------------- geo feed

def console_port():
    _, out = adb("devices", timeout=30)
    m = re.search(r"emulator-(\d+)", out)
    return int(m.group(1)) if m else 5554


def geo_fix_via_console(lng, lat):
    port = console_port()
    try:
        s = socket.create_connection(("127.0.0.1", port), timeout=10)
        f = s.makefile("rw", encoding="utf-8", newline="\r\n")
        f.readline()
        token_path = os.path.expanduser("~/.emulator_console_auth_token")
        if os.path.exists(token_path):
            with open(token_path) as fh:
                token = fh.read().strip()
            if token:
                f.write("auth %s\r\n" % token)
                f.flush()
                f.readline()
        f.write("geo fix %f %f\r\n" % (lng, lat))
        f.flush()
        resp = f.readline()
        s.close()
        return "OK" in resp
    except OSError:
        return False


def geo_fix(lng, lat):
    rc, _ = adb("emu", "geo", "fix", str(lng), str(lat), timeout=30)
    if rc == 0:
        return True
    return geo_fix_via_console(lng, lat)


class Feeder(threading.Thread):
    """Walks the route: ~14 m steps every 5 s. Sized against the
    recorder's own rules (tracking.js onPos): steps >= 8 m pass the
    still filter, fixes at least every 40 s avoid a gap break, and
    ~2.8 m/s implied speed is nowhere near the teleport ceiling."""

    def __init__(self):
        super().__init__(daemon=True)
        self.stop_event = threading.Event()
        dlat = STEP_M / 111320.0
        dlng = STEP_M / (111320.0 * 0.7477)  # cos(41.63 deg)
        legs = [(0, 1)] * 8 + [(1, 0)] * 8 + [(0, -1)] * 8 + [(-1, 0)] * 8
        self.route = [(START_LAT, START_LNG)]
        lat, lng = START_LAT, START_LNG
        for a, b in legs:
            lat += a * dlat
            lng += b * dlng
            self.route.append((lat, lng))
        self.idx = 0

    def run(self):
        while not self.stop_event.is_set():
            lat, lng = self.route[min(self.idx, len(self.route) - 1)]
            ok = geo_fix(lng, lat)
            if self.idx < 3 or self.idx % 6 == 0:
                log("geo fix #%d -> %.5f,%.5f (%s)" % (self.idx, lat, lng, "ok" if ok else "FAILED"))
            self.idx += 1
            self.stop_event.wait(FEED_S)


# ---------------------------------------------------------------- recording

REC_PROC = None


def record_start():
    global REC_PROC
    adb("shell", "rm", "-f", VIDEO_REMOTE, timeout=30)
    REC_PROC = subprocess.Popen(
        ["adb", "shell", "screenrecord", "--bit-rate", "8000000", VIDEO_REMOTE],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(1.0)
    log("screenrecord started")


def record_stop():
    global REC_PROC
    adb("shell", "pkill", "-2", "screenrecord", timeout=30)
    time.sleep(2.5)
    if REC_PROC:
        try:
            REC_PROC.wait(timeout=10)
        except subprocess.TimeoutExpired:
            REC_PROC.terminate()
        REC_PROC = None
    dest = os.path.join(OUT_DIR, "of-bg-demo.mp4")
    rc, _ = adb("pull", VIDEO_REMOTE, dest, timeout=180)
    if rc == 0 and os.path.exists(dest):
        log("video pulled: %s (%d bytes)" % (dest, os.path.getsize(dest)))
        return True
    log("VIDEO PULL FAILED")
    return False


# ---------------------------------------------------------------- phases

def launch_app():
    rc, _ = adb("shell", "am", "start", "-n", MAIN_ACTIVITY, timeout=60)
    if rc != 0:
        adb("shell", "monkey", "-p", PKG, "-c",
            "android.intent.category.LAUNCHER", "1", timeout=60)
    time.sleep(2)


def onboarding():
    log("phase: onboarding")
    if not wait_for("Which state are you trapping in", timeout=90):
        # Slow or hung cold start (run #3: install took 19s and the
        # card never showed within 90s, though runs #1/#2 found it
        # in ~20s). Name what IS on screen, then force-stop,
        # relaunch once, and wait longer before giving up.
        root = dump_tree("fail-onboard-open")
        texts = [n.get("text", "") for n in nodes(root) if n.get("text", "")]
        log("screen census at timeout: %s"
            % (" | ".join(texts[:30]) or "(no text nodes)"))
        adb("shell", "am", "force-stop", PKG, timeout=30)
        time.sleep(2)
        launch_app()
        if not wait_for("Which state are you trapping in", timeout=180):
            dump_tree("fail-onboard-open-2")
            log("onboarding state card never appeared (after relaunch)")
            return False
    # The state <select> may already carry a value; try Next first.
    tap_text("Next", timeout=15)
    time.sleep(2.5)
    if not wait_for("home ground", timeout=6):
        # No state was preselected: open the select, choose Iowa.
        # Runs #1 and #2 both died here WITHOUT ever tapping the
        # select: in this WebView's uiautomator dump the <select>
        # matches neither the Spinner search nor the textless-band
        # fallback. So: try Spinner, then the band, then a geometry
        # tap anchored on the "Trapping State" label (the select
        # sits directly under its label) — and log a census of every
        # clickable node so a failed run names the select's true
        # signature in the step log.
        # The popup, once open, is a native scrollable list starting
        # at Alabama; Iowa is below the fold, so scroll-and-search.
        def pick_iowa_from_popup():
            w, h = screen_size()
            for attempt in range(10):
                root = dump_tree()
                hit = find(root, text="Iowa") if root is not None else None
                if hit is not None:
                    tap_node(hit, "Iowa option")
                    return True
                adb("shell", "input", "swipe",
                    str(int(w * 0.5)), str(int(h * 0.75)),
                    str(int(w * 0.5)), str(int(h * 0.35)),
                    "300", timeout=30)
                time.sleep(0.8)
            return False

        root = dump_tree()
        sel = None
        for n in nodes(root):
            if "Spinner" in n.get("class", "") and n.get("clickable") == "true":
                sel = n
                break
        sel_how = "spinner" if sel is not None else None
        if sel is None:
            w, h = screen_size()
            for n in nodes(root):
                if n.get("clickable") == "true" and n.get("text", "") == "":
                    c = bounds_center(n)
                    if c and c[1][0] > w * 0.4 and h * 0.2 < c[0][1] < h * 0.8:
                        sel = n
                        sel_how = "band"
                        break
        if root is not None:
            census = []
            for n in nodes(root):
                if n.get("clickable") == "true":
                    c = bounds_center(n)
                    census.append("%s|%r|%s" % (
                        n.get("class", ""), n.get("text", "")[:28],
                        c[0] if c else None))
            log("clickable census: %s" % "; ".join(census[:24]))
        picked = False
        if sel is not None:
            tap_node(sel, "state select (%s)" % sel_how)
            time.sleep(2)
            picked = pick_iowa_from_popup()
        if not picked:
            # Geometry fallback: tap just under the "Trapping State"
            # label, where the select control sits.
            root = dump_tree()
            lab = find(root, text="Trapping State") if root is not None else None
            if lab is not None:
                m = re.findall(r"\d+", lab.get("bounds", ""))
                if len(m) == 4:
                    lx = (int(m[0]) + int(m[2])) // 2
                    ly = int(m[3]) + 70
                    adb("shell", "input", "tap", str(lx), str(ly), timeout=30)
                    log("tapped under label at (%d,%d)" % (lx, ly))
                    time.sleep(2)
                    picked = pick_iowa_from_popup()
            else:
                log("no 'Trapping State' label node in dump")
        time.sleep(1.5)
        root = dump_tree()
        shown = None
        if root is not None:
            for n in nodes(root):
                if "Spinner" in n.get("class", ""):
                    shown = n.get("text", "")
                    break
        log("state pick done (picked=%s, spinner shows %r)" % (picked, shown))
        tap_text("Next", timeout=15)
        time.sleep(2.5)
    if not wait_for("home ground", timeout=15):
        dump_tree("fail-onboard-home")
        log("home-ground card never appeared")
        return False
    # Skip — NOT "Use my current location": no location ask may
    # precede the prominent disclosure.
    if not tap_text("Skip for now", timeout=15):
        return False
    if not wait_for("Scorecard", timeout=30):
        dump_tree("fail-onboard-main")
        log("main UI (tab bar) never appeared after onboarding")
        return False
    log("onboarding complete")
    return True


def permission_phase():
    """After Continue: shepherd whatever the phone puts up — the
    system foreground prompt, possibly the app's gate sheet, possibly
    a notifications prompt — until the track bar proves recording."""
    log("phase: permission exchange")
    end = time.time() + 75
    while time.time() < end:
        root = dump_tree()
        if root is None:
            time.sleep(1.5)
            continue
        has_pause = find(root, text="Pause") is not None
        has_stop = find(root, text="Stop") is not None
        if has_pause and has_stop:
            log("track bar visible — recording")
            return True
        if find(root, text="While using the app") is not None:
            tap_text("While using the app", timeout=5)
            time.sleep(2)
            continue
        # A location prompt in wording we did not expect (apostrophe
        # and capitalization vary by build): take whichever control
        # offers while-using, case-insensitively.
        for n in nodes(root):
            if "while using" in n.get("text", "").lower() and \
                    n.get("clickable") == "true":
                tap_node(n, "while-using (variant wording)")
                time.sleep(2)
                break
        else:
            pass
        if find(root, text="Pause") is not None:
            continue
        if any_text(root, "Tracking needs"):
            tap_text("OK", timeout=5)
            time.sleep(2)
            continue
        if any_text(root, "send you notifications"):
            tap_text("Allow", timeout=5)
            time.sleep(2)
            continue
        time.sleep(1.5)
    dump_tree("fail-permission-phase")
    log("permission phase timed out without a track bar")
    return False


def track_stats_mi():
    root = dump_tree()
    best = None
    for n in nodes(root):
        m = re.search(r"(\d+\.\d+)\s*mi", n.get("text", ""))
        if m:
            v = float(m.group(1))
            best = v if best is None else max(best, v)
    return best


def settings_grant():
    """Shot 3's second half, on camera: deep-link to the app's
    Settings page, Permissions -> Location -> Allow all the time.
    The track keeps recording in the background throughout."""
    log("phase: Settings walk for 'Allow all the time'")
    adb("shell", "am", "start", "-a",
        "android.settings.APPLICATION_DETAILS_SETTINGS",
        "-d", "package:" + PKG, timeout=60)
    time.sleep(3)
    ok = tap_text("Permissions", timeout=25)
    if ok:
        time.sleep(2)
        ok = tap_text("Location", timeout=20)
    if ok:
        time.sleep(2)
        screenshot("05a-location-permissions.png")
        ok = tap_text("Allow all the time", timeout=20)
    time.sleep(2)
    _, out = adb("shell", "dumpsys", "package", PKG, timeout=60)
    granted = "ACCESS_BACKGROUND_LOCATION" in out and "granted=true" in out
    if ok and granted:
        CORE["settings_walk"] = True
        log("background location granted via Settings UI (verified in dumpsys)")
    else:
        # FALLBACK — logged loudly on purpose: the grant then happens
        # off-camera, and whoever reviews this video must know the
        # Settings leg is not in the footage.
        log("SETTINGS WALK FAILED (ok=%s, dumpsys-granted=%s) — "
            "FALLBACK: granting background location via adb pm grant; "
            "THIS LEG IS NOT ON CAMERA" % (ok, granted))
        adb("shell", "pm", "grant", PKG,
            "android.permission.ACCESS_BACKGROUND_LOCATION", timeout=60)
    screenshot("05b-after-settings.png")
    adb("shell", "input", "keyevent", "4", timeout=30)
    time.sleep(1)
    launch_app()
    return wait_for("Stop", timeout=30)


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    if not APK_PATH or not os.path.exists(APK_PATH):
        log("DEMO_APK_PATH missing or not a file: %r" % APK_PATH)
        return 1
    log("driver start; apk=%s out=%s" % (APK_PATH, OUT_DIR))

    adb("wait-for-device", timeout=120)
    end = time.time() + 180
    while time.time() < end:
        _, out = adb("shell", "getprop", "sys.boot_completed", timeout=30)
        if out.strip() == "1":
            break
        time.sleep(3)
    adb("shell", "wm", "dismiss-keyguard", timeout=30)
    adb("shell", "input", "keyevent", "82", timeout=30)
    adb("shell", "settings", "put", "system", "screen_off_timeout",
        "1800000", timeout=30)
    adb("shell", "svc", "power", "stayon", "usb", timeout=30)

    rc, out = adb("install", "-r", APK_PATH, timeout=600)
    log("install rc=%d %s" % (rc, out.strip()[-200:]))
    if rc != 0:
        return 1
    adb("shell", "pm", "clear", PKG, timeout=60)
    geo_fix(START_LNG, START_LAT)  # device-side only; nothing granted
    launch_app()

    if not onboarding():
        screenshot("99-failed-onboarding.png")
        write_log()
        return 1
    screenshot("00-map-open.png")

    feeder = Feeder()
    record_start()
    rec_start = time.time()
    feeder.start()
    try:
        time.sleep(8)  # shot 1: app open on the map

        # Shot 2: the prominent disclosure.
        if not tap_fab("Track a route", 5, "Track FAB"):
            raise RuntimeError("track FAB not tappable")
        if wait_for("Route recording", timeout=25):
            CORE["disclosure"] = True
            log("prominent disclosure sheet is up")
            screenshot("01-disclosure.png")
            time.sleep(6)  # hold so a reviewer can read it
            tap_text("Continue", timeout=15)
        else:
            dump_tree("fail-disclosure")
            log("DISCLOSURE SHEET NEVER APPEARED — shot 2 is missing; "
                "continuing so the rest of the run still yields evidence")

        # Shot 3, first half: the system prompt and the grant.
        if not permission_phase():
            raise RuntimeError("track never started")
        CORE["track_started"] = True
        screenshot("02-track-started.png")
        time.sleep(3)

        # Shot 4: recording, line drawing. Center the map on the
        # walker (a normal user tap — the crosshair FAB).
        tap_fab("Locate me", 0, "Locate FAB")
        time.sleep(14)
        screenshot("03-tracking-follow.png")
        mi = track_stats_mi()
        log("track distance readout after ~20 s of fixes: %s mi" % mi)
        if mi is not None and mi <= 0:
            log("WARNING: distance still 0.0 mi — the recorder may be "
                "dropping emulator fixes (accuracy gate); check the "
                "finish sheet's diagnostic line in the footage")

        # Shot 3, second half + a background interval in one move.
        if not settings_grant():
            log("WARNING: track bar not seen after the Settings trip — "
                "the track may not have survived backgrounding")
        screenshot("04-back-from-settings.png")
        time.sleep(8)

        # Shot 5 (emulator form): Home — app backgrounded, the
        # recording continues; then return to a longer line.
        adb("shell", "input", "keyevent", "3", timeout=30)
        log("Home pressed — app in background, feeder still walking")
        time.sleep(15)
        launch_app()
        wait_for("Stop", timeout=30)
        screenshot("05-back-from-home.png")
        time.sleep(8)

        # Shot 6: stop, finish sheet, file it.
        tap_text("Stop", timeout=20)
        if wait_for("Track finished", timeout=25):
            CORE["finish_sheet"] = True
            screenshot("06-track-finished.png")
            time.sleep(6)
            if tap_text("Save to mileage log", timeout=15):
                CORE["saved"] = True
                time.sleep(4)
        else:
            dump_tree("fail-finish-sheet")
            log("finish sheet never appeared")
        screenshot("07-end.png")
    except RuntimeError as e:
        log("CORE FAILURE: %s" % e)
        screenshot("98-failed.png")
    finally:
        feeder.stop_event.set()
        record_stop()
        write_log()
    ok = all(CORE[k] for k in ("disclosure", "track_started",
                               "finish_sheet", "saved"))
    log("core beats: %s -> exit %d" % (CORE, 0 if ok else 1))
    write_log()
    return 0 if ok else 1


def write_log():
    with open(os.path.join(OUT_DIR, "step-log.txt"), "w") as f:
        f.write("\n".join(LOG_LINES) + "\n")
        f.write("CORE: %r\n" % (CORE,))


if __name__ == "__main__":
    sys.exit(main())
