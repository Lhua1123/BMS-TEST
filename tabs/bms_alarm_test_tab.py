"""
BMS报警测试Tab
集成故障码测试、测试报告两个子功能
改为左侧导航 + 右侧内容区，利用横向空间，不再垂直堆叠
"""

import logging
import atexit
import math
import time
from PyQt5.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QStackedWidget,
                             QPushButton, QFrame, QLabel, QSizePolicy,
                             QMessageBox, QApplication, QStyle, QStyleOptionButton, QStylePainter)
from PyQt5.QtCore import Qt, QSize, QTimer
from PyQt5.QtGui import QFont, QIcon, QPainter, QColor, QRadialGradient

from shared.style import COLORS, themed_qss, on_theme_changed
from shared.utils import get_db_path
from shared.startup_preload import get_preloaded
from shared.ui_pump import pump_ui
from bms_alarm_test.can.device_arbiter import (
    acquire as acquire_device,
    busy_owner,
    release as release_device,
)

logger = logging.getLogger(__name__)


class _NavButton(QPushButton):
    """导航按钮：文字居中"""
    def paintEvent(self, event):
        painter = QStylePainter(self)
        option = QStyleOptionButton()
        self.initStyleOption(option)
        option.textAlignment = Qt.AlignCenter
        painter.drawControl(QStyle.CE_PushButton, option)


