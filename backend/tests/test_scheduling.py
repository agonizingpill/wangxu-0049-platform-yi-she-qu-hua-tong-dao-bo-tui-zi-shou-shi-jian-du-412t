from conftest import gesture, seed_experts, seed_holdouts

BASE = "2030-01-01T10:00:00+00:00"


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


# --------------------------------------------------------------------- guards

def test_requires_idempotency_header(client, operator):
    r = client.post(
        "/broadcasts/QUAY-LIVE/schedule",
        headers=operator,
        json=order(program("PRG-01", "CH-01", 0, 10)),
    )
    assert r.status_code == 400
    assert "Idempotency-Key" in r.json()["detail"]


def test_viewer_cannot_book(client, viewer):
    r = client.post(
        "/broadcasts/QUAY-LIVE/schedule",
        headers={**viewer, "Idempotency-Key": "key-viewer-0001"},
        json=order(program("PRG-01", "CH-01", 0, 10)),
    )
    assert r.status_code == 403


def test_unknown_socket_rejected(client, operator):
    r = client.post(
        "/broadcasts/QUAY-LIVE/schedule",
        headers={**operator, "Idempotency-Key": "key-bad-socket-1"},
        json=order(program("PRG-01", "CH-99", 0, 10)),
    )
    assert r.status_code == 404


def test_risk_needs_holdout_measurements(client, admin, operator):
    seed_experts(client, admin)  # expert fit must exist before holdout is consulted
    r = client.post(
        "/broadcasts/QUAY-LIVE/schedule",
        headers={**operator, "Idempotency-Key": "key-no-holdout-1"},
        json=order(program("PRG-01", "CH-01", 0, 10)),
    )
    assert r.status_code == 409
    assert "paired field measurements" in r.json()["detail"]


# ------------------------------------------------------------------ main flow

def test_book_eligible_and_reject_over_limit(client, admin, operator):
    seed_experts(client, admin)
    seed_holdouts(client, admin)
    body = order(
        program("SAFE-1", "CH-01", 0, 10),                                  # fits
        program("HOT-1", "CH-01", 20, 30, travel=.95, ms=1500, holds=4, approach=.5),
    )
    r = client.post(
        "/broadcasts/QUAY-LIVE/schedule",
        headers={**operator, "Idempotency-Key": "key-main-0001"},
        json=body,
    )
    assert r.status_code == 201, r.text
    data = r.json()
    assert data["scheduled_count"] == 1
    assert [p["program_code"] for p in data["scheduled"]] == ["SAFE-1"]
    assert data["max_exceedance_probability"] is not None
    safe = data["scheduled"][0]
    # Both point estimates are inside the CH-01 ceiling and risk is reported.
    assert safe["predicted_gain_db"] <= 6
    assert safe["predicted_delay_ms"] <= 350
    assert 0.0 <= safe["risk"]["exceedance_probability"] <= 1.0
    assert safe["risk"]["holdout_rows"] == 8
    hot = data["not_scheduled"][0]
    assert hot["program_code"] == "HOT-1"
    assert "exceeds socket ceiling" in hot["rejection_reason"]
    assert hot["risk"] is None


def test_both_metrics_must_fit_independent_ceiling(client, admin, operator):
    seed_experts(client, admin)
    seed_holdouts(client, admin)
    # mid gesture fits CH-01 but crosses CH-02's tighter 2dB / 220ms ceiling.
    body = order(program("MID-1", "CH-02", 0, 10, travel=.4, ms=700, holds=2))
    r = client.post(
        "/broadcasts/QUAY-LIVE/schedule",
        headers={**operator, "Idempotency-Key": "key-ceiling-01"},
        json=body,
    )
    assert r.status_code == 201
    data = r.json()
    assert data["scheduled_count"] == 0
    assert "exceeds socket ceiling" in data["not_scheduled"][0]["rejection_reason"]


