-- 通用型平台：相机类型说明覆盖 MAX 命名和通用多光谱命名。
UPDATE param_definitions
SET description = $d$按哪种相机读输入目录。auto 自动识别：文件名是 MAX_<编号>_<Color|波长nm>_<D|W|R>，或 <前缀><曝光号>_<Color|波长nm>[_D|W|R] 的按多光谱相机读；按序号命名（如 000000.tif）且 XMP 型号为 VEN-* 或厂商为 Wayho 的按 Wayho VEN 系列 RGB 相机读。max_ms、wayho_rgb 为手动指定。Wayho 相机 XMP 里俯仰、横滚为 0 表示正下视；没有绝对高程时相机高度取相对航高，DSM 为相对起飞点的高度。$d$
WHERE key = 'camera_source';
