-- Applied at every startup, so every statement must be safe to run again.

CREATE TABLE IF NOT EXISTS users (
    id            UUID PRIMARY KEY,
    role          TEXT NOT NULL CHECK (role IN ('customer', 'restaurant', 'rider', 'admin')),
    name          TEXT NOT NULL,
    email         TEXT UNIQUE,          -- NULL for users made by the eval hook
    password_hash TEXT,
    lat           DOUBLE PRECISION,     -- where a restaurant or customer is
    lng           DOUBLE PRECISION,
    capacity      INT NOT NULL DEFAULT 2 CHECK (capacity > 0),  -- riders only
    -- Riders only: orders being carried plus offers awaiting an answer.
    load          INT NOT NULL DEFAULT 0,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- Last line of defence: the database refuses to overload a rider.
    CHECK (load >= 0 AND load <= capacity)
);

CREATE TABLE IF NOT EXISTS orders (
    id              UUID PRIMARY KEY,
    customer_id     UUID NOT NULL REFERENCES users(id),
    restaurant_id   UUID NOT NULL REFERENCES users(id),
    rider_id        UUID REFERENCES users(id),
    status          TEXT NOT NULL DEFAULT 'PLACED' CHECK (status IN
                      ('PLACED', 'ACCEPTED', 'READY', 'PICKED_UP', 'DELIVERED', 'CANCELLED')),
    payment_status  TEXT NOT NULL DEFAULT 'PENDING' CHECK (payment_status IN
                      ('PENDING', 'PAID', 'REFUND_DUE')),
    items           JSONB NOT NULL,
    total           NUMERIC(12, 2) NOT NULL CHECK (total >= 0),
    drop_lat        DOUBLE PRECISION,
    drop_lng        DOUBLE PRECISION,
    idempotency_key TEXT NOT NULL,
    request_hash    TEXT NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- The database, not the application, guarantees one order per key.
    UNIQUE (customer_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS orders_rider_active_idx ON orders (rider_id)
    WHERE status IN ('READY', 'PICKED_UP');
CREATE INDEX IF NOT EXISTS orders_open_idx ON orders (created_at)
    WHERE status NOT IN ('DELIVERED', 'CANCELLED');

-- History of every status change: feeds support answers and delay reasons.
CREATE TABLE IF NOT EXISTS order_events (
    id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_id   UUID NOT NULL REFERENCES orders(id),
    status     TEXT NOT NULL,
    actor_id   UUID,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS order_events_order_idx ON order_events (order_id, id);

-- One row per webhook event. The primary key makes a repeat delivery harmless.
CREATE TABLE IF NOT EXISTS payment_events (
    id          TEXT PRIMARY KEY,
    order_id    UUID NOT NULL REFERENCES orders(id),
    amount      NUMERIC(12, 2) NOT NULL,
    received_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS offers (
    id         UUID PRIMARY KEY,
    order_id   UUID NOT NULL REFERENCES orders(id),
    rider_id   UUID NOT NULL REFERENCES users(id),
    status     TEXT NOT NULL DEFAULT 'PENDING'
                 CHECK (status IN ('PENDING', 'ACCEPTED', 'EXPIRED', 'CANCELLED')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL
);
-- An order can have only one live or accepted offer, so it can never have two riders.
CREATE UNIQUE INDEX IF NOT EXISTS offers_one_live_idx ON offers (order_id)
    WHERE status IN ('PENDING', 'ACCEPTED');
CREATE INDEX IF NOT EXISTS offers_order_idx ON offers (order_id);
CREATE INDEX IF NOT EXISTS offers_rider_idx ON offers (rider_id) WHERE status = 'PENDING';

-- The dispatch queue: one row per order that still needs a rider.
CREATE TABLE IF NOT EXISTS dispatch_jobs (
    order_id UUID PRIMARY KEY REFERENCES orders(id),
    run_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    waiting  BOOLEAN NOT NULL DEFAULT false   -- true when no free rider was found
);
CREATE INDEX IF NOT EXISTS dispatch_jobs_run_idx ON dispatch_jobs (run_at);
