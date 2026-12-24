/** 参数填写帮助：说明见后端 description；此处补充示例与改动效果。 */
export type ParamHelp = {
  summary?: string;
  examples: string[];
  tips?: string[];
  up?: string;
  down?: string;
  off?: string;
};

export const PARAM_HELP: Record<string, ParamHelp> = {
  input_dir: {
    examples: ["/data/input/MAX_20251017/MAX_20251017_001", "/data/input/其它测区名/架次目录"],
    tips: ["容器约定：server/data/input/<测区名>/<架次目录> 映射为 /data/input/...", "只读，不要把输出写进此目录"],
  },
  output_dir: {
    examples: ["/data/output/runs/replay_max_20251017_rgb", "/data/output/runs/job_01"],
    tips: ["容器约定：server/data/output/runs/<任务名>", "其下会生成 拼图结果/、附件/、cache/、log/"],
  },
  cache_dir: {
    examples: ["留空 → 默认 {output_dir}/cache/features", "/data/output/runs/某任务/cache/features"],
    tips: ["续跑/复现时可指向已有特征缓存，显著加快空三"],
    off: "留空用输出目录下 cache/features；清空该目录则空三重做",
  },
  log_dir: {
    examples: ["留空 → 默认 {output_dir}/log"],
  },
  process_dir: {
    examples: ["留空 → 默认 {output_dir}/附件"],
  },
  products_dir_name: {
    examples: ["拼图结果"],
    tips: ["交付约定用这个名字，改了下载路径会变"],
  },
  run_mode: {
    examples: ["全流程", "跑到指定阶段", "逐步确认"],
    tips: ["交付常用全流程", "跑到指定阶段时需同时填停止阶段"],
  },
  start_stage: {
    examples: ["S0_io", "S2_at", "S5_ortho"],
    tips: ["从中间阶段续跑时，需已有对应检查点/产物"],
    up: "越往后跳过越多；从 S5 起应同时填 reuse_dsm",
    down: "从更早阶段开始等于重算",
  },
  stop_after_stage: {
    examples: ["S4_dsm", "S5_ortho", "留空（full 模式）"],
    off: "全流程时忽略；填了会在该节点等待继续",
  },
  preset: {
    examples: ["通用", "RGB 快速预览"],
    tips: ["RGB 快速预览会强制只跑 Color、并走全流程"],
  },
  benchmark_dir: {
    examples: [
      "/Users/jiangshengping/wwwroot/shenzhen/spectrum/algorithm/projects/数据融合/prod/docs/需求/测试正式数据/MAX_20251017/拼图结果",
      "留空 → 不做调试比对",
    ],
    tips: ["调试用：写比对报告.txt，不改格网、覆盖、颜色", "目录内需有 DSM.tif 与 Orthomosaic_pix_surf_group0.tif"],
    off: "留空不写比对报告",
  },
  match_reference_color: {
    examples: ["false（合格主路径）"],
    tips: ["调试套色，等于抄商业颜色；调算法时不要开"],
    up: "打开后 RGB 低频套到参考图，不是算法自己的颜色",
    off: "关闭才是合格主路径",
  },
  max_index: {
    examples: ["留空（全量）", "120（调试：只扫编号≤120）"],
    up: "覆盖更多曝光，更慢更完整",
    down: "只做局部调试，拼图会缺角",
    off: "留空扫描全部编号",
  },
  max_frames: {
    examples: ["留空（全量）", "12（调试预览）"],
    up: "用更多曝光，覆盖更完整",
    down: "预览更快，DSM/正射更容易空洞",
    off: "交付必须留空",
  },
  min_agl_m: {
    examples: ["5.0"],
    up: "更多起飞/降落帧被扔，测区边缘可能缺影像",
    down: "可能把地面滑行/标定帧吃进空三",
  },
  camera_source: {
    examples: ["auto（推荐）", "max_ms", "wayho_rgb"],
    tips: [
      "自动识别：MAX_<编号>_<波段>_<D/W/R> 或 <曝光号>_<Color|波长nm> 按多光谱读；000000.tif 这类序号命名、型号 VEN-* 的按 Wayho RGB 读",
      "Wayho 相机 XMP 的俯仰、横滚写 0，按正下视处理",
      "没有绝对高程时相机高取相对航高，DSM 是相对起飞点的高度",
    ],
  },
  pixel_size_um: {
    examples: ["留空（按型号表，VEN-1220 为 1.85）", "2.4"],
    tips: ["焦距初值 = 焦距 mm × 1000 ÷ 像元尺寸", "只对非 MAX 相机生效"],
    up: "焦距初值变小，空三从更短的焦距开始收敛",
    down: "焦距初值变大；偏差过大时空三可能不收敛",
  },
  max_tilt_deg: {
    examples: ["60.0"],
    up: "侧视也进网，接缝和遮挡更难",
    down: "可用片减少，航带边缘空洞增加",
  },
  drop_white_panel: {
    examples: ["true（推荐）"],
    up: "打开：白板不当场景",
    off: "关闭会把高亮板当地面，匹配和外点暴增",
  },
  require_pos: {
    examples: ["true（推荐）"],
    tips: ["关闭后仍然会丢无 POS 帧：没有 GNSS 初值无法建测区"],
    off: "无 POS 帧仍会丢弃",
  },
  primary_band: {
    examples: ["Color", "560nm"],
    tips: [
      "留空时有 Color 用 Color，对应组 0；没有 Color 时用测区波长顺序中的第一个波段",
      "未参与空三的波段，正射外方位从几何主波段迁出",
    ],
  },
  workers_at: {
    examples: ["随任务核数"],
    tips: [
      "开跑时按这次任务设置的核数算进程数，不看方案里原来的 12",
      "内存养不住这么多进程时，实际路数会少于核数",
      "提点若在一张显卡上，仍然串行，多出来的进程给像对匹配",
    ],
    up: "要多开匹配进程，把任务核数调高。内存大约 0.55 GB/进程",
    down: "要少开进程，把任务核数调低",
  },
  max_features: {
    examples: ["8192（默认）", "4096"],
    tips: [
      "每张影像最多保留的特征点数，与 LiMapper 影像关键点数最大值一致",
      "已有缓存不是按这个上限提的会重新提取；复用空三检查点时不再提点",
    ],
    up: "弱纹理可能多留点，匹配更慢，描述子内存按点数上涨",
    down: "更快、更省内存，道路和裸土上的点会先被裁掉",
  },
  ba_stage3: {
    examples: ["true（默认）", "false"],
    tips: ["打开时和现在一样做完阶段 3。关闭后停在阶段 2，大约少 12 分钟"],
    off: "像幅四角最多大约 4 像素（约 15 厘米），正射接缝可能挪动大约 1 个像素；中心几乎不动",
  },
  memory_gb: {
    examples: ["0"],
    tips: [
      "进程数取核数和内存能养住的路数里较小的那个，不按核平分",
      "新建处理选定测区后，按影像尺寸估算各阶段路数。空闲内存多时，建议用空闲的 80%",
      "0 表示按节点可见内存自动封顶。滑块上限是计算节点内存，配高了不会多分",
    ],
    up: "能同时养住的进程变多。正射和写出才会明显变快；空三通常先被核数封顶",
    off: "0 表示按节点可见内存自动封顶",
  },
  cpus: {
    examples: ["0", "8"],
    tips: [
      "核数是进程数的上限。内存养不住这么多进程时，实际路数会少于核数",
      "建议用节点可见核数的 80%。核给多了也不会超过内存能养住的路数",
      "0 表示按节点核数自动取 80%。滑块拉到节点核数会占满本机，系统和页面容易卡住",
    ],
    up: "空三、匹配会按核数加进程，直到内存养不住",
    off: "0 表示按节点可见 CPU 封顶",
  },
  gpu: {
    examples: ["auto", "off", "0"],
    tips: ["auto=选空闲显存最多的卡；匹配固定走 CPU FLANN。没有显卡或该阶段不用 GPU 时走 CPU"],
    off: "off 表示整个任务只用 CPU",
  },
  gpu_memory_gb: {
    examples: ["0", "12"],
    tips: ["0=所选显卡空闲显存的 85%；配高了不会超过空闲显存"],
    down: "显存不够时自动分批；仍不够则该阶段改用 CPU",
  },
  sigma_xy_m: {
    examples: ["3.0"],
    up: "更信影像、平面可能漂，适合 POS 很差",
    down: "更钉死 GPS。本批 XMP 为 3 m，再小会把真误差拧进网形",
  },
  sigma_z_m: {
    examples: ["5.0"],
    up: "高程更靠立体，碗状可能减轻",
    down: "高程被 GPS 拉住。本批 GPS Z 约 6 m RMSE，不要小于 3",
  },
  sigma_attitude_deg: {
    examples: ["3.0"],
    up: "姿态更自由，弱纹理区可能抖",
    down: "更信云台；正下视默认 3° 够用",
  },
  outlier_threshold_px: {
    examples: ["6.0"],
    up: "留更多错匹配，接缝容易花",
    down: "点更干净但可能剔光导致平差失败。6 px 是报告口径",
  },
  calibrate_intrinsics: {
    examples: ["true（推荐）"],
    up: "分阶段释放畸变，修厂家未给的 k/p/b",
    off: "内参钉死初值；本批 XMP 畸变全 0，关闭会出现边缘错位",
  },
  dsm_gsd: {
    examples: ["留空 → 按航高/焦距自动估计", "0.1（手写）"],
    tips: ["正射 GSD 约为 DSM 的一半，不要为对齐某份商业图而手写"],
    up: "格网更粗、更快、文件更小",
    down: "更细，内存和时间近似平方增长",
    off: "留空按航高/焦距估计，这是合格主路径",
  },
  reuse_dsm: {
    examples: [
      "/Users/jiangshengping/wwwroot/shenzhen/spectrum/algorithm/projects/数据融合/prod/runs/full_surface_rgb/拼图结果/DSM.tif",
      "留空 → 重新做密集匹配",
    ],
    tips: ["指定后跳过 S3 密集匹配，只重做正射"],
    off: "留空则重算立体",
  },
  n_layers: {
    examples: ["48"],
    up: "高程采样更细、更慢；64 以上收益很小",
    down: "台阶感、树冠被削；少于 24 明显糊",
  },
  z_margin_m: {
    examples: ["留空 → 按稀疏点起伏估计", "12.0"],
    up: "能跟上陡坎/高树，更慢、弱纹理更易配错",
    down: "快，但真表面在窗外会整片错高",
    off: "留空按稀疏点 p90−p10 估计（夹在 8～48 m）",
  },
  workers_dense: {
    examples: ["留空 → CPU-1", "12"],
    up: "立体更快，每进程约 2GB",
    down: "更稳、防 OOM",
    off: "留空由 CPU 与内存自动封顶",
  },
  spike_tolerance_m: {
    examples: ["2.5"],
    up: "尖刺留下，屋顶/树尖更碎",
    down: "陡坡和树冠被削平；不要小于 1.5",
  },
  max_fill_gap_m: {
    examples: ["40.0"],
    up: "航带边缘更满，可能把测区外涂进来",
    down: "边缘黑洞更多",
  },
  at_bands: {
    examples: ['["Color"]', '["Color","800nm"]', "留空 → 只解 Color"],
    tips: [
      "有 Color 时默认只解 Color，留空也只解 Color",
      "写成 Color 与 800nm：只解这两路，其余波段正射沿用 Color 的外方位",
      "仍提交原来的 8 个名字时，数据里每个波段都提特征、匹配、平差",
      "测区有 Color 时，空三列表必须包含 Color",
      "没有 Color 的纯多光谱测区，可只提交实际存在的波段",
    ],
    up: "每多一个波段，空三时间大约按张数增加",
    down: "少做的波段没有自己的重投影，几何从几何主波段迁出",
  },
  bands: {
    examples: ['["Color"]', '["Color","450nm","510nm","850nm"]'],
    tips: ["留空或保持默认 8 项：按数据里实际有的波长全部出图，可以是几十个", "只出彩色就只留 Color"],
    up: "多加波段时间近似线性增加",
    down: "只留 Color 则没有多光谱产品",
  },
  color_correction: {
    examples: ["off", "on"],
    up: "on：只对 RGB 做全图曝光增益；多光谱始终不加",
    off: "off（默认）：RGB 也不做增益，航带亮度保持原片",
  },
  seamline_enabled: {
    examples: ["true"],
    up: "写出附件/seamlines.geojson 便于质检",
    off: "关闭仍内部图割镶嵌，只是不写附件",
  },
  workers_ortho: {
    examples: ["留空 → 默认并行", "8"],
    up: "正射分块更快",
    down: "防 OOM；多光谱还会再拆成波段并发",
    off: "留空按内存自动封顶",
  },
  write_pdf_report: {
    examples: ["true"],
    off: "关闭则无法下载质量报告.pdf",
  },
  write_json_report: {
    examples: ["true"],
    off: "关闭不影响 GeoTIFF，只少机器可读报告",
  },
};
