"""从 run.log 拆出每个流程节点里完成的功能、耗时和统计，并写入任务表。"""

from __future__ import annotations

import logging
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("uvicorn.error")

# 阶段墙钟：同一节点内两条日志超过此间隔视为睡眠/死机，不计入（正射块进度常见数分钟一行）。
STAGE_RUN_IDLE_GAP_S = 7200.0

STAGES = (
    "S0_io",
    "S1_catalog",
    "S2_at",
    "S3_dense",
    "S4_dsm",
    "S5_ortho",
    "S6_report",
)

_TS = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")
_START = re.compile(r"start (S\d_[A-Za-z0-9_]+)\s*(.*)$")
_SECS = re.compile(r"(\d+(?:\.\d+)?)s")
# 块进度，以及空三里「已提取 / 已匹配」的心跳。这些行只给日志看，不单列成一步。
_PROGRESS = re.compile(r"\d+\s*/\s*\d+\s*块|^已(?:提取|匹配)\s+\d+\s*/\s*\d+")
_AT_PARALLEL = re.compile(r"空三并行\s+(\d+)\s*进程")
_POOL = re.compile(r"(\d+)\s*块\s*/\s*\d+\s*段\s*/\s*(\d+)\s*进程")


def _parse_ts(text: str) -> datetime | None:
    match = _TS.match(text.strip())
    if not match:
        return None
    return datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)


def _message(line: str) -> str:
    text = line.strip()
    text = _TS.sub("", text).strip()
    if " INFO " in text:
        text = text.split(" INFO ", 1)[1]
        if " " in text:
            # job <uuid> 后面才是正文
            parts = text.split(" ", 2)
            if len(parts) == 3 and parts[0] == "job":
                text = parts[2]
    return text.strip()


def _explicit_seconds(text: str) -> float | None:
    found = _SECS.findall(text)
    if not found:
        return None
    return float(found[0])


def _strip_seconds(text: str) -> str:
    return _SECS.sub("", text).replace("，，", "，").strip(" ，,")


def _ms_share_detail(text: str) -> str:
    """「多光谱正射几何共用 450nm/550nm，48 进程。……」收成波段和进程数。"""
    body = text.removeprefix("多光谱正射几何共用").strip()
    names, _, rest = body.partition("，")
    procs = re.search(r"(\d+)\s*进程", rest)
    bits = [names.strip("。")] if names.strip("。") else []
    if procs:
        bits.append(f"{procs.group(1)} 个进程")
    return " · ".join(bits)


_ALIGN_PROGRESS = re.compile(r"^波段配准：(逐曝光匹配|影像复核|局部残差)\s+(\d+)\s*/\s*(\d+)")
_ALIGN_OFFSET = re.compile(
    r"^波段配准：(\S+)\s*→\s*(\S+)\s+(\d+)/(\d+)\s*次曝光直接对上，中位偏移\s*\(([^)]+)\)\s*px"
)
_ALIGN_MISS = re.compile(r"^波段配准：(\S+)\s*→\s*(\S+)\s+一次都没对上")
_QA_PAIR = re.compile(r"^通道对齐\s+(.+?)：.*?中位\s+(\S+)\s*px，P95\s+(\S+)\s*px")
_MS_POOL = re.compile(r"^正射多光谱（几何共用 .+?）：\s*\d+\s*块，\s*(\d+)\s*进程")
_TILE_PROGRESS = re.compile(r"(\d+)\s*/\s*(\d+)\s*块")
_DENSE_POOL = re.compile(r"(\d+)\s*块(?:\s*/\s*\d+\s*段)?\s*[/，,]\s*(\d+)\s*进程")
_AT_EXTRACT = re.compile(r"已提取\s+(\d+)\s*/\s*(\d+)")
_AT_MATCH = re.compile(r"已匹配\s+(\d+)\s*/\s*(\d+)")
_TRI_PROGRESS = re.compile(r"^前方交会(?:：整理观测)?\s+(\d+)\s*/\s*(\d+)")
_BA_ROUND = re.compile(r"^平差\s+第\s+(\d+)\s*/\s*(\d+)\s*轮")
_COARSE_TILE = re.compile(r"^粗格网密集匹配\s+(\d+)\s*/\s*(\d+)\s*块")
_FINE_TILE = re.compile(r"^密集匹配\s+(\d+)\s*/\s*(\d+)\s*块")
_MS_TILE = re.compile(r"^正射多光谱（.+?）\s+(\d+)\s*/\s*(\d+)\s*块")
_ALIGN_PROGRESS_STEP = {
    "逐曝光匹配": "波段匹配",
    "影像复核": "影像复核",
    "局部残差": "局部残差",
}


def _join_detail(left: str, right: str) -> str:
    left = (left or "").strip(" ，,·")
    right = (right or "").strip(" ，,·")
    if not left:
        return right
    if not right or right in left:
        return left
    return f"{left} · {right}"


def _set_progress_detail(step: dict, done: int, total: int) -> None:
    base = re.sub(r"(?: · )?已完成 \d+/\d+", "", step.get("detail") or "").strip(" ·")
    step["detail"] = _join_detail(base, f"已完成 {done}/{total}")


def _clear_progress_detail(step: dict) -> None:
    step["detail"] = re.sub(r"(?: · )?已完成 \d+/\d+", "", step.get("detail") or "").strip(" ·")


