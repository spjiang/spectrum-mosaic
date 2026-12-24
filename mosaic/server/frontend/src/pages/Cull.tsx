import { useCallback, useEffect, useMemo, useRef, useState, type PointerEvent } from "react";
import {
  CompressOutlined,
  DragOutlined,
  MinusOutlined,
  PlusOutlined,
} from "@ant-design/icons";
import { Alert, Button, Checkbox, Empty, Tooltip, Typography, message } from "antd";
import { useSearchParams } from "react-router-dom";
import { api, type FrameShot, type FrameShotScan } from "../api";
import { useAuth } from "../auth";
import DirPicker from "../components/DirPicker";
import { canExecute } from "../roles";

type LineGroup = {
  id: number;
  shots: FrameShot[];
};

type WorldPoint = { x: number; y: number };
type View = { zoom: number; x: number; y: number };
type WorldModel = {
  points: Map<number, WorldPoint>;
  spanX: number;
  spanY: number;
};

const MIN_ZOOM_RATIO = 0.55;
const MAX_ZOOM_RATIO = 48;

function sameIndexes(a: number[], b: number[]) {
  if (a.length !== b.length) return false;
  return a.every((value, i) => value === b[i]);
}

function sortedUnique(values: Iterable<number>) {
  return Array.from(new Set(values)).sort((x, y) => x - y);
}

function buildWorld(shots: FrameShot[]): WorldModel {
  const located = shots.filter((shot) => shot.has_pos && shot.lat != null && shot.lon != null);
  const points = new Map<number, WorldPoint>();
  if (!located.length) return { points, spanX: 1, spanY: 1 };
  const lats = located.map((shot) => shot.lat as number);
  const lons = located.map((shot) => shot.lon as number);
  const lat0 = Math.min(...lats);
  const lat1 = Math.max(...lats);
  const lon0 = Math.min(...lons);
  const lon1 = Math.max(...lons);
  const mid = ((lat0 + lat1) / 2) * (Math.PI / 180);
  const spanX = Math.max((lon1 - lon0) * 111_320 * Math.cos(mid), 1);
  const spanY = Math.max((lat1 - lat0) * 111_320, 1);
  for (const shot of located) {
    points.set(shot.index, {
      x: ((shot.lon as number) - lon0) * 111_320 * Math.cos(mid),
      y: (lat1 - (shot.lat as number)) * 111_320,
    });
  }
  return { points, spanX, spanY };
}

function fitView(world: WorldModel, width: number, height: number): View {
  const pad = 42;
  const zoom = Math.min((width - pad * 2) / world.spanX, (height - pad * 2) / world.spanY);
  return {
    zoom,
    x: (width - world.spanX * zoom) / 2,
    y: (height - world.spanY * zoom) / 2,
  };
}

function toScreen(point: WorldPoint, view: View) {
  return { x: point.x * view.zoom + view.x, y: point.y * view.zoom + view.y };
}

function clamp(value: number, min: number, max: number) {
  return Math.min(max, Math.max(min, value));
}

function surveyTitle(path: string) {
  const parts = path.replace(/\/+$/, "").split("/").filter(Boolean);
  return parts[parts.length - 1] || path || "测区";
}

const LEFT_MIN = 180;
const LEFT_MAX = 420;
const RIGHT_MIN = 220;
const RIGHT_MAX = 480;
const CENTER_MIN = 360;
const SPLITTER = 8;
const WIDTH_KEY = "cull_panel_widths";

function readPanelWidths() {
  try {
    const raw = localStorage.getItem(WIDTH_KEY);
    if (!raw) return { left: 228, right: 268 };
    const parsed = JSON.parse(raw) as { left?: number; right?: number };
    return {
      left: clamp(Number(parsed.left) || 228, LEFT_MIN, LEFT_MAX),
      right: clamp(Number(parsed.right) || 268, RIGHT_MIN, RIGHT_MAX),
    };
  } catch {
    return { left: 228, right: 268 };
  }
}

function ShotPreview({
  inputDir,
  shotIndex,
  band,
  maxSide,
  alt,
}: {
  inputDir: string;
  shotIndex: number;
  band: string;
  maxSide: number;
  alt: string;
}) {
  const [url, setUrl] = useState("");
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let alive = true;
    let objectUrl = "";
    setFailed(false);
    setUrl("");
    api
      .frameShotPreview(inputDir, shotIndex, band, maxSide)
      .then((blob) => {
        if (!alive) return;
        objectUrl = URL.createObjectURL(blob);
        setUrl(objectUrl);
      })
      .catch(() => {
        if (alive) setFailed(true);
      });
    return () => {
      alive = false;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [inputDir, shotIndex, band, maxSide]);

  if (failed) return <div className="cull-thumb-fallback">无法预览</div>;
  if (!url) return <div className="cull-thumb-fallback">读取中</div>;
  return <img src={url} alt={alt} />;
}

