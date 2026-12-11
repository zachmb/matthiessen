"""Matthiessen trading engine.

One code path for backtest, paper and live: a Strategy returns the positions it wants,
the Gateway turns that into orders, checks them against risk limits, and sends them to a
Broker. Only the gateway ever talks to a broker, and only the production box holds keys.
"""

__version__ = "0.1.0"
