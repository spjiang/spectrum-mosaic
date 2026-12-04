-- 推扫安装配置的递增编号。主键仍是 UUID，页面和任务记录用这个序号。
CREATE SEQUENCE IF NOT EXISTS pushbroom_mount_profiles_seq;

ALTER TABLE pushbroom_mount_profiles ADD COLUMN IF NOT EXISTS seq INTEGER;

WITH numbered AS (
  SELECT id, ROW_NUMBER() OVER (ORDER BY created_at ASC, effective_from ASC, name ASC) AS n
  FROM pushbroom_mount_profiles
  WHERE seq IS NULL
)
UPDATE pushbroom_mount_profiles AS s
SET seq = numbered.n
FROM numbered
WHERE s.id = numbered.id;

SELECT setval(
  'pushbroom_mount_profiles_seq',
  GREATEST(COALESCE((SELECT MAX(seq) FROM pushbroom_mount_profiles), 1), 1),
  (SELECT MAX(seq) FROM pushbroom_mount_profiles) IS NOT NULL
);

ALTER TABLE pushbroom_mount_profiles ALTER COLUMN seq SET DEFAULT nextval('pushbroom_mount_profiles_seq');
ALTER TABLE pushbroom_mount_profiles ALTER COLUMN seq SET NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS pushbroom_mount_profiles_seq_uidx ON pushbroom_mount_profiles (seq);
ALTER SEQUENCE pushbroom_mount_profiles_seq OWNED BY pushbroom_mount_profiles.seq;
