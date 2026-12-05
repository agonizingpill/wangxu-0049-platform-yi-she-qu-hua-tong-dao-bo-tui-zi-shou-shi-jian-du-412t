import threading

import psycopg
import pytest
from psycopg.errors import ExclusionViolation
from psycopg.rows import dict_row

from conftest import ThreadedPoster, gesture, seed_experts, seed_holdouts
from core.config import DATABASE_URL
from core.db import transaction
from domain.scheduling import book


def program(code, channel, start_min, end_min, **gest):
    return {
        "code": code,
        "channel_code": channel,
        "starts_at": f"2030-01-01T{10 + start_min // 60:02d}:{start_min % 60:02d}:00+00:00",
        "ends_at": f"2030-01-01T{10 + end_min // 60:02d}:{end_min % 60:02d}:00+00:00",
        **gesture(**gest),
    }


def order(*programs):
    return {"programs": list(programs)}


def login_local(client, username, password):
    r = client.post("/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


# ------------------------------------------------------------- idempotency

def test_retry_replays_receipt_without_double_booking(client, admin, operator):
    seed_experts(client, admin)
    seed_holdouts(client, admin)
    headers = {**operator, "Idempotency-Key": "key-idem-00001"}
    body = order(program("IDEM-1", "CH-01", 0, 10))

    first = client.post("/broadcasts/QUAY-LIVE/schedule", headers=headers, json=body)
    assert first.status_code == 201
    second = client.post("/broadcasts/QUAY-LIVE/schedule", headers=headers, json=body)
    assert second.status_code == 201
    # Replayed byte-for-byte receipt, including rejected-program explanations.
    assert first.json() == second.json()

    alloc = client.get(
        "/broadcasts/QUAY-LIVE/channels/CH-01/allocations", headers=operator
    ).json()["allocations"]
    assert [a["code"] for a in alloc].count("IDEM-1") == 1

    with transaction() as conn:
        n = conn.execute(
            "SELECT count(*) AS n FROM schedule_orders WHERE idempotency_key=%s",
            ("key-idem-00001",),
        ).fetchone()["n"]
        assert n == 1


def test_same_key_with_different_body_is_rejected(client, admin, operator):
    seed_experts(client, admin)
    seed_holdouts(client, admin)
    headers = {**operator, "Idempotency-Key": "key-idem-body-01"}
    first = client.post(
        "/broadcasts/QUAY-LIVE/schedule",
        headers=headers,
        json=order(program("BODY-1", "CH-01", 0, 10)),
    )
    assert first.status_code == 201
    reused = client.post(
        "/broadcasts/QUAY-LIVE/schedule",
        headers=headers,
        json=order(program("BODY-2", "CH-01", 0, 10)),
    )
    assert reused.status_code == 422
    assert "different request body" in reused.json()["detail"]
    # The original order is untouched and still replayable.
    replay = client.post(
        "/broadcasts/QUAY-LIVE/schedule",
        headers=headers,
        json=order(program("BODY-1", "CH-01", 0, 10)),
    )
    assert replay.status_code == 201
    assert replay.json() == first.json()


def test_retry_with_pending_candidates_still_answers_original_order(client, admin, operator):
    seed_experts(client, admin)
    seed_holdouts(client, admin)
    headers = {**operator, "Idempotency-Key": "key-idem-00002"}
    # The original order includes an over-limit program that must remain in the
    # replayed answer rather than being silently dropped on retry.
    body = order(
        program("KEPT", "CH-01", 0, 10),
        program("OVER", "CH-01", 20, 30, travel=.95, ms=1500, holds=4, approach=.5),
    )
    first = client.post("/broadcasts/QUAY-LIVE/schedule", headers=headers, json=body).json()
    second = client.post("/broadcasts/QUAY-LIVE/schedule", headers=headers, json=body).json()
    assert first == second
    assert {p["program_code"] for p in second["not_scheduled"]} == {"OVER"}


# ------------------------------------------------------------- concurrency

def test_concurrent_directors_never_double_book_the_socket(client, admin):
    """Two operators submit different orders for the identical window at once."""
    seed_experts(client, admin)
    seed_holdouts(client, admin)
    op_a = login_local(client, "operator", "pw-op")
    op_b = login_local(client, "operator", "pw-op")

    def post(headers, key, code):
        return client.post(
            "/broadcasts/QUAY-LIVE/schedule",
            headers={**headers, "Idempotency-Key": key},
            json=order(program(code, "CH-01", 0, 10)),
        )

    t1 = ThreadedPoster(lambda: post(op_a, "key-race-a-001", "RACE-A"))
    t2 = ThreadedPoster(lambda: post(op_b, "key-race-b-001", "RACE-B"))
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert t1.error is None and t2.error is None
    for t in (t1, t2):
        # A blocked order is declined gracefully (201, zero scheduled) rather
        # than silently seizing the same socket a second time.
        assert t.result.status_code == 201

    counts = sorted(t.result.json()["scheduled_count"] for t in (t1, t2))
    assert counts == [0, 1]
    reasons = [
        p["rejection_reason"]
        for t in (t1, t2) for p in t.result.json()["not_scheduled"]
    ]
    assert any("reservation" in (r or "") or "overlap" in (r or "") for r in reasons)

    alloc = client.get(
        "/broadcasts/QUAY-LIVE/channels/CH-01/allocations", headers=op_a
    ).json()["allocations"]
    assert len(alloc) == 1
    assert alloc[0]["code"] in {"RACE-A", "RACE-B"}


def test_parallel_connections_serialize_on_socket_row_lock(client, admin):
    """Real concurrent transactions on separate connections: exactly one wins."""
    seed_experts(client, admin)
    seed_holdouts(client, admin)
    barrier = threading.Barrier(2)
    outcomes = []

    def worker(key, code):
        with psycopg.connect(DATABASE_URL, row_factory=dict_row) as conn:
            with conn.transaction():
                barrier.wait()
                from domain.scheduling import ScheduleRequest
                body = ScheduleRequest.model_validate(
                    {"programs": [program(code, "CH-01", 0, 10)]}
                )
                outcomes.append(book(conn, "QUAY-LIVE", body, key, "operator"))

    t1 = threading.Thread(target=worker, args=("key-par-a-001", "PARA-A"))
    t2 = threading.Thread(target=worker, args=("key-par-b-001", "PARA-B"))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert sorted(o["scheduled_count"] for o in outcomes) == [0, 1]
    with transaction() as conn:
        rows = conn.execute(
            "SELECT code FROM input_allocations WHERE channel_code='CH-01' "
            "AND starts_at='2030-01-01 10:00:00+00'"
        ).fetchall()
    assert len(rows) == 1
    assert rows[0]["code"] in {"PARA-A", "PARA-B"}


def test_gist_exclusion_constraint_blocks_raw_overlapping_insert(client, admin, operator):
    """The durable backstop rejects an overlap even if application locks are bypassed."""
    seed_experts(client, admin)
    seed_holdouts(client, admin)
    ok = client.post(
        "/broadcasts/QUAY-LIVE/schedule",
        headers={**operator, "Idempotency-Key": "key-gist-0001"},
        json=order(program("GIST-1", "CH-02", 0, 10, travel=.1, ms=300, holds=0)),
    )
    assert ok.status_code == 201 and ok.json()["scheduled_count"] == 1

    with pytest.raises(ExclusionViolation):
        with transaction() as conn:
            conn.execute(
                "INSERT INTO input_allocations"
                "(code,broadcast_code,channel_code,performer_ref,starts_at,ends_at) "
                "VALUES ('GIST-2','QUAY-LIVE','CH-02','GIST-2',"
                "'2030-01-01T10:05:00+00:00','2030-01-01T10:15:00+00:00')"
            )


def test_concurrent_same_idempotency_key_serializes_to_one_order(client, admin):
    seed_experts(client, admin)
    seed_holdouts(client, admin)
    op_a = login_local(client, "operator", "pw-op")
    body = order(program("DUP-KEY", "CH-02", 40, 50, travel=.1, ms=300, holds=0))

    def post():
        return client.post(
            "/broadcasts/QUAY-LIVE/schedule",
            headers={**op_a, "Idempotency-Key": "key-race-same-1"},
            json=body,
        )

    t1 = ThreadedPoster(post)
    t2 = ThreadedPoster(post)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert t1.error is None and t2.error is None
    statuses = sorted((t1.result.status_code, t2.result.status_code))
    assert 201 in statuses
    assert all(s in (201, 409) for s in statuses)

    with transaction() as conn:
        n = conn.execute(
            "SELECT count(*) AS n FROM input_allocations WHERE code='DUP-KEY'"
        ).fetchone()["n"]
        assert n == 1
