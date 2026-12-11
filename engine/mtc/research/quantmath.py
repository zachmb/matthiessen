"""Quantitative-finance mathematics used by the research engine. numpy only (no scipy/pandas).

Every function cites the reference it was implemented from; docs/MATH.md has the formulas, what
each one is for at this firm, and the tests that check it.

    ledoit_wolf        shrinkage covariance (constant-correlation or scaled-identity target)
    mp_edge, mp_fit    Marchenko-Pastur noise edge and the bulk variance fit
    mp_denoise         eigenvalue clipping of a correlation matrix
    pca_factors        top eigenportfolios of a returns window (works when N > T)
    pca_residuals      residuals of each stock on the first k eigenportfolios (Avellaneda-Lee)
    ou_fit             Ornstein-Uhlenbeck parameters from an AR(1) regression, and the s-score
    kalman_beta        random-walk regression beta by Kalman filter
    hurst              Hurst exponent: rescaled range (R/S) or variance scaling
    adf_stat           augmented Dickey-Fuller t statistic
    engle_granger      two-step cointegration test with MacKinnon (2010) critical values
    hrp_weights        Hierarchical Risk Parity (Lopez de Prado 2016)
    kelly_fraction     continuous-time Kelly fraction, scalar or multi-asset
    newey_west_se      HAC standard error of a mean (Bartlett weights)
    min_variance_hedge hedge weights that minimise the variance of asset 0

Conventions: return matrices are (T, N), rows = time, oldest first. Nothing here looks ahead; the
caller decides which rows a function sees.
"""
from __future__ import annotations

import math

import numpy as np

TRADING_DAYS = 252


# ---- covariance shrinkage ----------------------------------------------------------------------

def ledoit_wolf(X: np.ndarray, target: str = "constant_correlation") -> tuple[np.ndarray, float]:
    """Ledoit-Wolf shrinkage covariance: delta * F + (1 - delta) * S, with the analytic intensity.

    X is (T, N) observations; S is the sample covariance with a 1/T divisor, as in the papers.
    Returns (covariance, delta) with delta in [0, 1].

    target = "constant_correlation": F keeps the sample variances and sets every correlation to
    the average sample correlation rbar. Intensity (Ledoit & Wolf 2004b, Appendix B):
        pi    = sum_ij AsyVar[sqrt(T) s_ij]   ~ sum_ij mean_t[(y_it y_jt - s_ij)^2]
        rho   = sum_i pi_ii + sum_{i!=j} rbar/2 * (sqrt(s_jj/s_ii) theta_ii,ij + sqrt(s_ii/s_jj) theta_jj,ij)
                theta_ii,ij = mean_t[(y_it^2 - s_ii)(y_it y_jt - s_ij)]
        gamma = sum_ij (f_ij - s_ij)^2
        delta = max(0, min(1, (pi - rho) / gamma / T))
    target = "identity": F = mu * I with mu = trace(S)/N (Ledoit & Wolf 2004a):
        d^2 = ||S - mu I||_F^2,  b^2 = min(d^2, (1/T^2) sum_t ||y_t y_t' - S||_F^2),  delta = b^2/d^2.

    Sources: https://en.wikipedia.org/wiki/Estimation_of_covariance_matrices#Shrinkage_estimation ;
    Ledoit & Wolf (2004a) "A well-conditioned estimator for large-dimensional covariance matrices",
    J. Multivariate Analysis 88; Ledoit & Wolf (2004b) "Honey, I shrunk the sample covariance
    matrix", J. Portfolio Management 30(4); Ledoit & Wolf (2003), J. Empirical Finance 10.
    """
    X = np.asarray(X, dtype=float)
    if X.ndim != 2 or X.shape[0] < 2:
        raise ValueError("X must be (T, N) with T >= 2")
    T, N = X.shape
    Y = X - X.mean(axis=0)
    S = Y.T @ Y / T
    Y2 = Y * Y
    # pi_ij = mean_t (y_i y_j)^2 - s_ij^2
    pi_mat = Y2.T @ Y2 / T - S * S
    pi = float(pi_mat.sum())
    if target == "identity":
        mu = float(np.trace(S)) / N
        F = mu * np.eye(N)
        d2 = float(((S - F) ** 2).sum())
        if d2 <= 0:
            return S, 0.0
        b2 = min(pi / T, d2)
        delta = max(0.0, min(1.0, b2 / d2))
        return delta * F + (1 - delta) * S, delta
    if target != "constant_correlation":
        raise ValueError(f"unknown target {target!r}: use 'constant_correlation' or 'identity'")
    var = np.diag(S).copy()
    if N < 2 or np.any(var <= 0):
        return S, 0.0
    sd = np.sqrt(var)
    corr = S / np.outer(sd, sd)
    rbar = float((corr.sum() - N) / (N * (N - 1)))
    F = rbar * np.outer(sd, sd)
    np.fill_diagonal(F, var)
    gamma = float(((F - S) ** 2).sum())
    if gamma <= 0:
        return S, 0.0
    # theta_ii,ij = mean_t[(y_i^2 - s_ii)(y_i y_j - s_ij)] = mean_t[y_i^3 y_j] - s_ii s_ij
    theta = (Y2 * Y).T @ Y / T - var[:, None] * S           # [i, j] = theta_ii,ij
    ratio = sd[None, :] / sd[:, None]                        # [i, j] = sqrt(s_jj / s_ii)
    off = theta * ratio                                      # sqrt(s_jj/s_ii) theta_ii,ij
    # by symmetry sum_{i!=j} sqrt(s_ii/s_jj) theta_jj,ij equals sum_{i!=j} sqrt(s_jj/s_ii) theta_ii,ij
    rho = float(np.trace(pi_mat)) + rbar * float(off.sum() - np.trace(off))
    kappa = (pi - rho) / gamma
    delta = max(0.0, min(1.0, kappa / T))
    return delta * F + (1 - delta) * S, delta


