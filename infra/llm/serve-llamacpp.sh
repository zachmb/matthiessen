#!/bin/bash
# Serve one GGUF model on this machine with llama.cpp's llama-server (OpenAI-compatible at /v1).
# Works on Linux and WSL2 (CUDA build), macOS (Metal) and, with Git Bash or directly as
# llama-server.exe, Windows. Use it for GGUF files and for GPUs too small or too mixed for vLLM.
#
#   infra/llm/serve-llamacpp.sh                 # settings from the environment / defaults
#   LLM_ENV_FILE=/opt/mtc/llm-fast.env infra/llm/serve-llamacpp.sh
#   python3 infra/llm/gen_litellm.py --env <this host>     # prints the settings for this machine
#
# Settings (environment, or the env file: /opt/mtc/llm.env unless LLM_ENV_FILE says otherwise):
#   LLM_MODEL        GGUF file name from machines.toml (required). Looked up in LLM_GGUF_DIR;
#                    the server answers to this name.
#   LLM_GGUF_DIR     where the GGUF files are (default /opt/mtc/models). Download them yourself.
#   LLM_PORT         default 8080. One process holds one model.
#   LLM_HOST         default 0.0.0.0, so the router can reach it over Tailscale. Do NOT forward
#                    this port to the internet: the server has no authentication.
#   LLM_GPUS         GPU indexes this model may use, e.g. "0" or "0,1" (default: all). Layers
#                    are spread over the GPUs of THIS machine only, never across machines.
#   LLM_GPU_LAYERS   layers to put on the GPU (default 999 = all; lower it to keep some on CPU)
#   LLM_CTX          context length in tokens (default 8192)
#   LLM_PARALLEL     requests answered at once (default 2; the context is divided between them)
#   LLM_EXTRA_ARGS   anything else to pass to llama-server
#   LLAMA_SERVER     path to the binary (default: llama-server on PATH)
#
# Install llama.cpp first, built for this machine's GPU: https://github.com/ggml-org/llama.cpp
# Endpoint: http://<this-machine>:$LLM_PORT/v1  (chat/completions, models)
set -euo pipefail
ENV_FILE="${LLM_ENV_FILE:-/opt/mtc/llm.env}"
if [ -f "$ENV_FILE" ]; then set -a; source "$ENV_FILE"; set +a; fi

MODEL="${LLM_MODEL:?set LLM_MODEL to the GGUF file name from machines.toml}"
DIR="${LLM_GGUF_DIR:-/opt/mtc/models}"
PORT="${LLM_PORT:-8080}"
HOST="${LLM_HOST:-0.0.0.0}"
BIN="${LLAMA_SERVER:-llama-server}"

command -v "$BIN" >/dev/null || { echo "$BIN not found: install llama.cpp (see the top of this file)" >&2; exit 1; }
case "$MODEL" in /*) FILE="$MODEL" ;; *) FILE="$DIR/$MODEL" ;; esac
if [ ! -f "$FILE" ]; then echo "$FILE not found: download the GGUF file into $DIR" >&2; exit 1; fi
if [ -n "${LLM_GPUS:-}" ]; then export CUDA_VISIBLE_DEVICES="$LLM_GPUS"; fi

ARGS=(--model "$FILE" --alias "$(basename "$MODEL")" --host "$HOST" --port "$PORT"
      --n-gpu-layers "${LLM_GPU_LAYERS:-999}" --ctx-size "${LLM_CTX:-8192}" --parallel "${LLM_PARALLEL:-2}")
# shellcheck disable=SC2206
if [ -n "${LLM_EXTRA_ARGS:-}" ]; then ARGS+=(${LLM_EXTRA_ARGS}); fi

echo "serving $FILE on $HOST:$PORT (GPUs ${LLM_GPUS:-all})"
exec "$BIN" "${ARGS[@]}"
