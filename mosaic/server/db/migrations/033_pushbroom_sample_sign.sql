-- 安装配置记下像元方向。已有配置都是 FS-60C，方向为向左（-1）。
ALTER TABLE pushbroom_mount_profiles
  ADD COLUMN IF NOT EXISTS sample_sign SMALLINT NOT NULL DEFAULT -1;
