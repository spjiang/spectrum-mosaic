-- 架次逻辑删除：只从列表隐藏，不删磁盘上的原始数据。再次核对同一路径时删掉这条记录。
CREATE TABLE IF NOT EXISTS pushbroom_flight_hides (
  input_dir TEXT PRIMARY KEY,
  deleted_by INTEGER REFERENCES users(id),
  deleted_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
