RESEARCH = [
 ('Foundations', 'The probability, stochastic calculus and statistics that everything else is built on.', [
  ('probability', 'Probability', 'Bluff Trail', 'Classic interview-style problems with full answers: expected waiting times, ruin probabilities, stopping-time arguments and bet sizing.',
   ['Coin patterns', "Gambler's ruin", 'Optional stopping', 'Coupon collector', 'A market on dice', 'The Kelly bet']),
  ('stochastic-calculus', 'Stochastic Calculus', "Devil's Paint Box", 'The continuous-time toolkit behind derivative pricing: Brownian motion, Ito calculus, changes of measure and the link between expectations and PDEs.',
   ['Brownian motion', "Ito's lemma", 'Geometric Brownian motion', 'Change of measure (Girsanov)', 'Feynman&ndash;Kac', 'Reflection principle']),
  ('statistics', 'Statistics &amp; Overfitting', 'Matthiessen Dells Nature Preserve', 'How to fit models to noisy financial data without fooling yourself: regularization, leakage-free validation and corrections for trying many ideas.',
   ['Regularized regression', 'Purged, embargoed cross-validation', 'Multiple testing', 'Deflated Sharpe ratio', 'Information coefficient', 'Log loss']),
 ]),
 ('Derivatives and volatility', 'Pricing options, and measuring and modeling the volatility that drives their value.', [
  ('options', 'Options Pricing', 'Lower Dells waterfall', 'Black&ndash;Scholes from the hedging argument to the closed form, the Greeks, where option P&amp;L really comes from, and how to back out implied volatility.',
   ['Black&ndash;Scholes PDE', 'Closed form (European call)', 'The Greeks', 'Gamma vs. theta', 'Implied volatility']),
  ('volatility', 'Volatility', 'Cascade Falls', 'Estimating volatility from price ranges, forecasting it with GARCH, modeling it as a random process, and trading it through variance swaps.',
   ['Range estimators', 'GARCH(1,1)', 'Stochastic volatility (Heston)', 'Variance swaps', 'The volatility risk premium']),
 ]),
 ('Market microstructure and trading', 'How prices form in an order book, how liquidity providers set quotes, and how large orders get executed.', [
  ('microstructure', 'Market Microstructure', 'The Fort', 'Reading the limit order book: imbalance as a short-term signal, better estimates of fair price, and what the bid&ndash;ask spread is paying for.',
   ['Book imbalance', 'Weighted mid', "Roll's implied spread", 'Decomposing the spread', 'Queue position']),
  ('market-making', 'Market Making', 'Dells Area', 'The classic models of a liquidity provider: inventory risk, adverse selection against informed traders, and price impact.',
   ['Avellaneda&ndash;Stoikov', 'Glosten&ndash;Milgrom', 'Kyle', 'Square-root impact']),
  ('execution', 'Optimal Execution', 'Bluff Trail bridge', 'Trading a large order at the lowest expected cost: measuring slippage, trading off impact against risk, and deciding when to cross the spread.',
   ['Implementation shortfall', 'Almgren&ndash;Chriss', 'Square-root law', 'Participation and VWAP', 'When to cross the spread']),
 ]),
 ('Signals and portfolios', 'Turning forecasts into positions, and many positions into one portfolio.', [
  ('stat-arb', 'Statistical Arbitrage', 'Cedar Point', 'Mean-reverting spreads modeled as an Ornstein&ndash;Uhlenbeck process: fitting it, sizing the bet, and checking whether the edge is real.',
   ['The Ornstein&ndash;Uhlenbeck process', 'Exact AR(1) fit', 'Kelly sizing', 'Sharpe ratio uncertainty']),
  ('portfolio', 'Portfolio Construction', 'Matthiessen Lake', 'Combining assets and signals: mean&ndash;variance optimization, stable covariance estimates, risk parity, and the limits of diversification.',
   ['Mean&ndash;variance (Markowitz)', 'Shrinkage (Ledoit&ndash;Wolf)', 'Risk parity', 'Diversification limit', 'The fundamental law (Grinold)']),
 ]),
 ('Computing', 'The numerical and hardware side.', [
  ('compute', 'Compute: Macs, PCs &amp; Local AI', 'Bluff Trail bridge (east)', 'Back-of-the-envelope math for running language models on our cluster of Macs and PCs: per-node speed limits, memory, quantization, pooling replicas, and when local beats hosted.',
   ['Per-node decode speed', 'Prefill by node', 'KV cache and node eligibility', 'Quantization and fit', 'Pooling: replicas, not splitting', 'Local vs. hosted']),
  ('fluid-dynamics', 'Fluid Dynamics', 'Lake Falls', 'Simulating incompressible flow in real time: the Navier&ndash;Stokes equations and the stable-fluids method used in graphics.',
   ['2D incompressible Navier&ndash;Stokes', 'Stable fluids (semi-Lagrangian step)', 'Vorticity confinement', 'Parameters']),
 ]),
]

