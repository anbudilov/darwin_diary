-- Исходные сообщения из Telegram (текст или расшифровка голосового) — первоисточник дневника.
CREATE TABLE source_messages (
    id              bigserial PRIMARY KEY,
    chat_id         bigint      NOT NULL,
    tg_message_id   bigint      NOT NULL,
    author_id       bigint      NOT NULL,
    author_name     text        NOT NULL,
    kind            text        NOT NULL CHECK (kind IN ('text', 'voice')),
    text            text,
    sent_at         timestamptz NOT NULL,
    edited_at       timestamptz,
    clarification   text,
    processed_at    timestamptz,
    created_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (chat_id, tg_message_id)
);

-- Какие ответы бота относятся к какому исходному сообщению (для исправлений ответом на подтверждение).
CREATE TABLE bot_replies (
    chat_id            bigint NOT NULL,
    bot_message_id     bigint NOT NULL,
    source_message_id  bigint NOT NULL REFERENCES source_messages (id),
    PRIMARY KEY (chat_id, bot_message_id)
);

-- План питания. Действует последняя активная версия с valid_from <= момента.
CREATE TABLE plan_versions (
    id               bigserial PRIMARY KEY,
    status           text        NOT NULL CHECK (status IN ('draft', 'active', 'discarded')),
    valid_from       timestamptz NOT NULL,
    general_notes    text,
    source_text      text        NOT NULL,
    created_by_id    bigint      NOT NULL,
    created_by_name  text        NOT NULL,
    created_at       timestamptz NOT NULL DEFAULT now(),
    activated_at     timestamptz
);
CREATE INDEX plan_versions_active_idx ON plan_versions (valid_from) WHERE status = 'active';

CREATE TABLE plan_items (
    id               bigserial PRIMARY KEY,
    plan_version_id  bigint  NOT NULL REFERENCES plan_versions (id) ON DELETE CASCADE,
    kind             text    NOT NULL CHECK (kind IN ('food', 'treat', 'medication', 'supplement', 'restriction')),
    name             text    NOT NULL,
    amount_value     numeric CHECK (amount_value >= 0),
    amount_unit      text,
    per              text    CHECK (per IN ('serving', 'day')),
    times_per_day    integer CHECK (times_per_day > 0),
    schedule         text,
    notes            text
);

-- Фактические события. Отсутствие события не означает отсутствие симптома;
-- явное «не было» хранится как present = false.
CREATE TABLE events (
    id                 bigserial PRIMARY KEY,
    source_message_id  bigint      NOT NULL REFERENCES source_messages (id),
    author_id          bigint      NOT NULL,
    author_name        text        NOT NULL,
    category           text        NOT NULL CHECK (category IN (
                           'feeding', 'treat', 'water', 'stool', 'gas', 'vomit',
                           'appetite', 'behavior', 'medication', 'other')),
    occurred_at        timestamptz NOT NULL,
    time_approximate   boolean     NOT NULL DEFAULT false,
    present            boolean     NOT NULL DEFAULT true,
    item               text,
    plan_item_id       bigint      REFERENCES plan_items (id),
    amount_value       numeric     CHECK (amount_value >= 0),
    amount_unit        text,
    amount_text        text,
    eaten_fraction     numeric     CHECK (eaten_fraction BETWEEN 0 AND 1),
    stool_consistency  text        CHECK (stool_consistency IN ('liquid', 'soft', 'formed', 'hard')),
    appetite_level     text        CHECK (appetite_level IN ('none', 'reduced', 'normal', 'increased')),
    details            text,
    source_quote       text,
    created_at         timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz,
    deleted_at         timestamptz
);
CREATE INDEX events_occurred_idx ON events (occurred_at) WHERE deleted_at IS NULL;
CREATE INDEX events_source_idx ON events (source_message_id);

-- История исправлений: кто, когда и через какое сообщение поменял запись.
CREATE TABLE event_revisions (
    id                 bigserial PRIMARY KEY,
    event_id           bigint      NOT NULL REFERENCES events (id),
    change_kind        text        NOT NULL CHECK (change_kind IN ('update', 'delete')),
    changed_at         timestamptz NOT NULL DEFAULT now(),
    changed_by_id      bigint      NOT NULL,
    changed_by_name    text        NOT NULL,
    via_message_id     bigint      REFERENCES source_messages (id),
    before             jsonb       NOT NULL,
    after              jsonb
);