def _close_open_steps(steps: list[dict], ts: datetime | None) -> None:
    """后一步开始时，把还开着的前一步收到这一刻。"""
    if not isinstance(ts, datetime):
        return
    for step in steps:
        if not step.get("_open"):
            continue
        start = step.get("_ts")
        if step.get("elapsed_s") is None and isinstance(start, datetime) and ts >= start:
            step["elapsed_s"] = (ts - start).total_seconds()
        step["_open"] = False
        step["status"] = "done"
        step["_ts"] = ts
        _clear_progress_detail(step)


def _find_step(steps: list[dict], name: str) -> dict | None:
    for step in reversed(steps):
        if step.get("name") == name:
            return step
    return None


def _open_named_step(steps: list[dict], name: str, detail: str, ts: datetime | None) -> dict:
    step = _find_step(steps, name)
    if step is not None:
        if step.get("_open") and detail:
            step["detail"] = _join_detail(step.get("detail") or "", detail)
        return step
    opened = _step(name, detail, None, ts)
    opened["_open"] = True
    steps.append(opened)
    return opened


def _merge_open_step(prev: dict, step: dict, ts: datetime | None) -> None:
    procs = re.search(r"\d+\s*个进程", prev.get("detail") or "")
    if step.get("detail"):
        prev["detail"] = step["detail"]
    _clear_progress_detail(prev)
    if procs and "进程" not in (prev.get("detail") or ""):
        prev["detail"] = _join_detail(prev.get("detail") or "", procs.group(0))
    if step.get("elapsed_s") is not None:
        prev["elapsed_s"] = step["elapsed_s"]
    elif ts is not None and isinstance(prev.get("_ts"), datetime):
        prev["elapsed_s"] = max(0.0, (ts - prev["_ts"]).total_seconds())
    prev["_open"] = False
    prev["status"] = "done"
    if ts is not None:
        prev["_ts"] = ts
    if prev.get("gpu") or step.get("gpu"):
        prev["gpu"] = True


def _note_live_progress(stage: str, steps: list[dict], msg: str, ts: datetime | None, share: dict | None) -> None:
    """进度行不单列成一步，但要写进当前正在跑的子节点。"""
    extract = _AT_EXTRACT.search(msg)
    if stage == "S2_at" and extract:
        step = _open_named_step(steps, "特征提取", "", ts)
        if step.get("_open"):
            _set_progress_detail(step, int(extract.group(1)), int(extract.group(2)))
    matched = _AT_MATCH.search(msg)
    if stage == "S2_at" and matched:
        step = _open_named_step(steps, "像对匹配", "", ts)
        if step.get("_open"):
            _set_progress_detail(step, int(matched.group(1)), int(matched.group(2)))
    tri = _TRI_PROGRESS.match(msg)
    if stage == "S2_at" and tri:
        step = _open_named_step(steps, "前方交会", "", ts)
        if step.get("_open"):
            _set_progress_detail(step, int(tri.group(1)), int(tri.group(2)))
    rounds = _BA_ROUND.match(msg)
    if stage == "S2_at" and rounds:
        current = next((step for step in reversed(steps) if str(step.get("name") or "").startswith("平差阶段") and step.get("_open")), None)
        if current is None:
            current = _find_step(steps, "平差")
        if current is not None and current.get("_open"):
            _set_progress_detail(current, int(rounds.group(1)), int(rounds.group(2)))
    coarse = _COARSE_TILE.match(msg)
    if stage == "S3_dense" and coarse:
        step = _open_named_step(steps, "粗格网", "", ts)
        if step.get("_open"):
            _set_progress_detail(step, int(coarse.group(1)), int(coarse.group(2)))
    fine = _FINE_TILE.match(msg)
    if stage == "S3_dense" and fine:
        step = _open_named_step(steps, "细格网", "", ts)
        if step.get("_open"):
            _set_progress_detail(step, int(fine.group(1)), int(fine.group(2)))
    tile = _MS_TILE.match(msg)
    if stage == "S5_ortho" and tile and share is not None and not share.get("closed"):
        share["progress"] = (int(tile.group(1)), int(tile.group(2)))
        share["detail"] = _join_detail(
            re.sub(r"(?: · )?已完成 \d+/\d+", "", share.get("detail") or "").strip(" ·"),
            f"已完成 {tile.group(1)}/{tile.group(2)}",
        )


def _align_match_detail(text: str) -> str:
    body = text.removeprefix("波段配准：").strip()
    shots = re.search(r"(\d+)\s*次曝光", body)
    procs = re.search(r"(\d+)\s*进程", body)
    ref = re.search(r"先对\s+([^\s，,]+)", body)
    bits: list[str] = []
    if shots:
        bits.append(f"{shots.group(1)} 次曝光")
    if ref:
        bits.append(f"参考 {ref.group(1)}")
    if "相邻波段" in body:
        bits.append("相邻波段关系")
    if "再对 Color" in body or "再对" in body:
        primary = re.search(r"再对\s+([^\s，,]+)", body)
        if primary:
            bits.append(f"再对 {primary.group(1)}")
    if procs:
        bits.append(f"{procs.group(1)} 个进程")
    return " · ".join(bits) if bits else _dot_join(body)


def _align_summary_detail(text: str) -> str:
    body = text.removeprefix("波段配准：").strip()
    return _dot_join(body.replace("；", "，"))


