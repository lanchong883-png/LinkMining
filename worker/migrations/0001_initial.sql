CREATE TABLE runs (
  id TEXT PRIMARY KEY NOT NULL,
  source TEXT NOT NULL,
  config TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE jobs (
  run_id TEXT NOT NULL REFERENCES runs(id),
  id TEXT NOT NULL,
  kind TEXT NOT NULL,
  payload TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','retry','done','failed')),
  cursor INTEGER NOT NULL DEFAULT 0,
  attempts INTEGER NOT NULL DEFAULT 0,
  retry_at INTEGER NOT NULL DEFAULT 0,
  error TEXT,
  PRIMARY KEY (run_id, id)
);
CREATE INDEX jobs_due ON jobs(run_id, state, retry_at, kind, id);
CREATE TABLE applied_batches (
  run_id TEXT NOT NULL,
  job_id TEXT NOT NULL,
  batch_id TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  expected_cursor INTEGER NOT NULL,
  expected_attempts INTEGER NOT NULL,
  PRIMARY KEY (run_id, job_id, batch_id),
  FOREIGN KEY (run_id, job_id) REFERENCES jobs(run_id, id)
);

CREATE TABLE sources (
  id TEXT PRIMARY KEY NOT NULL,
  channel TEXT NOT NULL,
  url TEXT NOT NULL,
  metadata TEXT NOT NULL
);
CREATE INDEX source_channel ON sources(channel, id);
CREATE TABLE discoveries (
  run_id TEXT NOT NULL REFERENCES runs(id),
  source_id TEXT NOT NULL REFERENCES sources(id),
  query TEXT NOT NULL,
  position INTEGER NOT NULL,
  title TEXT,
  snippet TEXT,
  observed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (run_id, query, source_id)
);
CREATE TABLE blobs (
  hash TEXT PRIMARY KEY NOT NULL,
  size INTEGER NOT NULL
);
CREATE TABLE assets (
  id TEXT PRIMARY KEY NOT NULL,
  source_id TEXT NOT NULL REFERENCES sources(id),
  blob_hash TEXT NOT NULL REFERENCES blobs(hash),
  identity TEXT NOT NULL,
  requested_url TEXT NOT NULL,
  final_url TEXT NOT NULL,
  format TEXT NOT NULL,
  license TEXT,
  UNIQUE (source_id, identity, blob_hash)
);
CREATE TABLE asset_observations (
  run_id TEXT NOT NULL REFERENCES runs(id),
  asset_id TEXT NOT NULL REFERENCES assets(id),
  commit_sha TEXT,
  observed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (run_id, asset_id)
);
CREATE TABLE records (
  id TEXT PRIMARY KEY NOT NULL,
  asset_id TEXT NOT NULL REFERENCES assets(id),
  version TEXT NOT NULL,
  locator TEXT NOT NULL,
  original TEXT NOT NULL,
  issue TEXT,
  UNIQUE (asset_id, version, locator)
);
CREATE TABLE domains (hostname TEXT PRIMARY KEY NOT NULL, website_url TEXT NOT NULL);
CREATE TABLE resources (
  id TEXT PRIMARY KEY NOT NULL,
  hostname TEXT NOT NULL REFERENCES domains(hostname),
  category TEXT NOT NULL,
  website_url TEXT NOT NULL,
  submission_url TEXT,
  source_page_url TEXT,
  target_url TEXT,
  status TEXT NOT NULL DEFAULT 'initial'
);
CREATE INDEX resource_host ON resources(hostname, id);
CREATE INDEX resource_category ON resources(category, id);
CREATE TABLE resource_sources (
  resource_id TEXT NOT NULL REFERENCES resources(id),
  record_id TEXT NOT NULL REFERENCES records(id),
  claims TEXT NOT NULL,
  PRIMARY KEY (resource_id, record_id)
);
CREATE INDEX rs_record ON resource_sources(record_id);

CREATE TRIGGER check_batch_progress BEFORE INSERT ON applied_batches
WHEN NOT EXISTS (
  SELECT 1 FROM jobs
  WHERE run_id = NEW.run_id AND id = NEW.job_id
    AND cursor = NEW.expected_cursor AND attempts = NEW.expected_attempts
    AND state IN ('pending', 'retry') AND retry_at <= unixepoch()
)
BEGIN
  SELECT RAISE(ABORT, 'job checkpoint changed');
END;
