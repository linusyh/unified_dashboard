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
