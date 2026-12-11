"""Run research jobs (sweeps, factor grids, LLM scoring batches) across the research Mac minis.

One coordinator holds a durable SQLite queue and serves it over HTTP on the tailnet; a worker on
each research mini leases jobs, runs them in a local process pool and posts results back.
See docs/CLUSTER.md. Standard library only (the factor_test job needs numpy on the worker).
"""
DEFAULT_PORT = 8788
TOKEN_ENV = "MTC_CLUSTER_TOKEN"
URL_ENV = "MTC_CLUSTER_URL"
