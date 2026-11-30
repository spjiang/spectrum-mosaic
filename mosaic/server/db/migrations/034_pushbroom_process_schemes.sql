-- 推扫处理方案。和框幅的 param_profiles 分开，只保存推扫处理参数。
CREATE TABLE IF NOT EXISTS pushbroom_process_schemes (
  id UUID PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  description TEXT NOT NULL DEFAULT '',
  values JSONB NOT NULL,
  created_by INTEGER REFERENCES users(id),
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