export default function CullPage() {
  const { roles } = useAuth();
  const allowEditRole = canExecute(roles);
  const [params, setParams] = useSearchParams();
  const [inputDir, setInputDir] = useState(params.get("dir") || "");
  const [scan, setScan] = useState<FrameShotScan | null>(null);
  const [excluded, setExcluded] = useState<number[]>([]);
  const [saved, setSaved] = useState<number[]>([]);
  const [selected, setSelected] = useState<number[]>([]);
  const [activeLine, setActiveLine] = useState<number | null>(null);
  const [showExcluded, setShowExcluded] = useState(true);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [panMode, setPanMode] = useState(false);
  const [spacePan, setSpacePan] = useState(false);
  const [hover, setHover] = useState<{ index: number; x: number; y: number } | null>(null);
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const wrapRef = useRef<HTMLDivElement | null>(null);
  const dragRef = useRef<{
    x: number;
    y: number;
    moved: boolean;
    pan: boolean;
    viewX: number;
    viewY: number;
  } | null>(null);
  const viewRef = useRef<View>({ zoom: 1, x: 0, y: 0 });
  const fitZoomRef = useRef(1);
  const [box, setBox] = useState<{ x0: number; y0: number; x1: number; y1: number } | null>(null);
  const [size, setSize] = useState({ width: 640, height: 480 });
  const [view, setView] = useState<View>({ zoom: 1, x: 0, y: 0 });
  const [openLines, setOpenLines] = useState<number[]>([]);
  const [previewBand, setPreviewBand] = useState("Color");
  const [leftWidth, setLeftWidth] = useState(() => readPanelWidths().left);
  const [rightWidth, setRightWidth] = useState(() => readPanelWidths().right);
  const [resizing, setResizing] = useState<"left" | "right" | null>(null);
  const layoutRef = useRef<HTMLDivElement | null>(null);
  const resizeRef = useRef<{
    side: "left" | "right";
    startX: number;
    startLeft: number;
    startRight: number;
  } | null>(null);

  const dirty = !sameIndexes(excluded, saved);
  const excludedSet = useMemo(() => new Set(excluded), [excluded]);
  const selectedSet = useMemo(() => new Set(selected), [selected]);
  const canEdit = Boolean(scan?.can_edit && allowEditRole);
  const shots = scan?.shots || [];
  const world = useMemo(() => buildWorld(shots), [shots]);
  const panning = panMode || spacePan;

  useEffect(() => {
    localStorage.setItem(WIDTH_KEY, JSON.stringify({ left: leftWidth, right: rightWidth }));
  }, [leftWidth, rightWidth]);

  function beginResize(side: "left" | "right", event: PointerEvent<HTMLDivElement>) {
    event.preventDefault();
    resizeRef.current = {
      side,
      startX: event.clientX,
      startLeft: leftWidth,
      startRight: rightWidth,
    };
    setResizing(side);
    event.currentTarget.setPointerCapture(event.pointerId);
  }

  function moveResize(event: PointerEvent<HTMLDivElement>) {
    const drag = resizeRef.current;
    const layout = layoutRef.current;
    if (!drag || !layout) return;
    const total = layout.getBoundingClientRect().width;
    const dx = event.clientX - drag.startX;
    if (drag.side === "left") {
      const maxLeft = Math.min(LEFT_MAX, total - drag.startRight - CENTER_MIN - SPLITTER * 2);
      setLeftWidth(clamp(drag.startLeft + dx, LEFT_MIN, Math.max(LEFT_MIN, maxLeft)));
      return;
    }
    const maxRight = Math.min(RIGHT_MAX, total - drag.startLeft - CENTER_MIN - SPLITTER * 2);
    setRightWidth(clamp(drag.startRight - dx, RIGHT_MIN, Math.max(RIGHT_MIN, maxRight)));
  }

  function endResize() {
    resizeRef.current = null;
    setResizing(null);
  }

  const lines = useMemo(() => {
    const groups = new Map<number, FrameShot[]>();
    for (const shot of shots) {
      if (shot.line_id == null) continue;
      const list = groups.get(shot.line_id) || [];
      list.push(shot);
      groups.set(shot.line_id, list);
    }
    return Array.from(groups.entries())
      .sort((a, b) => a[0] - b[0])
      .map(([id, items]) => ({ id, shots: items })) as LineGroup[];
  }, [shots]);

  const noPos = shots.filter((shot) => !shot.has_pos);
  const nKeep = shots.filter((shot) => shot.has_pos && !excludedSet.has(shot.index)).length;
  const current = shots.find((shot) => shot.index === selected[0]);
  const hoverShot = hover ? shots.find((shot) => shot.index === hover.index) : null;
  const filmShots = activeLine != null ? lines.find((line) => line.id === activeLine)?.shots || [] : [];
  const previewShot = selected.length === 1 ? current : filmShots.find((shot) => selected.includes(shot.index)) || null;
  const previewBands = previewShot?.bands || [];
  const activePreviewBand = previewShot
    ? previewBands.includes(previewBand)
      ? previewBand
      : previewBands.includes("Color")
        ? "Color"
        : previewBands[0] || "Color"
    : "Color";

  const applyView = useCallback((next: View) => {
    viewRef.current = next;
    setView(next);
  }, []);

  const fitAll = useCallback(() => {
    const next = fitView(world, size.width, size.height);
    fitZoomRef.current = next.zoom;
    applyView(next);
  }, [applyView, size.height, size.width, world]);

  const zoomAt = useCallback(
    (factor: number, cx: number, cy: number) => {
      const currentView = viewRef.current;
      const minZoom = fitZoomRef.current * MIN_ZOOM_RATIO;
      const maxZoom = fitZoomRef.current * MAX_ZOOM_RATIO;
      const zoom = clamp(currentView.zoom * factor, minZoom, maxZoom);
      const scale = zoom / currentView.zoom;
      applyView({
        zoom,
        x: cx - (cx - currentView.x) * scale,
        y: cy - (cy - currentView.y) * scale,
      });
    },
    [applyView],
  );

  const load = useCallback(
    async (dir: string) => {
      const path = dir.trim();
      if (!path) {
        message.warning("请填写测区目录");
        return;
      }
      setLoading(true);
      setError("");
      try {
        const data = await api.frameShots(path);
        setScan(data);
        setExcluded(sortedUnique(data.excluded_shot_indexes));
        setSaved(sortedUnique(data.excluded_shot_indexes));
        setSelected([]);
        setActiveLine(null);
        setOpenLines([]);
        setPreviewBand("Color");
        setHover(null);
        setParams(path ? { dir: path } : {}, { replace: true });
      } catch (err) {
        setScan(null);
        setError(String((err as Error).message || err));
      } finally {
        setLoading(false);
      }
    },
    [setParams],
  );

  useEffect(() => {
    const dir = params.get("dir");
    if (dir) {
      setInputDir(dir);
      load(dir).catch(() => undefined);
    }
  }, []);

  useEffect(() => {
    const onLeave = (event: BeforeUnloadEvent) => {
      if (!dirty) return;
      event.preventDefault();
      event.returnValue = "";
    };
    window.addEventListener("beforeunload", onLeave);
    return () => window.removeEventListener("beforeunload", onLeave);
  }, [dirty]);

  useEffect(() => {
    if (!dirty) return;
    const onClick = (event: MouseEvent) => {
      if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
        return;
      }
      const link = (event.target as HTMLElement | null)?.closest("a");
      if (!link) return;
      const href = link.getAttribute("href");
      if (!href || href.startsWith("http") || href.startsWith("mailto:") || link.target === "_blank") return;
      if (!window.confirm("还有未保存的排除标记。离开后这些勾选会丢掉。")) {
        event.preventDefault();
        event.stopPropagation();
      }
    };
    document.addEventListener("click", onClick, true);
    return () => document.removeEventListener("click", onClick, true);
  }, [dirty]);

  useEffect(() => {
    const node = wrapRef.current;
    if (!node) return;
    const sync = () => {
      const rect = node.getBoundingClientRect();
      setSize({ width: Math.max(1, Math.floor(rect.width)), height: Math.max(1, Math.floor(rect.height)) });
    };
    sync();
    const observer = new ResizeObserver(sync);
    observer.observe(node);
    return () => observer.disconnect();
  }, [scan]);

  const fittedScanRef = useRef<FrameShotScan | null>(null);
  useEffect(() => {
    if (!scan) return;
    const scanChanged = fittedScanRef.current !== scan;
    fittedScanRef.current = scan;
    const atFit = Math.abs(viewRef.current.zoom - fitZoomRef.current) < 1e-6 || fitZoomRef.current === 1;
    if (scanChanged || atFit) fitAll();
  }, [scan, size.width, size.height, fitAll]);

  useEffect(() => {
    const node = wrapRef.current;
    if (!node) return;
    const onWheel = (event: WheelEvent) => {
      if (!scan) return;
      event.preventDefault();
      const rect = node.getBoundingClientRect();
      const factor = event.deltaY < 0 ? 1.14 : 1 / 1.14;
      zoomAt(factor, event.clientX - rect.left, event.clientY - rect.top);
    };
    node.addEventListener("wheel", onWheel, { passive: false });
    return () => node.removeEventListener("wheel", onWheel);
  }, [scan, zoomAt]);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement | null;
      if (target && (target.tagName === "INPUT" || target.tagName === "TEXTAREA" || target.isContentEditable)) return;
      if (event.code === "Space") {
        event.preventDefault();
        setSpacePan(true);
      }
      if (event.key === "Escape") {
        setSelected([]);
        setActiveLine(null);
      }
      if ((event.key === "+" || event.key === "=") && scan) zoomAt(1.2, size.width / 2, size.height / 2);
      if ((event.key === "-" || event.key === "_") && scan) zoomAt(1 / 1.2, size.width / 2, size.height / 2);
      if (event.key === "0" && scan) fitAll();
      if ((event.key === "Delete" || event.key === "Backspace") && canEdit && selected.length) {
        event.preventDefault();
        markUnused();
      }
    };
    const onKeyUp = (event: KeyboardEvent) => {
      if (event.code === "Space") setSpacePan(false);
    };
    window.addEventListener("keydown", onKeyDown);
    window.addEventListener("keyup", onKeyUp);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      window.removeEventListener("keyup", onKeyUp);
    };
  }, [canEdit, fitAll, scan, selected.length, size.height, size.width, zoomAt]);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    const ratio = window.devicePixelRatio || 1;
    canvas.width = Math.floor(size.width * ratio);
    canvas.height = Math.floor(size.height * ratio);
    canvas.style.width = `${size.width}px`;
    canvas.style.height = `${size.height}px`;
    ctx.setTransform(ratio, 0, 0, ratio, 0, 0);

    const bg = ctx.createLinearGradient(0, 0, size.width, size.height);
    bg.addColorStop(0, "#172231");
    bg.addColorStop(0.55, "#101820");
    bg.addColorStop(1, "#0b1218");
    ctx.fillStyle = bg;
    ctx.fillRect(0, 0, size.width, size.height);
    const vignette = ctx.createRadialGradient(
      size.width / 2,
      size.height / 2,
      Math.min(size.width, size.height) * 0.18,
      size.width / 2,
      size.height / 2,
      Math.max(size.width, size.height) * 0.72,
    );
    vignette.addColorStop(0, "rgba(0,0,0,0)");
    vignette.addColorStop(1, "rgba(0,0,0,0.28)");
    ctx.fillStyle = vignette;
    ctx.fillRect(0, 0, size.width, size.height);

    const zoomRatio = view.zoom / Math.max(fitZoomRef.current, 0.0001);
    ctx.save();
    ctx.strokeStyle = "rgba(148, 168, 190, 0.08)";
    ctx.lineWidth = 1;
    const grid = Math.max(28, 48 * Math.min(zoomRatio, 2.4));
    const originX = ((view.x % grid) + grid) % grid;
    const originY = ((view.y % grid) + grid) % grid;
    for (let x = originX; x < size.width; x += grid) {
      ctx.beginPath();
      ctx.moveTo(x, 0);
      ctx.lineTo(x, size.height);
      ctx.stroke();
    }
    for (let y = originY; y < size.height; y += grid) {
      ctx.beginPath();
      ctx.moveTo(0, y);
      ctx.lineTo(size.width, y);
      ctx.stroke();
    }
    ctx.restore();

    for (const line of lines) {
      const dimmed = activeLine != null && line.id !== activeLine;
      const pts: { x: number; y: number }[] = [];
      for (const shot of line.shots) {
        const worldPt = world.points.get(shot.index);
        if (!worldPt) continue;
        pts.push(toScreen(worldPt, view));
      }
      if (pts.length < 2) continue;
      ctx.beginPath();
      ctx.moveTo(pts[0].x, pts[0].y);
      for (let i = 1; i < pts.length; i += 1) ctx.lineTo(pts[i].x, pts[i].y);
      ctx.lineJoin = "round";
      ctx.lineCap = "round";
      ctx.strokeStyle = dimmed ? "rgba(214, 176, 74, 0.08)" : activeLine === line.id ? "rgba(255, 214, 120, 0.28)" : "rgba(230, 195, 92, 0.16)";
      ctx.lineWidth = activeLine === line.id ? 7 : 4.5;
      ctx.stroke();
      ctx.strokeStyle = dimmed ? "rgba(214, 176, 74, 0.16)" : activeLine === line.id ? "rgba(255, 226, 150, 0.92)" : "rgba(230, 195, 92, 0.55)";
      ctx.lineWidth = activeLine === line.id ? 2.1 : 1.15;
      ctx.stroke();
      if (!dimmed && (activeLine === line.id || zoomRatio > 1.35) && line.shots.length >= 8) {
        ctx.fillStyle = activeLine === line.id ? "rgba(255, 236, 186, 0.92)" : "rgba(226, 232, 240, 0.55)";
        ctx.font = "11px IBM Plex Sans, PingFang SC, sans-serif";
        ctx.fillText(String(line.id), pts[0].x + 8, pts[0].y - 8);
      }
    }

    const marker = clamp(3.5 * Math.sqrt(zoomRatio), 3.3, 9.2);
    for (const shot of shots) {
      const worldPt = world.points.get(shot.index);
      if (!worldPt) continue;
      const pt = toScreen(worldPt, view);
      const isExcluded = excludedSet.has(shot.index);
      if (isExcluded && !showExcluded) continue;
      const isSelected = selectedSet.has(shot.index);
      const isHover = hover?.index === shot.index;
      const dimmed = activeLine != null && shot.line_id !== activeLine;
      const radius = isSelected ? marker + 1.5 : isHover ? marker + 0.8 : marker;
      ctx.globalAlpha = dimmed ? 0.26 : 1;
      if (isSelected || isHover) {
        ctx.beginPath();
        ctx.arc(pt.x, pt.y, radius + 5.5, 0, Math.PI * 2);
        ctx.fillStyle = isSelected ? "rgba(94, 196, 255, 0.18)" : "rgba(255, 255, 255, 0.10)";
        ctx.fill();
      }
      ctx.beginPath();
      ctx.arc(pt.x, pt.y, radius, 0, Math.PI * 2);
      if (isExcluded) {
        ctx.fillStyle = "#1a232c";
        ctx.fill();
        ctx.lineWidth = 1.6;
        ctx.strokeStyle = isSelected ? "#9ad7ff" : "#9aa3ad";
        ctx.stroke();
        ctx.beginPath();
        ctx.moveTo(pt.x - radius * 0.55, pt.y - radius * 0.55);
        ctx.lineTo(pt.x + radius * 0.55, pt.y + radius * 0.55);
        ctx.strokeStyle = isSelected ? "#d7efff" : "#c5ccd3";
        ctx.lineWidth = 1.3;
        ctx.stroke();
      } else {
        ctx.fillStyle = isSelected ? "#7dd3fc" : "#f0c85a";
        ctx.fill();
        ctx.lineWidth = 1.15;
        ctx.strokeStyle = isSelected ? "#e0f2fe" : "#fff1b8";
        ctx.stroke();
      }
      ctx.globalAlpha = 1;
    }

    if (box) {
      ctx.fillStyle = "rgba(90, 168, 255, 0.12)";
      ctx.strokeStyle = "rgba(186, 220, 255, 0.9)";
      ctx.lineWidth = 1;
      const x = Math.min(box.x0, box.x1);
      const y = Math.min(box.y0, box.y1);
      const w = Math.abs(box.x1 - box.x0);
      const h = Math.abs(box.y1 - box.y0);
      ctx.fillRect(x, y, w, h);
      ctx.strokeRect(x, y, w, h);
    }
  }, [shots, world, lines, excludedSet, selectedSet, showExcluded, activeLine, box, size, view, hover]);

  function canvasPoint(event: PointerEvent<HTMLCanvasElement>) {
    const canvas = canvasRef.current;
    if (!canvas) return { x: 0, y: 0 };
    const rect = canvas.getBoundingClientRect();
    return { x: event.clientX - rect.left, y: event.clientY - rect.top };
  }

  function hitShot(x: number, y: number) {
    let best: number | null = null;
    const zoomRatio = viewRef.current.zoom / Math.max(fitZoomRef.current, 0.0001);
    let bestD = Math.max(12, clamp(3.5 * Math.sqrt(zoomRatio), 3.3, 9.2) + 7);
    for (const shot of shots) {
      const worldPt = world.points.get(shot.index);
      if (!worldPt) continue;
      if (excludedSet.has(shot.index) && !showExcluded) continue;
      const pt = toScreen(worldPt, viewRef.current);
      const d = Math.hypot(pt.x - x, pt.y - y);
      if (d < bestD) {
        bestD = d;
        best = shot.index;
      }
    }
    return best;
  }

  function previewBandFor(shot: FrameShot | undefined) {
    if (!shot) return "Color";
    if (shot.bands.includes(previewBand)) return previewBand;
    if (shot.bands.includes("Color")) return "Color";
    return shot.bands[0] || "Color";
  }

  function selectShot(index: number, additive: boolean) {
    const shot = shots.find((item) => item.index === index);
    setActiveLine(shot?.line_id ?? null);
    if (shot?.line_id != null) {
      setOpenLines((prev) => (prev.includes(shot.line_id as number) ? prev : [...prev, shot.line_id as number]));
    }
    setPreviewBand(previewBandFor(shot));
    setSelected((prev) => {
      if (!additive) return [index];
      return prev.includes(index) ? prev.filter((idx) => idx !== index) : [...prev, index];
    });
  }

  function selectLine(line: LineGroup) {
    setActiveLine(line.id);
    setOpenLines((prev) => (prev.includes(line.id) ? prev : [...prev, line.id]));
    const keep = line.shots.filter((shot) => !excludedSet.has(shot.index)).map((shot) => shot.index);
    setSelected(keep);
    setPreviewBand(previewBandFor(line.shots.find((shot) => keep.includes(shot.index)) || line.shots[0]));
  }

  function markUnused() {
    if (!canEdit) return;
    setExcluded((prev) => sortedUnique([...prev, ...selected.filter((idx) => shots.find((s) => s.index === idx)?.has_pos)]));
  }

  function restore() {
    if (!canEdit) return;
    const drop = new Set(selected);
    setExcluded((prev) => prev.filter((idx) => !drop.has(idx)));
  }

  async function save() {
    if (!scan || !canEdit) return;
    setSaving(true);
    try {
      const result = await api.saveFrameExclusions(scan.input_dir, excluded);
      setExcluded(sortedUnique(result.excluded_shot_indexes));
      setSaved(sortedUnique(result.excluded_shot_indexes));
      message.success("已保存。下次提交这个测区时生效。");
    } catch (err) {
      message.error(String((err as Error).message || err));
    } finally {
      setSaving(false);
    }
  }

  function confirmIfDirty(next: () => void) {
    if (!dirty) {
      next();
      return;
    }
    if (window.confirm("还有未保存的排除标记。离开后这些勾选会丢掉。")) next();
  }

  return (
    <div className="cull-page">
      <div className="cull-toolbar mosaic-panel">
        <div className="cull-toolbar-main">
          <div className="cull-dir">
            <Typography.Text type="secondary">测区目录</Typography.Text>
            <DirPicker
              value={inputDir}
              onChange={setInputDir}
              onPick={(path) => confirmIfDirty(() => load(path))}
            />
          </div>
          <Button type="primary" loading={loading} onClick={() => confirmIfDirty(() => load(inputDir))}>
            读取
          </Button>
          <Button type="primary" ghost disabled={!canEdit || !dirty} loading={saving} onClick={save}>
            保存
          </Button>
          <Button
            disabled={!dirty}
            onClick={() => {
              setExcluded(saved);
              setSelected([]);
            }}
          >
            撤销未保存
          </Button>
        </div>
        {scan ? (
          <div className="cull-stats">
            <span>{scan.camera_label}</span>
            <span>曝光 {scan.n_shots}</span>
            <span>有定位 {scan.n_with_pos}</span>
            <span>已排除 {excluded.length}</span>
            <span>仍使用 {nKeep}</span>
            <span className="cull-stats-note">白板、航高和倾角仍由提交后的编目过滤</span>
          </div>
        ) : (
          <Typography.Text type="secondary">一次曝光画一个点。标成不用时，这一拍的全部通道一起排除，原始文件仍留在目录里。</Typography.Text>
        )}
        {scan?.lock_reason ? <Alert type="warning" showIcon message={scan.lock_reason} /> : null}
        {!allowEditRole ? <Alert type="info" showIcon message="当前账号只能查看，不能改排除标记。" /> : null}
        {error ? <Alert type="error" showIcon message={error} /> : null}
      </div>

      <div
        ref={layoutRef}
        className="cull-layout"
        style={{ ["--cull-left" as string]: `${leftWidth}px`, ["--cull-right" as string]: `${rightWidth}px` }}
      >
        <aside className="cull-side mosaic-panel">
          <div className="cull-side-head">
            <strong>工作面板</strong>
            <span>{lines.length ? `${lines.length} 条航线` : ""}</span>
          </div>
          {!scan ? (
            <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="先读取测区" />
          ) : (
            <div className="cull-tree">
              <div className="cull-tree-root">
                <span>{surveyTitle(scan.input_dir)}</span>
                <em>
                  {scan.n_shots} 次
                  {excluded.length ? ` · 排除 ${excluded.length}` : ""}
                </em>
              </div>
              {lines.length === 0 ? (
                <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="没有可画的航线" />
              ) : (
                lines.map((line) => {
                  const dropped = line.shots.filter((shot) => excludedSet.has(shot.index)).length;
                  const opened = openLines.includes(line.id);
                  return (
                    <div key={line.id} className="cull-tree-line">
                      <button
                        type="button"
                        className={activeLine === line.id ? "cull-line-item is-active" : "cull-line-item"}
                        onClick={() => selectLine(line)}
                      >
                        <span className="cull-line-id">
                          <i
                            className={opened ? "cull-tree-caret is-open" : "cull-tree-caret"}
                            onClick={(event) => {
                              event.stopPropagation();
                              setOpenLines((prev) =>
                                prev.includes(line.id) ? prev.filter((id) => id !== line.id) : [...prev, line.id],
                              );
                            }}
                          />
                          航线 {line.id}
                        </span>
                        <span className="cull-line-meta">
                          {line.shots.length} 次
                          {dropped ? ` · 排除 ${dropped}` : ""}
                        </span>
                      </button>
                      {opened
                        ? line.shots.map((shot) => (
                            <button
                              key={shot.index}
                              type="button"
                              className={
                                selectedSet.has(shot.index)
                                  ? "cull-tree-shot is-active"
                                  : excludedSet.has(shot.index)
                                    ? "cull-tree-shot is-dropped"
                                    : "cull-tree-shot"
                              }
                              onClick={(event) => selectShot(shot.index, event.shiftKey)}
                            >
                              <span>曝光 {shot.index}</span>
                              <span>{excludedSet.has(shot.index) ? "不用" : shot.bands.includes("Color") ? "Color" : shot.bands[0]}</span>
                            </button>
                          ))
                        : null}
                    </div>
                  );
                })
              )}
              {noPos.length ? (
                <div className="cull-nopos">
                  无定位 {noPos.length} 次，不进航线，也不能标成不用。
                  {noPos.map((shot) => (
                    <div key={shot.index}>曝光 {shot.index}</div>
                  ))}
                </div>
              ) : null}
            </div>
          )}
        </aside>

        <div
          className={resizing === "left" ? "cull-splitter is-dragging" : "cull-splitter"}
          role="separator"
          aria-orientation="vertical"
          aria-label="调整工作面板宽度"
          onPointerDown={(event) => beginResize("left", event)}
          onPointerMove={moveResize}
          onPointerUp={endResize}
          onPointerCancel={endResize}
        />

        <section className="cull-stage mosaic-panel">
          <div className="cull-stage-bar">
            <div className="cull-stage-actions">
              <Button danger type="primary" disabled={!canEdit || selected.length === 0} onClick={markUnused}>
                标为不用
              </Button>
              <Button disabled={!canEdit || selected.length === 0} onClick={restore}>
                恢复使用
              </Button>
              <Checkbox checked={showExcluded} onChange={(e) => setShowExcluded(e.target.checked)}>
                显示已排除
              </Checkbox>
            </div>
            <Typography.Text type="secondary">选中 {selected.length} 次</Typography.Text>
          </div>
          <div ref={wrapRef} className={panning ? "cull-canvas-wrap is-pan" : "cull-canvas-wrap"}>
            {scan ? (
              <canvas
                ref={canvasRef}
                onPointerDown={(event) => {
                  const pt = canvasPoint(event);
                  const pan = panning || event.button === 1;
                  dragRef.current = {
                    x: pt.x,
                    y: pt.y,
                    moved: false,
                    pan,
                    viewX: viewRef.current.x,
                    viewY: viewRef.current.y,
                  };
                  if (!pan && canEdit) setBox({ x0: pt.x, y0: pt.y, x1: pt.x, y1: pt.y });
                  event.currentTarget.setPointerCapture(event.pointerId);
                }}
                onPointerMove={(event) => {
                  const pt = canvasPoint(event);
                  const drag = dragRef.current;
                  if (!drag) {
                    const hit = hitShot(pt.x, pt.y);
                    setHover(hit == null ? null : { index: hit, x: pt.x, y: pt.y });
                    return;
                  }
                  if (Math.hypot(pt.x - drag.x, pt.y - drag.y) > 4) drag.moved = true;
                  if (drag.pan) {
                    applyView({
                      zoom: viewRef.current.zoom,
                      x: drag.viewX + (pt.x - drag.x),
                      y: drag.viewY + (pt.y - drag.y),
                    });
                    return;
                  }
                  if (canEdit) setBox({ x0: drag.x, y0: drag.y, x1: pt.x, y1: pt.y });
                }}
                onPointerUp={(event) => {
                  const drag = dragRef.current;
                  const pt = canvasPoint(event);
                  dragRef.current = null;
                  setBox(null);
                  if (!drag) return;
                  if (drag.pan && drag.moved) return;
                  if (!drag.moved || !canEdit) {
                    const hit = hitShot(pt.x, pt.y);
                    if (hit == null) {
                      if (!event.shiftKey) setSelected([]);
                      return;
                    }
                    selectShot(hit, event.shiftKey);
                    return;
                  }
                  const x0 = Math.min(drag.x, pt.x);
                  const x1 = Math.max(drag.x, pt.x);
                  const y0 = Math.min(drag.y, pt.y);
                  const y1 = Math.max(drag.y, pt.y);
                  const picked = shots
                    .filter((shot) => {
                      const worldPt = world.points.get(shot.index);
                      if (!worldPt) return false;
                      if (excludedSet.has(shot.index) && !showExcluded) return false;
                      const pos = toScreen(worldPt, viewRef.current);
                      return pos.x >= x0 && pos.x <= x1 && pos.y >= y0 && pos.y <= y1;
                    })
                    .map((shot) => shot.index);
                  setActiveLine(null);
                  setSelected(event.shiftKey ? sortedUnique([...selected, ...picked]) : picked);
                }}
                onPointerLeave={() => setHover(null)}
                onDoubleClick={() => fitAll()}
              />
            ) : (
              <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="读取测区后显示相机位置" />
            )}
            {scan ? (
              <>
                <div className="cull-zoom">
                  <Tooltip title="放大">
                    <button type="button" onClick={() => zoomAt(1.25, size.width / 2, size.height / 2)}>
                      <PlusOutlined />
                    </button>
                  </Tooltip>
                  <div className="cull-zoom-level">{Math.round((view.zoom / Math.max(fitZoomRef.current, 0.0001)) * 100)}%</div>
                  <Tooltip title="缩小">
                    <button type="button" onClick={() => zoomAt(0.8, size.width / 2, size.height / 2)}>
                      <MinusOutlined />
                    </button>
                  </Tooltip>
                  <Tooltip title="适应窗口">
                    <button type="button" onClick={() => fitAll()}>
                      <CompressOutlined />
                    </button>
                  </Tooltip>
                  <Tooltip title="拖动画布。轻点仍可选中曝光，也可按住空格拖动">
                    <button type="button" className={panMode ? "is-on" : ""} onClick={() => setPanMode((value) => !value)}>
                      <DragOutlined />
                    </button>
                  </Tooltip>
                </div>
                <div className="cull-legend">
                  <span>
                    <i style={{ background: "#f0c85a" }} />
                    仍会使用
                  </span>
                  <span>
                    <i style={{ background: "#7dd3fc" }} />
                    当前选中
                  </span>
                  <span>
                    <i className="is-excluded" />
                    已排除
                  </span>
                </div>
                <div className="cull-hint">滚轮缩放 · 拖动画布 · 轻点选中 · 双击复位</div>
                {hover && hoverShot ? (
                  <div className="cull-hover" style={{ left: hover.x + 14, top: hover.y + 14 }}>
                    曝光 {hoverShot.index}
                    {hoverShot.line_id != null ? ` · 航线 ${hoverShot.line_id}` : ""}
                    {excludedSet.has(hoverShot.index) ? " · 已排除" : ""}
                  </div>
                ) : null}
              </>
            ) : null}
          </div>
          {scan && filmShots.length ? (
            <div className="cull-film">
              <div className="cull-film-head">
                <strong>航线 {activeLine} 的拍摄</strong>
                <span>{filmShots.length} 张航片缩略图，点一张可切换波段</span>
              </div>
              <div className="cull-film-strip">
                {filmShots.map((shot) => (
                  <button
                    key={shot.index}
                    type="button"
                    className={
                      selectedSet.has(shot.index)
                        ? "cull-film-item is-active"
                        : excludedSet.has(shot.index)
                          ? "cull-film-item is-dropped"
                          : "cull-film-item"
                    }
                    onClick={(event) => selectShot(shot.index, event.shiftKey)}
                  >
                    {shot.bands.includes("Color") ? (
                      <ShotPreview
                        inputDir={scan.input_dir}
                        shotIndex={shot.index}
                        band="Color"
                        maxSide={160}
                        alt={`曝光 ${shot.index}`}
                      />
                    ) : (
                      <div className="cull-thumb-fallback">无 Color</div>
                    )}
                    <span>
                      {shot.index}
                      {excludedSet.has(shot.index) ? " · 不用" : ""}
                    </span>
                  </button>
                ))}
              </div>
            </div>
          ) : scan ? (
            <div className="cull-film is-empty">点左侧航线，或点图上的曝光，这里会显示对应拍摄的照片。</div>
          ) : null}
        </section>

        <div
          className={resizing === "right" ? "cull-splitter is-dragging" : "cull-splitter"}
          role="separator"
          aria-orientation="vertical"
          aria-label="调整当前曝光面板宽度"
          onPointerDown={(event) => beginResize("right", event)}
          onPointerMove={moveResize}
          onPointerUp={endResize}
          onPointerCancel={endResize}
        />

        <aside className="cull-side mosaic-panel cull-inspect">
          <div className="cull-side-head">
            <strong>当前曝光</strong>
            {selected.length === 1 && current ? (
              <span className={excludedSet.has(current.index) ? "cull-status is-dropped" : "cull-status"}>
                {excludedSet.has(current.index) ? "不用" : "使用"}
              </span>
            ) : selected.length > 1 ? (
              <span>{selected.length} 次</span>
            ) : null}
          </div>
          {selected.length === 1 && current && scan ? (
            <div className="cull-detail">
              <div className="cull-preview">
                <ShotPreview
                  inputDir={scan.input_dir}
                  shotIndex={current.index}
                  band={activePreviewBand}
                  maxSide={480}
                  alt={`曝光 ${current.index} ${activePreviewBand}`}
                />
                <div className="cull-preview-caption">
                  曝光 {current.index}
                  {current.line_id != null ? ` · 航线 ${current.line_id}` : ""}
                  {` · ${activePreviewBand}`}
                </div>
              </div>
              <div className="cull-bands">
                {previewBands.map((band) => (
                  <button
                    key={band}
                    type="button"
                    className={band === activePreviewBand ? "is-on" : ""}
                    onClick={() => setPreviewBand(band)}
                  >
                    {band}
                  </button>
                ))}
              </div>
              <dl className="cull-meta">
                <div>
                  <dt>经度</dt>
                  <dd>{current.lon ?? "—"}</dd>
                </div>
                <div>
                  <dt>纬度</dt>
                  <dd>{current.lat ?? "—"}</dd>
                </div>
                <div>
                  <dt>航高</dt>
                  <dd>{current.alt_m == null ? "—" : `${current.alt_m} m`}</dd>
                </div>
                <div>
                  <dt>相对航高</dt>
                  <dd>{current.agl_m == null ? "—" : `${current.agl_m} m`}</dd>
                </div>
              </dl>
              <div className="cull-detail-actions">
                <Button danger type="primary" block disabled={!canEdit} onClick={markUnused}>
                  标为不用
                </Button>
                <Button block disabled={!canEdit} onClick={restore}>
                  恢复使用
                </Button>
              </div>
            </div>
          ) : selected.length > 1 ? (
            <div className="cull-detail">
              <p className="cull-detail-lead">已选中 {selected.length} 次曝光。可整批标为不用，或点其中一张查看照片。</p>
              <p>{selected.join("、")}</p>
              <div className="cull-detail-actions">
                <Button danger type="primary" block disabled={!canEdit} onClick={markUnused}>
                  把选中的标为不用
                </Button>
                <Button block disabled={!canEdit} onClick={restore}>
                  恢复选中的曝光
                </Button>
              </div>
            </div>
          ) : (
            <Typography.Text type="secondary">点工作面板里的航线，下方会列出这条航线拍到的照片。再点一张，可切换波段并标为不用。</Typography.Text>
          )}
        </aside>
      </div>
    </div>
  );
}
