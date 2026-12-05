"""Book microphone sockets for a batch of programs behind one idempotent order.

Flow per order:
  1. Fit gain/delay on the expert sample and reject any program whose point
     estimate already crosses its socket ceiling (both must fit).
  2. Price exceedance risk from holdout residuals for every program that fits.
  3. Honor existing reservations immovably; on each socket pick a maximum
     cardinality, non-overlapping subset via earliest-finish-time greedy, so a
     feasible batch always schedules at least one program.
  4. Persist allocations and a complete receipt; retries replay that receipt
     and never occupy a socket twice.
"""
from datetime import timedelta

from fastapi import Header
from psycopg.types.json import Jsonb
from pydantic import AwareDatetime, BaseModel, Field, model_validator

from core.errors import DomainError
from domain import risk
from domain.channel_book import Ref, broadcast
from domain.gesture_history import Gesture, history
from domain.measured_pairs import pairs as holdout_pairs
from domain.ridge_model import fit_model, predict_many

MIN_SLOT = timedelta(seconds=10)
MAX_SLOT = timedelta(hours=8)


class ProgramRequest(Gesture):
    code: Ref
    channel_code: Ref
    starts_at: AwareDatetime
    ends_at: AwareDatetime


class ScheduleRequest(BaseModel):
    programs: list[ProgramRequest] = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def _shape(self):
        seen = set()
        for program in self.programs:
            if program.code in seen:
                raise ValueError("program codes must be unique within an order")
            seen.add(program.code)
            if not MIN_SLOT <= program.ends_at - program.starts_at <= MAX_SLOT:
                raise ValueError("each program must last ten seconds to eight hours")
        return self


def idempotency_key(key: str | None = Header(default=None, alias="Idempotency-Key")) -> str:
    if not key or not key.strip():
        raise DomainError(400, "Idempotency-Key header is required for booking orders")
    key = key.strip()
    if not 8 <= len(key) <= 128:
        raise DomainError(400, "Idempotency-Key must be 8 to 128 characters")
    return key


def _candidate_blocker(conn, show, program):
    return conn.execute(
        "SELECT code FROM input_allocations "
        "WHERE broadcast_code=%s AND channel_code=%s AND starts_at<%s AND ends_at>%s "
        "ORDER BY starts_at LIMIT 1",
        (show, program.channel_code, program.ends_at, program.starts_at),
    ).fetchone()


def book(conn, show, body, key, actor):
    broadcast(conn, show)
    serialized = body.model_dump(mode="json")

    existing = conn.execute(
        "SELECT status, response, request_body FROM schedule_orders "
        "WHERE idempotency_key=%s FOR UPDATE", (key,)
    ).fetchone()
    if existing is not None:
        if existing["status"] == "completed":
            if existing["request_body"] != serialized:
                raise DomainError(
                    422,
                    "Idempotency-Key was already used with a different request body; "
                    "retry the original order instead of reusing the key",
                )
            return existing["response"]
        raise DomainError(409, "The same booking order is still being processed")

    conn.execute(
        "INSERT INTO schedule_orders(idempotency_key,broadcast_code,request_body,status,created_by) "
        "VALUES (%s,%s,%s,'processing',%s)",
        (key, show, Jsonb(serialized), actor),
    )

    # Serialize directors that touch the same sockets; the gist exclusion is
    # the durable backstop behind these row locks.
    channels = {program.channel_code for program in body.programs}
    limits = {}
    for channel_code in sorted(channels):
        limits[channel_code] = conn.execute(
            "SELECT * FROM mixer_inputs WHERE broadcast_code=%s AND code=%s FOR UPDATE",
            (show, channel_code),
        ).fetchone()
        if limits[channel_code] is None:
            raise DomainError(404, f"Mixer socket {channel_code} not found")

    training, digest = history(conn)
    holdout = holdout_pairs(conn)
    fitted = fit_model(training)
    predictions = predict_many(fitted, [p.model_dump() for p in body.programs])
    by_code = {program.code: program for program in body.programs}

    evaluated = []
    for program, (gain, delay) in zip(body.programs, predictions):
        ceiling = limits[program.channel_code]
        entry = {
            "program_code": program.code,
            "channel_code": program.channel_code,
            "socket_ref": ceiling["socket_ref"],
            "starts_at": program.model_dump(mode="json")["starts_at"],
            "ends_at": program.model_dump(mode="json")["ends_at"],
            "gesture": program.model_dump(mode="json"),
            "predicted_gain_db": gain,
            "predicted_delay_ms": delay,
            "selected": False,
            "risk": None,
            "rejection_reason": None,
        }
        if gain > ceiling["max_gain_db"] or delay > ceiling["max_delay_ms"]:
            entry["rejection_reason"] = (
                f"estimated gain {gain:.2f} dB / delay {delay:.0f} ms exceeds socket ceiling "
                f"{ceiling['max_gain_db']} dB / {ceiling['max_delay_ms']} ms"
            )
            evaluated.append(entry)
            continue
        blocker = _candidate_blocker(conn, show, program)
        if blocker is not None:
            entry["rejection_reason"] = f"blocked by existing reservation {blocker['code']}"
            evaluated.append(entry)
            continue
        entry["risk"] = risk.assess(
            fitted, holdout, (gain, delay), ceiling
        )
        evaluated.append(entry)

    eligible = [e for e in evaluated if e["rejection_reason"] is None]
    # Maximum non-overlapping subset per socket: earliest finish time first.
    eligible.sort(
        key=lambda e: (
            by_code[e["program_code"]].ends_at,
            by_code[e["program_code"]].starts_at,
            e["program_code"],
        )
    )
    last_end: dict[str, object] = {}
    for entry in eligible:
        program = by_code[entry["program_code"]]
        socket = entry["channel_code"]
        if socket in last_end and last_end[socket] > program.starts_at:
            entry["rejection_reason"] = "not chosen: overlaps a higher-priority earlier-finishing program"
            continue
        entry["selected"] = True
        last_end[socket] = program.ends_at

    chosen = [e for e in evaluated if e["selected"]]
    if chosen:
        with conn.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO input_allocations"
                "(code,broadcast_code,channel_code,performer_ref,starts_at,ends_at,order_key) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                [
                    (
                        e["program_code"], show, e["channel_code"], e["program_code"],
                        by_code[e["program_code"]].starts_at,
                        by_code[e["program_code"]].ends_at, key,
                    )
                    for e in chosen
                ],
            )

    risks = [e["risk"]["exceedance_probability"] for e in chosen]
    response = {
        "order_key": key,
        "broadcast_code": show,
        "training_digest": digest,
        "scheduled_count": len(chosen),
        "max_exceedance_probability": max(risks) if risks else None,
        "scheduled": chosen,
        "not_scheduled": [e for e in evaluated if not e["selected"]],
    }
    conn.execute(
        "UPDATE schedule_orders SET status='completed', response=%s, completed_at=now() "
        "WHERE idempotency_key=%s",
        (Jsonb(response), key),
    )
    return response


def receipt(conn, key):
    row = conn.execute(
        "SELECT status, response FROM schedule_orders WHERE idempotency_key=%s", (key,)
    ).fetchone()
    if row is None:
        raise DomainError(404, "Scheduling order not found")
    if row["status"] != "completed":
        raise DomainError(409, "Scheduling order is still being processed")
    return row["response"]
