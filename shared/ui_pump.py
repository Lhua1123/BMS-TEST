"""GUI 线程协作式让位（分片构建重页用）

主窗口先显示，数据就绪后重页（协议核对 / BMS监控 / 报警测试）才在 GUI 线程上创建。
一次性把整页建完会让界面僵住近 1 秒；构造过程在关键节点调用 pump_ui()（由
MainWindow 用 cooperative_ui() 上下文激活）把事件循环转一圈，绘制和用户操作先走一步。

不在 cooperative_ui() 上下文里时 pump_ui() 是空操作，所以普通启动/重试路径行为不变。
"""

from contextlib import contextmanager

_pump = None


class BuildAborted(BaseException):
    """分片构建过程中主窗口关闭，放弃剩余构建。

    继承 BaseException 是刻意的：构造函数里的 `except Exception` 兜底块
    不能把它吞掉当成普通错误处理。
    """


@contextmanager
def cooperative_ui(should_abort=None):
    """激活协作式让位；块内 pump_ui() 生效"""
    global _pump
    prev = _pump

    def _pump_once():
        from PyQt5.QtWidgets import QApplication
        app = QApplication.instance()
        if app is not None:
            app.processEvents()
        if should_abort is not None and should_abort():
            raise BuildAborted()

    _pump = _pump_once
    try:
        yield
    finally:
        _pump = prev


def pump_ui():
    """把事件循环转一圈（仅在 cooperative_ui() 上下文内有效）"""
    fn = _pump
    if fn is not None:
        fn()