def _update_s5_log(steps: list[dict], msg: str, ts: datetime | None, share: dict | None) -> bool:
    """进度和分波段结果并进当前这一步，不另起一行。"""
    progress = _ALIGN_PROGRESS.match(msg)
    if progress:
        name = _ALIGN_PROGRESS_STEP[progress.group(1)]
        step = _find_step(steps, name)
        if step is not None:
            _set_progress_detail(step, int(progress.group(2)), int(progress.group(3)))
        return True
    offset = _ALIGN_OFFSET.match(msg)
    if offset:
        step = _find_step(steps, "波段匹配")
        if step is not None:
            _close_open_steps([step], ts)
            bit = f"{offset.group(1)} {offset.group(3)}/{offset.group(4)}"
            step["detail"] = _join_detail(step.get("detail") or "", bit)
        return True
    missed = _ALIGN_MISS.match(msg)
    if missed:
        step = _find_step(steps, "波段匹配")
        if step is not None:
            _close_open_steps([step], ts)
            step["detail"] = _join_detail(step.get("detail") or "", f"{missed.group(1)} 未对上")
        return True
    pair = _QA_PAIR.match(msg)
    if pair:
        step = _find_step(steps, "通道对齐")
        if step is not None:
            step["detail"] = _join_detail(step.get("detail") or "", f"{pair.group(1)} P95 {pair.group(3)} px")
        return True
    pool = _MS_POOL.match(msg)
    if pool and share is not None:
        detail = share.get("detail") or ""
        detail = re.sub(r"\d+\s*个进程", f"{pool.group(1)} 个进程", detail)
        if "进程" not in detail:
            detail = _join_detail(detail, f"{pool.group(1)} 个进程")
        share["detail"] = detail
        return True
    return False


def _shared_ortho_step(share: dict) -> dict | None:
    """块进度的最后一行是计算结束。没有进度就不能从写出时间里拆出计算。"""
    start = share.get("start")
    end = share.get("end")
    if not isinstance(start, datetime) or not isinstance(end, datetime) or end <= start:
        return None
    detail = re.sub(r"(?: · )?已完成 \d+/\d+", "", share.get("detail") or "").strip(" ·")
    return _step("多光谱正射", detail, max(0.0, (end - start).total_seconds()), end)


def _uses_gpu(text: str) -> bool:
    """这行日志是在用显卡，而不是退回 CPU。"""
    if "半全局聚合 GPU" in text:
        return True
    if "使用 CPU" in text or "用 CPU" in text:
        return False
    return re.search(r"GPU\s*\d", text) is not None


def _gpu_step_name(stage: str, msg: str) -> str | None:
    """用了显卡的那一行，对应哪一个分项。平差阶段要等后面的「阶段 N」才落得上。"""
    if not _uses_gpu(msg):
        return None
    body = _strip_seconds(msg)
    if stage == "S2_at":
        if body.startswith("特征提取"):
            return "特征提取"
        if body.startswith("前方交会"):
            return "前方交会"
        if body.startswith("平差"):
            return "平差阶段"
    if stage == "S3_dense":
        if body.startswith("粗格网"):
            return "粗格网"
        if body.startswith("密集匹配"):
            return "细格网"
    if stage == "S5_ortho":
        band = re.search(r"\(([^)]+)\)\s*[：:]", body)
        if band:
            return f"正射 {band.group(1)}"
    return None


def _gpu_hit(name: str, target: str) -> bool:
    if target == "平差阶段":
        return name.startswith("平差阶段")
    return name == target


def _mark_gpu(steps: list[dict], target: str) -> bool:
    if steps and _gpu_hit(steps[-1]["name"], target):
        steps[-1]["gpu"] = True
        return True
    return False


def _step(name: str, detail: str, elapsed: float | None, ts: datetime | None, *, status: str = "done") -> dict:
    return {
        "name": name,
        "detail": detail.strip(" ，,"),
        "elapsed_s": elapsed,
        "status": status,
        "_ts": ts,
    }


def _finish_elapsed(steps: list[dict]) -> None:
    """每个子步骤的耗时只取它自己的开始到结束。

    有日志写明的秒数就用那个数。否则用上一条到这一条的间隔。
    阶段入口（正射波段、路径校验）不是一项工作，不占这段时间。
    再次进入同一阶段时，起点改到这次的 start，上一段到这次之间的中断不算。
    """
    prev: datetime | None = None
    for step in steps:
        ts = step.get("_ts")
        anchor = step.pop("_anchor", None)
        restart = step.pop("_restart", False)
        marker = step.pop("_marker", False)
        if restart:
            prev = anchor if isinstance(anchor, datetime) else None
        if marker:
            if ts is not None:
                prev = ts
            step.pop("_ts", None)
            continue
        if step["elapsed_s"] is None and prev is None and isinstance(anchor, datetime):
            prev = anchor
        if step.pop("_open", False):
            # 开工行的耗时收到本阶段最后一条，下一项从那里接着算。
            until = step.pop("_until", None)
            prev = until if isinstance(until, datetime) else ts
            step.pop("_ts", None)
            continue
        if step["elapsed_s"] is None and prev is not None and ts is not None:
            step["elapsed_s"] = max(0.0, (ts - prev).total_seconds())
        if ts is not None:
            prev = ts
        step.pop("_ts", None)


def _seal_open(steps: list[dict], end: datetime | None, status: str) -> None:
    """细格网的日志在开扫前打出。耗时从这一行记到本阶段最后一条，而不是到下一行。"""
    if not isinstance(end, datetime):
        return
    for step in steps:
        if not step.get("_open"):
            continue
        ts = step.get("_ts")
        if step["elapsed_s"] is None and isinstance(ts, datetime) and end >= ts:
            step["elapsed_s"] = (end - ts).total_seconds()
        step["_until"] = end
        if status == "running":
            step["status"] = "running"
        else:
            _clear_progress_detail(step)


