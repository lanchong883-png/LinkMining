CREATE TABLE asset_validators (
  source_id TEXT NOT NULL REFERENCES sources(id),
  identity TEXT NOT NULL,
  asset_id TEXT NOT NULL REFERENCES assets(id),
  etag TEXT,
  last_modified TEXT,
  PRIMARY KEY (source_id, identity)
);
