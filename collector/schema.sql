CREATE TABLE IF NOT EXISTS daily_reports (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  received_at TEXT,
  install_id TEXT,
  app_version TEXT,
  gpu TEXT,
  gpu_vendor TEXT,
  backend TEXT,
  payload TEXT
);
