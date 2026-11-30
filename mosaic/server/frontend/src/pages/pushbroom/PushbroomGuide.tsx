import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import { Tag } from "antd";

type Term = {
  id: string;
  label: string;
  where: string;
  text: string;
};

/** 推扫页面上出现的词，和下面的图对应 */
const TERMS: Term[] = [
  {
    id: "gps",
    label: "定位点",
    where: "架次旁的 figspec.gps",
    text: "飞机上 GPS 大约一秒记下的一个位置。不是一个像元一个点，也不是一行一个点。",
  },
  {
    id: "line",
    label: "一行",
    where: "立方体里的扫描行",
    text: "同一时刻拍下的一条缝。960 个像元就是这一行，沿缝左右排开，沿飞行方向只有这一个位置。",
  },
  {
    id: "pixel",
    label: "像元",
    where: "波段序号、狭缝中心",
    text: "缝上从左到右的一格。序号从 1 开始，和 ENVI 一致。这一架次共 960 个空间像元、600 条光谱。",
  },
  {
    id: "along",
    label: "沿航向偏移",
    where: "安装参数里的米",
    text: "整行相对定位点沿飞行方向挪多少米。向前为正。来自标定，提交任务时不能手填。",
  },
  {
    id: "bore",
    label: "狭缝中心",
    where: "安装参数里的像元",
    text: "960 个像元里哪一个算正下方。0 是正中。设错了，每一行都向航迹的一侧挪。",
  },
  {
    id: "gsd",
    label: "成果分辨率",
    where: "提交拼图",
    text: "成果图上每个格子的地面边长。自动按航高和相机估算。它不改变一行有 960 个像元。",
  },
  {
    id: "bands",
    label: "输出波段",
    where: "提交拼图 · 波段序号",
    text: "写入 mosaic.spe 的光谱条。填的是第几条，从 1 到 600，不是波长纳米。全部波段就是 600 条都写。",
  },
  {
    id: "preview",
    label: "结果预览",
    where: "架次列表缩略图、全屏查看",
    text: "红绿蓝快视图，按头文件里的 default bands 生成。和这次选择的输出波段可以不同。",
  },
];

function TermTags({ ids }: { ids: string[] }) {
  return (
    <div className="pb-guide-tags">
      {ids.map((id) => {
        const term = TERMS.find((item) => item.id === id);
        if (!term) return null;
        return (
          <a key={id} href={`#term-${id}`}>
            <Tag>{term.label}</Tag>
          </a>
        );
      })}
    </div>
  );
}

function Figure({ label, children }: { label: string; children: ReactNode }) {
  return (
    <svg className="pb-guide-svg" viewBox="0 0 640 210" role="img" aria-label={label}>
      {children}
    </svg>
  );
}

function FilesFigure() {
  const files = [
    { x: 36, name: "figspec.spe", note: "光谱立方体" },
    { x: 236, name: "figspec.hdr", note: "行列、波长、坐标" },
    { x: 436, name: "figspec.gps", note: "约 1 秒一个定位" },
  ];
  return (
    <Figure label="一次飞行的三个文件">
      {files.map((file) => (
        <g key={file.name}>
          <rect x={file.x} y={48} width={168} height={96} rx={8} className="pb-guide-box" />
          <text x={file.x + 84} y={92} textAnchor="middle" className="pb-guide-strong">
            {file.name}
          </text>
          <text x={file.x + 84} y={118} textAnchor="middle" className="pb-guide-note">
            {file.note}
          </text>
        </g>
      ))}
    </Figure>
  );
}

function LineFigure() {
  const lines = [36, 58, 80, 126, 148, 170];
  return (
    <Figure label="两个定位点之间大约 70 行，其中一行有 960 个像元">
      <line x1={28} y1={186} x2={28} y2={28} className="pb-guide-axis" />
      <polygon points="28,18 22,30 34,30" className="pb-guide-axis-head" />
      <text x={40} y={28} className="pb-guide-note">
        飞行方向
      </text>
      {lines.map((y) => (
        <line key={y} x1={150} y1={y} x2={610} y2={y} className={y === 126 ? "pb-guide-line-hot" : "pb-guide-line"} />
      ))}
      <text x={380} y={108} textAnchor="middle" className="pb-guide-note">
        …
      </text>
      <circle cx={380} cy={36} r={6} className="pb-guide-gps" />
      <circle cx={380} cy={170} r={6} className="pb-guide-gps" />
      <text x={396} y={40} className="pb-guide-note">
        定位点
      </text>
      <text x={602} y={118} textAnchor="end" className="pb-guide-strong">
        这一行
      </text>
      <text x={118} y={112} textAnchor="middle" className="pb-guide-note" transform="rotate(-90 118 112)">
        约 70 行
      </text>
    </Figure>
  );
}

