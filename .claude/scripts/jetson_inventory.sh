#!/usr/bin/env bash
# Read-only inventory of a Jetson (built for an Orin Nano) for the engagement-check feasibility study.
# Installs nothing, uses no network, needs no sudo, writes no files and saves no camera frames.
#
#   bash .claude/scripts/jetson_inventory.sh            # inventory only
#   bash .claude/scripts/jetson_inventory.sh --bench    # also time the webcam and the face detector
#
# --bench reads about 60 webcam frames into memory (never saved or shown) and, if a YuNet model is found
# under models/, times the face detector on 10 of them. Env: CAM_INDEX (0), CAM_W (640), CAM_H (480).
# Run it from the repository root.

set -u
BENCH=0
case "${1:-}" in
  "") ;;
  --bench) BENCH=1 ;;
  *) echo "usage: $0 [--bench]"; exit 2 ;;
esac

h() { printf '\n## %s\n' "$1"; }

# try <command...>: print the command, then up to 30 lines of its output. Never fails the script.
try() {
  printf '$ %s\n' "$*"
  if ! command -v "$1" >/dev/null 2>&1; then echo "(not installed: $1)"; return 0; fi
  timeout 20 "$@" 2>&1 | head -n 30
  return 0
}

h "WHERE THIS RAN"
IS_JETSON=no
if [ -f /etc/nv_tegra_release ]; then
  IS_JETSON=yes
elif [ -r /proc/device-tree/compatible ] && tr -d '\0' </proc/device-tree/compatible | grep -qi tegra; then
  IS_JETSON=yes
fi
echo "IS_JETSON=$IS_JETSON"
echo "host: $(hostname)   arch: $(uname -m)   date: $(date -Is)"
if [ -r /proc/device-tree/model ]; then echo "model: $(tr -d '\0' </proc/device-tree/model)"; fi
if [ -f /etc/nv_tegra_release ]; then head -n 2 /etc/nv_tegra_release; fi
if [ "$IS_JETSON" = no ]; then
  echo "NOTE: this is not a Jetson. Everything below describes THIS machine, not the robot's Orin Nano."
fi

h "OS, KERNEL, JETPACK"
uname -srvm
if [ -r /etc/os-release ]; then ( . /etc/os-release; echo "$PRETTY_NAME" ); fi
echo '$ dpkg-query nvidia-jetpack nvidia-l4t-core'
dpkg-query -W -f='${Package} ${Version}\n' nvidia-jetpack nvidia-l4t-core 2>&1 | head -n 4

h "CPU, MEMORY, DISK"
echo '$ lscpu (filtered)'
lscpu 2>&1 | grep -E 'Architecture|Model name|^CPU\(s\)|Max MHz|Core\(s\) per|Thread\(s\)' | head -n 8
grep -E 'MemTotal|MemAvailable|SwapTotal|SwapFree' /proc/meminfo
echo "nproc: $(nproc)"
df -h / 2>&1 | head -n 3

h "POWER MODE, CLOCKS, LOAD, TEMPERATURE"
echo '(nvpmodel and jetson_clocks can need root. A permission error means the power mode is UNKNOWN, not default.)'
try nvpmodel -q
if command -v tegrastats >/dev/null 2>&1; then
  echo '$ tegrastats --interval 1000   (3 s sample, shows CPU/GPU load, RAM, temps, power)'
  timeout 3 tegrastats --interval 1000 2>&1 | head -n 3
else
  echo "(tegrastats not installed)"
fi
for z in /sys/devices/virtual/thermal/thermal_zone*; do
  [ -r "$z/temp" ] && printf '%s: %s C\n' "$(cat "$z/type" 2>/dev/null)" "$(( $(cat "$z/temp" 2>/dev/null || echo 0) / 1000 ))"
done 2>/dev/null | head -n 12

h "CUDA, TENSORRT, CUDNN, VPI (installed packages)"
ls /usr/local/cuda*/bin/nvcc 2>/dev/null || echo "(no nvcc under /usr/local/cuda*)"
dpkg -l 2>/dev/null | awk '/^ii/ && $2 ~ /^(nvidia-jetpack|cuda-toolkit-[0-9-]+|libnvinfer[0-9]*|tensorrt|libcudnn[0-9]*|python3-libnvinfer|libnvvpi[0-9]*|vpi[0-9]*)$/ {print $2, $3}' | head -n 20

h "PYTHON PACKAGES"
echo "python: $(command -v python3 || echo none) $(python3 --version 2>&1)"
timeout 90 python3 - <<'PY' 2>&1 | head -n 60
import importlib, importlib.util

def ver(name):
    try:
        if importlib.util.find_spec(name) is None:
            return "missing"
    except Exception:
        return "missing"
    try:
        m = importlib.import_module(name)
        return str(getattr(m, "__version__", "installed (no version string)"))
    except Exception as e:
        return f"import failed: {type(e).__name__}: {e}"[:120]

for n in ["numpy", "cv2", "yaml", "onnxruntime", "torch", "torchvision", "tensorrt", "pycuda",
          "mediapipe", "ultralytics", "dlib", "tflite_runtime", "scipy", "sklearn", "serial", "pyzbar",
          "jetson_inference", "jetson_utils"]:
    print(f"{n:18} {ver(n)}")

