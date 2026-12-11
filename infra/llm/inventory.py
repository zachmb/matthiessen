"""Read infra/llm/machines.toml (shared by gen_litellm.py and healthcheck.py). Stdlib only.

The inventory holds Macs and PCs. What a model must fit in depends on the machine:

  Mac (os = "macos")            unified memory: memory_gb minus reserve_gb, shared by every model
  PC with NVIDIA GPUs           VRAM, per GPU: each GPU's memory minus vram_reserve_gb
  PC without GPUs               system memory, like a Mac (slow; small models only)

A model is always served whole by one machine. It may be spread over several GPUs inside that
machine (vLLM tensor-parallel, llama.cpp / Ollama layer split), never over the network.
servers() refuses any placement that does not fit.
"""
from __future__ import annotations

import math
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT = HERE / "machines.toml"
# Ollama is one process for every model; the others hold one model per process, on 8080, 8081, ...
BASE_PORT = {"mlx": 8080, "ollama": 11434, "vllm": 8080, "llamacpp": 8080}
BACKEND_OS = {"mlx": ("macos",), "ollama": ("macos", "linux", "windows"), "vllm": ("linux",),
              "llamacpp": ("macos", "linux", "windows")}
DEFAULT_BACKEND = {"macos": "mlx", "linux": "vllm", "windows": "ollama"}
VLLM_TP_SIZES = (1, 2, 4, 8)         # tensor-parallel sizes tried, smallest first
VLLM_MAX_UTILIZATION = 0.98


def load(path: str | Path = DEFAULT) -> dict:
    with open(path, "rb") as fh:
        inv = tomllib.load(fh)
    inv.setdefault("router", {})
    inv.setdefault("models", {})
    inv.setdefault("machines", [])
    return inv


def model_id(spec: dict, backend: str) -> tuple[str, dict]:
    """(id, options) of a model alias for one backend. The entry is either a string or a table:
         vllm = "org/Model-AWQ"
         vllm = { id = "org/Model-AWQ", quantization = "awq", vram_gb = 20 }
         llamacpp = { file = "model-q4_k_m.gguf", vram_gb = 20 }
    For llamacpp the id is the GGUF file name (what llama-server is told to call the model)."""
    entry = spec[backend]
    if isinstance(entry, str):
        return entry, {}
    if not isinstance(entry, dict):
        raise ValueError(f"{backend} entry must be a string or a table, got {entry!r}")
    ident = entry.get("id") or entry.get("file")
    if not ident:
        raise ValueError(f"{backend} entry needs an id" + (" or a file" if backend == "llamacpp" else ""))
    return str(ident), {k: v for k, v in entry.items() if k != "id"}


def gpu_list(m: dict) -> list[float]:
    """VRAM of each GPU in a machine, in GB. `gpus` is a count (vram_gb is then the total,
    split evenly) or a list of per-GPU sizes for mixed cards. [] for Macs and CPU-only PCs."""
    host, gpus, total = m.get("host", "?"), m.get("gpus"), m.get("vram_gb")
    if isinstance(gpus, bool):
        raise ValueError(f"{host}: gpus must be a count or a list of GB per GPU")
    if isinstance(gpus, (list, tuple)):
        out = [float(g) for g in gpus]
        if any(g <= 0 for g in out):
            raise ValueError(f"{host}: every entry in gpus must be a positive number of GB")
        if total is not None and abs(float(total) - sum(out)) > 0.5:
            raise ValueError(f"{host}: vram_gb = {total} but gpus adds up to {sum(out):g}")
        return out
    n = int(gpus or 0)
    if n < 0:
        raise ValueError(f"{host}: gpus must not be negative")
    if n == 0:
        if total:
            raise ValueError(f"{host}: vram_gb is set but gpus is not; say how many GPUs share it")
        return []
    if not total or float(total) <= 0:
        raise ValueError(f"{host}: gpus = {n} needs vram_gb (the total VRAM of this machine, in GB)")
    return [float(total) / n] * n


def machine_os(m: dict) -> str:
    name = str(m.get("os", "macos")).strip().lower()
    name = {"mac": "macos", "darwin": "macos", "wsl": "linux", "wsl2": "linux", "win": "windows"}.get(name, name)
    if name not in ("macos", "linux", "windows"):
        raise ValueError(f"{m.get('host', '?')}: os must be macos, linux (also for WSL2) or windows, got {m.get('os')!r}")
    return name


def _place_gpu(host: str, backend: str, alias: str, need: float, free: list[float], sizes: list[float]) -> dict:
    """Pick GPUs inside one machine for a model needing `need` GB, and take the memory from
    `free`. Raises ValueError when it does not fit."""
    order = sorted(range(len(free)), key=lambda i: (-free[i], i))        # most free first
    if backend == "vllm":
        # vLLM splits evenly: tensor-parallel size k puts need/k on each of k GPUs.
        for k in VLLM_TP_SIZES:
            share = need / k
            # one GPU: the fullest that still fits (keeps big GPUs free); several: the emptiest k
            pick = sorted(order[:k]) if k > 1 else [i for i in reversed(order) if free[i] >= share][:1]
            if len(pick) == k and all(free[i] >= share for i in pick):
                for i in pick:
                    free[i] -= share
                util = min(VLLM_MAX_UTILIZATION, math.ceil(100 * share / min(sizes[i] for i in pick)) / 100)
                return {"gpu_ids": pick, "tensor_parallel": k, "gpu_memory_utilization": util}
    else:
        # llama.cpp (and Ollama) can split layers unevenly: one GPU if possible, else spill over.
        fit = [i for i in reversed(order) if free[i] >= need]
        if fit:
            free[fit[0]] -= need
            return {"gpu_ids": [fit[0]], "tensor_parallel": 1}
        if sum(free) >= need:
            pick, left = [], need
            for i in order:
                take = min(free[i], left)
                if take > 0:
                    free[i] -= take
                    left -= take
                    pick.append(i)
            return {"gpu_ids": sorted(pick), "tensor_parallel": 1}
    raise ValueError(
        f"{host}: model {alias!r} needs about {need:g} GB of VRAM but the GPUs have "
        f"{', '.join(f'{f:g}' for f in free) or 'none'} GB free ({backend}; a model must fit inside one "
        "machine, it is never split across machines). Use a smaller or more quantized model, or a bigger node.")


