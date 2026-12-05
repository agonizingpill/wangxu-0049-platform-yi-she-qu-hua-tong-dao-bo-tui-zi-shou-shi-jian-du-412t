"""Paired field measurements kept out of the expert fitting set.

These rows are holdout evidence: they use the same four gesture inputs as the
expert history but are never fed to the Ridge fit, so their residuals describe
real out-of-sample error rather than in-sample optimism.
"""
from pydantic import Field

from core.errors import DomainError
from domain.channel_book import Ref
from domain.gesture_history import FIELDS, Gesture

MIN_HOLDOUT = 8


class MeasuredPair(Gesture):
    code: Ref
    gain_db: float = Field(ge=-30, le=25)
    delay_ms: float = Field(ge=0, le=2000)


def add(conn, form):
    return conn.execute(
        "INSERT INTO measured_pairs VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING *",
        (form.code, *(getattr(form, key) for key in FIELDS), form.gain_db, form.delay_ms),
    ).fetchone()


def pairs(conn):
    rows = conn.execute("SELECT * FROM measured_pairs ORDER BY code").fetchall()
    if len(rows) < MIN_HOLDOUT:
        raise DomainError(
            409,
            f"At least {MIN_HOLDOUT} paired field measurements are required before risk can be priced",
        )
    return rows
