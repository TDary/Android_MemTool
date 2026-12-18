"""当前采集会话的健康状态；每台设备的采集与事件通道分别记录。"""


from collections import Counter


class SessionHealth:
    LABELS = {"failed": "因连续失败已停", "stopped": "采集已停", "error": "通信异常",
              "waiting": "等待应用", "running": "采集中"}
    TERMINAL = ("failed", "stopped")

    def __init__(self, serials=()):
        self.collectors = {s: ("running", "") for s in serials}
        self.watcher_errors = {}

    def change(self, serial, state, reason=""):
        old = self.collectors[serial]
        if old[0] in self.TERMINAL or old == (state, reason):
            return False
        self.collectors[serial] = (state, reason)
        return True

    @property
    def unavailable(self):
        return {s for s, (state, _) in self.collectors.items() if state != "running"}

    def details(self, states=None):
        return "\n".join("[%s] %s%s" % (s, self.LABELS[state], "：" + reason if reason else "")
                         for s, (state, reason) in self.collectors.items()
                         if states is None or state in states)

    def summary(self):
        counts = Counter(state for state, _ in self.collectors.values())
        labels = [f"{label} {counts[key]}" for key, label in self.LABELS.items() if counts[key]]
        # 常见的两种并行状态直接显示，更多状态仍可在悬停明细中逐台核对。
        text = " · ".join(labels[:2]) + (" …" if len(labels) > 2 else "")
        if any(counts[k] for k in ("error", *self.TERMINAL)):
            severity = "warning"
        else:
            severity = "busy" if counts["waiting"] else "running"
        return severity, text, self.details()