def min_variance_hedge(cov: np.ndarray) -> np.ndarray:
    """Weights h on assets 1..n that minimise Var(r_0 + h' r_1..n): h = -Sigma_hh^{-1} Sigma_h0.
    (First-order condition of the quadratic; the population regression of asset 0 on the others,
    with the sign flipped.) Feed it a shrunk covariance so the inverse is stable."""
    cov = np.asarray(cov, dtype=float)
    return -np.linalg.solve(cov[1:, 1:], cov[1:, 0])


# ---- Marchenko-Pastur --------------------------------------------------------------------------

def mp_edge(n_over_t: float, sigma2: float = 1.0) -> tuple[float, float]:
    """(lambda_minus, lambda_plus) = sigma^2 (1 -/+ sqrt(N/T))^2: the support of the eigenvalues of
    the sample covariance of N independent series of variance sigma^2 observed T times.
    Wikipedia's lambda = m/n is N/T here; for N > T there is also an atom at 0 of mass 1 - T/N.
    Source: https://en.wikipedia.org/wiki/Marchenko%E2%80%93Pastur_distribution"""
    s = math.sqrt(n_over_t)
    return sigma2 * (1 - s) ** 2, sigma2 * (1 + s) ** 2


def mp_fit(eigvals: np.ndarray, n: int, t: int, max_factors: int | None = None) -> tuple[int, float, float]:
    """Count the eigenvalues above the Marchenko-Pastur edge, fitting sigma^2 from the bulk.

    eigvals: the eigenvalues of an N x N correlation matrix estimated from T observations (the
    N - len(eigvals) missing ones are taken as 0, which is what the T x T Gram matrix gives when
    N > T). Pass t = T - 1 when the series were demeaned. The noise variance is not 1 when real
    factors are present, because the factors take part of the trace. The mean of the
    Marchenko-Pastur law is sigma^2 (zeros included), and in the spiked model each factor's sample
    eigenvalue also carries about sigma^2 N/T of noise with it (Paul 2007), so
        sigma^2 = (sum of eigenvalues not counted as signal) / (N - k (1 + N/T))
    and k = #{lambda > sigma^2 (1 + sqrt(N/T))^2}. The two are iterated from k = 0 until k stops
    growing (Laloux, Cizeau, Bouchaud & Potters 1999 fit the bulk by its trace the same way).
    Returns (k, sigma2, lambda_plus); k is capped at max_factors.

    The edge assumes every series has the same noise variance. Stocks do not (the idiosyncratic
    share of variance differs a lot across names, and returns have fat tails), which widens the
    real bulk beyond lambda_plus: on real data k is an upper bound on the number of factors.
    """
    lam = np.sort(np.asarray(eigvals, dtype=float))[::-1]
    lam = np.clip(lam, 0.0, None)
    total = float(lam.sum())
    g = n / t
    k = 0
    sigma2, edge = 1.0, mp_edge(g)[1]
    for _ in range(len(lam) + 1):
        denom = n - k * (1 + g)
        if denom <= 0:
            break
        sigma2 = (total - float(lam[:k].sum())) / denom
        edge = mp_edge(g, sigma2)[1]
        k_new = int((lam > edge).sum())
        if k_new <= k:
            break
        k = k_new
    if max_factors is not None:
        k = min(k, int(max_factors))
    return k, sigma2, edge


