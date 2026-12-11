-- Напоминания о разовых/периодических процедурах и лекарствах (например, таблетка от клещей раз в N недель).
CREATE TABLE reminders (
    id                 bigserial PRIMARY KEY,
    item               text        NOT NULL,
    due_date           date        NOT NULL,
    note               text,
    status             text        NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'done', 'cancelled')),
    created_by_id      bigint      NOT NULL,
    created_by_name    text        NOT NULL,
    source_message_id  bigint      REFERENCES source_messages (id),
    created_at         timestamptz NOT NULL DEFAULT now(),
    last_notified_at   timestamptz,
    notify_count       integer     NOT NULL DEFAULT 0,
    closed_at          timestamptz,
    closed_by_name     text,
    closed_event_id    bigint      REFERENCES events (id)
);
CREATE INDEX reminders_pending_idx ON reminders (due_date) WHERE status = 'pending';