def parse_stage_steps(
    text: str,
    *,
    current_stage: str | None = None,
    running: bool = False,
    now: datetime | None = None,
    alive: bool = True,
) -> dict[str, list[dict]]:
    """把日志拆成 stage_id → 功能列表。进度刷屏（10/825 块）不单列。"""
    buckets: dict[str, list[dict]] = {stage: [] for stage in STAGES}
    current: str | None = None
    at_workers: int | None = None
    pending_dense: int | None = None
    ortho_open: dict[str, datetime] = {}
    # 几何共用：计算在各波段写出之前结束。用最后一条块进度把计算和写出拆开。
    share: dict | None = None
    # 同一阶段再次 start 后，下一行从这次 start 起算，不能去减上一次的时间。
    restart_next: set[str] = set()
    anchors: dict[str, datetime] = {}
    # 含块进度。细格网的开工行早于真正扫完，耗时要收到本阶段最后一条。
    last_seen: dict[str, datetime] = {}
    pending_gpu: str | None = None
    ba_progress: tuple[int, int] | None = None
    for raw in text.splitlines():
        msg = _message(raw)
        if not msg or "mq publisher" in msg or msg.startswith("RuntimeWarning"):
            continue
        ts = _parse_ts(raw)
        if msg.startswith("start input="):
            if current in buckets:
                restart_next.add(current)
            current = None
            continue
        started = _START.search(msg)
        if started:
            pending_gpu = None
            if started.group(1) == "S2_at":
                ba_progress = None
            current = started.group(1)
            tail = started.group(2).strip()
            if current in buckets and ts is not None:
                anchors[current] = ts
            if current in buckets and buckets[current]:
                restart_next.add(current)
            if current in buckets and tail and tail not in {"进入主计算", "空三 / 稀疏重建", "密集匹配"}:
                name = _start_name(current, tail)
                steps = buckets[current]
                # 中断后续跑会再打一行 start。上次进入还没有分项时，不另起一行。
                if (
                    steps
                    and steps[-1]["name"] == name
                    and not steps[-1]["detail"]
                    and steps[-1]["elapsed_s"] is None
                ):
                    steps[-1]["_restart"] = True
                    steps[-1]["_ts"] = ts
                else:
                    step = _step(name, "", None, ts)
                    step["_marker"] = True
                    if steps:
                        step["_restart"] = True
                    steps.append(step)
            continue
        if current not in buckets:
            continue
        if ts is not None:
            last_seen[current] = ts
        _note_live_progress(current, buckets[current], msg, ts, share)
        rounds = _BA_ROUND.match(msg)
        if current == "S2_at" and rounds:
            ba_progress = (int(rounds.group(1)), int(rounds.group(2)))
        if current == "S5_ortho" and msg.startswith("多光谱正射几何共用"):
            _close_open_steps(buckets[current], ts)
            share = {"start": ts, "end": ts, "detail": _ms_share_detail(msg), "closed": False}
            continue
        if current == "S5_ortho" and _update_s5_log(buckets[current], msg, ts, share):
            continue
        if current == "S5_ortho" and msg.startswith("多光谱正射计算完成"):
            # 耗时取日志起止。自报的 perf_counter 在虚拟机里会比墙上时间短一截，不能拿来入账。
            if share is not None and ts is not None:
                share["end"] = ts
                share["closed"] = True
            elapsed = None
            if share is not None:
                start = share.get("start")
                end = share.get("end")
                if isinstance(start, datetime) and isinstance(end, datetime) and end >= start:
                    elapsed = (end - start).total_seconds()
            if elapsed is None:
                elapsed = _explicit_seconds(msg)
            detail = share.get("detail") if share else ""
            detail = re.sub(r"(?: · )?已完成 \d+/\d+", "", detail or "").strip(" ·")
            buckets[current].append(_step("多光谱正射", detail or "", elapsed, ts))
            continue
        if _PROGRESS.search(msg):
            if current == "S5_ortho" and share is not None and not share["closed"] and ts is not None:
                share["end"] = ts
            tile = _TILE_PROGRESS.search(msg)
            if current == "S5_ortho" and tile and buckets[current]:
                last = buckets[current][-1]
                if last.get("_open") and str(last.get("name") or "").startswith("正射 "):
                    _set_progress_detail(last, int(tile.group(1)), int(tile.group(2)))
            continue
        gpu_target = _gpu_step_name(current, msg)
        step = _classify(current, msg, ts, ortho_open)
        if step is not None and gpu_target and _gpu_hit(step["name"], gpu_target):
            step["gpu"] = True
            gpu_target = None
        if step is None:
            # 平差的 GPU 行在「阶段 N」之前。上一阶段已经在列表末尾，不能记到它头上。
            if gpu_target and (gpu_target == "平差阶段" or not _mark_gpu(buckets[current], gpu_target)):
                pending_gpu = gpu_target
            parallel = _AT_PARALLEL.search(msg)
            if parallel:
                at_workers = int(parallel.group(1))
            pool = _DENSE_POOL.search(msg) or _POOL.search(msg)
            if pool and current == "S3_dense":
                n_proc = int(pool.group(2))
                last = buckets[current][-1] if buckets[current] else None
                if last is not None and last["name"] in {"粗格网", "细格网"} and "进程" not in last["detail"]:
                    last["detail"] = f"{last['detail']} · {n_proc} 个进程" if last["detail"] else f"{n_proc} 个进程"
                else:
                    pending_dense = n_proc
            continue
        if current in restart_next:
            step["_restart"] = True
            restart_next.discard(current)
            if current in anchors:
                step["_anchor"] = anchors[current]
        elif not buckets[current] and current in anchors:
            step["_anchor"] = anchors[current]
        if step["name"] in {"特征提取", "像对匹配"} and at_workers:
            extra = f"{at_workers} 个进程"
            step["detail"] = f"{step['detail']} · {extra}" if step["detail"] else extra
        if (
            step["name"] == "细格网"
            and buckets[current]
            and buckets[current][-1]["name"] == "细格网"
            and buckets[current][-1].get("_open")
        ):
            prev_step = buckets[current][-1]
            if step["detail"]:
                prev_step["detail"] = (
                    f"{prev_step['detail']} · {step['detail']}" if prev_step["detail"] else step["detail"]
                )
            if step.get("gpu"):
                prev_step["gpu"] = True
            continue
        if pending_gpu and _gpu_hit(step["name"], pending_gpu):
            step["gpu"] = True
            pending_gpu = None
        open_same = _find_step(buckets[current], step["name"])
        if (
            open_same is not None
            and open_same.get("_open")
            and step.get("_open")
            and step["name"] not in {"细格网"}
        ):
            if step.get("detail"):
                open_same["detail"] = _join_detail(open_same.get("detail") or "", step["detail"])
            if step.get("gpu"):
                open_same["gpu"] = True
            continue
        if (
            open_same is not None
            and open_same.get("_open")
            and not step.get("_open")
            and step["name"] not in {"细格网"}
        ):
            if step["name"].startswith("正射 ") and step.get("detail"):
                step["detail"] = _join_detail(open_same.get("detail") or "", step["detail"])
            _merge_open_step(open_same, step, ts)
            if current == "S5_ortho":
                _close_open_steps([other for other in buckets[current] if other is not open_same], ts)
            continue
        if current == "S2_at" and step["name"] not in {"特征提取", "像对匹配", "平差"} and not str(step["name"]).startswith("平差阶段"):
            _close_open_steps(
                [other for other in buckets[current] if other.get("name") in {"特征提取", "像对匹配", "前方交会"}],
                ts,
            )
        if current == "S5_ortho":
            _close_open_steps(buckets[current], ts)
        if (
            buckets[current]
            and buckets[current][-1]["name"] == step["name"]
            and buckets[current][-1].get("gpu")
        ):
            step["gpu"] = True
        if step["name"] in {"粗格网", "细格网"} and pending_dense and "进程" not in step["detail"]:
            step["detail"] = f"{step['detail']} · {pending_dense} 个进程" if step["detail"] else f"{pending_dense} 个进程"
            pending_dense = None
        if (
            current == "S5_ortho"
            and share is not None
            and not share["closed"]
            and step["name"].startswith("正射 ")
        ):
            shared = _shared_ortho_step(share)
            if shared is not None:
                buckets[current].append(shared)
                share["closed"] = True
        buckets[current].append(step)
    if share is not None and not share["closed"]:
        if running and alive and current_stage == "S5_ortho" and share.get("start") is not None:
            elapsed = None if now is None else max(0.0, (now - share["start"]).total_seconds())
            detail = share.get("detail") or ""
            buckets["S5_ortho"].append(
                _step("多光谱正射", detail, elapsed, now, status="running")
            )
        else:
            shared = _shared_ortho_step(share)
            if shared is not None:
                buckets["S5_ortho"].append(shared)
    for stage, steps in buckets.items():
        last_ts = steps[-1].get("_ts") if steps else None
        last_name = steps[-1]["name"] if steps else ""
        alive_here = running and alive and stage == current_stage
        end = now if alive_here else last_seen.get(stage)
        _seal_open(steps, end, "running" if alive_here else "done")
        _finish_elapsed(steps)
        if running and alive and stage == current_stage and steps and steps[-1]["status"] == "done":
            nxt = _next_name(last_name)
            if nxt:
                # 进程还在时，这一步从上一行日志记到现在。进程已经不在，就停在上一行，不能把死机空档算进去。
                elapsed = None
                if now is not None and last_ts is not None:
                    elapsed = max(0.0, (now - last_ts).total_seconds())
                appended = {
                    "name": nxt,
                    "detail": "",
                    "elapsed_s": elapsed,
                    "status": "running",
                    "started_at": last_ts.isoformat() if last_ts is not None else None,
                }
                if stage == "S2_at" and nxt == "平差" and ba_progress is not None:
                    _set_progress_detail(appended, ba_progress[0], ba_progress[1])
                steps.append(appended)
        elif running and alive and stage == "S2_at" and stage == current_stage and ba_progress is not None:
            current_ba = next((step for step in reversed(steps) if step.get("status") == "running" and (step.get("name") == "平差" or str(step.get("name") or "").startswith("平差阶段"))), None)
            if current_ba is not None:
                _set_progress_detail(current_ba, ba_progress[0], ba_progress[1])
    return buckets


