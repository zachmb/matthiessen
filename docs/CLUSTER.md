# The compute cluster

The research machines (Mac minis and PCs) can work on one job together: a parameter sweep, a grid of factor
tests, or a batch of news items to score. This page explains how that works and how to run it.
The code is in `engine/mtc/cluster/`; the commands are `mtc cluster ...`.

## The idea in one paragraph

One research mini runs the **coordinator**. It keeps a list of jobs in a SQLite file and
answers HTTP requests on the tailnet. Every research mini runs a **worker**. A worker asks the
coordinator "anything for me?", gets one job, runs it, posts the result back, and asks again.
You submit work from any machine with `mtc cluster sweep ...`; it prints the same summary as
`mtc sweep`, just sooner.

```
 your laptop / any mini                research-1 (coordinator)            research-1..N (workers)
 mtc cluster sweep  ── submit ──▶  queue in state/cluster.db  ◀── lease ──  mtc cluster worker
                    ◀── results ──                              ── result ─▶  (process pool)
```

## What runs where

| Machine | Runs | Never runs |
|---|---|---|
| **prod** mini | the trading engine, ledgers, daily job | the coordinator; workers (see below) |
| one **research** mini | the coordinator, and a worker | |
| every other **research** mini | a worker, and usually a model server (MLX) | |
| every **research** PC (Linux, WSL2 or Windows) | a worker, and usually a model server on its GPUs | anything prod |

**Prod is protected.** Set `MTC_ROLE=prod` in `/opt/mtc/env` on the prod box. With that set,
`mtc cluster serve` refuses to start, and `mtc cluster worker` refuses to start unless you pass
both `--allow-prod` and `--max-cores N`. In that case it runs at nice 15 or lower priority and
never more than N jobs. The recommendation is simpler: don't run a worker on prod at all.

**Windows boxes are never prod.** The prod role (engine, ledgers, broker keys, launchd jobs) is
built and tested for the Mac. A Windows PC reboots for updates on its own schedule and the
worker cannot guarantee low priority there, so a worker refuses to start with `MTC_ROLE=prod`
on Windows, even with `--allow-prod`. Leave `MTC_ROLE=research` on every PC.

## Setting it up

1. **Pick a token.** One shared secret for the whole cluster:
   `python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`.
   Put it in `/opt/mtc/cluster.env` (mode 600, never in git) on every research mini:

   ```sh
   MTC_CLUSTER_URL=http://research-1:8788
   MTC_CLUSTER_TOKEN=<the secret>
   MTC_ROLE=research
   ```

2. **Start the coordinator** on one research mini, bound to its Tailscale address:

   ```sh
   mtc cluster serve --host "$(tailscale ip -4)" --port 8788
   ```

   The queue is `engine/state/cluster.db`. It survives restarts: stop the coordinator, start
   it again, and unfinished jobs carry on.