class _StatusLamp(QWidget):
    """CAN 状态呼吸灯：未连接=灰，已连接无通讯=红，有通讯=绿呼吸"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._state = 'off'  # off=未连接 / idle=已连接无通讯 / active=通讯中
        self._phase = 0.0
        self.setFixedSize(22, 22)
        self.setToolTip("CAN: 未连接")
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(60)

    def set_state(self, state: str, tip: str = ""):
        if tip:
            self.setToolTip(tip)
        if state != self._state:
            self._state = state
            self.update()

    def _tick(self):
        if self._state == 'active':
            self._phase = (self._phase + 0.055) % 1.0
            self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = self.rect()

        if self._state == 'active':
            # 呼吸：绿 ↔ 灰，颜色随相位在两者间过渡
            breath = 0.5 + 0.5 * math.sin(self._phase * 2 * math.pi)
            green = QColor(COLORS['success'])
            gray = QColor(COLORS['text_dim'])
            base = QColor(
                round(green.red() * breath + gray.red() * (1 - breath)),
                round(green.green() * breath + gray.green() * (1 - breath)),
                round(green.blue() * breath + gray.blue() * (1 - breath)),
            )
            glow = 0.30 + 0.70 * breath
        elif self._state == 'idle':
            base = QColor(COLORS['error'])
            glow = 0.9
        else:
            base = QColor(COLORS['text_dim'])
            glow = 0.5

        # 外圈光晕
        center = rect.center()
        radius = rect.width() / 2
        gradient = QRadialGradient(center, radius)
        outer = QColor(base)
        outer.setAlphaF(0.30 * glow)
        gradient.setColorAt(0.0, outer)
        edge = QColor(base)
        edge.setAlphaF(0.0)
        gradient.setColorAt(1.0, edge)
        painter.setPen(Qt.NoPen)
        painter.setBrush(gradient)
        painter.drawEllipse(rect)

        # 灯体
        core = rect.adjusted(5, 5, -5, -5)
        body = QColor(base)
        body.setAlphaF(0.55 + 0.45 * glow)
        painter.setBrush(body)
        painter.drawEllipse(core)
        painter.end()


# 以下样式都是函数，每次调用读取当前主题颜色（切换主题后由 themed_qss 重新生成）
def _btn_primary_qss() -> str:
    return (
        f"QPushButton {{ background-color: {COLORS['accent']}; color: white; "
        f"padding: 6px 18px; border: none; border-radius: 4px; font-weight: bold; }}"
        f"QPushButton:hover {{ background-color: {COLORS['accent_hover']}; }}"
        f"QPushButton:disabled {{ background-color: {COLORS['border']}; color: {COLORS['text_dim']}; }}"
    )


def _btn_danger_qss() -> str:
    return (
        f"QPushButton {{ background-color: {COLORS['error']}; color: white; "
        f"padding: 6px 18px; border: none; border-radius: 4px; font-weight: bold; }}"
        f"QPushButton:hover {{ background-color: #b91c1c; }}"
        f"QPushButton:disabled {{ background-color: {COLORS['border']}; color: {COLORS['text_dim']}; }}"
    )


def _nav_btn_qss() -> str:
    return (
        f"QPushButton {{"
        f"background: {COLORS['bg_panel']};"
        f"color: {COLORS['text']};"
        f"border: 1px solid {COLORS['border']};"
        f"border-radius: 4px;"
        f"padding: 6px 18px;"
        f"font-weight: bold;"
        f"text-align: center;"
        f"}}"
        f"QPushButton:hover {{ background: {COLORS['bg_hover']}; }}"
        f"QPushButton:checked {{"
        f"background: {COLORS['accent']};"
        f"color: white;"
        f"border-color: {COLORS['accent']};"
        f"}}"
        f"QPushButton:checked:hover {{ background: {COLORS['accent_hover']}; }}"
        f"QPushButton:disabled {{ background: {COLORS['border']}; color: {COLORS['text_dim']}; }}"
    )


# 顶部通讯状态胶囊：颜色随状态变化（未连接/连接中/已连接/连接失败/不可用）
_CHIP_COLOR_KEYS = {
    'off': 'text_dim',
    'connecting': 'accent',
    'ok': 'success',
    'fail': 'error',
    'unavailable': 'warning',
}


def _chip_qss(state: str) -> str:
    color = COLORS.get(_CHIP_COLOR_KEYS.get(state, 'text_dim'), COLORS['text_dim'])
    c = QColor(color)
    tint = f"rgba({c.red()}, {c.green()}, {c.blue()}, 0.12)"
    return (
        f"QLabel {{ color: {color}; background: {tint}; border: 1px solid {color}; "
        f"border-radius: 11px; padding: 2px 10px; font-weight: bold; font-size: 9.5pt; }}"
    )


class BmsAlarmTestTab(QWidget):
    """BMS报警测试主Tab，左侧导航 + 右侧内容区"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._can_manager = None
        self._settings = None
        self._fault_mapping = None
        self._test_logger = None
        self._backend_error = ""
        self._conn_state = 'off'
        self._conn_text = '未连接'
        self._can_tip = 'CAN: 未连接'
        self._can_cfg_snapshot = None
        self._init_backend()
        if self._can_manager is None:
            self._conn_state, self._conn_text, self._can_tip = 'unavailable', '不可用', 'CAN: 不可用'
        self._init_ui()
        self._bind_can_config_events()

    def _init_backend(self):
        """初始化后端对象（延迟导入，避免循环依赖）"""
        try:
            from bms_alarm_test.config.settings import get_global_settings, set_global_settings
            from bms_alarm_test.config.dbc_loader import DBCLoader
            from bms_alarm_test.config.fault_mapping import FaultMapping
            from bms_alarm_test.can.can_manager import CANManager
            from bms_alarm_test.logger.test_logger import TestLogger

            # 与 CANManager 共用同一份全局配置，避免 UI 修改不生效
            self._settings = get_global_settings()
            set_global_settings(self._settings)
            # 后台已解析好的 DBC 直接用；没有（独立使用/后台任务失败）就同步解析兜底
            dbc_loader = get_preloaded("dbc")
            if dbc_loader is None:
                dbc_loader = DBCLoader()
                dbc_loader.load_inner_dbc(self._settings.get_inner_dbc_path())
                dbc_loader.load_outer_dbc(self._settings.get_outer_dbc_path())
            self._can_manager = CANManager(dbc_loader)
            self._fault_mapping = FaultMapping()

            # 初始化测试结果数据库
            self._test_logger = TestLogger(get_db_path())
            atexit.register(self._force_cleanup)
        except Exception as e:
            logger.error(f"报警测试后端初始化失败: {e}")
            import traceback
            traceback.print_exc()
            self._can_manager = None
            self._backend_error = str(e)

    def _force_cleanup(self):
        """强制清理CAN设备（atexit兜底）"""
        try:
            if self._can_manager:
                self._can_manager.disconnect()
        except Exception:
            pass

    def _init_ui(self):
        """初始化UI"""
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(8)

        # 顶部：左侧页面导航 + 右侧 CAN 控制与状态灯
        header = self._create_header_bar()
        root.addWidget(header)
        pump_ui()

        # 内容区
        self.stack = QStackedWidget()
        self._create_pages()
        root.addWidget(self.stack, 1)

    # ------------------------------------------------------------------
    # 顶部栏
    # ------------------------------------------------------------------
    def _create_header_bar(self) -> QWidget:
        """顶部栏：左侧页面导航 + 右侧 CAN 控制与状态呼吸灯"""
        frame = QFrame()
        themed_qss(frame, lambda: (
            f"QFrame {{ border: 1px solid {COLORS['border']}; border-radius: 6px; "
            f"background: {COLORS['bg_panel']}; }}"
        ))
        bar = QHBoxLayout(frame)
        bar.setContentsMargins(12, 8, 12, 8)
        bar.setSpacing(8)

        # 左：页面导航
        self.nav_buttons = []
        for idx, (name, key) in enumerate([
            ("故障码测试", "fault"),
            ("阈值测试", "threshold"),
            ("测试报告", "report"),
        ]):
            btn = _NavButton(name)
            btn.setCheckable(True)
            themed_qss(btn, _nav_btn_qss)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setMinimumHeight(34)
            if idx == 0:
                btn.setChecked(True)
            btn.clicked.connect(lambda checked, k=key, i=idx: self._switch_page(k, i))
            bar.addWidget(btn)
            self.nav_buttons.append(btn)

        bar.addStretch()

        # 右：CAN 控制
        self.btn_connect = QPushButton("连接 CAN")
        themed_qss(self.btn_connect, _btn_primary_qss)
        self.btn_connect.setCursor(Qt.PointingHandCursor)
        self.btn_connect.setMinimumHeight(34)
        self.btn_connect.clicked.connect(self._on_connect_clicked)
        bar.addWidget(self.btn_connect)

        self.btn_disconnect = QPushButton("断开 CAN")
        themed_qss(self.btn_disconnect, _btn_danger_qss)
        self.btn_disconnect.setCursor(Qt.PointingHandCursor)
        self.btn_disconnect.setMinimumHeight(34)
        self.btn_disconnect.setEnabled(False)
        self.btn_disconnect.clicked.connect(self._on_disconnect_clicked)
        bar.addWidget(self.btn_disconnect)

        self.btn_config = QPushButton("CAN 配置")
        themed_qss(self.btn_config, lambda: (
            f"QPushButton {{ background-color: {COLORS['bg_input']}; color: {COLORS['text']}; "
            f"padding: 6px 14px; border: 1px solid {COLORS['border']}; border-radius: 4px; }}"
            f"QPushButton:hover {{ background-color: {COLORS['bg_hover']}; }}"
        ))
        self.btn_config.setCursor(Qt.PointingHandCursor)
        self.btn_config.setMinimumHeight(34)
        self.btn_config.clicked.connect(self._on_config_clicked)
        bar.addWidget(self.btn_config)

        # 右端：通讯状态胶囊 + 呼吸灯
        self._conn_label = QLabel(self._conn_text)
        self._conn_label.setAlignment(Qt.AlignCenter)
        self._conn_label.setMinimumHeight(24)
        self._conn_label.setToolTip(self._can_tip)
        themed_qss(self._conn_label, lambda: _chip_qss(self._conn_state))
        bar.addWidget(self._conn_label, 0, Qt.AlignVCenter)

        self._lamp = _StatusLamp()
        bar.addWidget(self._lamp, 0, Qt.AlignVCenter)

        self._last_counts = None
        self._last_activity = None

        # 状态灯定时刷新（含通讯活动检测）
        self._refresh_timer = QTimer(self)
        self._refresh_timer.timeout.connect(self._update_status_lamp)
        self._refresh_timer.start(500)

        return frame

    def _switch_page(self, key: str, index: int):
        """切换右侧页面"""
        for btn in self.nav_buttons:
            btn.setChecked(False)
        self.nav_buttons[index].setChecked(True)

        mapping = {
            "fault": 0,
            "threshold": 1,
            "report": 2,
        }
        self.stack.setCurrentIndex(mapping.get(key, 0))

    # ------------------------------------------------------------------
    # 页面
    # ------------------------------------------------------------------
    def _create_pages(self):
        """创建子页面"""
        try:
            from bms_alarm_test.ui.fault_test_panel import FaultTestPanel
            from bms_alarm_test.ui.report_panel import ReportPanel
            from bms_alarm_test.ui.threshold_panel import ThresholdTestPanel
            from bms_alarm_test.config.pid_table import PIDTable

            # 故障码测试
            self.fault_panel = FaultTestPanel(fault_mapping=self._fault_mapping)
            if self._can_manager:
                from bms_alarm_test.engine.fault_engine import FaultTestEngine
                engine = FaultTestEngine(self._can_manager, self._fault_mapping)
                self.fault_panel.set_fault_engine(engine)
            if self._test_logger:
                self.fault_panel.set_test_logger(self._test_logger)
            self.stack.addWidget(self.fault_panel)
            pump_ui()

            # 阈值测试：PID 表优先取后台解析结果（不可用再同步解析兜底）
            self.pid_table = get_preloaded("pid")
            if self.pid_table is None:
                self.pid_table = PIDTable()
                pid_path = None
                if self._settings:
                    try:
                        pid_path = self._settings.get_pid_excel_path()
                    except Exception:
                        pid_path = None
                if pid_path:
                    self.pid_table.load_from_excel(pid_path)
            pump_ui()
            self.threshold_panel = ThresholdTestPanel(pid_table=self.pid_table)
            if self._can_manager and self._fault_mapping:
                from bms_alarm_test.engine.threshold_engine import ThresholdTestEngine
                thr_engine = ThresholdTestEngine(self._can_manager, self.pid_table, self._fault_mapping)
                self.threshold_panel.set_threshold_engine(thr_engine)
            if self._test_logger:
                self.threshold_panel.set_test_logger(self._test_logger)
            self.stack.addWidget(self.threshold_panel)
            pump_ui()

            # 测试报告
            self.report_panel = ReportPanel(test_logger=self._test_logger)
            self.stack.addWidget(self.report_panel)
            pump_ui()
            self.fault_panel.test_completed.connect(lambda _results: self.report_panel.refresh_report())
            self.threshold_panel.test_completed.connect(lambda _results: self.report_panel.refresh_report())

            self.stack.setCurrentIndex(0)
        except Exception as e:
            logger.error(f"创建报警测试子页面失败: {e}")
            import traceback
            traceback.print_exc()
            error_label = QLabel(f"加载失败: {e}\n请检查依赖是否安装（python-can, cantools等）")
            themed_qss(error_label, lambda: f"color: {COLORS['error']}; padding: 20px;")
            self.stack.addWidget(error_label)

    # ------------------------------------------------------------------
    # 状态灯刷新
    # ------------------------------------------------------------------
    def _update_status_lamp(self):
        """按连接状态与收发活动刷新呼吸灯：未连接=灰，已连接无通讯=红，有通讯=绿呼吸"""
        if not self._can_manager:
            self._lamp.set_state('off', "CAN: 不可用")
            return
        try:
            total_tx, total_rx = 0, 0
            for ch in (1, 2):
                status = self._can_manager.get_status(ch)
                if status:
                    counts = status.message_count
                    total_tx += counts.get("tx", 0)
                    total_rx += counts.get("rx", 0)

            now = time.time()
            if not self._can_manager.is_connected():
                self._last_counts = None
                self._last_activity = None
                self._lamp.set_state('off', self._can_tip)
                return

            counts_now = (total_tx, total_rx)
            if self._last_counts is not None and counts_now != self._last_counts:
                self._last_activity = now
            self._last_counts = counts_now

            counter = f"TX={total_tx}  RX={total_rx}"
            if self._last_activity is not None and now - self._last_activity < 2.0:
                self._lamp.set_state('active', f"{self._can_tip}\n通讯中 | {counter}")
            else:
                self._lamp.set_state('idle', f"{self._can_tip}\n无通讯 | {counter}")
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 通讯状态胶囊（顶部栏右侧文字，与呼吸灯配合）
    # ------------------------------------------------------------------
    def _set_conn_status(self, state: str, text: str, tip: str = None):
        """更新顶部状态胶囊/呼吸灯：state 为 off / connecting / ok / fail / unavailable"""
        self._conn_state = state
        self._conn_text = text
        if tip is not None:
            self._can_tip = tip
        lamp = getattr(self, "_lamp", None)
        if lamp is not None:
            if state == 'ok':
                lamp.set_state('idle', self._can_tip)
            else:
                lamp.set_state('off', self._can_tip)
        label = getattr(self, "_conn_label", None)
        if label is not None:
            label.setText(text)
            label.setToolTip(self._can_tip)
            label.setStyleSheet(_chip_qss(state))

    def _release_device_for_other(self) -> bool:
        """其它页面要连接 CAN 盒时调用：正在连接时不能让出，已连接则断开让出"""
        if self._conn_state == 'connecting':
            return False
        if self._can_manager and self._can_manager.is_connected():
            self._on_disconnect_clicked()
        release_device("alarm")
        return not (self._can_manager and self._can_manager.is_connected())

    def _apply_connected_summary(self):
        """按各通道实际连接结果刷新提示、胶囊与连接/断开按钮"""
        real_channels, failed_channels, err_msgs = [], [], []
        for ch in (1, 2):
            status = self._can_manager.get_status(ch)
            if status and status.state.name == "CONNECTED":
                real_channels.append(ch)
            else:
                failed_channels.append(ch)
                err = status.last_error if status and status.last_error else "未知错误"
                err_msgs.append(f"CH{ch}: {err}")

        if not real_channels:
            release_device("alarm")
            tip = f"CAN: 连接失败 — {'; '.join(err_msgs)}"
            self._set_conn_status('fail', "连接失败", tip)
            logger.error(f"CAN连接失败: {'; '.join(err_msgs)}")
        else:
            ch_str = ",".join(f"CH{ch}" for ch in real_channels)
            if failed_channels:
                tip = f"CAN: 部分通道已连接 ({ch_str}) — {'; '.join(err_msgs)}"
                text = f"已连接 · {ch_str}（部分）"
                for msg in err_msgs:
                    logger.warning(f"通道连接失败: {msg}")
            else:
                tip = f"CAN: 已连接 ({ch_str})"
                text = f"已连接 · {ch_str}"
            self._set_conn_status('ok', text, tip)
            role_desc = ""
            try:
                role_desc = self._can_manager.describe_channel_roles()
            except Exception:
                pass
            logger.info(f"CAN 硬件连接成功: {ch_str}" + (f" | {role_desc}" if role_desc else ""))
            if role_desc:
                logger.info(
                    "接线核对: 故障注入/清故障请接【对内通道】；"
                    "若发送报 VCI_Transmit 失败，优先检查对内线是否接到了对外口。\n"
                    f"当前: {role_desc}"
                )

        connected = bool(real_channels)
        self.btn_connect.setEnabled(not connected)
        self.btn_disconnect.setEnabled(connected)

    # ------------------------------------------------------------------
    # 统一 CAN 设置变更联动
    # ------------------------------------------------------------------
    def _bind_can_config_events(self):
        """监听统一 CAN 设置变化：设备类型 / 波特率 / 角色变了就按新配置重连"""
        if self._settings is None:
            return
        self._can_cfg_snapshot = self._alarm_can_snapshot()
        try:
            self._settings.on_config_changed(self._on_settings_changed)
        except Exception as e:
            logger.warning(f"注册 CAN 设置变更监听失败: {e}")

    def _alarm_can_snapshot(self):
        try:
            baud = {}
            for ch in (1, 2):
                cfg = self._settings.get_can_config(ch)
                baud[ch] = cfg.baud_rate.value if cfg else None
            return (
                self._settings.get_can_device_profile(),
                baud[1], baud[2],
                self._settings.get_inner_channel(),
                self._settings.get_outer_channel(),
            )
        except Exception:
            return None

    def _on_settings_changed(self):
        new_snapshot = self._alarm_can_snapshot()
        if new_snapshot == self._can_cfg_snapshot:
            return
        self._can_cfg_snapshot = new_snapshot
        if not self._can_manager or not self._can_manager.is_connected():
            return
        # 已连接时按新配置重连：设备类型/波特率/通道角色都可能变，旧参数对不上总线
        logger.info("检测到 CAN 设置变更，正在按新配置重连...")
        self._set_conn_status('connecting', "重连中…", "CAN: 正在按新配置重连...")
        QApplication.processEvents()
        try:
            ok = self._can_manager.reconnect()
        except Exception as e:
            logger.error(f"按新设置重连失败: {e}")
            ok = False
        if ok and self._can_manager.is_connected():
            self._apply_connected_summary()
        else:
            release_device("alarm")
            self._set_conn_status('fail', "连接失败", "CAN: 连接失败（按新配置重连未成功）")
            self.btn_connect.setEnabled(True)
            self.btn_disconnect.setEnabled(False)

    # ------------------------------------------------------------------
    # CAN 控制
    # ------------------------------------------------------------------
    def _on_connect_clicked(self):
        """连接 CAN"""
        if not self._can_manager:
            detail = getattr(self, "_backend_error", "") or ""
            msg = (
                "后端初始化失败，无法连接 CAN。\n"
                "请检查以下事项：\n"
                "1. resources/ 目录是否存在\n"
                "2. DBC 和 Excel 文件是否完整\n"
                "3. 查看日志 bms_test.log 了解详细错误"
            )
            if detail:
                msg += f"\n\n详细错误:\n{detail}"
            QMessageBox.critical(self, "CAN 不可用", msg)
            return
        # 同一台 CAN 盒不能被两个页面同时打开：先问清楚，让对方断开后再连
        owner = busy_owner("alarm")
        if owner is not None:
            _name, label, owner_release = owner
            answer = QMessageBox.question(
                self,
                "CAN 盒被占用",
                f"{label}正在使用 CAN 盒。\n"
                "同一台 CAN 盒不能被两个页面同时连接，继续将先断开它的连接。\n\n"
                f"是否断开「{label}」并使用本页连接？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if answer != QMessageBox.Yes:
                return
            if not owner_release():
                QMessageBox.warning(
                    self, "无法断开",
                    f"「{label}」当前无法断开（可能正在刷写或正在连接），请等它结束后再连接。",
                )
                return
        acquire_device("alarm", "报警测试", self._release_device_for_other)
        self.btn_connect.setEnabled(False)
        self._set_conn_status('connecting', "连接中…", "CAN: 连接中...")
        from PyQt5.QtCore import QThread, pyqtSignal

        class _ConnectWorker(QThread):
            finished = pyqtSignal(bool, str)

            def __init__(self, mgr):
                super().__init__()
                self.mgr = mgr

            def run(self):
                try:
                    ok = self.mgr.connect()
                    self.finished.emit(ok, "" if ok else "连接失败")
                except Exception as e:
                    self.finished.emit(False, str(e))

        self._connect_worker = _ConnectWorker(self._can_manager)
        self._connect_worker.finished.connect(self._on_connect_finished)
        self._connect_worker.start()

    def _on_connect_finished(self, ok, err_msg):
        """CAN 连接完成回调"""
        if not ok:
            release_device("alarm")
            # connect() 只返回 True/False，具体原因在各通道状态里：取出来展示给用户
            if not err_msg or err_msg == "连接失败":
                for ch in (1, 2):
                    status = self._can_manager.get_status(ch)
                    if status and status.last_error:
                        err_msg = status.last_error
                        break
            err_msg = err_msg or "未知错误"
            self._set_conn_status('fail', "连接失败", f"CAN: 连接失败 — {err_msg}")
            self.btn_connect.setEnabled(True)
            self.btn_disconnect.setEnabled(False)
            logger.error(f"CAN 连接失败: {err_msg}")
            return

        self._apply_connected_summary()

    def _on_disconnect_clicked(self):
        """断开 CAN"""
        release_device("alarm")
        if self._can_manager:
            self._can_manager.disconnect()
        self._set_conn_status('off', "未连接", "CAN: 未连接")
        self.btn_connect.setEnabled(True)
        self.btn_disconnect.setEnabled(False)
        logger.info("CAN 已断开")

    def _on_config_clicked(self):
        """打开通道角色对话框：只分配对内/对外通道（波特率在右上角「CAN 设置」统一调整）"""
        if self._settings is None:
            QMessageBox.warning(self, "CAN 设置", "后端初始化失败，无法修改通道角色。")
            return
        try:
            from tabs.can_settings_dialog import CanChannelRoleDialog
            dlg = CanChannelRoleDialog(self, self._settings)
            dlg.exec_()
        except Exception as e:
            logger.exception("打开通道角色对话框失败")
            QMessageBox.critical(self, "CAN 配置", f"打开通道角色设置失败：\n{e}")

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def cleanup(self):
        """清理资源"""
        release_device("alarm")
        try:
            if getattr(self, "threshold_panel", None):
                self.threshold_panel.cleanup()
        except Exception as e:
            logger.error(f"清理阈值测试面板失败: {e}")
        try:
            if self._can_manager:
                self._can_manager.disconnect()
        except Exception as e:
            logger.error(f"清理报警测试资源失败: {e}")