def mp_denoise(corr: np.ndarray, t_over_n: float, max_factors: int | None = None) -> tuple[np.ndarray, dict]:
    """Eigenvalue clipping: keep the eigenvalues above the Marchenko-Pastur edge
    lambda_plus = sigma^2 (1 + sqrt(N/T))^2 and replace the rest by their average, which preserves
    the trace; then rescale to a unit diagonal. `t_over_n` is T/N (observations per series).
    Returns (denoised correlation, {"k", "sigma2", "lambda_plus", "eigvals"}).
    Sources: https://en.wikipedia.org/wiki/Marchenko%E2%80%93Pastur_distribution (the section on
    correlation matrices); Laloux et al. (1999) "Noise dressing of financial correlation matrices",
    Phys. Rev. Lett. 83; Bouchaud & Potters (2009) "Financial applications of random matrix theory".
    """
    corr = np.asarray(corr, dtype=float)
    n = corr.shape[0]
    t = max(int(round(t_over_n * n)), 1)
    lam, vec = np.linalg.eigh(corr)
    lam, vec = lam[::-1], vec[:, ::-1]
    k, sigma2, edge = mp_fit(lam, n, t, max_factors)
    clipped = lam.copy()
    if k < n:
        clipped[k:] = lam[k:].mean()
    out = (vec * clipped) @ vec.T
    d = np.sqrt(np.clip(np.diag(out), 1e-12, None))
    out = out / np.outer(d, d)
    out = (out + out.T) / 2
    np.fill_diagonal(out, 1.0)
    return out, {"k": k, "sigma2": sigma2, "lambda_plus": edge, "eigvals": lam}


# ---- PCA ---------------------------------------------------------------------------------------

def pca_factors(R: np.ndarray, k: int | None = None, max_factors: int | None = 15) -> dict:
    """Principal components of the correlation matrix of a (T, N) returns window.

    The columns are standardised (Y) and the eigenproblem is solved on whichever of Y'Y/T (N x N)
    and YY'/T (T x T) is smaller: they share their non-zero eigenvalues, and the eigenvectors of
    the first are v = Y'u / sqrt(T lambda) (the SVD relation). With k=None, k is the number of
    eigenvalues above the fitted Marchenko-Pastur edge (mp_fit), capped at max_factors.

    Returns {"k", "eigvals" (all, descending), "vectors" (N, k) unit eigenvectors, "sd" (N,),
    "Q" (N, k) eigenportfolio dollar weights v_i / sd_i, "sigma2", "lambda_plus"}.
    The eigenportfolio return is F_j = sum_i Q_ij R_i (Avellaneda & Lee 2010, section 2.1).
    Sources: https://en.wikipedia.org/wiki/Principal_component_analysis ; Avellaneda & Lee (2010)
    "Statistical arbitrage in the US equities market", Quantitative Finance 10(7).
    """
    R = np.asarray(R, dtype=float)
    T, N = R.shape
    mu, sd = R.mean(axis=0), R.std(axis=0)
    if np.any(sd <= 0):
        raise ValueError("a column has zero variance")
    Y = (R - mu) / sd
    if N <= T:
        lam, vec = np.linalg.eigh(Y.T @ Y / T)
        lam, vec = lam[::-1], vec[:, ::-1]
    else:
        lam, u = np.linalg.eigh(Y @ Y.T / T)
        lam, u = lam[::-1], u[:, ::-1]
        vec = None
    lam = np.clip(lam, 0.0, None)
    k_mp, sigma2, edge = mp_fit(lam, N, T - 1, max_factors)     # T - 1: the columns were demeaned
    if k is None:
        k = k_mp
    k = int(min(k, len(lam)))
    if vec is None:
        vec = Y.T @ u[:, :k] / np.sqrt(T * np.clip(lam[:k], 1e-300, None))
    vec = vec[:, :k].copy()
    # sign convention: each eigenvector has a non-negative sum (the market mode is long)
    sign = np.where(vec.sum(axis=0) < 0, -1.0, 1.0)
    vec *= sign
    return {"k": k, "eigvals": lam, "vectors": vec, "sd": sd, "Q": vec / sd[:, None],
            "sigma2": sigma2, "lambda_plus": edge}


