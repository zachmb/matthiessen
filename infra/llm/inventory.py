"""Read infra/llm/machines.toml (shared by gen_litellm.py and healthcheck.py). Stdlib only."""
from __future__ import annotations

import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT = HERE / "machines.toml"
BASE_PORT = {"mlx": 8080, "ollama": 11434}


def load(path: str | Path = DEFAULT) -> dict:
    with open(path, "rb") as fh:
        inv = tomllib.load(fh)
    inv.setdefault("router", {})
    inv.setdefault("models", {})
    inv.setdefault("machines", [])
    return inv


def servers(inv: dict) -> list[dict]:
    """One entry per (machine, model alias): where it is served and under what model id.
    Raises ValueError on an unknown alias or backend, a duplicate host, or a mini asked to
    hold more than its memory."""
    out, seen = [], set()
    for m in inv["machines"]:
        host, backend = m["host"], m.get("backend", "mlx")
        if host in seen:
            raise ValueError(f"machine {host!r} is listed twice")
        seen.add(host)
        if backend not in BASE_PORT:
            raise ValueError(f"{host}: backend must be mlx or ollama, got {backend!r}")
        need = 0.0
        for i, alias in enumerate(m.get("models", [])):
            spec = inv["models"].get(alias)
            if spec is None:
                raise ValueError(f"{host}: unknown model alias {alias!r}; define [models.{alias}]")
            if backend not in spec:
                raise ValueError(f"{host}: model {alias!r} has no {backend} id in [models.{alias}]")
            need += float(spec.get("memory_gb", 0))
            port = m.get("ports", {}).get(alias) or m.get("port") or BASE_PORT[backend]
            if backend == "mlx" and not m.get("ports", {}).get(alias):
                port += i                       # mlx_lm.server holds one model per process
            out.append({"host": host, "backend": backend, "alias": alias, "model": spec[backend],
                        "port": int(port), "api_base": f"http://{host}:{int(port)}/v1"})
        free = float(m.get("memory_gb", 0)) - float(m.get("reserve_gb", 8))
        if m.get("memory_gb") and need > free:
            raise ValueError(f"{host}: models need about {need:g} GB but only {free:g} GB is available "
                             f"({m['memory_gb']} GB minus {m.get('reserve_gb', 8)} GB reserve)")
    return out
