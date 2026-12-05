#!/usr/bin/env bash
# Install the speech-to-text environment (Qwen3-ASR, ROCm PyTorch for an AMD GPU) and the model.
set -euo pipefail
DIR="${AOD_DATA_DIR:-${HOME}/.local/share/agent-ops-dashboard}/voice"
MODEL="${AOD_VOICE_MODEL:-Qwen/Qwen3-ASR-1.7B}"
PY="${DIR}/.venv-rocm/bin/python"
mkdir -p "${DIR}"
[ -x "${PY}" ] || uv venv --python 3.12 "${DIR}/.venv-rocm"
uv pip install --python "${PY}" --index-url https://download.pytorch.org/whl/rocm7.1 'torch==2.10.0' 'torchaudio==2.10.0'
uv pip install --python "${PY}" qwen-asr 'fastapi>=0.115' 'uvicorn[standard]'
"${PY}" -c "from huggingface_hub import snapshot_download as s; print(s('${MODEL}'))"

# Read-aloud (text-to-speech). Qwen3-TTS needs CUDA: its codec vocoder is convolution-heavy and
# MIOpen falls back to an untuned solver under ROCm (~60x slower). Kokoro runs on the CPU, so the
# CUDA venv is only needed for the qwen engine.
TTS="${DIR}/.venv-tts-cuda"
if command -v nvidia-smi >/dev/null 2>&1; then
  [ -x "${TTS}/bin/python" ] || uv venv --python 3.12 "${TTS}"
  uv pip install --python "${TTS}/bin/python" --index-url https://download.pytorch.org/whl/cu128 'torch==2.9.1' 'torchaudio==2.9.1'
  uv pip install --python "${TTS}/bin/python" qwen-tts 'kokoro>=0.9.4' soundfile 'fastapi>=0.115' 'uvicorn[standard]'
  "${TTS}/bin/python" -c "from huggingface_hub import snapshot_download as s; print(s('Qwen/Qwen3-TTS-12Hz-0.6B-CustomVoice'))"
else
  TTS="${DIR}/.venv-tts-rocm"
  echo "No NVIDIA GPU found: installing the Kokoro (CPU) engine only."
  [ -x "${TTS}/bin/python" ] || uv venv --python 3.12 "${TTS}"
  uv pip install --python "${TTS}/bin/python" 'kokoro>=0.9.4' soundfile 'fastapi>=0.115' 'uvicorn[standard]' torch
fi