def servers(inv: dict) -> list[dict]:
    """One entry per (machine, model alias): where it is served and under what model id.
    GPU placements also carry gpu_ids, tensor_parallel and (vllm) gpu_memory_utilization.
    Raises ValueError on an unknown alias or backend, a backend that does not run on the
    machine's OS, a duplicate host, or a machine asked to hold more than its memory (unified
    memory on a Mac, VRAM on a GPU node)."""
    out, seen = [], set()
    for m in inv["machines"]:
        host = m["host"]
        if host in seen:
            raise ValueError(f"machine {host!r} is listed twice")
        seen.add(host)
        osname = machine_os(m)
        backend = m.get("backend") or DEFAULT_BACKEND[osname]
        if backend not in BASE_PORT:
            raise ValueError(f"{host}: backend must be one of {', '.join(sorted(BASE_PORT))}, got {backend!r}")
        if osname not in BACKEND_OS[backend]:
            hint = " (vLLM needs Linux; on a Windows box run it in WSL2 and list the machine as os = \"linux\")" \
                if backend == "vllm" and osname == "windows" else ""
            raise ValueError(f"{host}: backend {backend} does not run on {osname}{hint}")
        sizes = gpu_list(m)
        if osname == "macos" and sizes:
            raise ValueError(f"{host}: a Mac has unified memory; set memory_gb, not gpus / vram_gb")
        if backend == "vllm" and not sizes:
            raise ValueError(f"{host}: vllm needs NVIDIA GPUs; set gpus and vram_gb")
        vram_reserve = float(m.get("vram_reserve_gb", 1))
        free = [max(0.0, s - vram_reserve) for s in sizes]
        need_total = 0.0
        for i, alias in enumerate(m.get("models", [])):
            spec = inv["models"].get(alias)
            if spec is None:
                raise ValueError(f"{host}: unknown model alias {alias!r}; define [models.{alias}]")
            if backend not in spec:
                raise ValueError(f"{host}: model {alias!r} has no {backend} id in [models.{alias}]")
            try:
                ident, opts = model_id(spec, backend)
            except ValueError as e:
                raise ValueError(f"[models.{alias}]: {e}") from None
            port = m.get("ports", {}).get(alias) or m.get("port") or BASE_PORT[backend]
            if backend != "ollama" and not m.get("ports", {}).get(alias):
                port += i                       # one model per process, each on its own port
            s = {"host": host, "os": osname, "backend": backend, "alias": alias, "model": ident,
                 "port": int(port), "api_base": f"http://{host}:{int(port)}/v1"}
            if opts.get("quantization"):
                s["quantization"] = str(opts["quantization"])
            if sizes:
                need = float(opts.get("vram_gb", spec.get("vram_gb", spec.get("memory_gb", 0))))
                s["vram_gb"] = need
                if backend == "ollama":         # Ollama places and swaps models itself: check the sum below
                    need_total += need
                else:
                    s.update(_place_gpu(host, backend, alias, need, free, sizes))
            else:
                need_total += float(spec.get("memory_gb", 0))
            out.append(s)
        if sizes:
            if need_total > sum(free):
                raise ValueError(f"{host}: models need about {need_total:g} GB of VRAM but only {sum(free):g} GB "
                                 f"is available ({sum(sizes):g} GB on {len(sizes)} GPU(s) minus {vram_reserve:g} GB "
                                 "reserve each)")
        else:
            avail = float(m.get("memory_gb", 0)) - float(m.get("reserve_gb", 8))
            if m.get("memory_gb") and need_total > avail:
                raise ValueError(f"{host}: models need about {need_total:g} GB but only {avail:g} GB is available "
                                 f"({m['memory_gb']} GB minus {m.get('reserve_gb', 8)} GB reserve)")
    return out


def launch_env(s: dict) -> dict:
    """The settings serve-<backend>.sh needs to start one servers() entry, as environment
    variables (what goes in /opt/mtc/llm.env or /opt/mtc/llm-<alias>.env on that machine)."""
    env = {"LLM_PORT": str(s["port"])}
    if s["backend"] == "ollama":
        env["LLM_OLLAMA_MODELS"] = s["model"]
        return env
    env["LLM_MODEL"] = s["model"]
    if s.get("gpu_ids") is not None:
        env["LLM_GPUS"] = ",".join(str(i) for i in s["gpu_ids"])
    if s["backend"] == "vllm":
        env["LLM_TENSOR_PARALLEL"] = str(s.get("tensor_parallel", 1))
        env["LLM_GPU_MEMORY_UTILIZATION"] = f"{s.get('gpu_memory_utilization', 0.9):.2f}"
        if s.get("quantization"):
            env["LLM_QUANTIZATION"] = s["quantization"]
    return env
