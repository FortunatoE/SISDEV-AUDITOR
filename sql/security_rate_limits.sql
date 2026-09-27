BEGIN;

CREATE TABLE IF NOT EXISTS api_rate_events (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES app_users(id),
    endpoint TEXT NOT NULL,
    ip_address TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS api_rate_events_user_endpoint_idx
    ON api_rate_events(user_id, endpoint, created_at);

COMMIT;
