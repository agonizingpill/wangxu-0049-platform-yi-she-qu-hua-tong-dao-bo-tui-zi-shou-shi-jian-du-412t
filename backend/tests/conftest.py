import sys
import threading

import pytest

sys.path.insert(0, "/tmp/httpxinst")

from starlette.testclient import TestClient  # noqa: E402

from core.bootstrap import migrate  # noqa: E402
from core.db import transaction  # noqa: E402
from core.passwords import encode_password  # noqa: E402
from main import app  # noqa: E402

TABLES = (
    "ready_handovers", "handover_observations", "handovers", "gesture_fits",
    "input_allocations", "schedule_orders", "measured_pairs", "known_gestures",
    "mixer_inputs", "broadcasts", "audit_events", "jobs", "users",
)


@pytest.fixture(scope="session", autouse=True)
def _schema():
    migrate()


@pytest.fixture(autouse=True)
def _clean():
    with transaction() as conn:
        for table in TABLES:
            conn.execute(f"TRUNCATE TABLE {table} RESTART IDENTITY CASCADE")
        conn.execute(
            "INSERT INTO users(username,password,role) VALUES "
            "('admin',%s,'admin'),('operator',%s,'operator'),('viewer',%s,'viewer')",
            (encode_password("pw-admin"), encode_password("pw-op"), encode_password("pw-view")),
        )
        conn.execute(
            "INSERT INTO broadcasts VALUES ('QUAY-LIVE','冬场彩排'),('QUAY-TEST','测试场')"
        )
        # Two sockets with independent, deliberately different ceilings.
        conn.execute(
            "INSERT INTO mixer_inputs VALUES "
            "('QUAY-LIVE','CH-01','SOCKET-Q1',6,350),"
            "('QUAY-LIVE','CH-02','SOCKET-Q2',2,220)"
        )
    yield


@pytest.fixture
def client():
    # Portal-backed synchronous client; requests run on a worker thread, which
    # lets the concurrency tests exercise real simultaneous transactions.
    c = TestClient(app)
    yield c


def login(client, username, password):
    r = client.post("/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


@pytest.fixture
def admin(client):
    return login(client, "admin", "pw-admin")


@pytest.fixture
def operator(client):
    return login(client, "operator", "pw-op")


@pytest.fixture
def viewer(client):
    return login(client, "viewer", "pw-view")


def seed_experts(client, admin, n=48):
    # Deterministic synthetic expert rows mirroring the seed relationship.
    from random import Random
    rng = Random(4921)
    for i in range(n):
        travel, ms, holds, approach = (
            rng.uniform(.03, .96), rng.randint(120, 1450), rng.randrange(0, 5), rng.uniform(-1, 1)
        )
        gain = -5 + 16 * travel + 1.6 * approach + .2 * holds + rng.uniform(-.2, .2)
        delay = 30 + .23 * ms + 30 * holds + 15 * travel + rng.uniform(-4, 4)
        r = client.post("/known-gestures", headers=admin, json={
            "code": f"EXPERT-{i:03}", "travel": round(travel, 4), "gesture_ms": ms,
            "holds": holds, "approach": round(approach, 4),
            "gain_db": round(gain, 3), "delay_ms": round(delay, 2),
        })
        assert r.status_code == 201, r.text


def seed_holdouts(client, admin, codes=("HOLD",), noisy=0.0):
    # Mild, centered gestures whose measurements track the expert relationship.
    for prefix in codes:
        for i in range(8):
            travel = 0.2 + 0.02 * i
            ms = 400 + 20 * i
            holds = i % 3
            approach = 0.0
            gain = -5 + 16 * travel + 1.6 * approach + .2 * holds + noisy
            delay = 30 + .23 * ms + 30 * holds + 15 * travel
            r = client.post("/measured-pairs", headers=admin, json={
                "code": f"{prefix}-{i:02}", "travel": round(travel, 4), "gesture_ms": ms,
                "holds": holds, "approach": approach,
                "gain_db": round(gain, 3), "delay_ms": round(delay, 2),
            })
            assert r.status_code == 201, r.text


def gesture(travel=.2, ms=450, holds=1, approach=0.0):
    return {"travel": travel, "gesture_ms": ms, "holds": holds, "approach": approach}


class ThreadedPoster(threading.Thread):
    def __init__(self, fn):
        super().__init__()
        self.fn = fn
        self.result = None
        self.error = None

    def run(self):
        try:
            self.result = self.fn()
        except Exception as exc:  # pragma: no cover - surfaced via assert
            self.error = exc
