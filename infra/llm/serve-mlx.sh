#!/bin/bash
# Serve one model on this mini with mlx-lm's OpenAI-compatible server (Apple-silicon native).
#
#   infra/llm/serve-mlx.sh                      # model and port from the environment / defaults
#   LLM_MODEL=mlx-community/Qwen2.5-7B-Instruct-4bit LLM_PORT=8081 infra/llm/serve-mlx.sh
#
# Settings (environment, or /opt/mtc/llm.env which is sourced if it exists):
#   LLM_MODEL   model id on Hugging Face (default below). Use the id from machines.toml.
#   LLM_PORT    default 8080. One server process holds one model: a second model on the same
#               mini needs a second copy of this script on the next port.
#   LLM_HOST    default 0.0.0.0, so the router can reach it over Tailscale. Do NOT forward this
#               port to the internet: the server has no authentication.
#   LLM_VENV    virtualenv with mlx-lm (default /opt/mtc/llm-venv; created on first run)
#
# The first start downloads the model (tens of GB) into ~/.cache/huggingface.
# Endpoint: http://<this-mini>:$LLM_PORT/v1  (chat/completions, models)
set -euo pipefail
ENV_FILE="${LLM_ENV_FILE:-/opt/mtc/llm.env}"
if [ -f "$ENV_FILE" ]; then set -a; source "$ENV_FILE"; set +a; fi

MODEL="${LLM_MODEL:-mlx-community/Qwen2.5-32B-Instruct-4bit}"
PORT="${LLM_PORT:-8080}"
HOST="${LLM_HOST:-0.0.0.0}"
VENV="${LLM_VENV:-/opt/mtc/llm-venv}"

if [ "$(uname -m)" != "arm64" ]; then echo "mlx needs Apple silicon; on a PC use serve-vllm.sh, serve-llamacpp.sh or serve-ollama.sh" >&2; exit 1; fi
if [ ! -x "$VENV/bin/mlx_lm.server" ]; then
  python3 -m venv "$VENV"
  "$VENV/bin/pip" install --upgrade pip mlx-lm
fi

MEM_GB=$(( $(sysctl -n hw.memsize) / 1073741824 ))
echo "serving $MODEL on $HOST:$PORT (this mini has ${MEM_GB} GB)"
exec "$VENV/bin/mlx_lm.server" --model "$MODEL" --host "$HOST" --port "$PORT"