def pca_residuals(R: np.ndarray, k: int | None = None, fit_rows: int | None = None,
                  max_factors: int | None = 15) -> dict:
    """Residuals of each stock's returns on the first k eigenportfolios (Avellaneda & Lee 2010).

    The eigenportfolios come from the correlation matrix of the whole window R (T, N). Each
    stock's returns over the last `fit_rows` rows (default: all of them) are then regressed on
    the k eigenportfolio returns with an intercept:
        R_i = beta_0i + sum_j beta_ij F_j + eps_i
    Returns {"resid" (rows, N), "betas" (N, k), "alpha" (N,), "F" (rows, k), "k", "Q", ...}.
    With k=None, k is the number of eigenvalues above the Marchenko-Pastur edge.
    """
    R = np.asarray(R, dtype=float)
    pc = pca_factors(R, k, max_factors)
    rows = R.shape[0] if fit_rows is None else int(fit_rows)
    Rf = R[-rows:]
    F = Rf @ pc["Q"]
    X = np.column_stack([np.ones(rows), F])
    coef, *_ = np.linalg.lstsq(X, Rf, rcond=None)
    resid = Rf - X @ coef
    return {**pc, "resid": resid, "betas": coef[1:].T, "alpha": coef[0], "F": F}


# ---- Ornstein-Uhlenbeck ------------------------------------------------------------------------

def ou_fit(x: np.ndarray, dt: float = 1.0 / TRADING_DAYS) -> dict:
    """Fit dX = kappa (m - X) dt + sigma dW to a series sampled every `dt` years, by the AR(1)
    regression X_{n+1} = a + b X_n + zeta (the exact discretisation of the OU process):
        b = exp(-kappa dt)                 kappa    = -ln(b) / dt
        a = m (1 - b)                      m        = a / (1 - b)
        Var(zeta) = sigma^2 (1 - b^2) / (2 kappa)
                                           sigma_eq = sqrt(Var(zeta) / (1 - b^2))   (stationary sd)
                                           sigma    = sigma_eq sqrt(2 kappa)
        half-life = ln 2 / kappa   (in years; `half_life_steps` is ln 2 / -ln b, in samples)
        s-score   = (X_last - m) / sigma_eq
    x is one series (n,) or several as columns (n, N); every output is then an array over columns.
    Where b is not in (0, 1) the process is not mean-reverting: kappa, m, sigma_eq, s are nan and
    `ok` is False.
    Sources: https://en.wikipedia.org/wiki/Ornstein%E2%80%93Uhlenbeck_process (SDE, conditional mean
    x0 e^{-theta t} + mu (1 - e^{-theta t}), conditional variance sigma^2/(2 theta) (1 - e^{-2 theta t}),
    stationary variance sigma^2/(2 theta)); Avellaneda & Lee (2010), Appendix, equation (21).
    """
    x = np.asarray(x, dtype=float)
    one = x.ndim == 1
    X = x[:, None] if one else x
    n = X.shape[0]
    if n < 4:
        raise ValueError("need at least 4 observations")
    x0, x1 = X[:-1], X[1:]
    mx, my = x0.mean(axis=0), x1.mean(axis=0)
    sxx = ((x0 - mx) ** 2).sum(axis=0)
    sxy = ((x0 - mx) * (x1 - my)).sum(axis=0)
    with np.errstate(all="ignore"):
        b = sxy / sxx
        a = my - b * mx
        resid = x1 - a - b * x0
        var_z = (resid ** 2).sum(axis=0) / (n - 3)             # n-1 pairs, 2 parameters
        ok = (b > 0) & (b < 1) & (var_z > 0) & np.isfinite(b)
        bb = np.where(ok, b, np.nan)
        kappa = -np.log(bb) / dt
        m = a / (1 - bb)
        sigma_eq = np.sqrt(var_z / (1 - bb ** 2))
        sigma = sigma_eq * np.sqrt(2 * kappa)
        s = (X[-1] - m) / sigma_eq
        out = {"a": a, "b": b, "var_zeta": var_z, "kappa": kappa, "m": m, "sigma": sigma,
               "sigma_eq": sigma_eq, "half_life": math.log(2) / kappa,
               "half_life_steps": math.log(2) / -np.log(bb), "s_score": s, "ok": ok}
    if one:
        out = {k: (bool(v[0]) if k == "ok" else float(v[0])) for k, v in out.items()}
    return out