def _start_name(stage: str, tail: str) -> str:
    names = {
        "S0_io": "路径校验",
        "S4_dsm": "写出 DSM",
        "S5_ortho": "正射波段",
        "S6_report": "质量报告",
    }
    if stage in names:
        return names[stage]
    if tail.startswith("复用"):
        return "复用已有成果"
    return tail


def _classify(stage: str, msg: str, ts: datetime | None, ortho_open: dict[str, datetime]) -> dict | None:
    elapsed = _explicit_seconds(msg)
    body = _strip_seconds(msg)
    if stage == "S2_at":
        if body.startswith("曝光"):
            return _step("影像筛选", _screen_detail(body), elapsed, ts)
        if body.startswith("候选像对"):
            return _step("候选像对", _pair_detail(body), elapsed, ts)
        if body.startswith("特征提取："):
            opened = _step("特征提取", body.removeprefix("特征提取").strip(" ：:"), None, ts)
            opened["_open"] = True
            return opened
        if body.startswith("特征提取"):
            return _step("特征提取", body.removeprefix("特征提取").strip(), elapsed, ts)
        if body.startswith("匹配："):
            opened = _step("像对匹配", body.removeprefix("匹配").strip(" ：:"), None, ts)
            opened["_open"] = True
            return opened
        if body.startswith("匹配"):
            return _step("像对匹配", body.removeprefix("匹配").strip(), elapsed, ts)
        if body.startswith("连接点已释放"):
            return None
        if body.startswith("连接点"):
            return _step("连接点", _dot_join(body.removeprefix("连接点")), elapsed, ts)
        if body.startswith("前方交会："):
            opened = _step("前方交会", body.removeprefix("前方交会").strip(" ：:"), None, ts)
            opened["_open"] = True
            return opened
        if body.startswith("交会"):
            return _step("前方交会", _dot_join(body.removeprefix("交会")), elapsed, ts)
        stage_no = re.match(r"阶段(\d+)\s*(.*)", body)
        if stage_no:
            return _step(f"平差阶段{stage_no.group(1)}", _tidy_ba(stage_no.group(2)), elapsed, ts)
        if body.startswith("平差阶段3已关闭"):
            return _step("平差阶段3", "已关闭，停在阶段2（焦距、主点、k1、k2）", elapsed, ts)
        if body.startswith("空三并行") or body.startswith("空三波段") or body.startswith("空三只解"):
            return None
        # 只有收尾那行「空三 12.0s，稀疏重建合计」才是平差合计。波段说明打在候选像对之前。
        if body.startswith("空三") and "稀疏重建" in body:
            return _step("平差", body.removeprefix("空三").strip(), elapsed, ts)
        if body.startswith("复用空三"):
            return _step("复用空三", body, elapsed, ts)
        return None
    if stage == "S3_dense":
        if body.startswith("DSM GSD") or body.startswith("锁定交付格网"):
            return _step("分辨率", _gsd_detail(body), elapsed, ts)
        if body.startswith("高程搜索半宽"):
            return _step("高程搜索", body.removeprefix("高程搜索半宽").strip(), elapsed, ts)
        if body.startswith("粗格网搜索") or (body.startswith("粗格网密集匹配：") and "块" not in body):
            opened = _step("粗格网", body.split("：", 1)[-1].strip() if "：" in body else body.removeprefix("粗格网搜索").strip(), None, ts)
            opened["_open"] = True
            return opened
        if body.startswith("粗格网解出"):
            return _step("粗格网", _dot_join(body.removeprefix("粗格网")), elapsed, ts)
        if body.startswith("密集匹配：") and "块" not in body:
            # 这行在扫格网之前打出。耗时收到本阶段最后一条，不能只算到下一行。
            opened = _step("细格网", body.removeprefix("密集匹配：").strip(), None, ts)
            opened["_open"] = True
            return opened
        if body.startswith("复用 DSM"):
            return _step("复用 DSM", body, elapsed, ts)
        return None
    if stage == "S5_ortho":
        if body.startswith("波段配准沿用缓存"):
            detail = body.removeprefix("波段配准沿用缓存").strip(" （）")
            return _step("波段匹配", _dot_join(detail) or "沿用缓存", elapsed, ts)
        if (
            body.startswith("波段配准：")
            and "次曝光" in body
            and "→" not in body
            and "开始逐曝光局部残差" not in body
            and "直接对上" not in body
        ):
            opened = _step("波段匹配", _align_match_detail(body), None, ts)
            opened["_open"] = True
            return opened
        if body.startswith("波段配准：") and "进入影像复核" in body:
            count = re.search(r"(\d+)\s*张", body)
            detail = f"{count.group(1)} 张偏离中位关系" if count else _dot_join(body.removeprefix("波段配准："))
            opened = _step("影像复核", detail, None, ts)
            opened["_open"] = True
            return opened
        if body.startswith("波段配准：") and "开始逐曝光局部残差" in body:
            shots = re.search(r"(\d+)\s*次曝光", body)
            procs = re.search(r"(\d+)\s*进程", body)
            bits = []
            if shots:
                bits.append(f"{shots.group(1)} 次曝光")
            if procs:
                bits.append(f"{procs.group(1)} 个进程")
            opened = _step("局部残差", " · ".join(bits), None, ts)
            opened["_open"] = True
            return opened
        if body.startswith("波段配准：") and "局部残差采用" in body:
            return _step("波段配准", _align_summary_detail(body), elapsed, ts)
        if body.startswith("波段配准：") and "没有一次曝光能对上" in body:
            return _step("波段配准", _dot_join(body.removeprefix("波段配准：")), elapsed, ts)
        opened = re.search(r"\(([^)]+)\)\s+(\d+)\s*张", body) if body.startswith("===") else None
        if opened and ts is not None:
            ortho_open[opened.group(1)] = ts
            step = _step(f"正射 {opened.group(1)}", f"{opened.group(2)} 张", None, ts)
            step["_open"] = True
            return step
        wrote = re.match(r"已写出\s+\S+（(.+?)\s*完成）", body)
        if wrote:
            band = wrote.group(1)
            if elapsed is None and ts is not None and band in ortho_open:
                elapsed = max(0.0, (ts - ortho_open[band]).total_seconds())
            detail = ""
            return _step(f"正射 {band}", detail, elapsed, ts)
        if body.startswith("多光谱正射并发"):
            return _step("多光谱并发", body.removeprefix("多光谱正射并发").strip(), elapsed, ts)
        if body.startswith("通道对齐检查未完成"):
            return _step("通道对齐", body.removeprefix("通道对齐检查未完成").strip(" ：:"), elapsed, ts)
        if body.startswith("通道对齐检查：开始"):
            opened = _step("通道对齐", body.removeprefix("通道对齐检查：").strip(), None, ts)
            opened["_open"] = True
            return opened
        if body.startswith("通道对齐检查："):
            status = body.removeprefix("通道对齐检查：").split("，", 1)[0].strip()
            failed = re.search(r"未通过项\s+(.+?)，详见", body)
            bits = [status] if status else []
            if failed:
                bits.append(f"未通过 {failed.group(1)}")
            return _step("通道对齐", " · ".join(bits), elapsed, ts)
        return None
    if stage == "S6_report":
        if "比对" in body or "报告" in body:
            return _step("质量报告", body, elapsed, ts)
        return None
    if stage == "S0_io" and "检查路径" in body:
        return _step("检查路径", "", elapsed, ts)
    return None


