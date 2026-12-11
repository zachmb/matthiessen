from .base import Broker
from .paper import PaperBroker

__all__ = ["Broker", "PaperBroker", "paper_broker"]


def paper_broker(firm):
    """The simulated broker for backtest and paper mode, per firm.execution."""
    if firm.execution == "realistic":
        from .sim import SimBroker
        return SimBroker(firm)
    return PaperBroker(firm.slippage_bps, firm.fee_bps, firm.fee_per_share)
