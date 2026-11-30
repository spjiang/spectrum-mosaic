"""标定请求在 worker 里执行，失败时回错误而不是抛出。"""

import queue

from pb_mosaic.calibrate_rpc import _send_replies, execute


def test_execute_returns_cli_json():
    seen = {}

    def run(dirs, timeout):
        seen["dirs"] = dirs
        seen["timeout"] = timeout
        return {"combined": {"usable": True}}

    out = execute(["/data/input/pushbroom/A"], run=run)
    assert out["combined"]["usable"] is True
    assert seen["dirs"] == ["/data/input/pushbroom/A"]
    assert seen["timeout"] == 600


class _Props:
    def __init__(self, reply_to, correlation_id):
        self.reply_to = reply_to
        self.correlation_id = correlation_id


class _Channel:
    def __init__(self):
        self.acked = []
        self.published = []

    def basic_ack(self, delivery_tag):
        self.acked.append(delivery_tag)

    def basic_publish(self, exchange, routing_key, properties, body):
        self.published.append((routing_key, properties.correlation_id, body))


def test_stale_reply_is_dropped_and_current_one_is_acked():
    replies = queue.Queue()
    replies.put((1, 10, _Props("amq.gen", "old"), {"error": "过期"}))
    replies.put((2, 20, _Props("amq.gen", "new"), {"combined": {"usable": True}}))
    ch = _Channel()
    _send_replies(ch, replies, 2)
    assert ch.acked == [20]
    assert ch.published[0][1] == "new"


def test_execute_turns_timeout_and_bad_count_into_errors():
    def run(_dirs, _timeout):
        raise TimeoutError("超时")

    assert "超时" in execute(["/data/a"], run=run)["error"]
    assert "1～8" in execute([], run=run)["error"]
    assert "1～8" in execute([str(i) for i in range(9)], run=run)["error"]
