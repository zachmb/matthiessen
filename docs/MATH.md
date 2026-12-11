# Math: the quantitative methods in the research engine

Every method here lives in `engine/mtc/research/quantmath.py` (numpy only, no scipy), is checked
against a known case in `engine/tests/test_quantmath.py`, and cites the article or paper it was
implemented from. [EDGE.md](EDGE.md) records what each one did on real data; a method being in
this file does not mean it made money.

Conventions: return matrices are (T, N), rows are days, oldest first. T is the number of
observations, N the number of series. Nothing in `quantmath` looks ahead: the caller chooses
which rows a function sees.

| Method | Function | Used for |
|---|---|---|
| Ledoit-Wolf shrinkage | `ledoit_wolf`, `min_variance_hedge` | covariance of a book and its hedge instruments |
| Marchenko-Pastur edge | `mp_edge`, `mp_fit`, `mp_denoise` | how many PCA factors are real |
| PCA, eigenportfolios | `pca_factors`, `pca_residuals` | statistical risk factors, residual returns |
| Ornstein-Uhlenbeck fit, s-score | `ou_fit` | how far a residual is from equilibrium, how fast it reverts |
| Kalman filter | `kalman_beta` | a hedge ratio that moves |
| Hurst exponent | `hurst` | is a series trending, random or mean-reverting |
| Engle-Granger | `engle_granger`, `adf_stat`, `mackinnon_crit` | is a pair really cointegrated |
| Hierarchical Risk Parity | `hrp_weights` | weights without inverting a covariance matrix |
| Kelly criterion | `kelly_fraction` | an upper bound on position size |
| Newey-West | `newey_west_se`, `newey_west_t` | t-statistics for autocorrelated daily returns |

---

## 1. Ledoit-Wolf covariance shrinkage

**Problem.** The sample covariance S of N assets from T days has N(N+1)/2 entries estimated
from NT numbers. When N is not small next to T its extreme eigenvalues are too extreme, and an
optimizer (minimum variance, a hedge regression) loads on exactly those errors.

**Formula.** Shrink S toward a structured target F:

    Sigma_hat = delta F + (1 - delta) S,        0 <= delta <= 1

with S computed with a 1/T divisor. The intensity that minimises the expected Frobenius loss
E||Sigma_hat - Sigma||^2 has a closed-form estimate.

Constant-correlation target (Ledoit and Wolf 2004b): f_ii = s_ii, f_ij = rbar sqrt(s_ii s_jj),
where rbar is the average sample correlation. With y_it the demeaned observations:

    pi_ij        = (1/T) sum_t (y_it y_jt - s_ij)^2
    theta_ii,ij  = (1/T) sum_t (y_it^2 - s_ii)(y_it y_jt - s_ij)
    pi           = sum_ij pi_ij
    rho          = sum_i pi_ii + sum_{i != j} (rbar/2) [ sqrt(s_jj/s_ii) theta_ii,ij + sqrt(s_ii/s_jj) theta_jj,ij ]
    gamma        = sum_ij (f_ij - s_ij)^2
    delta        = max(0, min(1, (pi - rho) / (gamma T)))

