-- Последний день курса для лекарств и добавок (включительно); NULL — бессрочно.
ALTER TABLE plan_items ADD COLUMN course_end date;

-- Сообщения, загруженные из экспорта истории Telegram (можно откатить импорт целиком).
ALTER TABLE source_messages ADD COLUMN imported_at timestamptz;
