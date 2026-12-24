-- 框幅测区的人工排除曝光。只记编号，不改原始航片。
CREATE TABLE IF NOT EXISTS frame_shot_exclusions (
  input_dir TEXT PRIMARY KEY,
  shot_indexes JSONB NOT NULL DEFAULT '[]'::jsonb,
  updated_by INTEGER REFERENCES users(id),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
