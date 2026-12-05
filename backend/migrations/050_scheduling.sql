CREATE EXTENSION IF NOT EXISTS btree_gist;

-- Paired field measurements that never join the expert Ridge fitting set.
CREATE TABLE measured_pairs (
    code text PRIMARY KEY,
    travel float NOT NULL CHECK (travel BETWEEN 0 AND 1),
    gesture_ms int NOT NULL CHECK (gesture_ms BETWEEN 100 AND 2000),
    holds int NOT NULL CHECK (holds BETWEEN 0 AND 8),
    approach float NOT NULL CHECK (approach BETWEEN -1 AND 1),
    gain_db float NOT NULL,
    delay_ms float NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT now()
);

-- Idempotent batch scheduling orders; the stored response is replayed on retries.
CREATE TABLE schedule_orders (
    idempotency_key text PRIMARY KEY,
    broadcast_code text NOT NULL REFERENCES broadcasts(code),
    request_body jsonb NOT NULL,
    status text NOT NULL CHECK (status IN ('processing', 'completed')),
    response jsonb,
    created_by text NOT NULL REFERENCES users(username),
    created_at timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz,
    CHECK (status <> 'completed' OR response IS NOT NULL)
);

-- Batch-created allocations remember the order that owns the microphone hold.
ALTER TABLE input_allocations ADD COLUMN order_key text;
ALTER TABLE input_allocations
    ADD CONSTRAINT input_allocations_order_fk
    FOREIGN KEY (order_key) REFERENCES schedule_orders(idempotency_key);

-- Final defence: the same physical socket can never hold two overlapping
-- half-open windows, even when two directors commit at the same instant.
ALTER TABLE input_allocations
    ADD CONSTRAINT input_allocations_no_overlap
    EXCLUDE USING gist (
        broadcast_code WITH =,
        channel_code WITH =,
        tstzrange(starts_at, ends_at, '[)') WITH &&
    );
