"""
启动后台数据准备：DBC / Excel 解析等纯数据工作放到后台线程，
主窗口先显示出来，用户操作/切页的过程中数据已就绪。

约束：
- 后台线程只做纯解析，不创建 QWidget、不打开 sqlite 连接；
- 结果缓存在本模块，GUI 线程建页时用 get_preloaded() 取；
  取不到（任务未完成或失败）时由调用方按原路径同步加载兜底；
- 任务都是 daemon 线程，提前退出程序不需要等待它们收尾。
"""

import logging
import threading

logger = logging.getLogger(__name__)

# 准备结果缓存：任务名 -> 值
_results = {}
_results_lock = threading.Lock()
# Settings 单例首次创建加锁，避免多个后台任务同时初始化出两份
_settings_lock = threading.Lock()


def get_preloaded(name: str):
    """取已准备好的结果；不在缓存里（未完成/失败）返回 None"""
    with _results_lock:
        return _results.get(name)


class PreloadTask:
    """一个后台准备任务：由后台线程执行，GUI 线程只轮询 ready()"""

    def __init__(self, name: str, fn):
        self.name = name
        self._fn = fn
        self._ready = threading.Event()

    def run(self):
        try:
            value = self._fn()
        except Exception:
            logger.exception(
                f"后台准备失败: {self.name}（该页将由 GUI 线程同步加载兜底）")
        else:
            if value is not None:
                with _results_lock:
                    _results[self.name] = value
        finally:
            self._ready.set()

    def ready(self) -> bool:
        return self._ready.is_set()


def _run_preload_sequence(tasks):
    for task in tasks:
        task.run()


def start_preload_tasks() -> dict:
    """启动后台准备线程，返回 {任务名: PreloadTask}

    单个后台线程按顺序执行：这些任务都是纯 Python 解析，多线程受 GIL 限制
    只能轮流占用，按优先级先后完成反而让前几页更早就绪
    （顺序：openpyxl → L2/L3 协议配置 → DBC → PID Excel）。
    """
    tasks = {
        "excel": PreloadTask("excel", _prepare_openpyxl),
        "protocol": PreloadTask("protocol", _prepare_protocol_configs),
        "dbc": PreloadTask("dbc", _prepare_dbc_loader),
        "pid": PreloadTask("pid", _prepare_pid_table),
    }
    threading.Thread(
        target=_run_preload_sequence, args=(list(tasks.values()),),
        name="startup-preload", daemon=True,
    ).start()
    return tasks


def _prepare_openpyxl():
    """先在后台导入 openpyxl（协议核对页构造时要用，避免卡在 GUI 线程）"""
    import openpyxl  # noqa: F401
    from openpyxl.styles import Alignment, Font, PatternFill  # noqa: F401
    from openpyxl.utils import get_column_letter  # noqa: F401
    return True


def _prepare_protocol_configs():
    """后台导入 L2/L3 协议配置模块（Excel 解析在模块导入时完成）"""
    import l2_protocol.protocol_config  # noqa: F401
    import l3_protocol.protocol_config  # noqa: F401
    return True


def _get_global_settings():
    with _settings_lock:
        from bms_alarm_test.config.settings import get_global_settings
        return get_global_settings()


def _prepare_dbc_loader():
    """后台完成 cantools 导入 + 内/外部 DBC 解析"""
    from bms_alarm_test.config.dbc_loader import DBCLoader
    settings = _get_global_settings()
    loader = DBCLoader()
    loader.load_inner_dbc(settings.get_inner_dbc_path())
    loader.load_outer_dbc(settings.get_outer_dbc_path())
    return loader


def _prepare_pid_table():
    """后台完成 PID 阈值 Excel 解析"""
    from bms_alarm_test.config.pid_table import PIDTable
    settings = _get_global_settings()
    table = PIDTable()
    path = settings.get_pid_excel_path()
    if path:
        table.load_from_excel(path)
    return table
