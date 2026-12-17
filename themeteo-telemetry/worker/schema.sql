-- TheMeteo Telemetry — Schéma Cloudflare D1 (SQLite)

CREATE TABLE IF NOT EXISTS server_state (
    server_id TEXT PRIMARY KEY,
    last_seen_ts INTEGER NOT NULL,
    last_seen_utc TEXT NOT NULL,
    raw_status TEXT NOT NULL,
    last_event TEXT NOT NULL,
    planned_wake_ts INTEGER,
    planned_wake_utc TEXT,
    is_snooze INTEGER NOT NULL DEFAULT 0,
    sleep_reason TEXT,
    sleep_hw_label TEXT,
    next_run_label TEXT,
    uptime_sec REAL,
    payload_json TEXT NOT NULL,
    updated_at_ts INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS heartbeats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    server_id TEXT NOT NULL,
    ts INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    status TEXT NOT NULL,
    is_snooze INTEGER NOT NULL DEFAULT 0,
    planned_wake_ts INTEGER,
    cpu_percent REAL,
    cpu_temp_c REAL,
    nvme_temp_c REAL,
    power_limit_w REAL,
    actual_power_w REAL,
    cpu_freq_avg_ghz REAL,
    ram_used_gb REAL,
    ram_total_gb REAL,
    ram_percent REAL,
    tmpfs_themeteo_mb REAL,
    net_rx_mbps REAL,
    net_tx_mbps REAL,
    block_reason TEXT
);

CREATE INDEX IF NOT EXISTS idx_heartbeats_server_ts
    ON heartbeats (server_id, ts DESC);

CREATE TABLE IF NOT EXISTS pipeline_runs (
    run_id TEXT PRIMARY KEY,
    server_id TEXT NOT NULL,
    started_ts INTEGER NOT NULL,
    started_utc TEXT NOT NULL,
    finished_ts INTEGER NOT NULL,
    finished_utc TEXT NOT NULL,
    duration_sec REAL NOT NULL,
    status TEXT NOT NULL,
    error_message TEXT,
    models_json TEXT NOT NULL,
    steps_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_pipeline_runs_server_finished
    ON pipeline_runs (server_id, finished_ts DESC);

CREATE TABLE IF NOT EXISTS sleep_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    server_id TEXT NOT NULL,
    ts INTEGER NOT NULL,
    ts_utc TEXT NOT NULL,
    event_type TEXT NOT NULL,
    sleep_hw_mode TEXT,
    sleep_hw_label TEXT,
    is_snooze INTEGER NOT NULL DEFAULT 0,
    planned_wake_ts INTEGER,
    actual_sleep_sec REAL,
    next_run_label TEXT,
    reason TEXT
);

CREATE INDEX IF NOT EXISTS idx_sleep_events_server_ts
    ON sleep_events (server_id, ts DESC);

CREATE TABLE IF NOT EXISTS error_logs (
    log_id TEXT PRIMARY KEY,
    server_id TEXT NOT NULL,
    ts INTEGER NOT NULL,
    ts_utc TEXT NOT NULL,
    level TEXT NOT NULL,
    source TEXT NOT NULL,
    message TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_error_logs_server_ts
    ON error_logs (server_id, ts DESC);

CREATE TABLE IF NOT EXISTS remote_commands (
    cmd_id TEXT PRIMARY KEY,
    server_id TEXT NOT NULL,
    action TEXT NOT NULL,
    target_ref TEXT,
    force INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    created_ts INTEGER NOT NULL,
    created_utc TEXT NOT NULL,
    expires_ts INTEGER NOT NULL,
    claimed_ts INTEGER,
    finished_ts INTEGER,
    requested_by TEXT,
    old_commit TEXT,
    new_commit TEXT,
    result_message TEXT,
    output_log TEXT
);

CREATE INDEX IF NOT EXISTS idx_remote_commands_server_status
    ON remote_commands (server_id, status, created_ts ASC);
