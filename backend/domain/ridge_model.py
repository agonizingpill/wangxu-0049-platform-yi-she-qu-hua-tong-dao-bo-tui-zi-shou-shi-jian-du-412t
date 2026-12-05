"""Estimate two independent fader targets using shared standardized gesture inputs."""
import numpy as np
from sklearn.linear_model import Ridge
from sklearn.preprocessing import StandardScaler

from domain.gesture_history import FIELDS


def design(rows):
    x = np.array([[row[key] for key in FIELDS] for row in rows], dtype=float)
    y = np.array([[row["gain_db"], row["delay_ms"]] for row in rows], dtype=float)
    return x, y


def fit_model(rows):
    x, y = design(rows)
    scaler = StandardScaler().fit(x)
    model = Ridge(alpha=.65).fit(scaler.transform(x), y)
    rmse = np.sqrt(np.mean((model.predict(scaler.transform(x)) - y) ** 2, axis=0)).tolist()
    return {
        "scaler": scaler,
        "model": model,
        "metrics": {
            "rows": len(rows),
            "rmse": rmse,
            "coefficients": model.coef_.tolist(),
        },
    }


def predict_many(fitted, forms):
    scaler, model = fitted["scaler"], fitted["model"]
    matrix = np.array([[form[key] for key in FIELDS] for form in forms], dtype=float)
    raw = model.predict(scaler.transform(matrix))
    return [
        (float(gain), max(0.0, float(delay)))
        for gain, delay in raw
    ]


def predict(form, rows):
    fitted = fit_model(rows)
    gain, delay = predict_many(fitted, [dict(form)])[0]
    return gain, delay, fitted["metrics"]
