"""Price out-of-limit risk from residuals of measurements that never joined the fit.

For every holdout pair we compute the residual (actual minus predicted) under
the expert-fitted model. Bootstrap resampling those residuals around a new
program's point estimate gives an empirical probability that the realized gain
or delay crosses a physical socket ceiling, without assuming a Gaussian error.
"""
import numpy as np

from domain.gesture_history import FIELDS
from domain.ridge_model import predict_many

DRAWS = 2000
# A fixed stream keeps an identical order reproducible across retries.
RNG_SEED = 20261205


def holdout_residuals(fitted, holdout):
    forms = [{key: row[key] for key in FIELDS} for row in holdout]
    predicted = np.array(predict_many(fitted, forms), dtype=float)
    actual = np.array([[row["gain_db"], row["delay_ms"]] for row in holdout], dtype=float)
    return actual - predicted  # positive residual: reality ran hotter than the estimate


def assess(fitted, holdout, prediction, limits):
    residuals = holdout_residuals(fitted, holdout)
    rng = np.random.default_rng(RNG_SEED)
    sampled = residuals[rng.integers(0, len(holdout), size=DRAWS)]
    pred_gain, pred_delay = prediction
    sim_gain = pred_gain + sampled[:, 0]
    sim_delay = np.maximum(0.0, pred_delay + sampled[:, 1])
    gain_over = sim_gain > limits["max_gain_db"]
    delay_over = sim_delay > limits["max_delay_ms"]
    return {
        "holdout_rows": len(holdout),
        "draws": DRAWS,
        "holdout_rmse": np.sqrt(np.mean(residuals ** 2, axis=0)).tolist(),
        "gain_limit_probability": float(np.mean(gain_over)),
        "delay_limit_probability": float(np.mean(delay_over)),
        "exceedance_probability": float(np.mean(gain_over | delay_over)),
        "gain_headroom_db": float(limits["max_gain_db"] - pred_gain),
        "delay_headroom_ms": float(limits["max_delay_ms"] - pred_delay),
    }
