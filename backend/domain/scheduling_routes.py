"""Expose idempotent batch microphone booking and its replayed receipts."""
from fastapi import APIRouter, Depends

from core.access import allow
from core.db import transaction
from domain.scheduling import ScheduleRequest, book, idempotency_key, receipt

router = APIRouter(tags=["Program scheduling"])


@router.post("/broadcasts/{code}/schedule", status_code=201)
def schedule(
    code: str,
    body: ScheduleRequest,
    key: str = Depends(idempotency_key),
    actor=Depends(allow("operator", "admin")),
):
    with transaction() as conn:
        return book(conn, code, body, key, actor["username"])


@router.get("/schedule-orders/{key}")
def read_receipt(key: str, _actor=Depends(allow())):
    with transaction() as conn:
        return receipt(conn, key)
