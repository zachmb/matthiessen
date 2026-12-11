# Cluster setup

## Roles

| Machine | Job | Who can log in |
|---|---|---|
| **prod** (one Mac mini) | engine, ledgers, broker keys, kill switch, daily jobs | founders only |
| **research** (the rest) | member logins, backtests, data, local AI models | members |

Nobody does research on prod, and nothing on research machines holds broker keys.

## 1. Network: Tailscale

Install Tailscale on every mini and every member's laptop. Use the ACL in
`tailscale-acl.json`:
- members reach the research machines (SSH and the model endpoint), not prod
- founders reach everything

Turn on Tailscale SSH or use normal SSH keys; no passwords, no public ports.

## 2. Member accounts (research machines)

One macOS user per member (`sudo sysadminctl -addUser <name>`), with Python 3.11+ and the
repo cloned. Shared read-only market data in `/Users/Shared/mtc/data`, pointed to with
`--data`.

## 3. Local AI models

Each research mini serves a model with MLX (Apple Silicon native):

```sh
pip install mlx-lm
mlx_lm.server --model mlx-community/Qwen2.5-32B-Instruct-4bit --host 0.0.0.0 --port 8080
```

PCs with NVIDIA GPUs serve models with vLLM, llama.cpp or Ollama instead (`serve-vllm.sh`,
`serve-llamacpp.sh`, systemd units in `infra/llm/systemd/`), and run the cluster worker from
`infra/systemd/mtc-worker.service`. Windows PCs are research machines only.

Pick models to fit each machine's memory (see https://matthtc.com/compute.html for the math).
LiteLLM on one machine puts them behind a single OpenAI-compatible endpoint. List the machines
in `infra/llm/machines.toml`, generate the router config with `infra/llm/gen_litellm.py`, and
start it with `infra/llm/run-router.sh`. `infra/llm/healthcheck.py` measures each host.
Per-member keys need LiteLLM's database (`DATABASE_URL`); without it everyone shares the master
key. Full guide: `docs/LOCAL-AI.md`.

Members then use `MTC_LLM_URL=http://<host>:4000/v1` (or `MTC_LLM_URLS` for several, with
failover) and `MTC_LLM_KEY` (see `engine/mtc/llm.py`).

## 4. Prod box

```sh
git clone https://github.com/zachmb/matthiessen /opt/mtc   # plus the private strategies repo
cd /opt/mtc/engine && python3 -m venv .venv && .venv/bin/pip install -e .
```

Secrets go in `/opt/mtc/env` (mode 600, never committed):

```sh
MTC_DISCORD_WEBHOOK=https://discord.com/api/webhooks/...
MTC_ALLOW_LIVE=0            # set to 1 only once a live adapter passed BROKERS.md's checklist
# broker keys, e.g. MYVENUE_KEY=...
```

The daily job (`run-daily.sh`) is scheduled with launchd:

```sh
sudo cp infra/com.matthiessen.daily.plist /Library/LaunchDaemons/
sudo launchctl bootstrap system /Library/LaunchDaemons/com.matthiessen.daily.plist
```

Back up `engine/state/` (the ledgers) every day to a second machine. That's the firm's books.

Set the prod mini to restart automatically after a power failure (System Settings → Energy).

## Roles and ports

- Set `MTC_ROLE=prod` in `/opt/mtc/env` on the trading box. Cluster workers refuse to run there.
- Research minis: cluster coordinator on 8788 (`docs/CLUSTER.md`), LLM router on 4000 and model
  servers on 11434 (Ollama) / 8080-8089 (mlx-lm) (`docs/LOCAL-AI.md`). The ACL lets research minis reach
  each other on these ports and members reach the coordinator, the router and SSH.
