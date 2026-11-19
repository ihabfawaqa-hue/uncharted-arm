#!/usr/bin/env python3
"""Run Uncharted 1 ARM64, advance past cutscene into in-game 3D rendering, and verify frame."""
import os
import sys
import time
import subprocess
from pathlib import Path
from PIL import Image

RUN_DIR = Path("/private/tmp/uncharted-arm-u1-run-9")
RUN_DIR.mkdir(parents=True, exist_ok=True)
DUMP_DIR = RUN_DIR / "dump"
DUMP_DIR.mkdir(exist_ok=True)
TRIGGERS_DIR = RUN_DIR / "triggers"
TRIGGERS_DIR.mkdir(exist_ok=True)
SHOTS_DIR = RUN_DIR / "screenshots"
SHOTS_DIR.mkdir(exist_ok=True)

PAD_CTL = RUN_DIR / "pad.ctl"
PAD_CTL.write_text("")

LOG_FILE = RUN_DIR / "launch.log"
TRIGGER_DISPLAY = TRIGGERS_DIR / "display"

env = os.environ.copy()
env["GOW3_DIRECT_MEMORY_ACCESS"] = "1"
env["UNCHARTED_GAME_DIR"] = "/Volumes/disk4s1/Uncharted_The_Nathan_Drake_Collection_CUSA02320_extracted/CUSA02320"
env["UNCHARTED_ARM64_BUILD_DIR"] = "/Users/ihabfawaqa/Downloads/uncharted-arm/out/u1-translation"
env["PS4_OUTPUT_WIDTH"] = "2560"
env["PS4_OUTPUT_HEIGHT"] = "1440"
env["GOW3_OUTPUT_RES"] = "2560x1440"
env["GOW3_INTERNAL_WIDTH"] = "2560"
env["GOW3_INTERNAL_HEIGHT"] = "1440"
env["PS4_PAD_CTL"] = str(PAD_CTL)
env["GOW3_DUMP_DIR"] = str(DUMP_DIR)
env["GOW3_FRAME_DUMP_TRIGGER"] = str(TRIGGER_DISPLAY)
env["PS4_SCREENSHOT_DIR"] = str(SHOTS_DIR)
env["PS4_SCREENSHOT_EVERY"] = "30"

print(f"[runner] Starting Uncharted 1 ARM64 with DMA=1 and FrameBegin EOP wait patch...")
log_f = open(LOG_FILE, "w")
proc = subprocess.Popen(
    ["/Users/ihabfawaqa/Downloads/uncharted-arm/scripts/arm64/run.sh"],
    env=env,
    stdout=log_f,
    stderr=subprocess.STDOUT,
    cwd="/Users/ihabfawaqa/Downloads/uncharted-arm",
)

print(f"[runner] Process started with PID {proc.pid}")

def read_log_tail():
    try:
        with open(LOG_FILE, "r", errors="ignore") as f:
            return f.read()
    except Exception:
        return ""

# Phase 1: Wait for GPU startup and collection menu
print("[runner] Waiting for GPU and menu startup...")
started = False
for _ in range(30):
    time.sleep(1)
    if proc.poll() is not None:
        print(f"[runner] Process exited prematurely with code {proc.returncode}!")
        sys.exit(1)
    txt = read_log_tail()
    if "Pipeline warm-up" in txt or "Swapchain: VSync" in txt:
        started = True
        break

if not started:
    print("[runner] Warning: startup marker not seen in 30s, continuing anyway...")

time.sleep(3)

# Phase 2: Send pad input to advance through menus to cutscene
print("[runner] Sending menu selection input via pad.ctl...")
pad_cmds = "\n".join([
    "p 4000 150",
    "w 1200",
    "p 4000 150",
    "w 1200",
    "p 4000 150",
    "w 1200",
    "p 4000 150",
    "w 1200",
    "p 4000 150",
    "w 1200",
    "p 4000 150",
    ""
])
with open(PAD_CTL, "a") as f:
    f.write(pad_cmds)
    f.flush()