REFERENCES = [
 ('Probability and stochastic calculus', [
  'J. L. Kelly Jr., &ldquo;A New Interpretation of Information Rate,&rdquo; <i>Bell System Technical Journal</i> 35 (1956).',
  'K. It&ocirc;, &ldquo;Stochastic Integral,&rdquo; <i>Proceedings of the Imperial Academy</i> 20 (1944).',
  'I. V. Girsanov, &ldquo;On Transforming a Certain Class of Stochastic Processes by Absolutely Continuous Substitution of Measures,&rdquo; <i>Theory of Probability and Its Applications</i> 5 (1960).',
  'S. Shreve, <i>Stochastic Calculus for Finance II: Continuous-Time Models</i>, Springer (2004).',
 ]),
 ('Statistics', [
  'A. E. Hoerl and R. W. Kennard, &ldquo;Ridge Regression: Biased Estimation for Nonorthogonal Problems,&rdquo; <i>Technometrics</i> 12 (1970).',
  'R. Tibshirani, &ldquo;Regression Shrinkage and Selection via the Lasso,&rdquo; <i>Journal of the Royal Statistical Society B</i> 58 (1996).',
  'A. W. Lo, &ldquo;The Statistics of Sharpe Ratios,&rdquo; <i>Financial Analysts Journal</i> 58 (2002).',
  'D. H. Bailey and M. L&oacute;pez de Prado, &ldquo;The Deflated Sharpe Ratio,&rdquo; <i>Journal of Portfolio Management</i> 40 (2014).',
  'M. L&oacute;pez de Prado, <i>Advances in Financial Machine Learning</i>, Wiley (2018).',
 ]),
 ('Derivatives and volatility', [
  'F. Black and M. Scholes, &ldquo;The Pricing of Options and Corporate Liabilities,&rdquo; <i>Journal of Political Economy</i> 81 (1973).',
  'R. C. Merton, &ldquo;Theory of Rational Option Pricing,&rdquo; <i>Bell Journal of Economics and Management Science</i> 4 (1973).',
  'M. Brenner and M. G. Subrahmanyam, &ldquo;A Simple Formula to Compute the Implied Standard Deviation,&rdquo; <i>Financial Analysts Journal</i> 44 (1988).',
  'M. Parkinson, &ldquo;The Extreme Value Method for Estimating the Variance of the Rate of Return,&rdquo; <i>Journal of Business</i> 53 (1980).',
  'M. B. Garman and M. J. Klass, &ldquo;On the Estimation of Security Price Volatilities from Historical Data,&rdquo; <i>Journal of Business</i> 53 (1980).',
  'T. Bollerslev, &ldquo;Generalized Autoregressive Conditional Heteroskedasticity,&rdquo; <i>Journal of Econometrics</i> 31 (1986).',
  'S. L. Heston, &ldquo;A Closed-Form Solution for Options with Stochastic Volatility with Applications to Bond and Currency Options,&rdquo; <i>Review of Financial Studies</i> 6 (1993).',
  'J. Gatheral, <i>The Volatility Surface: A Practitioner&rsquo;s Guide</i>, Wiley (2006).',
 ]),
 ('Microstructure, market making and execution', [
  'R. Roll, &ldquo;A Simple Implicit Measure of the Effective Bid-Ask Spread in an Efficient Market,&rdquo; <i>Journal of Finance</i> 39 (1984).',
  'L. R. Glosten and P. R. Milgrom, &ldquo;Bid, Ask and Transaction Prices in a Specialist Market with Heterogeneously Informed Traders,&rdquo; <i>Journal of Financial Economics</i> 14 (1985).',
  'A. S. Kyle, &ldquo;Continuous Auctions and Insider Trading,&rdquo; <i>Econometrica</i> 53 (1985).',
  'M. Avellaneda and S. Stoikov, &ldquo;High-Frequency Trading in a Limit Order Book,&rdquo; <i>Quantitative Finance</i> 8 (2008).',
  'R. Almgren and N. Chriss, &ldquo;Optimal Execution of Portfolio Transactions,&rdquo; <i>Journal of Risk</i> 3 (2000).',
  'J.-P. Bouchaud, J. Bonart, J. Donier and M. Gould, <i>Trades, Quotes and Prices</i>, Cambridge University Press (2018).',
 ]),
 ('Portfolios', [
  'H. Markowitz, &ldquo;Portfolio Selection,&rdquo; <i>Journal of Finance</i> 7 (1952).',
  'O. Ledoit and M. Wolf, &ldquo;A Well-Conditioned Estimator for Large-Dimensional Covariance Matrices,&rdquo; <i>Journal of Multivariate Analysis</i> 88 (2004).',
  'R. C. Grinold, &ldquo;The Fundamental Law of Active Management,&rdquo; <i>Journal of Portfolio Management</i> 15 (1989).',
  'R. C. Grinold and R. N. Kahn, <i>Active Portfolio Management</i>, 2nd ed., McGraw-Hill (2000).',
 ]),
 ('Computing', [
  'S. Williams, A. Waterman and D. Patterson, &ldquo;Roofline: An Insightful Visual Performance Model for Multicore Architectures,&rdquo; <i>Communications of the ACM</i> 52 (2009).',
  'W. Kwon et al., &ldquo;Efficient Memory Management for Large Language Model Serving with PagedAttention,&rdquo; <i>SOSP</i> (2023).',
  'J. Stam, &ldquo;Stable Fluids,&rdquo; <i>SIGGRAPH</i> (1999).',
  'R. Fedkiw, J. Stam and H. W. Jensen, &ldquo;Visual Simulation of Smoke,&rdquo; <i>SIGGRAPH</i> (2001).',
 ]),
]

