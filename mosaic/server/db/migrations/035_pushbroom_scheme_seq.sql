-- 推扫任务方案的递增编号。主键仍是 UUID，页面和任务记录用这个序号。
CREATE SEQUENCE IF NOT EXISTS pushbroom_process_schemes_seq;

ALTER TABLE pushbroom_process_schemes ADD COLUMN IF NOT EXISTS seq INTEGER;

WITH numbered AS (
  SELECT id, ROW_NUMBER() OVER (ORDER BY created_at ASC, name ASC) AS n
  FROM pushbroom_process_schemes
  WHERE seq IS NULL
)
UPDATE pushbroom_process_schemes AS s
SET seq = numbered.n
FROM numbered
WHERE s.id = numbered.id;

SELECT setval(
  'pushbroom_process_schemes_seq',
  GREATEST(COALESCE((SELECT MAX(seq) FROM pushbroom_process_schemes), 1), 1),
  (SELECT MAX(seq) FROM pushbroom_process_schemes) IS NOT NULL
);

ALTER TABLE pushbroom_process_schemes ALTER COLUMN seq SET DEFAULT nextval('pushbroom_process_schemes_seq');
ALTER TABLE pushbroom_process_schemes ALTER COLUMN seq SET NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS pushbroom_process_schemes_seq_uidx ON pushbroom_process_schemes (seq);
ALTER SEQUENCE pushbroom_process_schemes_seq OWNED BY pushbroom_process_schemes.seq;