# Phase 3: Wait for cutscene decoding (MovieDecodeThread)
print("[runner] Waiting for MovieDecodeThread (cutscene playback)...")
movie_started = False
for _ in range(45):
    time.sleep(1)
    if proc.poll() is not None:
        print(f"[runner] Process exited with code {proc.returncode}!")
        break
    txt = read_log_tail()
    if "00a-01a-sequence.bsf" in txt or txt.count("name='MovieDecodeThread'") >= 2:
        movie_started = True
        print("[runner] Cutscene 00a-01a-sequence.bsf is playing...")
        break

# Wait for MovieDecodeThread to exit (cutscene finished)
print("[runner] Monitoring cutscene playback...")
cutscene_done = False
start_time = time.time()
while time.time() - start_time < 120:
    time.sleep(2)
    if proc.poll() is not None:
        print(f"[runner] Process exited with code {proc.returncode}!")
        break
    txt = read_log_tail()
    if "sky-dive-boat.pak" in txt or txt.count("Thread exited: id=1039") >= 1 or "dvb-ocean-bg1.xvag" in txt:
        cutscene_done = True
        print(f"[runner] Cutscene finished! In-game 3D level sky-dive-boat.pak loaded! Time: {time.time() - start_time:.1f}s")
        break

# Phase 4: Monitor 3D level, trigger frame dumps and screenshots
print("[runner] In-game 3D level running. Monitoring frame rendering...")
for i in range(15):
    time.sleep(2)
    if proc.poll() is not None:
        print(f"[runner] Process exited with code {proc.returncode}!")
        break
    txt = read_log_tail()
    if "ASSERTION" in txt:
        print("[runner] Found ASSERTION in log:")
        for line in txt.splitlines():
            if "ASSERTION" in line or "fg-draw-mgr" in line:
                print(f"  {line}")
    # Trigger dump
    TRIGGER_DISPLAY.touch()
    with open(PAD_CTL, "a") as f:
        f.write("shot\n")
        f.flush()
    dumps = list(DUMP_DIR.glob("*.raw"))
    shots = list(SHOTS_DIR.glob("*.png"))
    print(f"[runner] Step {i+1}/15: {len(dumps)} raw dumps, {len(shots)} screenshots")

print("[runner] Concluding test run...")
time.sleep(2)
with open(PAD_CTL, "a") as f:
    f.write("terminate\n")
    f.flush()

time.sleep(3)
if proc.poll() is None:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()

log_f.close()
print(f"[runner] Process finished. Exit code: {proc.returncode}")

# Phase 5: Analyze dumped frames
print("\n[runner] --- Frame Analysis ---")
raw_files = sorted(DUMP_DIR.glob("*.raw"))
print(f"Total raw dump files: {len(raw_files)}")
for f in raw_files:
    size = f.stat().st_size
    data = f.read_bytes()
    nonzero = sum(1 for b in data if b != 0)
    pct = (nonzero / size) * 100
    print(f"  {f.name}: {size} bytes, {nonzero} nonzero bytes ({pct:.2f}%)")
    # If 1920x1080 display dump, convert to PNG and check color
    if "1920x1080" in f.name:
        img_rgba = Image.frombytes("RGBA", (1920, 1080), data)
        r, g, b, a = img_rgba.split()
        img_rgb = Image.merge("RGB", (r, g, b))
        png_out = DUMP_DIR / f.name.replace(".raw", ".png")
        img_rgb.save(png_out)
        print(f"    Saved RGB PNG to {png_out}")

shot_files = sorted(SHOTS_DIR.glob("*.png"))
print(f"Total screenshot files: {len(shot_files)}")
for s in shot_files:
    print(f"  {s.name}: {s.stat().st_size} bytes")

print("[runner] Done!")
