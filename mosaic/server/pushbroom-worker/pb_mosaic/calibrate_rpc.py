"""标定请求单独一条队列，在 worker 进程里跑 calibrate，不占用正在拼图的那条航带任务。"""

from __future__ import annotations

import json
import logging
import queue
import subprocess
import sys
import threading
import time
from typing import Any, Callable

log = logging.getLogger("pb_mosaic.calibrate")

Run = Callable[[list[str], int], dict[str, Any]]

# 单架次配准要读立方体。以前 2 分钟，大架次还没算完，心跳就把连接掐了。
_TIMEOUT_PER_FLIGHT_S = 600
_TIMEOUT_CAP_S = 2400


def calibrate_timeout(n_dirs: int) -> int:
    return min(_TIMEOUT_CAP_S, max(1, n_dirs) * _TIMEOUT_PER_FLIGHT_S)


def execute(input_dirs: list[str], *, run: Run) -> dict[str, Any]:
    if not 1 <= len(input_dirs) <= 8:
        return {"error": "架次数量须为 1～8"}
    timeout = calibrate_timeout(len(input_dirs))
    try:
        return run(input_dirs, timeout)
    except Exception as exc:  # noqa: BLE001
        if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
            return {"error": "标定超时"}
        return {"error": str(exc) or exc.__class__.__name__}


def run_cli(input_dirs: list[str], timeout: int, process: dict[str, Any] | None = None) -> dict[str, Any]:
    cmd = [sys.executable, "-m", "pb_mosaic", "calibrate"]
    for path in input_dirs:
        cmd.extend(["--input", path])
    if process:
        cmd.extend(["--params", json.dumps({"process": process}, ensure_ascii=False)])
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        err = (proc.stderr or proc.stdout or "标定没有返回结果").strip()
        return {"error": err[-2000:]}
    if not isinstance(data, dict):
        return {"error": "标定没有返回结果"}
    return data


def _send_replies(ch, replies: queue.Queue, generation: int) -> None:
    """只在连接线程上发回包。上一代连接的结果丢弃，消息会重新投递。"""
    import pika

    while True:
        try:
            gen, tag, props, result = replies.get_nowait()
        except queue.Empty:
            return
        if gen != generation:
            continue
        if getattr(props, "reply_to", None):
            ch.basic_publish(
                exchange="",
                routing_key=props.reply_to,
                properties=pika.BasicProperties(correlation_id=props.correlation_id, content_type="application/json"),
                body=json.dumps(result, ensure_ascii=False).encode("utf-8"),
            )
        ch.basic_ack(delivery_tag=tag)


def serve(url: str, stop) -> None:
    """stop 是 threading.Event。计算放在别的线程，这条连接继续泵心跳。"""
    import pika

    from pb_mosaic.mq_pub import QUEUE_CALIBRATE, amqp_params

    replies: queue.Queue = queue.Queue()
    running = threading.Lock()
    generation = 0
    while not stop.is_set():
        while running.locked() and not stop.is_set():
            time.sleep(0.5)
        if stop.is_set():
            return
        generation += 1
        gen = generation
        try:
            conn = pika.BlockingConnection(amqp_params(url))
            ch = conn.channel()
            ch.queue_declare(queue=QUEUE_CALIBRATE, durable=True)
            ch.basic_qos(prefetch_count=1)

            def on_message(_ch, method, props, body: bytes, _gen: int = gen) -> None:
                if not running.acquire(blocking=False):
                    _ch.basic_nack(delivery_tag=method.delivery_tag, requeue=True)
                    return

                def work() -> None:
                    try:
                        msg = json.loads(body.decode("utf-8"))
                        dirs = msg.get("input_dirs") or []
                        paths = [str(d) for d in dirs] if isinstance(dirs, list) else []
                        process = msg.get("process") if isinstance(msg.get("process"), dict) else None
                        log.info("calibrate start %s", paths)
                        result = execute(paths, run=lambda dirs, timeout: run_cli(dirs, timeout, process))
                        log.info("calibrate done %s", result.get("error") or "ok")
                    except Exception as exc:  # noqa: BLE001
                        log.exception("calibrate request failed")
                        result = {"error": str(exc)}
                    finally:
                        running.release()
                    replies.put((_gen, method.delivery_tag, props, result))

                threading.Thread(target=work, name="pb-calibrate-run", daemon=True).start()

            ch.basic_consume(queue=QUEUE_CALIBRATE, on_message_callback=on_message)
            while not stop.is_set():
                conn.process_data_events(time_limit=1)
                _send_replies(ch, replies, gen)
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
        except Exception as exc:  # noqa: BLE001
            log.warning("calibrate consumer reconnecting: %s", exc)
            time.sleep(3)
