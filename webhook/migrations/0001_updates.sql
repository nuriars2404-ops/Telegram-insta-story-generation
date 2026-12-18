-- Cola de updates de Telegram recibidos por webhook (sustituye a getUpdates).
CREATE TABLE IF NOT EXISTS updates (
  update_id INTEGER PRIMARY KEY,
  body TEXT NOT NULL,
  received_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_updates_received ON updates (received_at);
