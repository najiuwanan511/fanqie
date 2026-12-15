"""Only the GUI timer reads and renders the latest download sample."""
from collections import deque
from math import ceil
from threading import Event
from time import monotonic

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QHBoxLayout, QLabel, QProgressBar, QPushButton, QWidget


def transfer_label(done, total, speed, idle):
    size = f"{done / 1048576:.1f} / {total / 1048576:.1f} MiB"
    if done >= total:
        return f"{size}    正在核验 SHA-256…"
    if idle >= 5:
        return f"{size}    已 {int(idle)} 秒未收到数据，等待网络…"
    if not done or speed <= 0:
        return f"{size}    正在连接，等待数据…"
    seconds = ceil((total - done) / speed)
    eta = f"{seconds // 60} 分 {seconds % 60:02d} 秒" if seconds >= 60 else f"{seconds} 秒"
    rate = f"{speed / 1048576:.1f} MiB/s" if speed >= 1048576 else f"{speed / 1024:.1f} KiB/s"
    return f"{size}    {rate}    预计剩余 {eta}"


class DownloadMeter(QWidget):
    def __init__(self, parent):
        super().__init__(parent)
        row = QHBoxLayout(self)
        row.setContentsMargins(12, 5, 12, 5)
        row.setSpacing(12)
        row.addWidget(QLabel("下载更新"))
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(9)
        self.bar.setMinimumWidth(80)
        row.addWidget(self.bar, 1)
        self.percent = QLabel()
        row.addWidget(self.percent)
        self.details = QLabel()
        row.addWidget(self.details)
        self.stop = QPushButton("取消下载")
        self.stop.clicked.connect(self.cancel)
        row.addWidget(self.stop)
        self.setStyleSheet("""
        QLabel{color:#25334b;font:13px "Microsoft YaHei UI"}
        QProgressBar{border:none;border-radius:4px;background:#e2e8f0}
        QProgressBar::chunk{background:#ed512e;border-radius:4px}
        QPushButton{padding:5px 12px;color:#a63016;border:1px solid #f5c4b9;
                    border-radius:6px;background:#fff4ed}
        QPushButton:disabled{color:#777}
        """)
        self.timer = QTimer(self)
        self.timer.setInterval(250)
        self.timer.timeout.connect(self.refresh)
        self.cancelled = Event()
        self.hide()

    def begin(self, size):
        self.cancelled = Event()
        self.total = size
        start = monotonic()
        self.sample = (0, start)
        self.history = deque([(0, start)])
        self.stop.setEnabled(True)
        self.refresh()
        self.show()
        self.timer.start()

    def record(self, done, total):
        # Called by the worker thread. Never touch a Qt control here.
        self.sample = (done, monotonic())

    def refresh(self):
        done, last = self.sample
        now = monotonic()
        while len(self.history) > 1 and self.history[1][1] < now - 6:
            self.history.popleft()
        first, since = self.history[0]
        self.history.append((done, now))
        speed = (done - first) / max(now - since, 0.01)
        value = done * 1000 // self.total
        self.bar.setValue(value)
        self.percent.setText(f"{value / 10:.1f}%")
        self.details.setText("正在取消，等待网络读取结束…" if self.cancelled.is_set()
                             else transfer_label(done, self.total, speed, now - last))

    def cancel(self):
        self.cancelled.set()
        self.stop.setEnabled(False)
        self.refresh()

    def finish(self):
        self.timer.stop()
        self.hide()
