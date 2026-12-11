#!/bin/bash
# Serve models on this mini with Ollama (OpenAI-compatible at /v1). Simpler than MLX when one
# mini should hold several models and swap between them; usually a little slower per token.
#
#   infra/llm/serve-ollama.sh                           # models from the environment / defaults
#   LLM_OLLAMA_MODELS="qwen2.5:32b qwen2.5:7b" infra/llm/serve-ollama.sh
#
# Settings (environment, or /opt/mtc/llm.env which is sourced if it exists):
#   LLM_OLLAMA_MODELS  space-separated Ollama tags to pull and keep available (default below).
#                      Use the tags from machines.toml.
#   LLM_PORT           default 11434
#   LLM_HOST           default 0.0.0.0, so the router can reach it over Tailscale. Do NOT
#                      forward this port to the internet: the server has no authentication.
#   LLM_PARALLEL       requests answered at once per model (default 2)
#   LLM_MAX_LOADED     models kept in memory at once (default 2; keep the sum under this
#                      mini's memory, see docs/LOCAL-AI.md)
#
# Install Ollama first: https://ollama.com/download (or `brew install ollama`).
# Endpoint: http://<this-mini>:$LLM_PORT/v1  (chat/completions, models)
set -euo pipefail
ENV_FILE="${LLM_ENV_FILE:-/opt/mtc/llm.env}"
if [ -f "$ENV_FILE" ]; then set -a; source "$ENV_FILE"; set +a; fi

MODELS="${LLM_OLLAMA_MODELS:-qwen2.5:32b qwen2.5:7b}"
PORT="${LLM_PORT:-11434}"
HOST="${LLM_HOST:-0.0.0.0}"

command -v ollama >/dev/null || { echo "ollama is not installed (https://ollama.com/download)" >&2; exit 1; }

export OLLAMA_HOST="$HOST:$PORT"
export OLLAMA_KEEP_ALIVE="${LLM_KEEP_ALIVE:--1}"          # keep models loaded; reloading costs a minute
export OLLAMA_NUM_PARALLEL="${LLM_PARALLEL:-2}"
export OLLAMA_MAX_LOADED_MODELS="${LLM_MAX_LOADED:-2}"

ollama serve &
SERVER=$!
trap 'kill $SERVER 2>/dev/null || true' EXIT INT TERM

for _ in $(seq 1 60); do
  if OLLAMA_HOST="127.0.0.1:$PORT" ollama list >/dev/null 2>&1; then break; fi
  sleep 1
done
for m in $MODELS; do
  echo "pulling $m (skipped if already present)"
  OLLAMA_HOST="127.0.0.1:$PORT" ollama pull "$m"
done
echo "serving $MODELS on $HOST:$PORT"
wait $SERVER