def _dot_join(text: str) -> str:
    parts = [p.strip() for p in re.split(r"[，,]", text) if p.strip()]
    return " · ".join(parts)


def _screen_detail(text: str) -> str:
    shots = re.search(r"曝光\s+(\d+)\s*→\s*可用\s+(\d+)", text)
    images = re.search(r"影像\s+(\d+)\s*张", text)
    bits: list[str] = []
    if shots:
        bits.append(f"可用 {shots.group(2)} / {shots.group(1)} 曝光")
    if images:
        bits.append(f"{images.group(1)} 张影像")
    dropped = [(k, int(v)) for k, v in re.findall(r"'(\w+)':\s*(\d+)", text) if int(v) > 0]
    if dropped:
        bits.append("剔除 " + "、".join(f"{k} {v}" for k, v in dropped))
    return " · ".join(bits)


def _pair_detail(text: str) -> str:
    count = re.search(r"(\d+)\s*对", text)
    bands = re.search(r"(\d+)\s*个波段", text)
    bits: list[str] = []
    if count:
        bits.append(f"{count.group(1)} 对")
    if bands:
        bits.append(f"{bands.group(1)} 个波段")
    return " · ".join(bits)


def _gsd_detail(text: str) -> str:
    gsd = re.search(r"(\d+\.\d+)\s*m", text)
    if gsd:
        return f"DSM {float(gsd.group(1)):.4f} 米，正射减半"
    return _dot_join(text)