def test_greedy_picks_maximum_non_overlapping_and_always_one(client, admin, operator):
    seed_experts(client, admin)
    seed_holdouts(client, admin)
    # Naive earliest-start would keep LONG alone (0-30) and stop. Earliest
    # finish picks SHORT (0-10), then MID (10-20), then TAIL (20-30): three
    # disjoint windows, proving the cardinality-maximizing choice.
    body = order(
        program("LONG", "CH-01", 0, 30),
        program("SHORT", "CH-01", 0, 10),
        program("MID", "CH-01", 10, 20),
        program("TAIL", "CH-01", 20, 30),
    )
    r = client.post(
        "/broadcasts/QUAY-LIVE/schedule",
        headers={**operator, "Idempotency-Key": "key-greedy-001"},
        json=body,
    )
    assert r.status_code == 201, r.text
    picked = sorted(p["program_code"] for p in r.json()["scheduled"])
    assert picked == ["MID", "SHORT", "TAIL"]
    dropped = {p["program_code"]: p["rejection_reason"] for p in r.json()["not_scheduled"]}
    assert "overlaps" in dropped["LONG"]


def test_existing_reservations_are_never_moved(client, admin, operator):
    seed_experts(client, admin)
    seed_holdouts(client, admin)
    # A pre-existing, immovable reservation on CH-01 10:05-10:15.
    booked = client.post(
        "/broadcasts/QUAY-LIVE/channels/CH-01/allocations",
        headers=operator,
        json={
            "code": "FIXED-1", "performer_ref": "PERM-FIXED",
            "starts_at": "2030-01-01T10:05:00+00:00",
            "ends_at": "2030-01-01T10:15:00+00:00",
        },
    )
    assert booked.status_code == 201
    body = order(
        program("CLASH", "CH-01", 0, 12),     # collides with FIXED-1
        program("LATER", "CH-01", 15, 25),    # free window -> still books one
    )
    r = client.post(
        "/broadcasts/QUAY-LIVE/schedule",
        headers={**operator, "Idempotency-Key": "key-fixed-0001"},
        json=body,
    )
    assert r.status_code == 201, r.text
    data = r.json()
    assert [p["program_code"] for p in data["scheduled"]] == ["LATER"]
    clash = data["not_scheduled"][0]
    assert clash["program_code"] == "CLASH"
    assert "FIXED-1" in clash["rejection_reason"]


def test_two_sockets_schedule_independently(client, admin, operator):
    seed_experts(client, admin)
    seed_holdouts(client, admin)
    body = order(
        program("ONE", "CH-01", 0, 10, travel=.1, ms=300, holds=0),
        program("TWO", "CH-02", 0, 10, travel=.1, ms=300, holds=0),
    )
    r = client.post(
        "/broadcasts/QUAY-LIVE/schedule",
        headers={**operator, "Idempotency-Key": "key-two-socket"},
        json=body,
    )
    assert r.status_code == 201, r.text
    assert r.json()["scheduled_count"] == 2


def test_booking_persists_allocations_and_receipt(client, admin, operator, viewer):
    seed_experts(client, admin)
    seed_holdouts(client, admin)
    headers = {**operator, "Idempotency-Key": "key-persist-01"}
    r = client.post(
        "/broadcasts/QUAY-LIVE/schedule",
        headers=headers,
        json=order(program("KEEP-1", "CH-01", 0, 10)),
    )
    assert r.status_code == 201
    alloc = client.get(
        "/broadcasts/QUAY-LIVE/channels/CH-01/allocations", headers=viewer
    )
    assert alloc.status_code == 200
    codes = [a["code"] for a in alloc.json()["allocations"]]
    assert "KEEP-1" in codes

    receipt = client.get("/schedule-orders/key-persist-01", headers=operator)
    assert receipt.status_code == 200
    assert receipt.json()["order_key"] == "key-persist-01"
    assert receipt.json()["scheduled_count"] == 1