function PixelsFigure() {
  const cells = ["1", "2", "3", "…", "958", "959", "960"];
  return (
    <Figure label="一行从像元 1 到 960 左右排开，只有一个行位置">
      <line x1={28} y1={150} x2={28} y2={42} className="pb-guide-axis" />
      <polygon points="28,32 22,44 34,44" className="pb-guide-axis-head" />
      <text x={40} y={40} className="pb-guide-note">
        飞行方向
      </text>
      <rect x={150} y={52} width={430} height={8} rx={2} className="pb-guide-next" />
      <text x={580} y={46} textAnchor="end" className="pb-guide-note">
        下一行
      </text>
      <line x1={132} y1={56} x2={132} y2={128} className="pb-guide-dim" />
      <text x={124} y={98} textAnchor="end" className="pb-guide-note">
        3.7 cm
      </text>
      {cells.map((mark, index) => {
        const x = 150 + index * 62;
        if (mark === "…") {
          return (
            <text key={mark} x={x + 24} y={134} textAnchor="middle" className="pb-guide-strong">
              …
            </text>
          );
        }
        return (
          <g key={mark}>
            <rect x={x} y={112} width={54} height={32} rx={4} className="pb-guide-cell" />
            <text x={x + 27} y={133} textAnchor="middle" className="pb-guide-strong">
              {mark}
            </text>
          </g>
        );
      })}
      <circle cx={365} cy={128} r={6} className="pb-guide-gps" />
      <text x={365} y={102} textAnchor="middle" className="pb-guide-note">
        这一行的位置
      </text>
      <text x={150} y={176} className="pb-guide-note">
        相邻约 3.7 cm，缝宽约 36 m。沿航向厚度已拉开。
      </text>
    </Figure>
  );
}

function MountFigure() {
  return (
    <Figure label="沿航向偏移挪整行，狭缝中心决定哪一个像元是正下方">
      <line x1={80} y1={150} x2={560} y2={150} className="pb-guide-line" />
      <circle cx={250} cy={150} r={6} className="pb-guide-gps" />
      <text x={250} y={176} textAnchor="middle" className="pb-guide-note">
        定位点
      </text>
      <line x1={250} y1={138} x2={330} y2={138} className="pb-guide-dim" />
      <polygon points="330,138 320,134 320,142" className="pb-guide-dim-head" />
      <text x={290} y={126} textAnchor="middle" className="pb-guide-note">
        沿航向偏移
      </text>
      <line x1={120} y1={78} x2={500} y2={78} className="pb-guide-line-hot" />
      <text x={492} y={70} textAnchor="end" className="pb-guide-strong">
        这一行
      </text>
      <line x1={310} y1={86} x2={310} y2={108} className="pb-guide-dim" />
      <circle cx={268} cy={78} r={5} className="pb-guide-mark" />
      <text x={268} y={64} textAnchor="middle" className="pb-guide-note">
        狭缝中心
      </text>
      <text x={318} y={104} className="pb-guide-note">
        正中
      </text>
    </Figure>
  );
}

function StripFigure() {
  return (
    <Figure label="一条飞行切成几条航带，往返方向相反">
      {[0, 1, 2, 3].map((index) => {
        const x = 70 + index * 145;
        const up = index % 2 === 0;
        return (
          <g key={index}>
            <rect x={x} y={36} width={36} height={140} rx={4} className="pb-guide-strip" />
            <polygon
              points={up ? `${x + 18},48 ${x + 10},64 ${x + 26},64` : `${x + 18},164 ${x + 10},148 ${x + 26},148`}
              className="pb-guide-axis-head"
            />
            <text x={x + 18} y={196} textAnchor="middle" className="pb-guide-note">
              {up ? "去" : "回"}
            </text>
          </g>
        );
      })}
      <text x={520} y={110} className="pb-guide-note">
        相邻航带有重叠
      </text>
    </Figure>
  );
}

function ProductsFigure() {
  const files = [
    { x: 36, name: "mosaic.spe", note: "拼好的立方体" },
    { x: 236, name: "结果预览", note: "RGB 快视图" },
    { x: 436, name: "质量报告", note: "标定是否相符" },
  ];
  return (
    <Figure label="成果是光谱立方体、预览图和报告">
      {files.map((file) => (
        <g key={file.name}>
          <rect x={file.x} y={48} width={168} height={96} rx={8} className="pb-guide-box" />
          <text x={file.x + 84} y={92} textAnchor="middle" className="pb-guide-strong">
            {file.name}
          </text>
          <text x={file.x + 84} y={118} textAnchor="middle" className="pb-guide-note">
            {file.note}
          </text>
        </g>
      ))}
    </Figure>
  );
}