3. **Start a worker on every research mini** (including the coordinator's):

   ```sh
   mtc cluster worker                    # reads MTC_CLUSTER_URL and MTC_CLUSTER_TOKEN
   ```

   To keep it running across reboots, install `infra/com.matthiessen.worker.plist` (the
   instructions are at the top of that file). It runs the worker at low priority and restarts
   it if it crashes.

   On a Linux PC use `infra/systemd/mtc-worker.service` instead; on Windows see "PCs in the
   cluster" below.

4. **Allow the port in the Tailscale ACL** (`infra/tailscale-acl.json`): research machines and
   members need to reach `tag:research:8788`. Prod does not.

5. **Check:** `mtc cluster status`.

## Running work

```sh
# A parameter sweep. Same output as `mtc sweep`, including deflated Sharpe and PBO, and the
# trials are added to state/sweeps/<name>.json so `mtc review` counts them.
mtc cluster sweep ou-reversion-example --grid "lookback=10,20,40 entry_z=0.5,1,1.5"

# A factor grid: every factor x every holding period x every liquidity band is one job.
# Bands are ranks by dollar volume: 0-500 is the 500 most liquid names, and so on.
mtc cluster factor-grid --factors rev_5,mom_12_1 --holds 1,5,21 --bands "0-500,500-1500,1500-3000"

# Score unscored news on several model servers at once. Run this on the coordinator's mini:
# it reads the items from state/signals.db, and the coordinator writes the scores back there.
mtc cluster score --endpoints http://research-1:8080/v1,http://research-2:8080/v1

mtc cluster cancel GROUP        # stop a group; Ctrl-C on a waiting command cancels its group too
```

A factor grid is multiple testing just like a sweep: 10 factors × 5 holds × 4 bands is 200
tries, and the best of 200 random results looks good. The command prints the t-statistic that
luck alone would reach for that many cells, and records the number of cells in
`state/sweeps/factor-grid.json` (change the name with `--record-as`).

## Keeping code and data the same everywhere

A backtest on a mini with last week's prices or old strategy code gives a different answer
without any error. To prevent that, every job carries a **data version**: a hash of

- the git commit of the checkout it was submitted from, and
- the name, size and content hash of every file the job reads (the config file and the bars
  directory for a sweep, the prices directory for a factor test).

Before running a job, a worker computes the same hash from its own disk. If it differs, the
worker **refuses** the job and hands it back; the job goes to a mini that matches, and
`mtc cluster status` shows which worker is refusing and why. A refusal does not use up one of
the job's attempts. If no mini matches, the job waits until one does.

To bring a mini up to date:

```sh
git pull                                                        # code
mtc cluster sync --from research-1:/opt/mtc/engine/data          # data (rsync over Tailscale SSH)
mtc cluster sync --from research-1:/opt/mtc/engine/data --dry-run   # show what would change
mtc cluster sync --show                                         # this machine's commit and data sizes
```

`sync` prints the exact rsync command before running it. It makes the local directory an exact
copy (files missing at the source are deleted locally unless you pass `--keep-extra`), and it
never copies ledgers, databases or hidden cache files.

Things to know:

- **Commit before you submit.** The hash uses the commit, not uncommitted edits. If you change
  a strategy without committing, the workers run their own (older) copy and nothing notices.
- Job payloads hold paths relative to the `engine/` directory, so the checkout can live in a
  different place on each mini. Data outside the checkout must be under a shared root, by
  default `/Users/Shared/mtc` (override with `MTC_CLUSTER_DATA_ROOTS=/a:/b`).
  On a PC that path does not exist: set `MTC_CLUSTER_DATA_ROOTS` there (separate several with
  `:` on Linux and `;` on Windows).
- Record new prices on one mini, then sync the others. While data is being recorded, versions
  change constantly and workers will refuse jobs submitted a minute ago.
- The first hash of a large price directory reads every file (a few seconds for a few GB).
  After that only changed files are re-read.

## How many jobs per mini: memory is shared

A Mac mini has one pool of memory for everything. A model server holding a 70B model at
4-bit uses about 40 GB of it whether or not anyone is asking it questions; backtests use the
rest. If the total goes over, macOS swaps and everything on that mini gets slow, including the
model.

The worker picks its slots (jobs at once) like this:

```
slots = min(cores - 1 - reserved cores,  --max-cores if given,  (memory - reserve) / memory per slot)
```

- `--reserve-cores`: cores left alone for a model server on the same machine. The default is
  0 on a Mac and 2 per NVIDIA GPU on a PC (see "PCs in the cluster").

- `--reserve-mem-gb`: what the model server on this mini uses. Look at its memory in Activity
  Monitor and round up.
- `--mem-per-slot-gb` (default 2): what one job needs. A sweep trial on daily bars needs well
  under 1 GB. A factor test holds the whole price panel in every job process: roughly
  `days × symbols × 60 bytes`, so about 1 GB for 5,000 days × 3,000 symbols, plus working
  space. Use 3 to 4 for factor grids on the full universe.

Examples:

| Mini | Also serving | Command |
|---|---|---|
| 64 GB, 14 cores | nothing | `mtc cluster worker` (13 slots) |
| 64 GB, 14 cores | a 32B model (~20 GB) | `mtc cluster worker --reserve-mem-gb 24` |
| 128 GB, 16 cores | a 70B model (~42 GB) | `mtc cluster worker --reserve-mem-gb 48 --mem-per-slot-gb 4` |
| any | a model that members use interactively | add `--max-cores 6` so answers stay fast |

LLM scoring jobs are different from backtests: the worker only sends requests and waits, so
they cost it almost no CPU. The work happens on the model servers named in `--endpoints`. To
keep a mini's cores for backtests only, start its worker with `--kinds sweep_trial,factor_test`.

Apple-silicon minis have fast and slow cores. Run `mtc cluster bench` on each kind of mini: it
times a fixed set of backtests on one core and on all cores and prints trials per minute, so
you can work out what another mini would add (`--minis N` does the multiplication).

## PCs in the cluster

A worker runs the same on a Linux PC, in WSL2 and on Windows. It detects the machine itself:
memory from `/proc/meminfo` (Linux) or the Windows API, usable cores from the CPU affinity
mask on Linux, and NVIDIA GPUs from `nvidia-smi` when the driver is installed. The GPUs and
their VRAM show up in `mtc cluster status`.

**Backtests use the CPU, models use the GPU, but they still share the machine.** A model
server needs a few CPU cores to feed its GPUs. If backtests fill every core, the model's
answers get slow. So on a machine with NVIDIA GPUs the worker leaves 2 cores per GPU alone
by default. Change it with `--reserve-cores N`; use `--reserve-cores 0` on a GPU box that
serves no model.

| PC | Also serving | Command |
|---|---|---|
| 32 cores, 2 GPUs | a model on the GPUs | `mtc cluster worker` (27 slots: 32 - 1 - 2×2) |
| 32 cores, 2 GPUs | nothing | `mtc cluster worker --reserve-cores 0` (31 slots) |
| 16 cores, 1 GPU | a model members use interactively | `mtc cluster worker --reserve-cores 6` |

On a PC the model's weights are in VRAM, not system memory, so `--reserve-mem-gb` is usually
small there (a few GB for the server process). It matters on a PC only if llama.cpp or Ollama
keeps part of a model in system memory.

VRAM does not pool across machines any more than memory does: each model is a whole copy on
one machine, and the cluster total only says how many copies fit. See
[LOCAL-AI.md](LOCAL-AI.md).

**Linux.** Install `infra/systemd/mtc-worker.service` (instructions at the top of the file).
It runs the worker at low priority and, on `systemctl stop`, lets running jobs finish.

**Windows.** WSL2 is the easy route: it counts as Linux, and everything on this page works
unchanged. Running natively also works, with these differences:

- There is no `os.nice`. The worker lowers its priority with `psutil` if it is installed
  (`pip install psutil`); otherwise it logs a line and runs at normal priority.
- Stop it with Ctrl-C, Ctrl-Break or the STOP file. Windows has no SIGTERM, so a plain "end
  task" kills it mid-job (the jobs are then retried elsewhere).
- At most 61 jobs at once (a Python limit on Windows), and `load` shows `-` in the status.
- To run it at boot, wrap `mtc cluster worker` with [NSSM](https://nssm.cc) or a Task
  Scheduler task that runs at startup. Set `MTC_CLUSTER_URL`, `MTC_CLUSTER_TOKEN` and
  `MTC_ROLE=research` as environment variables of that service, not in a file in the repo.
- `mtc cluster sync` needs rsync, which Windows does not have. Use WSL2, or install rsync
  (MSYS2 or cwRsync) and pass `--to` as a relative path. Without rsync the command says so
  and copies nothing.
- Run `git config core.autocrlf false` in the checkout before the first pull. Otherwise git
  rewrites line endings, the config files hash differently, and the worker refuses every job.

## Reading `mtc cluster status`

```
workers (3 heard from in the last 2 minutes)
  name             role     os      cores mem GB vram GB  load    jobs   seen  notes
  pc-1             research linux      32    128      32   4.1    6/27     1s  2x RTX 5080
  research-1       research macos      14     64       -   9.8   10/13     1s
  research-2       research macos      14     64       -   1.2    0/9     2s  refused 4 (stale code/data): data_version mismatch: ...
  total: 49 slots, 60 cores, 256 GB memory, 32 GB VRAM on 2 NVIDIA GPUs
queue
  sweep_trial    queued   412  running   10  done    588  failed    0
groups (newest first)
  79fdab35c31644d7  sweep_trial  ou-reversion-example       588/1000  running  3m ago
```

- **workers**: every worker that contacted the coordinator in the last two minutes. A mini
  missing from this list is off, asleep, or its worker is stopped.
  - `vram GB` is the memory of the machine's NVIDIA GPUs added up (`-` on a Mac, where the GPU
    uses the same memory as everything else). It is not used by backtests; it tells you what
    models the machine could serve.
  - `jobs` is running/slots. `load` is the machine's load average: well above `cores` means
    something else is using the machine too.
  - `refused ...` means the mini's code or data is out of date. Run `git pull` and
    `mtc cluster sync` there. It starts taking jobs again within a minute.
  - `stopping` means it was asked to stop and is finishing its current jobs.
- **queue**: per kind of job, how many are waiting, running, done and failed. Lots queued and
  nothing running means no worker can take them (all stopped, or all stale).
- **groups**: one line per sweep or grid, newest first, with done/total. Use the id with
  `mtc cluster cancel`.

## When things go wrong

| What happened | What the cluster does |
|---|---|
| A worker or mini crashes mid-job | Its lease (60 s, extended by heartbeats) runs out and the job goes to another worker. |
| A job raises an error | It is retried (sweeps and factor tests: 2 attempts in total), then marked failed. The waiting command prints the error and cancels the rest. |
| A job's request is wrong (unknown strategy, bad path) | Failed at once, no retry. |
| The same result arrives twice | The first is kept, the second is acknowledged and dropped. |
| The coordinator restarts | Workers keep their jobs, retry every 10 s, and deliver the results when it is back. |
| You need a machine back | `touch engine/state/cluster/STOP` (or SIGTERM; on Windows create the file or press Ctrl-C): it finishes its current jobs and takes no more. Remove the file to resume. |

Worker logs are in `engine/state/cluster/worker.log`.

## Security

- **Tailnet only.** The coordinator refuses to listen on anything but `127.0.0.1` or a
  Tailscale address, and refuses requests from any other network. There is no public port.
- **Token on every request.** Without the right `MTC_CLUSTER_TOKEN` every endpoint answers
  401. The token is compared in constant time. Anyone with the token can submit jobs and read
  results, so treat it like a password, and change it when a member leaves. Traffic is plain
  HTTP inside Tailscale's encryption.
- **No remote code execution.** A job is a small piece of JSON naming a kind (`sweep_trial`,
  `factor_test`, `llm_score`) and its parameters. Workers only run code that is already in
  their own git checkout: a strategy is named by the config file and strategy name in the
  repo, a factor by its registered name. There is no job kind that runs a command or uploaded
  code; `shell` exists only as a name that always fails. Paths in a job must stay inside the
  engine directory or the shared data root. To run something new, commit it, pull on the
  minis, and submit.
- **Workers hold no books.** They never open a ledger or the signal store. LLM scores come
  back in the job result and the coordinator writes them.
- **Nothing here touches prod.** No broker keys are needed on research minis, and the prod box
  runs neither the coordinator nor (by default) a worker.