ORDER = """<ol>
<li><a href="probability.html">Probability</a>, then <a href="statistics.html">Statistics &amp; Overfitting</a>: the habits of mind for everything else.</li>
<li><a href="stochastic-calculus.html">Stochastic Calculus</a>, then <a href="options.html">Options Pricing</a> and <a href="volatility.html">Volatility</a>.</li>
<li><a href="microstructure.html">Market Microstructure</a>, then <a href="market-making.html">Market Making</a> and <a href="execution.html">Optimal Execution</a>.</li>
<li><a href="stat-arb.html">Statistical Arbitrage</a>, then <a href="portfolio.html">Portfolio Construction</a>.</li>
<li><a href="compute.html">Compute</a> and <a href="fluid-dynamics.html">Fluid Dynamics</a> stand on their own.</li>
</ol>"""


def anchor(g):
    return g.split()[0].lower()


def research_body():
    n = sum(len(t) for _, _, t in RESEARCH)
    out = [f'<p>Reference notes on the mathematics of trading: {n} topics, each a short page of definitions, formulas and worked results. Every topic also has a pin on the <a href="index.html#research">map of Matthiessen State Park</a> on the home page.</p>']
    out.append('<p><b>Contents</b></p><ol>' + ''.join(f'<li><a href="#{anchor(g)}">{g}</a></li>' for g, _, _ in RESEARCH)
               + '<li><a href="#order">Suggested reading order</a></li><li><a href="#refs">References</a></li></ol>')
    for g, gdesc, topics in RESEARCH:
        out.append(f'<hr noshade><p><a name="{anchor(g)}"></a><font size="4"><b>{g}</b></font><br><i>{gdesc}</i></p>')
        out.append('<table border="1" cellpadding="6" cellspacing="0" style="width:100%">')
        for key, title, place, desc, secs in topics:
            out.append(f'<tr><th align="left" bgcolor="#c0c0c0"><a href="{key}.html">{title}</a> <span class="small">&middot; <a href="index.html#{key}">{place}</a> on the map</span></th></tr>')
            out.append(f'<tr><td>{desc}<br><span class="small">Sections: ' + ' &middot; '.join(secs) + '</span></td></tr>')
        out.append('</table>')
    out.append('<hr noshade><p><a name="order"></a><font size="4"><b>Suggested reading order</b></font></p>' + ORDER)
    out.append('<hr noshade><p><a name="refs"></a><font size="4"><b>References</b></font></p>')
    for g, refs in REFERENCES:
        out.append(f'<p><b>{g}</b></p><ul>' + ''.join(f'<li>{r}</li>' for r in refs) + '</ul>')
    out.append('<p class="small">These notes are general reference material for education. They are not investment advice. Corrections are welcome at <a href="mailto:zmb3@illinois.edu">zmb3@illinois.edu</a>.</p>')
    return '\n'.join(out)