function MosaicFigure() {
  return (
    <Figure label="重叠处取离缝中心更近的航带，拼成一张方格图">
      {Array.from({ length: 8 }, (_, row) =>
        Array.from({ length: 14 }, (_, col) => (
          <rect
            key={`${row}-${col}`}
            x={48 + col * 28}
            y={36 + row * 18}
            width={26}
            height={16}
            className={col < 7 ? "pb-guide-cell" : "pb-guide-cell-b"}
          />
        )),
      )}
      <text x={500} y={70} className="pb-guide-note">
        左航带
      </text>
      <text x={500} y={110} className="pb-guide-note">
        接缝靠中间
      </text>
      <text x={500} y={150} className="pb-guide-note">
        右航带
      </text>
    </Figure>
  );
}

const STEPS: { id: string; title: string; text: string; tags: string[]; figure: ReactNode }[] = [
  {
    id: "files",
    title: "1. 核对三件套",
    text: "一次飞行写成一个立方体，不是一堆照片。光谱、头文件、定位三个文件要在同一个架次目录里。缺一件，拼图停在这一步。",
    tags: ["gps"],
    figure: <FilesFigure />,
  },
  {
    id: "time",
    title: "2. 定位插到每一行",
    text: "定位大约一秒一个。相机大约一秒扫 70 行，所以一个定位点盖住大约 70 行。中间那些行的位置，用前后两个点按时间插出来。",
    tags: ["gps", "line"],
    figure: <LineFigure />,
  },
  {
    id: "pixels",
    title: "3. 一行里的 960 个像元",
    text: "960 个像元就是这一行。它们在同一时刻拍下，沿缝从左排到右。再往前飞一行，沿航向才前进大约 3.7 厘米。真实的一行大约 36 米宽、只有大约 3.7 厘米厚。",
    tags: ["line", "pixel", "gps"],
    figure: <PixelsFigure />,
  },
  {
    id: "mount",
    title: "4. 安装参数挪这一行",
    text: "定位点不是缝的正下方。沿航向偏移把整行往前或往后挪；狭缝中心决定 960 个里哪一个算正下方。两个数都来自往返航带标定。拆过相机后要重新标定，否则左右会差大约 1 米。",
    tags: ["along", "bore", "gps", "line"],
    figure: <MountFigure />,
  },
  {
    id: "strips",
    title: "5. 切成航带，再配准",
    text: "整条飞行按转弯切成一段段直飞。往返方向相反，重叠的地方对不上时，先整段平移，再修正缝和航迹不垂直造成的剪切。配准改的是航带之间的相对位置。",
    tags: ["line"],
    figure: <StripFigure />,
  },
  {
    id: "mosaic",
    title: "6. 镶嵌到一张图",
    text: "把每一行投到正北朝上的方格上。两张航带叠在一起时，用离自己缝中心更近的那一张。光谱不混合，一个成果格子的全部波段来自同一个原始像元。",
    tags: ["gsd", "pixel"],
    figure: <MosaicFigure />,
  },
  {
    id: "products",
    title: "7. 写出成果",
    text: "mosaic.spe 是拼好的立方体。选「全部波段」就写入 600 条；选「指定波段」只写入填的序号，体积更小。页面上的结果预览仍是一张 RGB 快视图，不跟着这次选的波段变。",
    tags: ["bands", "preview", "gsd"],
    figure: <ProductsFigure />,
  },
];

/** 推扫拼图过程：按处理顺序把定位、一行和安装参数画出来 */
export default function PushbroomGuidePage() {
  return (
    <div className="pb-guide">
      <p className="pb-guide-lead">
        从架次目录到 mosaic.spe，处理按下面的顺序走。图中的词和
        <Link to="/pushbroom"> 推扫拼图 </Link>
        页面上的名称一致。点标签可以跳到对应说明。
      </p>
      {STEPS.map((step) => (
        <section key={step.id} id={step.id} className="pb-guide-step">
          <h2>{step.title}</h2>
          <p>{step.text}</p>
          <TermTags ids={step.tags} />
          {step.figure}
        </section>
      ))}
      <section id="terms" className="pb-guide-step">
        <h2>推扫页面上的词</h2>
        <p>提交拼图、安装配置和结果预览里看到这些名称时，指的就是上面图中的对象。</p>
        <div className="pb-guide-terms">
          {TERMS.map((term) => (
            <article key={term.id} id={`term-${term.id}`} className="pb-guide-term">
              <div>
                <Tag>{term.label}</Tag>
                <span>{term.where}</span>
              </div>
              <p>{term.text}</p>
            </article>
          ))}
        </div>
      </section>
    </div>
  );
}