def _tidy_ba(text: str) -> str:
    text = re.sub(r"自由内参=", "内参 ", text)
    text = text.replace("RMS=", "RMS ")
    text = text.replace("剔除观测", "剔除")
    text = text.replace("剩余点", "剩余")
    text = re.sub(r"\s+", " ", text).strip()
    parts = re.split(r"\s+(?=RMS |剔除 |剩余 )", text)
    return " · ".join(p.strip() for p in parts if p.strip())


def _next_name(name: str) -> str | None:
    order = {
        "影像筛选": "候选像对",
        "候选像对": "特征提取",
        "特征提取": "像对匹配",
        "像对匹配": "连接点",
        "连接点": "前方交会",
        "前方交会": "平差",
        "平差阶段1": "平差",
        "平差阶段2": "平差",
        "平差阶段3": "平差",
        "分辨率": "高程搜索",
        "高程搜索": "粗格网",
        "粗格网": "细格网",
        "正射 Color": "通道对齐",
    }
    if name in order:
        return order[name]
    if name.startswith("平差阶段"):
        return "平差"
    return None


def read_run_log(output_dir: str | None, log_dir: str | None) -> str:
    candidates: list[Path] = []
    if log_dir:
        candidates.append(Path(log_dir) / "run.log")
    if output_dir:
        candidates.append(Path(output_dir) / "log" / "run.log")
    for path in candidates:
        try:
            if path.is_file():
                return path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
    return ""


def _add_run_slice(
    totals: dict[str, float],
    stage: str | None,
    start_ts: datetime | None,
    end_ts: datetime | None,
) -> None:
    if stage in totals and start_ts is not None and end_ts is not None and end_ts >= start_ts:
        totals[stage] += (end_ts - start_ts).total_seconds()


def stage_run_seconds(text: str, *, idle_gap_s: float = STAGE_RUN_IDLE_GAP_S) -> dict[str, float]:
    """每个节点按连续在跑的时段累加；同一节点内日志空档（睡眠/死机）切开，只计活跃段。

    同一节点再次 start 时先收口上一段。两段 start 之间是中断，不计入。
    """
    totals = {stage: 0.0 for stage in STAGES}
    current: str | None = None
    start_ts: datetime | None = None
    end_ts: datetime | None = None

    def close_slice() -> None:
        nonlocal start_ts, end_ts
        _add_run_slice(totals, current, start_ts, end_ts)
        start_ts = None
        end_ts = None

    def close_stage() -> None:
        close_slice()
        nonlocal current
        current = None

    for raw in text.splitlines():
        msg = _message(raw)
        if not msg or "mq publisher" in msg or msg.startswith("RuntimeWarning"):
            continue
        ts = _parse_ts(raw)
        # 新进程起来的第一行。它和上一条之间是死机或卡住，不能接到上一段后面。
        if msg.startswith("start input="):
            close_stage()
            continue
        started = _START.search(msg)
        if started and started.group(1) in totals:
            new = started.group(1)
            if current == new and start_ts is not None:
                close_slice()
            elif current != new:
                close_stage()
            current = new
            if ts is not None:
                start_ts = ts
                end_ts = ts
            continue
        if current in totals and ts is not None:
            if start_ts is None:
                start_ts = end_ts = ts
                continue
            if end_ts is not None and (ts - end_ts).total_seconds() > idle_gap_s:
                close_slice()
                start_ts = end_ts = ts
            else:
                end_ts = ts
    close_slice()
    return totals


