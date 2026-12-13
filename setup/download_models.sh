#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "${SCRIPT_DIR}")"
MODELS_DIR="${PROJECT_DIR}/models"

mkdir -p "${MODELS_DIR}/piper"

echo "[1/4] Downloading YOLO11n ONNX object detection model..."
if [ ! -f "${MODELS_DIR}/yolo11n.onnx" ]; then
  curl -L --fail --progress-bar \
    -o "${MODELS_DIR}/yolo11n.onnx" \
    "https://huggingface.co/aaurelions/yolo11n.onnx/resolve/main/yolo11n.onnx"
fi

echo "[2/4] Downloading Vosk offline speech recognition model..."
if [ ! -d "${MODELS_DIR}/vosk-model-small-en-us-0.15" ]; then
  curl -L --fail --progress-bar \
    -o "/tmp/vosk-small.zip" \
    "https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip"
  python3 -m zipfile -e "/tmp/vosk-small.zip" "${MODELS_DIR}"
  rm -f "/tmp/vosk-small.zip"
fi

echo "[3/4] Downloading Piper aarch64 neural TTS + en_US-lessac-medium voice..."
if [ ! -x "${MODELS_DIR}/piper/piper" ]; then
  PIPER_URL="$(curl -sL https://api.github.com/repos/rhasspy/piper/releases/latest | python3 -c "import json,sys; d=json.load(sys.stdin); print(next(a['browser_download_url'] for a in d['assets'] if a['name']=='piper_linux_aarch64.tar.gz'))")"
  curl -L --fail --progress-bar -o "/tmp/piper_aarch64.tar.gz" "${PIPER_URL}"
  tar -xzf "/tmp/piper_aarch64.tar.gz" -C "${MODELS_DIR}"
  rm -f "/tmp/piper_aarch64.tar.gz"
fi
if [ ! -f "${MODELS_DIR}/piper/en_US-lessac-medium.onnx" ]; then
  curl -L --fail --progress-bar \
    -o "${MODELS_DIR}/piper/en_US-lessac-medium.onnx" \
    "https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/lessac/medium/en_US-lessac-medium.onnx?download=true"
  curl -L --fail --progress-bar \
    -o "${MODELS_DIR}/piper/en_US-lessac-medium.onnx.json" \
    "https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/lessac/medium/en_US-lessac-medium.onnx.json?download=true"
fi

echo "[4/4] Downloading Qwen2.5-1.5B-Instruct (Q4_K_M GGUF, ~1.05 GB)..."
if [ ! -f "${MODELS_DIR}/qwen2.5-1.5b-instruct-q4_k_m.gguf" ]; then
  curl -L --fail --progress-bar \
    -o "${MODELS_DIR}/qwen2.5-1.5b-instruct-q4_k_m.gguf" \
    "https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF/resolve/main/qwen2.5-1.5b-instruct-q4_k_m.gguf"
fi

echo "All offline AI models downloaded to ${MODELS_DIR}!"
ls -lh "${MODELS_DIR}" "${MODELS_DIR}/piper"
