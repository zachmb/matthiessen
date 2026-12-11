"""Research rigor: is a backtest result real, or the best of many lucky tries?

- stats: Sharpe, probabilistic and deflated Sharpe, probability of backtest overfitting (PBO)
- sweep: run a strategy over a parameter grid on every core, and record how many trials ran
- walkforward: choose parameters on past data only, measure them on the data that follows
- cv: purged, embargoed k-fold splits for event-labelled datasets
"""
