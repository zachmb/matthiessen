#!/bin/bash
# Serve one model on this PC with vLLM's OpenAI-compatible server (Linux or WSL2, NVIDIA GPUs).
#
#   infra/llm/serve-vllm.sh                     # settings from the environment / defaults
#   LLM_ENV_FILE=/opt/mtc/llm-fast.env infra/llm/serve-vllm.sh
#   python3 infra/llm/gen_litellm.py --env <this host>     # prints the settings for this machine
#
# Settings (environment, or the env file: /opt/mtc/llm.env unless LLM_ENV_FILE says otherwise):
#   LLM_MODEL        Hugging Face id (default below is an example). Use the id from machines.toml.
#   LLM_PORT         default 8080. One process holds one model: a second model on the same PC is
#                    a second copy of this script with its own env file and port.
#   LLM_HOST         default 0.0.0.0, so the router can reach it over Tailscale. Do NOT forward
#                    this port to the internet: the server has no authentication.
#   LLM_GPUS         GPU indexes this model may use, e.g. "0" or "0,1" (default: all)
#   LLM_TENSOR_PARALLEL   how many of those GPUs one copy of the model is spread over (default 1).
#                    This is within THIS machine only. A model is never split across machines.
#   LLM_GPU_MEMORY_UTILIZATION   share of each GPU's memory vLLM takes (default 0.90). Two models
#                    on one GPU must add up to less than 1.
#   LLM_QUANTIZATION      awq, gptq, ... for a quantized build (usually detected; optional)
#   LLM_MAX_MODEL_LEN     context length in tokens (optional; lower it if the model won't load)
#   LLM_EXTRA_ARGS        anything else to pass to `vllm serve`
#   LLM_VENV         virtualenv with vllm (default /opt/mtc/llm-venv; created on first run)
#
# Needs the NVIDIA driver first (`nvidia-smi` must work); the vllm wheel brings its own CUDA
# libraries. The first start downloads the model into ~/.cache/huggingface.
# Endpoint: http://<this-pc>:$LLM_PORT/v1  (chat/completions, models)
set -euo pipefail
ENV_FILE="${LLM_ENV_FILE:-/opt/mtc/llm.env}"
if [ -f "$ENV_FILE" ]; then set -a; source "$ENV_FILE"; set +a; fi

MODEL="${LLM_MODEL:-Qwen/Qwen2.5-7B-Instruct-AWQ}"
PORT="${LLM_PORT:-8080}"
HOST="${LLM_HOST:-0.0.0.0}"
VENV="${LLM_VENV:-/opt/mtc/llm-venv}"
TP="${LLM_TENSOR_PARALLEL:-1}"
UTIL="${LLM_GPU_MEMORY_UTILIZATION:-0.90}"

if [ "$(uname -s)" != "Linux" ]; then echo "vLLM needs Linux (on Windows: WSL2). On a Mac use serve-mlx.sh" >&2; exit 1; fi
command -v nvidia-smi >/dev/null || { echo "nvidia-smi not found: install the NVIDIA driver first" >&2; exit 1; }
if [ -n "${LLM_GPUS:-}" ]; then export CUDA_VISIBLE_DEVICES="$LLM_GPUS"; fi

if [ -n "${LLM_GPUS:-}" ]; then
  NGPU=$(echo "$LLM_GPUS" | tr ',' '\n' | grep -c .)
else
  NGPU=$(nvidia-smi --query-gpu=name --format=csv,noheader | grep -c .)
fi
if [ "$TP" -gt "$NGPU" ]; then
  echo "LLM_TENSOR_PARALLEL=$TP but this model may use only $NGPU GPU(s) on this machine" >&2; exit 1
fi

if [ ! -x "$VENV/bin/vllm" ]; then
  python3 -m venv "$VENV"
  "$VENV/bin/pip" install --upgrade pip vllm
fi

ARGS=(serve "$MODEL" --host "$HOST" --port "$PORT" --served-model-name "$MODEL"
      --tensor-parallel-size "$TP" --gpu-memory-utilization "$UTIL")
if [ -n "${LLM_QUANTIZATION:-}" ]; then ARGS+=(--quantization "$LLM_QUANTIZATION"); fi
if [ -n "${LLM_MAX_MODEL_LEN:-}" ]; then ARGS+=(--max-model-len "$LLM_MAX_MODEL_LEN"); fi
# shellcheck disable=SC2206
if [ -n "${LLM_EXTRA_ARGS:-}" ]; then ARGS+=(${LLM_EXTRA_ARGS}); fi

echo "serving $MODEL on $HOST:$PORT (GPUs ${LLM_GPUS:-all}, tensor-parallel $TP, memory share $UTIL)"
nvidia-smi --query-gpu=index,name,memory.total --format=csv,noheader || true
exec "$VENV/bin/vllm" "${ARGS[@]}"