# ---- Kalman filter -----------------------------------------------------------------------------

def kalman_beta(y: np.ndarray, x: np.ndarray, q: float, r: float, beta0: float = 0.0,
                p0: float = 1.0) -> dict:
    """Time-varying regression beta as a random walk, by the scalar Kalman filter.

        state:        beta_t = beta_{t-1} + w_t,   w ~ N(0, q)         (F = 1, Q = q)
        observation:  y_t = x_t beta_t + v_t,      v ~ N(0, r)         (H = x_t, R = r)
    Predict:  beta_{t|t-1} = beta_{t-1|t-1};  P_{t|t-1} = P_{t-1|t-1} + q
    Update:   innovation e_t = y_t - x_t beta_{t|t-1};  S_t = x_t^2 P_{t|t-1} + r
              gain K_t = P_{t|t-1} x_t / S_t;  beta_{t|t} = beta_{t|t-1} + K_t e_t
              P_{t|t} = (1 - K_t x_t)^2 P_{t|t-1} + K_t^2 r        (Joseph form)
    Returns {"pred": beta_{t|t-1} (uses data through t-1 only: the one to trade on),
             "filt": beta_{t|t}, "P": P_{t|t}, "innov": e_t}.
    A nan in y_t or x_t skips the update (the prediction step still runs).
    Source: https://en.wikipedia.org/wiki/Kalman_filter (predict/update equations, Joseph form).
    """
    y = np.asarray(y, dtype=float)
    x = np.asarray(x, dtype=float)
    n = len(y)
    pred, filt, P, innov = (np.empty(n) for _ in range(4))
    b, p = float(beta0), float(p0)
    for t in range(n):
        p = p + q
        pred[t] = b
        if np.isfinite(y[t]) and np.isfinite(x[t]):
            e = y[t] - x[t] * b
            s = x[t] * x[t] * p + r
            k = p * x[t] / s
            b = b + k * e
            p = (1 - k * x[t]) ** 2 * p + k * k * r
            innov[t] = e
        else:
            innov[t] = np.nan
        filt[t], P[t] = b, p
    return {"pred": pred, "filt": filt, "P": P, "innov": innov}


# ---- Hurst exponent ----------------------------------------------------------------------------

def _anis_lloyd(n: int) -> float:
    """Expected R/S of n iid normal increments (Anis & Lloyd 1976), as given on Wikipedia:
    Gamma((n-1)/2) / (sqrt(pi) Gamma(n/2)) * sum_{i=1}^{n-1} sqrt((n-i)/i) for n <= 340, and
    1/sqrt(n pi/2) * the same sum for larger n."""
    i = np.arange(1, n)
    s = float(np.sqrt((n - i) / i).sum())
    if n <= 340:
        return math.exp(math.lgamma((n - 1) / 2) - math.lgamma(n / 2)) / math.sqrt(math.pi) * s
    return s / math.sqrt(n * math.pi / 2)


