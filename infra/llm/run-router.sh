#!/bin/bash
# Run the LiteLLM router: one OpenAI-compatible endpoint in front of every mini.
#
# Secrets come from /opt/mtc/llm.env (mode 600, never committed):
#   LITELLM_MASTER_KEY=sk-...        required; make one with: openssl rand -hex 24
#   DATABASE_URL=postgresql://...    optional; needed for per-member keys and usage tracking
# Settings:
#   LLM_ROUTER_PORT    default 4000
#   LLM_ROUTER_CONFIG  default <repo>/infra/llm/litellm.yaml (written by gen_litellm.py)
#   LLM_VENV           virtualenv with litellm (default /opt/mtc/llm-venv; created on first run)
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ENV_FILE="${LLM_ENV_FILE:-/opt/mtc/llm.env}"
if [ -f "$ENV_FILE" ]; then set -a; source "$ENV_FILE"; set +a; fi

PORT="${LLM_ROUTER_PORT:-4000}"
CONFIG="${LLM_ROUTER_CONFIG:-$HERE/litellm.yaml}"
VENV="${LLM_VENV:-/opt/mtc/llm-venv}"

if [ -z "${LITELLM_MASTER_KEY:-}" ]; then
  echo "LITELLM_MASTER_KEY is not set; put it in $ENV_FILE (chmod 600)" >&2; exit 1
fi
if [ ! -f "$CONFIG" ]; then
  echo "$CONFIG not found; run: python3 $HERE/gen_litellm.py" >&2; exit 1
fi
if [ ! -x "$VENV/bin/litellm" ]; then
  python3 -m venv "$VENV"
  "$VENV/bin/pip" install --upgrade pip 'litellm[proxy]'
fi
exec "$VENV/bin/litellm" --config "$CONFIG" --host 0.0.0.0 --port "$PORT"