def _last_stage_ts(text: str, stage: str) -> datetime | None:
    current: str | None = None
    last: datetime | None = None
    for raw in text.splitlines():
        msg = _message(raw)
        if not msg or "mq publisher" in msg:
            continue
        ts = _parse_ts(raw)
        if msg.startswith("start input="):
            current = None
            continue
        started = _START.search(msg)
        if started and started.group(1) in STAGES:
            current = started.group(1)
            if current == stage and ts is not None:
                last = ts
            continue
        if current == stage and ts is not None:
            last = ts
    return last


def _stages_in_log(text: str) -> set[str]:
    seen: set[str] = set()
    for raw in text.splitlines():
        msg = _message(raw)
        if not msg:
            continue
        started = _START.search(msg)
        if started and started.group(1) in STAGES:
            seen.add(started.group(1))
    return seen


def apply_step_clock(job, text: str, *, alive: bool, now: datetime) -> None:
    """节点耗时是它自己各段连续运行的起止时间。死机到再次开始之间的空档不在里面。

    进程还在时，最后一条日志之后的时间交给页面接着加，并且要求心跳是新的。
    日志里出现过的节点，即使用新算法算出 0，也要盖掉以前记进去的空档。
    """
    totals = stage_run_seconds(text)
    seen = _stages_in_log(text)
    timings = dict(getattr(job, "stage_timings", None) or {})
    current = getattr(job, "current_stage", None) if getattr(job, "status", None) == "running" else None
    for stage, sec in totals.items():
        if sec > 0:
            timings[stage] = sec
            continue
        if stage not in seen:
            continue
        # 日志起止是 0 时，短耗时仍用进程自己记下的数。只有原先那笔长到不可能是这一步（死机空档）才清掉。
        try:
            prev_s = float(timings.get(stage) or 0)
        except (TypeError, ValueError):
            prev_s = 0.0
        if prev_s > 600:
            timings[stage] = 0.0
    last = _last_stage_ts(text, str(current)) if current else None
    if alive and current and last is not None:
        timings["_open"] = {"stage": str(current), "since": last.isoformat(), "beat": now.isoformat()}
    else:
        timings.pop("_open", None)
    job.stage_timings = timings


def steps_payload(output_dir: str | None, log_dir: str | None, *, current_stage: str | None, status: str | None, alive: bool = True) -> dict:
    now = datetime.now(timezone.utc)
    stages = parse_stage_steps(
        read_run_log(output_dir, log_dir),
        current_stage=current_stage,
        running=status == "running",
        now=now,
        alive=alive,
    )
    return {"stages": stages}


def persist_stage_steps(job) -> dict:
    """解析日志并写入 job.stage_steps。节点耗时改成各段连续运行的起止，不含中断。"""
    output = getattr(job, "output_dir", None)
    log_dir = getattr(job, "log_dir", None)
    stored = dict(getattr(job, "stage_steps", None) or {})
    text = read_run_log(output, log_dir) if (output or log_dir) else ""
    if not text:
        return {"stages": stored}
    alive = False
    if getattr(job, "status", None) == "running":
        try:
            from app.config import Settings
            from app.services.worker_inspect import heartbeat_holds_job

            alive = heartbeat_holds_job(Settings(), job.id)
        except Exception:
            alive = False
    now = datetime.now(timezone.utc)
    stages = parse_stage_steps(
        text,
        current_stage=getattr(job, "current_stage", None),
        running=getattr(job, "status", None) == "running",
        now=now,
        alive=alive,
    )
    if not any(stages.values()):
        apply_step_clock(job, text, alive=alive, now=now)
        return {"stages": stored}
    # 拼接线任务的日志只有重跑过的阶段。没出现在新日志里的阶段，保留从原任务复制来的分项。
    merged = dict(stored)
    for stage, steps in stages.items():
        if steps:
            merged[stage] = steps
    before_timings = dict(getattr(job, "stage_timings", None) or {})
    if stored != merged:
        job.stage_steps = merged
    apply_step_clock(job, text, alive=alive, now=now)
    if dict(job.stage_timings or {}) == before_timings and stored == merged:
        return {"stages": merged}
    return {"stages": merged}


def sync_stage_steps(*, only_running: bool) -> None:
    """把已有日志补进数据库。运行中的任务会反复刷，已结束的只补一次。"""
    from sqlalchemy import select

    from app.db import SessionLocal
    from app.models import JobRun

    db = SessionLocal()
    try:
        query = select(JobRun)
        if only_running:
            query = query.where(JobRun.status == "running")
        changed = False
        for job in db.scalars(query):
            before = dict(job.stage_steps or {})
            before_timings = dict(job.stage_timings or {})
            persist_stage_steps(job)
            if dict(job.stage_steps or {}) != before or dict(job.stage_timings or {}) != before_timings:
                changed = True
        if changed:
            db.commit()
    finally:
        db.close()


_sync_started = False


def start_stage_step_sync() -> None:
    """后台把运行中任务的功能步骤写入数据库。当前这次空三不会发新事件，靠读日志。"""
    global _sync_started
    if _sync_started:
        return
    _sync_started = True

    def loop() -> None:
        first = True
        while True:
            try:
                sync_stage_steps(only_running=not first)
            except Exception:
                log.exception("保存阶段步骤失败")
            first = False
            time.sleep(30)

    threading.Thread(target=loop, name="stage-steps", daemon=True).start()