Scaled-identity target (Ledoit and Wolf 2004a): F = mu I with mu = trace(S)/N,

    d^2 = ||S - mu I||_F^2,    b^2 = min(d^2, (1/T^2) sum_t ||y_t y_t' - S||_F^2),    delta = b^2 / d^2

The result is always positive definite and well conditioned, and delta goes to 0 as T grows.

**Minimum-variance hedge.** For a book (asset 0) and hedge instruments (assets 1..n), the
weights that minimise Var(r_0 + h'r) are h = -Sigma_hh^{-1} Sigma_h0. `min_variance_hedge(cov)`.

**At this firm.** The covariance of the PEAD book with SPY, IWM and the sector ETFs (13 highly
correlated instruments, 252 days) for the minimum-variance overlay in EDGE.md. The
constant-correlation target is the right one for stock and ETF returns, which share one
dominant factor; the identity target is the wrong one for them (in the tests it only improves
the loss on average, not every time, when the truth has a strong common factor).

**Sources.** [Estimation of covariance matrices, "Shrinkage estimation"](https://en.wikipedia.org/wiki/Estimation_of_covariance_matrices#Shrinkage_estimation)
(the article "Shrinkage (statistics)" only points there). Ledoit and Wolf (2004a), "A
well-conditioned estimator for large-dimensional covariance matrices", *Journal of Multivariate
Analysis* 88. Ledoit and Wolf (2004b), "Honey, I shrunk the sample covariance matrix", *Journal
of Portfolio Management* 30(4), Appendix B. Ledoit and Wolf (2003), "Improved estimation of the
covariance matrix of stock returns with an application to portfolio selection", *Journal of
Empirical Finance* 10. The identity-target arithmetic was cross-checked against scikit-learn's
`ledoit_wolf_shrinkage`.

**Tests.** Intensity in (0, 1] and a positive-definite result for both targets; lower loss
against the true covariance than the sample matrix in at least 19 of 20 draws (one-factor
truth, constant-correlation target); positive definite when N > T; intensity falls as T grows.

## 2. Marchenko-Pastur distribution and eigenvalue clipping

**Problem.** The correlation matrix of N pure-noise series still has eigenvalues well above 1.
Which eigenvalues of a real correlation matrix are factors and which are noise?

**Formula.** For an N x T matrix of independent entries with variance sigma^2, the eigenvalues
of the sample covariance converge (N, T to infinity, N/T fixed) to a density supported on

    lambda_- <= lambda <= lambda_+,     lambda_+/- = sigma^2 (1 +/- sqrt(N/T))^2

    density(x) = sqrt((lambda_+ - x)(x - lambda_-)) / (2 pi sigma^2 (N/T) x)

plus, when N > T, a point mass 1 - T/N at zero. Wikipedia's lambda = m/n is our N/T. For a
correlation matrix of pure noise sigma^2 = 1. An eigenvalue above lambda_+ cannot be explained
by noise.

**Fitting sigma^2 from the bulk** (`mp_fit`). When real factors exist they take part of the
trace, so the noise variance is below 1. The mean of the law is sigma^2, and in the spiked
model each factor's sample eigenvalue also carries about sigma^2 N/T of noise (Paul 2007), so

    sigma^2 = (sum of eigenvalues not counted as signal) / (N - k (1 + N/T))
    k       = #{ lambda_i > sigma^2 (1 + sqrt(N/T))^2 }

iterated from k = 0 until k stops growing. Use T - 1 for demeaned series.

**Clipping** (`mp_denoise`). Keep the k eigenvalues above the edge with their eigenvectors,
replace the rest by their average (the trace is preserved), rebuild, and rescale to a unit
diagonal.

**Caveat that matters on real data.** The edge assumes every series has the same noise
variance and thin tails. Stocks have neither: the idiosyncratic share of variance differs a lot
between names and returns are fat-tailed, and both widen the real bulk beyond lambda_+. So on
stock data k is an upper bound on the number of factors, which is why the pre-registered tests
cap it at 15.

**At this firm.** Choosing the number of PCA factors for the residual-reversion test and for
the PCA hedge of the PEAD book, instead of picking "15" or "55% of variance" by eye.

**Sources.** [Marchenko-Pastur distribution](https://en.wikipedia.org/wiki/Marchenko%E2%80%93Pastur_distribution),
including its section on correlation matrices. Laloux, Cizeau, Bouchaud and Potters (1999),
"Noise dressing of financial correlation matrices", *Physical Review Letters* 83. Paul (2007),
"Asymptotics of sample eigenstructure for a large dimensional spiked covariance model",
*Statistica Sinica* 17 (the spike correction; not on the Wikipedia page).

**Tests.** The edge for Wikipedia's example (10 stocks, 252 days) is 1.438; pure-noise
matrices give k = 0 almost always (at most 3 exceedances in 10 matrices) and sigma^2 = 1; one
planted factor gives k = 1 and a denoised matrix closer to the truth than the sample one; three
planted factors with N = 800 > T = 252 give k = 3.

## 3. Principal component analysis and eigenportfolios

**Formula.** Standardise each column of the returns window: Y = (R - mean)/sd. The correlation
matrix is C = Y'Y/T. Its eigenvectors v^(1), v^(2), ... with eigenvalues lambda_1 >= lambda_2 >= ...
are the principal components; lambda_j / N is the share of variance component j explains.
When N > T the same non-zero eigenvalues come from the small T x T matrix YY'/T, with
v = Y'u / sqrt(T lambda) (the SVD relation), which is how 2,000 stocks and 252 days cost
milliseconds instead of seconds.

Eigenportfolio j (Avellaneda and Lee 2010) holds Q_i^(j) = v_i^(j) / sd_i dollars of stock i;
its return is F_j = sum_i Q_i^(j) R_i. The eigenportfolio returns are uncorrelated in the
window. The first is the market; the next few look like sectors and styles.

Residuals (`pca_residuals`): regress each stock on the k eigenportfolio returns with an
intercept, R_i = beta_0i + sum_j beta_ij F_j + eps_i, optionally over only the last rows of
the window (60 days in the paper).

**At this firm.** Statistical risk factors when no sector ETF fits (the PCA hedge), and the
residuals that the s-score is computed from.

**Sources.** [Principal component analysis](https://en.wikipedia.org/wiki/Principal_component_analysis).
Avellaneda and Lee (2010), "Statistical arbitrage in the US equities market", *Quantitative
Finance* 10(7), section 2.

**Tests.** Residuals sum to zero and are orthogonal to the factor returns; with two planted
factors the residual volatility equals the idiosyncratic volatility; the Gram-matrix route
gives the same eigenvalues as the N x N route and unit-length eigenvectors.

## 4. Ornstein-Uhlenbeck process and the s-score

**Formula.** The mean-reverting diffusion

    dX_t = kappa (m - X_t) dt + sigma dW_t

has conditional mean X_0 e^{-kappa t} + m (1 - e^{-kappa t}), conditional variance
sigma^2/(2 kappa) (1 - e^{-2 kappa t}) and stationary variance sigma^2/(2 kappa). Sampled every
dt it is exactly an AR(1):

    X_{n+1} = a + b X_n + zeta,     b = e^{-kappa dt},   a = m (1 - b),   Var(zeta) = sigma^2 (1 - b^2)/(2 kappa)

so an OLS regression of X_{n+1} on X_n gives

    kappa    = -ln(b) / dt                    (per year with dt = 1/252)
    m        = a / (1 - b)
    sigma_eq = sqrt(Var(zeta) / (1 - b^2))    (the stationary standard deviation)
    sigma    = sigma_eq sqrt(2 kappa)
    half-life = ln 2 / kappa
    s        = (X_now - m) / sigma_eq         (the s-score)

b outside (0, 1) means the series is not mean-reverting and the fit is rejected.

In Avellaneda and Lee, X is the cumulative sum of a stock's last 60 regression residuals (so
X_60 = 0 and s = -m/sigma_eq), m is centred by subtracting its cross-sectional average, and a
stock is traded only if kappa > 252/30 per year: mean-reversion time 1/kappa under 30 trading
days, which is a half-life under 20.8 days. Their thresholds: open long at s < -1.25, close at
s > -0.5; open short at s > +1.25, close at s < +0.75.

**At this firm.** The pre-registered residual-reversion test (`engine/mtc/research/statarb.py`).

**Sources.** [Ornstein-Uhlenbeck process](https://en.wikipedia.org/wiki/Ornstein%E2%80%93Uhlenbeck_process)
(the SDE, the conditional and stationary moments; it calls the process the continuous-time
analogue of AR(1) but does not write out the mapping or a half-life). Avellaneda and Lee
(2010), section 4 and the appendix, equation (21), for the AR(1) mapping, the s-score, the
centring and the thresholds.

**Tests.** A simulated OU path (kappa 20, m 0.5, sigma 0.3) returns all three parameters, the
equilibrium standard deviation and the half-life; fitting columns at once equals fitting each
alone; a random walk fails the speed filter; an explosive series is rejected.

## 5. Kalman filter for a time-varying beta

**Model.** The hedge ratio is a random walk observed through noisy returns:

    beta_t = beta_{t-1} + w_t,     w_t ~ N(0, q)
    y_t    = x_t beta_t + v_t,     v_t ~ N(0, r)

**Formula.** The scalar case of the Kalman recursions with F = 1, H = x_t, Q = q, R = r:

    predict:   beta_{t|t-1} = beta_{t-1|t-1}                 P_{t|t-1} = P_{t-1|t-1} + q
    innovate:  e_t = y_t - x_t beta_{t|t-1}                  S_t = x_t^2 P_{t|t-1} + r
    gain:      K_t = P_{t|t-1} x_t / S_t
    update:    beta_{t|t} = beta_{t|t-1} + K_t e_t
               P_{t|t} = (1 - K_t x_t)^2 P_{t|t-1} + K_t^2 r    (Joseph form)

`kalman_beta` returns both the predicted beta (data through t-1: the one a hedge may use on
day t) and the filtered beta. q sets how fast beta may move (q = 0 is recursive least squares
and converges to OLS); r is the variance of the hedged residual. Neither is fitted to P&L: in
the PEAD test q = 0.2^2/252 (beta wanders about 0.2 a year) and r comes from the year before
the test starts.

**At this firm.** An alternative to the rolling 252-day OLS beta for the IWM hedge: it reacts
to a change in the book's exposure without waiting for a year of data to roll through.

**Source.** [Kalman filter](https://en.wikipedia.org/wiki/Kalman_filter), "Predict" and
"Update", including the Joseph form of the covariance update.

**Tests.** A beta that steps from 0.5 to 1.5 is tracked (most of the step within 100
observations); with q = 0 the filter equals OLS to four decimals; the predicted series is the
filtered series lagged one step; a missing observation skips the update and widens P.

## 6. Hurst exponent

**Definition.** E[R(n)/S(n)] = C n^H as n grows, where R(n) is the range of the cumulative
deviations from the mean of n observations and S(n) their standard deviation. H = 0.5: no
long memory (a random walk in levels). H < 0.5: mean-reverting. H > 0.5: trending.

**Rescaled range** (`hurst(x, "rs")`, on the increments of the level series x). For each block
length n and each block: Y_t = X_t - mean; Z_t = cumulative sum of Y; R = max Z - min Z;
S = standard deviation of X; average R/S over blocks; H is the slope of log(R/S) on log n.
R/S is biased upward in short blocks, so the Anis-Lloyd expectation for white noise is
subtracted before fitting, H = 0.5 + slope of [log(R/S) - log E(R/S)], with

    E[R/S]_n = Gamma((n-1)/2) / (sqrt(pi) Gamma(n/2)) * sum_{i=1}^{n-1} sqrt((n-i)/i)     (n <= 340)
             = 1 / sqrt(n pi / 2)                     * sum_{i=1}^{n-1} sqrt((n-i)/i)     (n > 340)

**Variance scaling** (`hurst(x, "vr")`). The q = 2 structure function:
Var(x_{t+tau} - x_t) ~ tau^{2H}, so H is half the slope of the log variance of tau-day
changes on log tau.

**At this firm.** A cheap screen before fitting an OU model or a cointegration test to a
spread or residual: a series with H near 0.5 is not worth a mean-reversion model. Not used in
either pre-registered test; available for pair screening.

**Source.** [Hurst exponent](https://en.wikipedia.org/wiki/Hurst_exponent) (definition, the
R/S procedure, the Anis-Lloyd correction, the generalized exponent).

**Tests.** Random walks give 0.50 +/- 0.04 on both estimators; an AR(1) level series gives
well under 0.5; a walk with positively autocorrelated increments gives over 0.55.

## 7. Cointegration: the Engle-Granger two-step test

**Definition.** Two series that are each integrated of order 1 are cointegrated if some linear
combination of them is stationary: they share a stochastic trend, and the spread between them
has an equilibrium.

**Method.**

1. OLS: y_t = alpha + beta x_t + u_t.
2. Augmented Dickey-Fuller regression on the residuals:

       du_t = gamma u_{t-1} + delta_1 du_{t-1} + ... + delta_p du_{t-p} + e_t

   statistic = gamma_hat / SE(gamma_hat); no constant (the residuals have mean zero); p chosen
   by AIC up to 12 (T/100)^{1/4}.
3. Reject "no cointegration" if the statistic is below the critical value. Because beta was
   estimated to make u look as stationary as possible, the ordinary Dickey-Fuller table is too
   lenient. MacKinnon's response surface for N = 2 series with a constant:

       critical value = b_inf + b_1/T + b_2/T^2

       1%:  -3.89644  -10.9519  -33.527
       5%:  -3.33613   -6.1101   -6.823
       10%: -3.04445   -4.2412   -2.720

   (for comparison the plain Dickey-Fuller 5% value is -2.86).

**At this firm.** A gate for any pairs or basket trade: no cointegration at 5%, no trade. It
is also the reason not to trust a pair found by scanning: with 2,000 stocks there are two
million pairs, and 5% of unrelated ones pass.

**Sources.** [Cointegration](https://en.wikipedia.org/wiki/Cointegration) ("Engle-Granger
two-step method") and [Augmented Dickey-Fuller test](https://en.wikipedia.org/wiki/Augmented_Dickey%E2%80%93Fuller_test).
Engle and Granger (1987), "Co-integration and error correction", *Econometrica* 55. MacKinnon
(2010), "Critical values for cointegration tests", Queen's Economics Department Working Paper
1227; coefficients taken as tabulated in statsmodels' `tsa/adfvalues.py` (`tau_c_2010`).

**Tests.** Cointegrated pairs (AR(1) spread, coefficient 0.7, 500 observations) are rejected in
at least 19 of 20 draws and beta is recovered; independent random walks are rejected in about
5% of 200 draws (at most 22); critical values match the table and are stricter in small
samples.

## 8. Hierarchical Risk Parity

**Problem.** Minimum-variance weights need the inverse covariance matrix, which amplifies
estimation error and does not exist when N > T. HRP uses the covariance only through
clustering and inverse-variance splits.

**Algorithm.**

1. Tree clustering. d_ij = sqrt((1 - rho_ij)/2); then d~_ij = sqrt(sum_n (d_ni - d_nj)^2), the
   distance between the assets' distance profiles; single-linkage clustering on d~
   (d(k, u) = min over members).
2. Quasi-diagonalisation. Order the assets by the dendrogram's leaves, so similar assets sit
   next to each other.
3. Recursive bisection. Start with all weights 1. Split the ordered list into halves L1, L2.
   For each half, with V its covariance block and w~ proportional to 1/diag(V) (summing to 1),
   the cluster variance is V_j = w~'V w~. Then

       alpha = 1 - V_1 / (V_1 + V_2);   weights in L1 *= alpha;   weights in L2 *= 1 - alpha

   and recurse into each half.

Weights are positive and sum to 1 by construction.

**At this firm.** Sizing across strategies or across a long-only basket when the covariance
matrix is too noisy to invert (few months of live P&L, many sleeves). Not used in either
pre-registered test.

**Sources.** [Hierarchical Risk Parity](https://en.wikipedia.org/wiki/Hierarchical_Risk_Parity).
Lopez de Prado (2016), "Building diversified portfolios that outperform out of sample",
*Journal of Portfolio Management* 42(4).

**Tests.** Weights positive and summing to 1, including on a singular matrix with three
copies of one asset; two uncorrelated assets get inverse-variance weights (0.8 / 0.2 for
variances 1 and 4); the lowest-variance asset gets the largest weight.

## 9. Kelly criterion

**Formula.** For an asset with expected return mu, volatility sigma and risk-free rate r,
traded continuously, the fraction of wealth that maximises expected log growth is

    f* = (mu - r) / sigma^2

Growth at fraction f is G(f) = r + f (mu - r) - f^2 sigma^2 / 2: it peaks at f* and is back to
r at 2 f*. For several assets, f* = Sigma^{-1} (mu - r). (The betting form is f* = p/l - q/g.)

**At this firm.** An upper bound, not a target. mu is estimated with large error, and
overbetting is punished more than underbetting, so use a fraction (`fraction=0.5` or less) of
the Kelly size computed from a haircut Sharpe ratio. For a strategy with Sharpe ratio SR and
volatility sigma, f* = SR / sigma: the IWM-hedged PEAD book at SR 0.8 and 6% volatility has a
full-Kelly leverage near 13, which says only that the binding limits are drawdown tolerance,
capacity and doubt about the Sharpe ratio, not Kelly.

**Sources.** [Kelly criterion](https://en.wikipedia.org/wiki/Kelly_criterion) (sections on
geometric Brownian motion and on many assets; the article's multi-asset formula carries a
factor (1 + r) from its discrete-time derivation, omitted here). Kelly (1956), "A new
interpretation of information rate", *Bell System Technical Journal* 35.

**Tests.** (0.08 - 0.03)/0.2^2 = 1.25; the fraction maximises G and 2 f* has zero growth; the
two-asset diagonal case.

## 10. Newey-West standard errors

**Problem.** Daily returns of a book with overlapping 60-day holdings are autocorrelated, so
the usual standard error of the mean is too small and t-statistics are too big.

**Formula.** For the mean of x_1..x_T with d_t = x_t - mean:

    gamma_l   = (1/T) sum_{t=l+1}^{T} d_t d_{t-l}
    Var(mean) = (1/T) [ gamma_0 + 2 sum_{l=1}^{L} w_l gamma_l ],     w_l = 1 - l/(L+1)

The Bartlett weights w_l keep the variance non-negative. L = 0 gives the ordinary
(heteroskedasticity-robust) standard error. Lag choice: floor(T^{1/4}) by default (Wikipedia's
"common choice"); for overlapping holding periods use the holding period.

**At this firm.** Every t-statistic in EDGE.md. `quantmath.newey_west_se` is the numpy version
of `portfolio.newey_west_se` and returns the same numbers.

**Sources.** [Newey-West estimator](https://en.wikipedia.org/wiki/Newey%E2%80%93West_estimator).
Newey and West (1987), "A simple, positive semi-definite, heteroskedasticity and
autocorrelation consistent covariance matrix", *Econometrica* 55.

**Tests.** Equal to the standard-library implementation to 12 decimals at lags 0, 5 and 20;
larger than the naive standard error for a positively autocorrelated series.

---

## Where the methods are applied

- `engine/mtc/research/statarb.py`: PCA + Marchenko-Pastur + OU s-score, the Avellaneda-Lee
  residual-reversion backtest. Entry in EDGE.md: "PCA residual reversion".
- `engine/mtc/research/hedging.py`: rolling beta, PCA factor hedge, Ledoit-Wolf minimum-variance
  overlay and Kalman beta on the PEAD book. Entry in EDGE.md: "Factor-hedging the PEAD book".

How the sources were read: the Wikipedia articles were fetched on 2026-12-11 and the formulas
above compared with them. Where an article does not give what was needed (the OU-to-AR(1)
mapping, the Ledoit-Wolf intensity, MacKinnon's coefficients, the spike correction) the formula
comes from the paper named in that section; the Ledoit-Wolf constant-correlation intensity and
the journal details of the older papers were written from memory of the papers and should be
checked against them before being quoted outside the firm.
