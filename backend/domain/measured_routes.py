"""Expose holdout paired measurements used only to price over-limit risk."""
from fastapi import APIRouter, Depends

from core.access import allow
from core.db import transaction
from domain.measured_pairs import MeasuredPair, add

router = APIRouter(tags=["Holdout measurements"])


@router.post("/measured-pairs", status_code=201)
def record(body: MeasuredPair, _actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        return add(conn, body)


@router.get("/measured-pairs")
def list_pairs(_actor=Depends(allow())):
    with transaction() as conn:
        return conn.execute("SELECT * FROM measured_pairs ORDER BY code").fetchall()
