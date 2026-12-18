-- Chats que pidieron "Revisar ofertas ahora" desde Control revisa y
-- esperan el resultado (GitHub Actions avisa vía POST /notify).
CREATE TABLE IF NOT EXISTS pending_notify (
  chat_id INTEGER PRIMARY KEY,
  requested_at INTEGER NOT NULL
);