try:
    import cv2
    print("cv2.FaceDetectorYN  :", hasattr(cv2, "FaceDetectorYN"))
    print("cv2.FaceRecognizerSF:", hasattr(cv2, "FaceRecognizerSF"))
    import re
    info = [l.strip() for l in cv2.getBuildInformation().splitlines()]
    hits = [l for l in info if re.match(r"(nvidia cuda|cudnn|gstreamer|v4l)", l, re.I)]
    print("cv2 build ->", " | ".join(" ".join(l.split()) for l in hits) or "no CUDA, GStreamer or V4L lines listed")
    if not any(l.lower().startswith("nvidia cuda") for l in info):
        print("cv2 build -> no 'NVIDIA CUDA' line: this OpenCV is probably CPU-only")
    print("cv2 CUDA devices    :", cv2.cuda.getCudaEnabledDeviceCount() if hasattr(cv2, "cuda") else "no cv2.cuda module")
except Exception as e:
    print("cv2 details skipped:", type(e).__name__, e)
try:
    import onnxruntime as ort
    print("onnxruntime providers:", ort.get_available_providers())
except Exception:
    pass
try:
    import torch
    ok = torch.cuda.is_available()
    print("torch CUDA available:", ok, "|", torch.cuda.get_device_name(0) if ok else "-")
except Exception:
    pass
PY

h "CAMERA"
ls -l /dev/video* 2>&1 | head -n 6
try v4l2-ctl --list-devices
for d in /dev/video0 /dev/video1; do
  if [ -e "$d" ] && command -v v4l2-ctl >/dev/null 2>&1; then
    echo "\$ v4l2-ctl -d $d --list-formats-ext (trimmed)"
    timeout 10 v4l2-ctl -d "$d" --list-formats-ext 2>&1 | grep -E "\[[0-9]+\]|Size|Interval" | head -n 16
  fi
done

h "REPO: BRANCH, MODEL FILES, PERCEPTION CONFIG"
try git rev-parse --abbrev-ref HEAD
try git log -1 --oneline
echo '$ model-like files (depth <= 4)'
find . -maxdepth 4 -type f \( -name '*.onnx' -o -name '*.engine' -o -name '*.trt' -o -name '*.tflite' -o -name '*.pt' -o -name '*.pth' -o -name '*.xml' \) \
  -not -path './.git/*' -printf '%10s  %p\n' 2>/dev/null | head -n 30
echo '$ config lines mentioning camera, perception, engagement'
grep -nEi 'camera|perception|engage|interval_s|arrive_frames|leave_after' config/robot.yaml 2>/dev/null | head -n 30 || true

h "RUNNING NOW (top CPU)"
ps -eo pid,pcpu,pmem,etime,args --sort=-pcpu 2>/dev/null | head -n 8 | cut -c1-160

if [ "$BENCH" = 1 ]; then
  h "BENCH (frames stay in memory, nothing is saved or shown)"
  timeout 60 python3 - <<'PY' 2>&1 | head -n 20
import glob, os, time
try:
    import cv2
except Exception as e:
    print("cv2 missing, bench skipped:", e)
    raise SystemExit
idx = int(os.environ.get("CAM_INDEX", "0"))
w, hh = int(os.environ.get("CAM_W", "640")), int(os.environ.get("CAM_H", "480"))
cap = cv2.VideoCapture(idx)
if not cap.isOpened():
    print(f"camera {idx}: could not open")
    raise SystemExit
cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
cap.set(cv2.CAP_PROP_FRAME_WIDTH, w)
cap.set(cv2.CAP_PROP_FRAME_HEIGHT, hh)
for _ in range(5):
    cap.read()
frames, n, t0 = [], 0, time.perf_counter()
while n < 60 and time.perf_counter() - t0 < 8:
    ok, f = cap.read()
    if not ok:
        break
    n += 1
    if n % 6 == 0:
        frames.append(f.copy())
dt = time.perf_counter() - t0
cap.release()
if not frames:
    print(f"camera {idx}: no frames read")
    raise SystemExit
print(f"camera {idx}: asked {w}x{hh}, got {frames[0].shape[1]}x{frames[0].shape[0]}, {n / dt:.1f} fps over {n} frames")
models = glob.glob("models/**/*yunet*.onnx", recursive=True)
if models and hasattr(cv2, "FaceDetectorYN"):
    det = cv2.FaceDetectorYN.create(models[0], "", (frames[0].shape[1], frames[0].shape[0]), 0.6, 0.3, 5000)
    times, counts = [], []
    for f in frames * 3:
        t = time.perf_counter()
        _, faces = det.detect(f)
        times.append((time.perf_counter() - t) * 1000)
        counts.append(0 if faces is None else len(faces))
    times.sort()
    print(f"YuNet {models[0]} (OpenCV default backend): median {times[len(times) // 2]:.1f} ms/frame, "
          f"faces per frame {min(counts)}..{max(counts)}")
else:
    print("YuNet timing skipped:", "no models/**/*yunet*.onnx found" if not models else "cv2.FaceDetectorYN missing")
PY
fi

echo
echo "== end of inventory =="