def hurst(x: np.ndarray, method: str = "rs", min_n: int = 8) -> float:
    """Hurst exponent of the level series x (a log price, a cumulative residual). H = 0.5 for a
    random walk, below 0.5 for a mean-reverting series, above 0.5 for a trending one.

    method = "rs": rescaled range on the increments d = diff(x). For each block length n (powers
    of two from min_n to len/2) and each non-overlapping block: subtract the block mean, take the
    cumulative sum Z, R = max Z - min Z, S = the block standard deviation; average R/S over the
    blocks. E[R/S] ~ C n^H, so H is the slope of log(R/S) on log n. Small-sample bias is removed
    with the Anis-Lloyd expectation: H = 0.5 + slope of [log(R/S) - log E_AL(R/S)].
    method = "vr": variance scaling (the q = 2 structure function): Var(x_{t+tau} - x_t) ~ tau^{2H},
    so H is half the slope of log variance on log tau, tau = 1, 2, 4, ... up to len/4.
    Source: https://en.wikipedia.org/wiki/Hurst_exponent (definition, R/S procedure, Anis-Lloyd
    correction, generalized exponent).
    """
    x = np.asarray(x, dtype=float)
    if method == "vr":
        taus, v = [], []
        tau = 1
        while tau <= max(1, (len(x) - 1) // 4):
            d = x[tau:] - x[:-tau]
            var = float(d.var())
            if var > 0:
                taus.append(tau)
                v.append(var)
            tau *= 2
        if len(taus) < 2:
            raise ValueError("series too short for the variance-scaling estimate")
        return float(np.polyfit(np.log(taus), np.log(v), 1)[0] / 2)
    if method != "rs":
        raise ValueError(f"unknown method {method!r}: use 'rs' or 'vr'")
    d = np.diff(x)
    ns, ys = [], []
    n = min_n
    while n <= len(d) // 2:
        blocks = d[: len(d) // n * n].reshape(-1, n)
        dev = blocks - blocks.mean(axis=1, keepdims=True)
        z = np.cumsum(dev, axis=1)
        rng = z.max(axis=1) - z.min(axis=1)
        sd = blocks.std(axis=1)
        ok = sd > 0
        if ok.any():
            ns.append(n)
            ys.append(math.log(float((rng[ok] / sd[ok]).mean())) - math.log(_anis_lloyd(n)))
        n *= 2
    if len(ns) < 2:
        raise ValueError("series too short for the R/S estimate")
    return float(0.5 + np.polyfit(np.log(ns), ys, 1)[0])


# ---- cointegration -----------------------------------------------------------------------------

# MacKinnon (2010) response-surface coefficients for the "constant, no trend" case:
# critical value = b_inf + b_1/T + b_2/T^2 + b_3/T^3. N = number of I(1) series in the relation
# (N = 1 is the plain Dickey-Fuller test). Values as tabulated in statsmodels' tsa/adfvalues.py.
MACKINNON_C = {
    1: {"1%": (-3.43035, -6.5393, -16.786, -79.433), "5%": (-2.86154, -2.8903, -4.234, -40.040),
        "10%": (-2.56677, -1.5384, -2.809, 0.0)},
    2: {"1%": (-3.89644, -10.9519, -33.527, 0.0), "5%": (-3.33613, -6.1101, -6.823, 0.0),
        "10%": (-3.04445, -4.2412, -2.720, 0.0)},
}


def mackinnon_crit(n_series: int, t: int) -> dict:
    """Approximate critical values {"1%", "5%", "10%"} for sample size t (MacKinnon 2010)."""
    return {lvl: b[0] + b[1] / t + b[2] / t ** 2 + b[3] / t ** 3 for lvl, b in MACKINNON_C[n_series].items()}


def adf_stat(u: np.ndarray, lags: int | str = "aic", max_lags: int | None = None,
             constant: bool = False) -> tuple[float, int]:
    """Augmented Dickey-Fuller t statistic gamma_hat / SE(gamma_hat) from
        du_t = [alpha +] gamma u_{t-1} + delta_1 du_{t-1} + ... + delta_p du_{t-p} + e_t.
    lags = an integer p, or "aic" to choose p in 0..max_lags by Akaike's criterion on a common
    sample (max_lags defaults to Schwert's 12 (T/100)^{1/4}). Returns (statistic, p).
    Source: https://en.wikipedia.org/wiki/Augmented_Dickey%E2%80%93Fuller_test"""
    u = np.asarray(u, dtype=float)
    du = np.diff(u)
    n = len(du)
    if max_lags is None:
        max_lags = int(12 * (len(u) / 100) ** 0.25)
    max_lags = max(0, min(max_lags, n // 4))

    def fit(p: int, start: int):
        y = du[start:]
        cols = [u[start:-1]] + [du[start - j:n - j] for j in range(1, p + 1)]
        if constant:
            cols.append(np.ones(len(y)))
        Xm = np.column_stack(cols)
        coef, *_ = np.linalg.lstsq(Xm, y, rcond=None)
        e = y - Xm @ coef
        dof = len(y) - Xm.shape[1]
        s2 = float(e @ e) / max(dof, 1)
        se = math.sqrt(s2 * np.linalg.pinv(Xm.T @ Xm)[0, 0])
        aic = len(y) * math.log(max(float(e @ e) / len(y), 1e-300)) + 2 * Xm.shape[1]
        return (coef[0] / se if se > 0 else float("nan")), aic

    if lags == "aic":
        best = min(range(max_lags + 1), key=lambda p: fit(p, max_lags)[1])
    else:
        best = int(lags)
    return float(fit(best, best)[0]), best


def engle_granger(y: np.ndarray, x: np.ndarray, lags: int | str = "aic") -> dict:
    """Engle-Granger two-step cointegration test for two series.

    Step 1: OLS y_t = alpha + beta x_t + u_t. Step 2: ADF test (no constant; the residuals have
    mean zero) on u_t. Because beta was estimated, the statistic does not follow the ordinary
    Dickey-Fuller distribution: the critical values are MacKinnon's (2010) for N = 2 series with
    a constant. Reject "no cointegration" when the statistic is below the critical value.
    Returns {"stat", "crit": {"1%","5%","10%"}, "reject_5pct", "alpha", "beta", "lags", "resid"}.
    Sources: https://en.wikipedia.org/wiki/Cointegration (Engle-Granger two-step method);
    Engle & Granger (1987), Econometrica 55; MacKinnon (2010) "Critical values for cointegration
    tests", Queen's Economics Department Working Paper 1227.
    """
    y = np.asarray(y, dtype=float)
    x = np.asarray(x, dtype=float)
    X = np.column_stack([np.ones(len(x)), x])
    coef, *_ = np.linalg.lstsq(X, y, rcond=None)
    u = y - X @ coef
    stat, p = adf_stat(u, lags=lags, constant=False)
    crit = mackinnon_crit(2, len(y))
    return {"stat": stat, "crit": crit, "reject_5pct": bool(stat < crit["5%"]), "alpha": float(coef[0]),
            "beta": float(coef[1]), "lags": p, "resid": u}


# ---- Hierarchical Risk Parity ------------------------------------------------------------------

def _single_linkage_order(dist: np.ndarray) -> list[int]:
    """Leaf order of the single-linkage dendrogram of a distance matrix (quasi-diagonalisation):
    merge the two closest clusters, d(k, u) = min over members, and keep each cluster's leaves in
    the order they were joined."""
    n = dist.shape[0]
    d = dist.astype(float).copy()
    np.fill_diagonal(d, np.inf)
    members: dict[int, list[int]] = {i: [i] for i in range(n)}
    alive = np.ones(n, bool)
    for _ in range(n - 1):
        sub = np.where(alive[:, None] & alive[None, :], d, np.inf)
        i, j = np.unravel_index(int(np.argmin(sub)), sub.shape)
        i, j = (i, j) if i < j else (j, i)
        members[i] = members[i] + members[j]
        new = np.minimum(d[i], d[j])
        d[i, :], d[:, i] = new, new
        d[i, i] = np.inf
        alive[j] = False
        del members[j]
    return members[int(np.flatnonzero(alive)[0])]


def hrp_weights(cov: np.ndarray) -> np.ndarray:
    """Hierarchical Risk Parity weights (Lopez de Prado 2016): positive, summing to 1, and no
    matrix inversion, so it works on singular or badly conditioned covariance matrices.

    1. Tree clustering: d_ij = sqrt((1 - rho_ij)/2), then d~_ij = Euclidean distance between
       columns i and j of d; single linkage on d~.
    2. Quasi-diagonalisation: order the assets by the dendrogram's leaves.
    3. Recursive bisection: split the ordered list in halves L1, L2; each half's variance is
       V_j = w~' V w~ with inverse-variance weights w~ proportional to 1/diag(V); scale the weights
       of L1 by alpha = 1 - V_1/(V_1 + V_2) and those of L2 by 1 - alpha; recurse.
    Sources: https://en.wikipedia.org/wiki/Hierarchical_Risk_Parity ; Lopez de Prado (2016)
    "Building diversified portfolios that outperform out of sample", J. Portfolio Management 42(4).
    """
    cov = np.asarray(cov, dtype=float)
    n = cov.shape[0]
    if n == 1:
        return np.ones(1)
    sd = np.sqrt(np.diag(cov))
    corr = np.clip(cov / np.outer(sd, sd), -1.0, 1.0)
    d = np.sqrt((1 - corr) / 2)
    g = d @ d.T
    sq = np.diag(g)
    dt = np.sqrt(np.clip(sq[:, None] + sq[None, :] - 2 * g, 0.0, None))
    order = _single_linkage_order(dt)

    def cluster_var(idx: list[int]) -> float:
        v = cov[np.ix_(idx, idx)]
        iv = 1.0 / np.diag(v)
        iv /= iv.sum()
        return float(iv @ v @ iv)

    w = np.ones(n)
    stack = [order]
    while stack:
        items = stack.pop()
        if len(items) < 2:
            continue
        half = len(items) // 2
        left, right = items[:half], items[half:]
        v1, v2 = cluster_var(left), cluster_var(right)
        alpha = 1 - v1 / (v1 + v2)
        w[left] *= alpha
        w[right] *= 1 - alpha
        stack += [left, right]
    return w


# ---- Kelly -------------------------------------------------------------------------------------

def kelly_fraction(mu, sigma, r: float = 0.0, fraction: float = 1.0):
    """Kelly bet size for a continuously traded asset: f* = (mu - r) / sigma^2, the fraction of
    wealth that maximises expected log growth; growth at fraction f is r + f (mu - r) - f^2 sigma^2 / 2.
    mu, sigma: expected return and volatility over the same period (e.g. annual). If `sigma` is a
    2-D array it is taken as the covariance matrix and the result is the vector
    Sigma^{-1} (mu - r). `fraction` scales the answer (0.5 = half Kelly), which is what to use
    when mu is an estimate: betting twice the true Kelly fraction has zero growth.
    Source: https://en.wikipedia.org/wiki/Kelly_criterion (sections on geometric Brownian motion
    and many assets); Kelly (1956), Bell System Technical Journal 35; Thorp (2006).
    """
    sig = np.asarray(sigma, dtype=float)
    if sig.ndim == 2:
        return fraction * np.linalg.solve(sig, np.asarray(mu, dtype=float) - r)
    return fraction * (np.asarray(mu, dtype=float) - r) / sig ** 2 if np.ndim(mu) else fraction * (float(mu) - r) / float(sig) ** 2


# ---- Newey-West --------------------------------------------------------------------------------

def newey_west_se(x: np.ndarray, lags: int | None = None) -> float:
    """Standard error of the mean of x, robust to heteroskedasticity and autocorrelation:
        Var(mean) = (1/T) [gamma_0 + 2 sum_{l=1}^{L} (1 - l/(L+1)) gamma_l],  gamma_l = (1/T) sum_t d_t d_{t-l}
    (Bartlett weights, which keep the estimate non-negative). lags=None uses floor(T^{1/4}), the
    "common choice" on Wikipedia; for overlapping holds use the holding period instead.
    Same numbers as mtc.research.portfolio.newey_west_se, vectorised.
    Source: https://en.wikipedia.org/wiki/Newey%E2%80%93West_estimator ; Newey & West (1987).
    """
    x = np.asarray(x, dtype=float)
    n = len(x)
    if n < 2:
        return 0.0
    L = int(n ** 0.25) if lags is None else int(lags)
    L = max(0, min(L, n - 1))
    d = x - x.mean()
    var = float(d @ d) / n
    for l in range(1, L + 1):
        var += 2.0 * (1.0 - l / (L + 1.0)) * float(d[l:] @ d[:-l]) / n
    return math.sqrt(var / n) if var > 0 else 0.0


def newey_west_t(x: np.ndarray, lags: int | None = None) -> float:
    """t statistic of mean(x) != 0 with Newey-West standard errors (0 if undefined)."""
    se = newey_west_se(x, lags)
    return float(np.mean(x) / se) if se > 0 else 0.0
