"""固件刷写 Tab。

协议来自 BMSBoat v2.0.20 的 UDSService，S19 解析与 2024 老版
ViewUpData 交叉核对。界面只负责连接、参数和进度，实际刷写在 QThread
里执行，避免 UDS 等待阻塞主界面。
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Optional

from PyQt5.QtCore import Qt, QThread, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QFont
from PyQt5.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

from bms_alarm_test.can.device_arbiter import (
    acquire as acquire_device,
    busy_owner,
    release as release_device,
)
from bms_alarm_test.config.settings import BaudRate, get_global_settings
from bms_alarm_test.ui.panel_style import btn_danger, btn_neutral, btn_primary, btn_warning
from flash.errors import FlashCancelled
from flash.isotp import IsoTpChannel
from flash.recorder import FlashRecorder
from flash.s19 import FirmwareImage, parse_s19_file
from flash.uds import (
    LEVEL1_CONTROLLER_ID,
    ControllerProfile,
    ControllerTier,
    UdsClient,
    resolve_profile,
)
from shared.style import COLORS, on_theme_changed, themed_qss
from shared.utils import get_log_dir
from tabs.protocol_check_ui import (
    FONT_BODY,
    FONT_FAMILY,
    PT_BODY,
    btn,
    common_qss,
    make_item,
    style_table,
)

logger = logging.getLogger(__name__)

# CAN 连接状态：固件刷写页只保留一个按钮，按钮文字/配色同时承担状态展示
STATE_IDLE = "idle"            # 未连接
STATE_CONNECTING = "connecting"  # 连接中
STATE_CONNECTED = "connected"  # 已连接
STATE_FAILED = "failed"        # 连接失败


def _tab_qss() -> str:
    return f"""
FlashTab {{
    background: {COLORS['bg_dark']};
    font-family: '{FONT_FAMILY}', 'Segoe UI', sans-serif;
    font-size: {PT_BODY}pt;
    color: {COLORS['text']};
}}
QLabel#flashStage {{
    color: {COLORS['accent']};
    background: transparent;
    font-family: '{FONT_FAMILY}';
    font-size: 12pt;
    font-weight: bold;
}}
QLabel#flashIds {{
    color: {COLORS['accent']};
    background: {COLORS['bg_input']};
    border: 1px solid {COLORS['border']};
    border-radius: 3px;
    padding: 4px 6px;
    font-family: 'Consolas', 'JetBrains Mono', monospace;
    font-size: {PT_BODY}pt;
    font-weight: bold;
}}
QLabel#flashConnDetail {{
    background: transparent;
    font-family: '{FONT_FAMILY}';
    font-size: 9.5pt;
}}
QPlainTextEdit#flashLog {{
    background: {COLORS['terminal_bg']};
    color: {COLORS['terminal_text']};
    border: 1px solid {COLORS['border']};
    border-radius: 3px;
    padding: 4px;
    font-family: 'Consolas', 'JetBrains Mono', monospace;
    font-size: 9pt;
}}
QProgressBar {{
    background: {COLORS['bg_input']};
    border: 1px solid {COLORS['border']};
    border-radius: 4px;
    text-align: center;
    color: {COLORS['text']};
    font-family: '{FONT_FAMILY}';
    font-size: {PT_BODY}pt;
}}
QProgressBar::chunk {{
    background: {COLORS['accent']};
    border-radius: 3px;
}}
""" + common_qss() + f"""
QGroupBox::title {{
    font-size: 10.5pt;
}}
QLabel, QCheckBox {{
    font-size: 10.5pt;
}}
QLabel#status {{
    font-size: 9.5pt;
}}
QLabel#flashIds {{
    font-size: 10.5pt;
    min-height: 22px;
    padding: 3px 6px;
}}
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {{
    font-size: 10.5pt;
    min-height: 28px;
    max-height: 32px;
    padding: 2px 6px;
}}
"""


class _CanConnectWorker(QThread):
    """后台打开 CAN 盒并初始化刷写通道。

    打开设备要按 can_driver.json 逐个档案/设备类型尝试，耗时可达 1 秒左右，
    放在 GUI 线程里「连接中」状态根本画不出来，所以放到后台线程。
    """

    done = pyqtSignal(bool, str)

    def __init__(self, profile_name: str, channel: int, baud: BaudRate, parent=None):
        super().__init__(parent)
        self.profile_name = profile_name
        self.channel = channel
        self.baud = baud
        self.manager = None
        self.adapter = None

    def run(self):
        try:
            from bms_alarm_test.can.zlg_adapter import ZLGAdapterManager

            manager = ZLGAdapterManager(self.profile_name)
            results = manager.open_and_init_all({self.channel: self.baud})
            adapter = results.get(self.channel)
            if adapter is None:
                if not manager.device_opened:
                    reason = getattr(manager, "last_error", "") or "未找到可用 CAN 盒"
                    err = (
                        f"{reason}。\n请检查 CAN 盒是否插好、驱动已安装，或是否被其它软件/页签占用；"
                        "也可在右上角「CAN 设置」中换一种设备类型。"
                    )
                else:
                    err = (
                        f"通道 {self.channel} 初始化失败（设备已打开，但 VCI_InitCAN / "
                        "VCI_StartCAN 未成功）。\n"
                        "请在右上角「CAN 设置」中核对通道与波特率。"
                    )
                try:
                    manager.shutdown()
                except Exception:
                    pass
                self.done.emit(False, err)
                return
            self.manager = manager
            self.adapter = adapter
            self.done.emit(True, "")
        except Exception as exc:
            logger.exception("CAN 连接失败")
            self.done.emit(False, str(exc))


class FlashWorker(QThread):
    progress = pyqtSignal(int, str)
    log = pyqtSignal(str)
    done = pyqtSignal(bool, str)

    def __init__(
        self,
        adapter,
        profile: ControllerProfile,
        image: FirmwareImage,
        timeout: float,
        show_trace: bool,
        max_retries: int = 3,
        parent=None,
    ):
        super().__init__(parent)
        self.adapter = adapter
        self.profile = profile
        self.image = image
        self.timeout = timeout
        self.show_trace = show_trace
        self.max_retries = max(0, int(max_retries))
        self.cancel_event = threading.Event()
        self.recorder: Optional[FlashRecorder] = None
        self.log_path: Optional[str] = None

    def _header_lines(self) -> list[str]:
        device = getattr(self.adapter, "device_info", None)
        channel = getattr(self.adapter, "channel", "?")
        baud = getattr(self.adapter, "baudrate", None)
        baud_text = getattr(baud, "value", baud)
        return [
            "===== 固件刷写现场记录 =====",
            f"开始时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
            f"控制器：{self.profile.tier.value}，ID {self.profile.controller_id}",
            f"CAN：请求 0x{self.profile.request_id:08X} / "
            f"响应 0x{self.profile.response_id:08X}，"
            f"{'扩展帧' if self.profile.extended else '标准帧'}",
            f"通道：CH{channel}，波特率：{baud_text}",
            f"设备：{device}",
            f"固件：{self.image.path}",
            f"固件信息：{self.image.summary()}",
            f"响应超时：{self.timeout:.0f} s，单块失败重试：{self.max_retries} 次",
            "",
            "说明：本文件是该次刷写的完整现场（每一步 + 每一帧 CAN 报文）。",
            "偶发失败时把整个文件回传即可定位；刷写成功不会保留本文件。",
        ]

    def run(self):
        recorder = FlashRecorder(get_log_dir())
        self.recorder = recorder
        recorder.start(self._header_lines())
        try:
            iso = IsoTpChannel(
                self.adapter,
                self.profile.request_id,
                self.profile.response_id,
                self.profile.extended,
                timeout=self.timeout,
                p2_extended=self.timeout,
                cancel_event=self.cancel_event,
                trace_cb=self._trace if self.show_trace else None,
                record_cb=recorder.frame,
                logger=logger,
                log_cb=self._log,
            )
            client = UdsClient(
                iso,
                self.profile,
                timeout=self.timeout,
                compat_extended_first=False,
                max_retries=self.max_retries,
                progress_cb=self._progress,
                log_cb=self._log,
                cancel_event=self.cancel_event,
                logger=logger,
            )
            result = client.run_flash(self.image)
            recorder.finish(True, result.summary)
            self.done.emit(True, result.summary)
        except FlashCancelled as exc:
            logger.warning("刷写已停止: %s", exc)
            self.log_path = recorder.finish(False, f"已停止：{exc}")
            self.done.emit(False, self._with_log_path(f"已停止：{exc}"))
        except Exception as exc:
            logger.exception("刷写失败")
            self.log_path = recorder.finish(False, str(exc))
            self.done.emit(False, self._with_log_path(str(exc)))

    def _with_log_path(self, message: str) -> str:
        if not self.log_path:
            return message
        return (
            f"{message}\n\n现场日志已保存：\n{self.log_path}\n"
            f"（偶发失败时把这一个文件回传即可定位）"
        )

    def _progress(self, percent: int, text: str):
        self.progress.emit(percent, text)

    def _log(self, level: str, message: str):
        if self.recorder is not None:
            self.recorder.log(level, message)
        stamp = time.strftime("%H:%M:%S")
        self.log.emit(f"[{stamp}] [{level}] {message}")

    def _trace(self, direction: str, frame_id: int, data: bytes):
        stamp = time.strftime("%H:%M:%S")
        self.log.emit(
            f"[{stamp}] [TRACE] {direction} 0x{frame_id:08X}  "
            f"{data.hex(' ').upper()}"
        )


class FlashTab(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("FlashTab")
        themed_qss(self, _tab_qss)
        on_theme_changed(self._on_theme_changed)
        self.setFont(FONT_BODY)

        self._manager = None
        self._adapter = None
        self._conn_state = STATE_IDLE
        self._conn_error = ""
        self._conn_note = ""
        self._flashing = False
        self._config_changed_locked = False
        self._connect_worker: Optional[_CanConnectWorker] = None
        self._settings = None
        try:
            self._settings = get_global_settings()
        except Exception:
            logger.exception("读取全局设置失败")
        self._image: Optional[FirmwareImage] = None
        _saved_dir = ""
        if self._settings is not None:
            try:
                _saved_dir = self._settings.get_flash_last_dir() or ""
            except Exception:
                logger.exception("读取上次固件目录失败")
        self._last_dir = (
            _saved_dir if _saved_dir and os.path.isdir(_saved_dir)
            else os.path.expanduser("~")
        )
        self._worker: Optional[FlashWorker] = None
        self._started_at = 0.0
        self._last_ok: Optional[bool] = None
        self._factory_choice = False

        self._elapsed_timer = QTimer(self)
        self._elapsed_timer.setInterval(250)
        self._elapsed_timer.timeout.connect(self._tick_elapsed)

        self._init_ui()
        self._refresh_conn_ui()
        self._on_tier_changed()
        self._update_buttons()
        if self._settings is not None:
            try:
                self._settings.on_config_changed(self._on_can_settings_changed)
            except Exception:
                logger.exception("注册 CAN 设置变更监听失败")
        self._append_log("INFO", "固件刷写页已就绪，请先连接 CAN 并选择 S19 文件")

    # ---------------- 界面 ----------------

    def _init_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(8)

        body = QHBoxLayout()
        body.setSpacing(8)

        left = QWidget()
        left.setFixedWidth(560)
        left_lay = QVBoxLayout(left)
        left_lay.setContentsMargins(0, 0, 0, 0)
        left_lay.setSpacing(8)
        left_lay.addWidget(self._build_connection_group())
        left_lay.addWidget(self._build_controller_group())
        left_lay.addWidget(self._build_firmware_group())
        left_lay.addWidget(self._build_action_group())
        left_lay.addStretch(1)

        right = QWidget()
        right_lay = QVBoxLayout(right)
        right_lay.setContentsMargins(0, 0, 0, 0)
        right_lay.setSpacing(8)
        right_lay.addWidget(self._build_progress_group())
        right_lay.addWidget(self._build_log_group(), 1)

        body.addWidget(left, 0)
        body.addWidget(right, 1)
        root.addLayout(body, 1)

    def _build_connection_group(self) -> QGroupBox:
        group = QGroupBox("① CAN 连接")
        lay = QVBoxLayout(group)
        lay.setContentsMargins(12, 12, 12, 10)
        lay.setSpacing(8)

        # 唯一的连接/断开按钮：文字与配色随状态切换（未连接 / 连接中 / 已连接 / 连接失败）
        self.btn_conn = QPushButton()
        self.btn_conn.setCursor(Qt.PointingHandCursor)
        self.btn_conn.setFixedHeight(44)
        self.btn_conn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        themed_qss(self.btn_conn, self._conn_btn_qss)
        self.btn_conn.clicked.connect(self._on_conn_clicked)
        lay.addWidget(self.btn_conn)

        self.lbl_conn_detail = QLabel("")
        self.lbl_conn_detail.setObjectName("flashConnDetail")
        self.lbl_conn_detail.setWordWrap(True)
        self.lbl_conn_detail.setMinimumHeight(38)
        self.lbl_conn_detail.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        self.lbl_conn_detail.setTextInteractionFlags(Qt.TextSelectableByMouse)
        lay.addWidget(self.lbl_conn_detail)
        return group

    def _build_controller_group(self) -> QGroupBox:
        group = QGroupBox("② 控制器")
        lay = QGridLayout(group)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setHorizontalSpacing(10)
        lay.setVerticalSpacing(5)

        self.cmb_tier = QComboBox()
        for tier in (ControllerTier.LEVEL1, ControllerTier.LEVEL2, ControllerTier.LEVEL3):
            self.cmb_tier.addItem(tier.value, tier)
        self.cmb_tier.setCurrentIndex(1)
        self.cmb_tier.currentIndexChanged.connect(self._on_tier_changed)

        self.spin_id = QSpinBox()
        self.spin_id.setRange(1, 255)
        self.spin_id.setValue(1)
        self.spin_id.setToolTip(
            "一级板固定为 244（0xF4）：它的地址 0x7F4 / 0x6F4 等于二级板公式里的 "
            "0x700+0xF4 / 0x600+0xF4，不能自定义。\n"
            "二级板 1–255，三级板 0–255；开启工厂模式后强制为 0。"
        )
        self.spin_id.valueChanged.connect(self._refresh_ids)

        self.chk_factory = QCheckBox("工厂模式")
        self.chk_factory.setMinimumHeight(24)
        self.chk_factory.toggled.connect(self._on_factory_toggled)

        self.edit_password = QLineEdit()
        self.edit_password.setEchoMode(QLineEdit.Normal)
        self.edit_password.setEnabled(True)
        self.edit_password.setFocusPolicy(Qt.StrongFocus)
        self.edit_password.setMinimumWidth(110)
        self.edit_password.setMaximumWidth(160)
        self.edit_password.textChanged.connect(self._on_password_changed)

        password_row = QHBoxLayout()
        password_row.setSpacing(6)
        password_row.addWidget(self.edit_password)
        password_row.addStretch(1)

        self.spin_timeout = QSpinBox()
        self.spin_timeout.setRange(5, 60)
        self.spin_timeout.setValue(20)
        self.spin_timeout.setSuffix(" 秒")

        self.lbl_ids = QLabel()
        self.lbl_ids.setObjectName("flashIds")
        self.lbl_ids.setMinimumHeight(34)
        self.lbl_ids.setTextInteractionFlags(Qt.TextSelectableByMouse)

        def add_label(text: str, row: int, col: int):
            lay.addWidget(QLabel(text), row, col)

        add_label("架构", 0, 0)
        lay.addWidget(self.cmb_tier, 0, 1)
        add_label("控制器 ID", 0, 2)
        lay.addWidget(self.spin_id, 0, 3)

        lay.addWidget(self.chk_factory, 1, 0, 1, 4)

        add_label("权限密码", 2, 0)
        lay.addLayout(password_row, 2, 1)
        add_label("响应超时", 2, 2)
        lay.addWidget(self.spin_timeout, 2, 3)

        add_label("CAN 报文 ID", 3, 0)
        lay.addWidget(self.lbl_ids, 3, 1, 1, 3)

        lay.setColumnStretch(1, 1)
        lay.setColumnStretch(3, 1)
        return group

    def _build_firmware_group(self) -> QGroupBox:
        group = QGroupBox("③ 固件文件")
        lay = QVBoxLayout(group)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(6)

        file_row = QHBoxLayout()
        file_row.setSpacing(8)

        self.btn_file = btn("选择 S19 固件…", btn_primary, height=36)
        self.btn_file.setFixedWidth(160)
        self.btn_file.clicked.connect(self._choose_file)

        self.edit_file = QLineEdit()
        self.edit_file.setReadOnly(True)
        self.edit_file.setPlaceholderText("未选择文件")
        file_row.addWidget(self.btn_file)
        file_row.addWidget(self.edit_file, 1)
        lay.addLayout(file_row)

        self.lbl_file_info = QLabel("—")
        self.lbl_file_info.setObjectName("status")
        self.lbl_file_info.setWordWrap(True)
        self.lbl_file_info.setMinimumHeight(44)
        self.lbl_file_info.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        lay.addWidget(self.lbl_file_info)

        self.tbl_blocks = QTableWidget(0, 3)
        self.tbl_blocks.setHorizontalHeaderLabels(["起始地址", "长度", "结束地址"])
        style_table(self.tbl_blocks, min_h=80)
        self.tbl_blocks.setMaximumHeight(118)
        self.tbl_blocks.horizontalHeader().setStretchLastSection(True)
        self.tbl_blocks.setColumnWidth(0, 110)
        self.tbl_blocks.setColumnWidth(1, 90)
        lay.addWidget(self.tbl_blocks)
        return group

    def _build_action_group(self) -> QGroupBox:
        group = QGroupBox("④ 执行")
        lay = QVBoxLayout(group)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(8)

        row = QHBoxLayout()
        row.setSpacing(8)
        self.btn_start = btn("开始刷写", btn_danger, height=44)
        self.btn_start.clicked.connect(self._start_flash)
        self.btn_stop = btn("停止", btn_warning, height=44)
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self._stop_flash)
        row.addWidget(self.btn_start, 2)
        row.addWidget(self.btn_stop, 1)
        lay.addLayout(row)

        tools = QHBoxLayout()
        tools.setSpacing(6)
        self.btn_help = btn("协议说明", btn_neutral, height=30)
        self.btn_help.clicked.connect(self._show_help)
        self.chk_trace = QCheckBox("显示 CAN 报文")
        self.btn_clear_log = btn("清空日志", btn_neutral, height=30)
        self.btn_clear_log.clicked.connect(self._clear_log)
        self.spin_retry = QSpinBox()
        self.spin_retry.setRange(0, 5)
        self.spin_retry.setValue(3)
        self.spin_retry.setSuffix(" 次")
        self.spin_retry.setMaximumWidth(90)
        self.spin_retry.setToolTip(
            "单条请求（含每个 36 数据块）失败后自动重发的次数。\n"
            "只对通信超时和控制器“忙”重试；会话/密钥这类错误不重试，直接报错。"
        )
        tools.addWidget(self.btn_help)
        tools.addWidget(self.chk_trace)
        tools.addWidget(self.btn_clear_log)
        tools.addStretch(1)
        tools.addWidget(QLabel("失败重试"))
        tools.addWidget(self.spin_retry)
        lay.addLayout(tools)
        return group

    def _build_progress_group(self) -> QGroupBox:
        group = QGroupBox("刷写进度")
        lay = QVBoxLayout(group)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(8)

        self.lbl_stage = QLabel("就绪")
        self.lbl_stage.setObjectName("flashStage")
        lay.addWidget(self.lbl_stage)

        self.pbar = QProgressBar()
        self.pbar.setRange(0, 100)
        self.pbar.setValue(0)
        self.pbar.setFormat("%p%")
        self.pbar.setMinimumHeight(26)
        lay.addWidget(self.pbar)

        self.lbl_elapsed = QLabel("耗时 0.0 s")
        self.lbl_elapsed.setObjectName("status")
        lay.addWidget(self.lbl_elapsed)
        return group

    def _build_log_group(self) -> QGroupBox:
        group = QGroupBox("刷写日志")
        lay = QVBoxLayout(group)
        lay.setContentsMargins(8, 10, 8, 8)
        lay.setSpacing(4)
        self.txt_log = QPlainTextEdit()
        self.txt_log.setObjectName("flashLog")
        self.txt_log.setReadOnly(True)
        self.txt_log.setMaximumBlockCount(5000)
        self.txt_log.setFont(QFont("Consolas", 9))
        self.txt_log.setPlaceholderText("刷写日志会显示在这里…")
        lay.addWidget(self.txt_log, 1)
        return group

    # ---------------- 主题 ----------------

    def _on_theme_changed(self):
        self._refresh_conn_ui()

    # ---------------- 统一 CAN 配置 ----------------

    def _global_settings(self):
        if self._settings is None:
            self._settings = get_global_settings()
        return self._settings

    def _config_brief(self) -> str:
        """当前统一 CAN 配置摘要：设备类型 · 通道 · 波特率"""
        try:
            settings = self._global_settings()
            channel = settings.get_flash_channel()
            cfg = settings.get_can_config(channel)
            baud = str(cfg.baud_rate) if cfg is not None else "?"
            device = settings.get_can_device_profile() or "自动识别"
            return f"{device} · CH{channel} · {baud}"
        except Exception:
            return "配置读取失败"

    def _conn_btn_qss(self) -> str:
        """单一状态按钮样式：未连接/连接中=蓝，已连接=绿，连接失败=红描边"""
        base = (
            f"QPushButton {{ font-family: '{FONT_FAMILY}'; font-size: 11pt; font-weight: bold; "
            f"border-radius: 6px; padding: 8px 16px; }}"
        )
        disabled = (
            f"QPushButton:disabled {{ background: {COLORS['bg_hover']}; color: {COLORS['text_dim']}; "
            f"border: 1px solid {COLORS['border']}; }}"
        )
        if self._conn_state == STATE_CONNECTING:
            acc = QColor(COLORS['accent'])
            tint = f"rgba({acc.red()}, {acc.green()}, {acc.blue()}, 0.14)"
            return base + (
                f"QPushButton {{ background: {tint}; color: {COLORS['accent']}; "
                f"border: 1px solid {COLORS['accent']}; }}"
                f"QPushButton:disabled {{ background: {tint}; color: {COLORS['accent']}; "
                f"border: 1px solid {COLORS['accent']}; }}"
            )
        if self._conn_state == STATE_IDLE:
            return base + (
                f"QPushButton {{ background: {COLORS['accent']}; color: #ffffff; "
                f"border: 1px solid {COLORS['accent']}; }}"
                f"QPushButton:hover {{ background: {COLORS['accent_hover']}; "
                f"border-color: {COLORS['accent_hover']}; }}"
                f"QPushButton:pressed {{ background: #1d4ed8; }}"
            ) + disabled
        if self._conn_state == STATE_CONNECTED:
            return base + (
                f"QPushButton {{ background: {COLORS['success']}; color: #ffffff; "
                f"border: 1px solid {COLORS['success']}; }}"
                f"QPushButton:hover {{ background: #047857; border-color: #047857; }}"
                f"QPushButton:pressed {{ background: #065f46; }}"
            ) + disabled
        err = QColor(COLORS['error'])
        tint = f"rgba({err.red()}, {err.green()}, {err.blue()}, 0.10)"
        tint_hover = f"rgba({err.red()}, {err.green()}, {err.blue()}, 0.18)"
        return base + (
            f"QPushButton {{ background: {tint}; color: {COLORS['error']}; "
            f"border: 1px solid {COLORS['error']}; }}"
            f"QPushButton:hover {{ background: {tint_hover}; }}"
        ) + disabled

    def _conn_button_text(self) -> str:
        if self._flashing:
            return "● 已连接 · 刷写中…"
        if self._conn_state == STATE_CONNECTING:
            return "● 正在连接…"
        if self._conn_state == STATE_CONNECTED:
            return "● 已连接 · 点击断开"
        if self._conn_state == STATE_FAILED:
            return "● 连接失败 · 点击重试"
        return "● 未连接 · 点击连接"

    def _connected_detail_text(self) -> str:
        settings = None
        try:
            settings = self._global_settings()
            channel = settings.get_flash_channel()
            cfg = settings.get_can_config(channel)
            baud = str(cfg.baud_rate) if cfg is not None else "?"
        except Exception:
            channel, baud = "?", "?"
        profile_name = getattr(getattr(self._adapter, "profile", None), "name", "")
        if not profile_name:
            try:
                profile_name = (settings.get_can_device_profile() if settings else "") or "自动识别"
            except Exception:
                profile_name = "自动识别"
        line = f"已连接：CH{channel} · {baud} · 驱动「{profile_name}」"
        info = getattr(self._adapter, "device_info", None)
        if info is not None:
            model = getattr(info, "device_type", "") or ""
            serial = getattr(info, "serial_number", "") or ""
            if model:
                line += f"\n设备：{model}" + (f" · 序列号 {serial}" if serial.strip() else "")
        return line

    def _refresh_conn_ui(self):
        """按当前状态刷新单一按钮（文字/配色/可用性）与下方说明文字"""
        btn = getattr(self, "btn_conn", None)
        detail = getattr(self, "lbl_conn_detail", None)
        if btn is None or detail is None:
            return
        state = self._conn_state
        btn.setText(self._conn_button_text())
        btn.setStyleSheet(self._conn_btn_qss())
        btn.setEnabled(state != STATE_CONNECTING and not self._flashing)

        if self._flashing:
            text = "刷写进行中，断开已锁定；刷写结束后才能断开 CAN。"
            color = COLORS['text_dim']
        elif state == STATE_CONNECTING:
            text = f"正在打开设备并初始化通道…（{self._config_brief()}）"
            color = COLORS['text_dim']
        elif state == STATE_CONNECTED:
            text = self._connected_detail_text()
            color = COLORS['text_dim']
        elif state == STATE_FAILED:
            text = self._conn_error
            color = COLORS['error']
        elif self._conn_note:
            text = self._conn_note
            color = COLORS['text_dim']
        else:
            text = (
                f"当前配置：{self._config_brief()}\n"
                "在右上角「CAN 设置」中可修改设备类型、通道与波特率。"
            )
            color = COLORS['text_dim']
        detail.setText(text)
        detail.setToolTip(text)
        detail.setStyleSheet(
            f"color: {color}; background: transparent; font-family: '{FONT_FAMILY}'; "
            "font-size: 9.5pt;"
        )

    def _on_can_settings_changed(self):
        """统一 CAN 设置变了：未连接只刷新摘要；已连接则旧参数作废、按新配置重连"""
        if self._conn_state in (STATE_IDLE, STATE_FAILED):
            self._conn_state = STATE_IDLE
            self._conn_error = ""
            self._conn_note = ""
            self._refresh_conn_ui()
            return
        if self._conn_state == STATE_CONNECTING:
            # 正在按旧参数打开设备：本次结果仍按旧参数判定，下次连接自动用新设置
            return
        if self._conn_state != STATE_CONNECTED:
            return
        if self._flashing:
            self._config_changed_locked = True
            self._append_log("WARN", "CAN 设置已修改，刷写结束后将断开当前连接")
            return
        self._append_log("INFO", "CAN 设置已更新，旧连接参数已作废，请按新配置重新连接")
        self._disconnect(note="CAN 设置已更新，请按新配置重新点击连接。")

    # ---------------- 连接 ----------------

    def _on_conn_clicked(self):
        if self._conn_state == STATE_CONNECTED:
            self._disconnect()
        elif self._conn_state in (STATE_IDLE, STATE_FAILED):
            self._connect()

    def _release_device_for_other(self) -> bool:
        """报警测试要连接 CAN 盒时调用：刷写/连接中不能让出，其余情况直接断开让出"""
        if self._flashing or self._conn_state == STATE_CONNECTING:
            return False
        if self._conn_state == STATE_CONNECTED:
            self._disconnect(note="CAN 盒已交给其它页面使用。")
        release_device("flash")
        return True

    def _connect(self):
        if self._conn_state in (STATE_CONNECTING, STATE_CONNECTED):
            return
        # 同一台 CAN 盒不能被两个页面同时打开：先问清楚，让对方断开后再连
        owner = busy_owner("flash")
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
        settings = self._global_settings()
        channel = settings.get_flash_channel()
        cfg = settings.get_can_config(channel)
        baud = cfg.baud_rate if cfg is not None else BaudRate.BAUD_500K
        profile_name = settings.get_can_device_profile()
        acquire_device("flash", "固件刷写", self._release_device_for_other)
        self._conn_error = ""
        self._conn_note = ""
        self._conn_state = STATE_CONNECTING
        self._refresh_conn_ui()
        self._update_buttons()
        self._append_log(
            "INFO", f"正在连接 CAN：{profile_name or '自动识别'} · 通道 {channel} · {baud}"
        )
        worker = _CanConnectWorker(profile_name, channel, baud, parent=self)
        worker.done.connect(self._on_connect_done)
        worker.finished.connect(worker.deleteLater)
        self._connect_worker = worker
        worker.start()

    def _on_connect_done(self, ok: bool, err: str):
        worker = self._connect_worker
        self._connect_worker = None
        if not ok:
            release_device("flash")
            self._manager = None
            self._adapter = None
            self._conn_state = STATE_FAILED
            self._conn_error = err or "未知错误"
            logger.error(f"CAN 连接失败: {self._conn_error}")
            self._append_log("ERROR", f"CAN 连接失败：{self._conn_error}")
            self._refresh_conn_ui()
            self._update_buttons()
            return
        self._manager = worker.manager if worker is not None else None
        self._adapter = worker.adapter if worker is not None else None
        self._conn_state = STATE_CONNECTED
        self._conn_error = ""
        self._append_log("INFO", f"CAN 已连接：{self._config_brief()}")
        self._refresh_conn_ui()
        self._update_buttons()

    def _disconnect(self, note: str = ""):
        if self._flashing:
            return
        release_device("flash")
        try:
            if self._manager is not None:
                self._manager.shutdown()
        except Exception as exc:
            logger.warning("关闭 CAN 失败: %s", exc)
        self._manager = None
        self._adapter = None
        self._conn_state = STATE_IDLE
        self._conn_error = ""
        self._conn_note = note
        self._append_log("INFO", "CAN 已断开" + (f"：{note}" if note else ""))
        self._refresh_conn_ui()
        self._update_buttons()

    # ---------------- 控制器 ----------------

    def _current_tier(self) -> ControllerTier:
        return self.cmb_tier.currentData()

    def _on_tier_changed(self):
        self._refresh_factory_gate()
        self._apply_factory_mode()
        self._refresh_ids()

    @staticmethod
    def _set_checkbox_state(box: QCheckBox, checked: bool, enabled: bool):
        """程序设置勾选状态时屏蔽 toggled，避免覆盖用户的一/二级选择。"""
        box.blockSignals(True)
        box.setChecked(checked)
        box.blockSignals(False)
        box.setEnabled(enabled)

    def _password_ok(self) -> bool:
        return self.edit_password.text() == "888"

    def _refresh_factory_gate(self):
        """密码正确时允许勾选工厂模式；一/二/三级均适用。"""
        allowed = self._password_ok()
        self.edit_password.setEnabled(True)
        if not allowed:
            self._factory_choice = False
            self._set_checkbox_state(self.chk_factory, False, False)
        else:
            self._set_checkbox_state(self.chk_factory, self._factory_choice, True)

    def _apply_factory_mode(self):
        """按板级、密码与勾选状态同步控制器 ID 的取值与可编辑性。

        一级板的 ID 不是 0：它的总线地址 0x7F4 / 0x6F4 正好等于
        0x700+0xF4 / 0x600+0xF4，所以 ID 恒为 244（0xF4），只展示不可改。
        工厂模式才是真的把 ID 落到 0（走 0x700 / 0x600 默认通道）。
        """
        tier = self._current_tier()
        factory_on = self._password_ok() and self._factory_choice
        if factory_on:
            self.spin_id.setRange(0, 0)
            self.spin_id.setValue(0)
            self.spin_id.setEnabled(False)
        elif tier is ControllerTier.LEVEL1:
            self.spin_id.setRange(LEVEL1_CONTROLLER_ID, LEVEL1_CONTROLLER_ID)
            self.spin_id.setValue(LEVEL1_CONTROLLER_ID)
            self.spin_id.setEnabled(False)
        elif tier is ControllerTier.LEVEL2:
            self.spin_id.setRange(1, 255)
            if self.spin_id.value() < 1:
                self.spin_id.setValue(1)
            self.spin_id.setEnabled(True)
        else:
            self.spin_id.setRange(0, 255)
            self.spin_id.setEnabled(True)

    def _on_factory_toggled(self, checked: bool):
        if checked and not self._password_ok():
            self._factory_choice = False
            self._set_checkbox_state(self.chk_factory, False, False)
            return
        self._factory_choice = checked
        self._apply_factory_mode()
        self._refresh_ids()

    def _on_password_changed(self, _text: str):
        self._refresh_factory_gate()
        self._apply_factory_mode()
        self._refresh_ids()

    def _refresh_ids(self):
        try:
            profile = self._build_profile()
        except ValueError as exc:
            self.lbl_ids.setText("—")
            self.lbl_ids.setToolTip(str(exc))
            self._update_buttons()
            return
        width = 8 if profile.extended else 3
        self.lbl_ids.setText(
            f"请求 0x{profile.request_id:0{width}X}    "
            f"响应 0x{profile.response_id:0{width}X}"
        )
        self.lbl_ids.setToolTip(
            f"{profile.tier.value}，控制器 ID {profile.controller_id}"
            + ("，工厂模式" if profile.factory_mode else "")
            + ("，扩展帧" if profile.extended else "，标准帧")
        )
        self._update_buttons()

    def _build_profile(self) -> ControllerProfile:
        return resolve_profile(
            self._current_tier(),
            int(self.spin_id.value()),
            factory_mode=bool(self.chk_factory.isChecked()),
            password=self.edit_password.text(),
        )

    # ---------------- 文件 ----------------

    def _choose_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self,
            "选择 S19 固件",
            self._last_dir,
            "S19 / S-record 固件 (*.s19 *.srec *.mot);;所有文件 (*)",
        )
        if not path:
            return
        self._load_file(path)

    def _load_file(self, path: str):
        try:
            image = parse_s19_file(path)
        except Exception as exc:
            logger.exception("S19 解析失败")
            self._image = None
            self._render_empty_file()
            QMessageBox.critical(self, "固件解析失败", str(exc))
            self._append_log("ERROR", f"固件解析失败：{exc}")
            self._update_buttons()
            return

        self._image = image
        self._last_dir = os.path.dirname(path)
        if self._settings is not None and self._last_dir:
            try:
                self._settings.set_flash_last_dir(self._last_dir)
            except Exception:
                logger.exception("保存固件目录失败")
        self.edit_file.setText(path)
        self.edit_file.setToolTip(path)

        file_size = 0
        try:
            file_size = os.path.getsize(path)
        except OSError:
            pass
        header = image.header or image.path.stem
        self.lbl_file_info.setText(
            f"{header}    {image.total_bytes:,} 字节\n"
            f"{image.data_record_count} 条记录 | {len(image.blocks)} 块 | "
            f"CRC32 0x{image.crc32:08X}"
        )
        self.lbl_file_info.setToolTip(
            f"{path}\n"
            f"文件 {file_size:,} 字节 / {image.data_record_count} 条记录\n"
            f"{image.summary()}"
        )
        self._render_blocks(image)
        self._append_log("INFO", f"已加载固件：{path}")
        self._append_log("INFO", f"固件信息：{image.summary()}")
        if image.ignored_lines:
            self._append_log(
                "WARN", f"文件中有 {image.ignored_lines} 行非 S-record 内容，已忽略"
            )
        if len(image.blocks) > 1:
            self._append_log(
                "WARN",
                f"固件包含 {len(image.blocks)} 个不连续块，将按块依次下载；"
                "请确认控制器支持多块下载。",
            )
        self._update_buttons()

    def _render_empty_file(self):
        self._image = None
        self.edit_file.clear()
        self.lbl_file_info.setText("—")
        self.tbl_blocks.setRowCount(0)

    def _render_blocks(self, image: FirmwareImage):
        self.tbl_blocks.setRowCount(len(image.blocks))
        for row, block in enumerate(image.blocks):
            self.tbl_blocks.setItem(
                row, 0, make_item(f"0x{block.start_address:08X}", mono=True)
            )
            self.tbl_blocks.setItem(
                row, 1, make_item(f"{block.size:,}", mono=True)
            )
            self.tbl_blocks.setItem(
                row, 2, make_item(f"0x{block.end_address:08X}", mono=True)
            )

    # ---------------- 刷写 ----------------

    def _start_flash(self):
        if self._conn_state != STATE_CONNECTED or self._adapter is None:
            QMessageBox.warning(self, "未连接", "请先连接 CAN。")
            return
        if self._worker is not None and self._worker.isRunning():
            QMessageBox.warning(self, "正在刷写", "当前已有刷写任务在运行。")
            return
        if self._image is None:
            QMessageBox.warning(self, "未选择固件", "请先选择并解析 S19 固件。")
            return
        try:
            profile = self._build_profile()
        except ValueError as exc:
            QMessageBox.warning(self, "控制器参数错误", str(exc))
            return

        image = self._image
        confirm = (
            f"即将擦除并刷写控制器：\n\n"
            f"架构：{profile.tier.value}\n"
            f"控制器 ID：{profile.controller_id}\n"
            f"CAN：{profile.id_text}\n"
            f"文件：{image.path.name}\n"
            f"数据：{image.summary()}\n"
            + "\n刷写过程中请勿断电、勿拔 CAN 线。\n"
            "确认继续？"
        )
        answer = QMessageBox.warning(
            self,
            "确认刷写",
            confirm,
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return

        self._last_ok = None
        self._started_at = time.monotonic()
        self.pbar.setValue(0)
        self.lbl_stage.setText("准备刷写")
        self.lbl_elapsed.setText("耗时 0.0 s")
        self._append_log("INFO", "=" * 58)
        self._append_log(
            "INFO",
            f"开始刷写：{profile.tier.value} ID {profile.controller_id}，"
            f"{image.path.name}",
        )

        self._worker = FlashWorker(
            self._adapter,
            profile,
            image,
            timeout=float(self.spin_timeout.value()),
            show_trace=self.chk_trace.isChecked(),
            max_retries=int(self.spin_retry.value()),
            parent=self,
        )
        self._worker.progress.connect(self._on_progress)
        self._worker.log.connect(self._on_worker_log)
        self._worker.done.connect(self._on_done)
        self._worker.finished.connect(self._on_worker_finished)
        self._set_running(True)
        self._elapsed_timer.start()
        self._worker.start()

    def _stop_flash(self):
        worker = self._worker
        if worker is None or not worker.isRunning():
            return
        answer = QMessageBox.warning(
            self,
            "停止刷写",
            "如果已经执行过擦除，停止后控制器会停留在 Bootloader，"
            "必须重新完整刷写才能恢复。\n\n"
            "建议让本次刷写跑完（每个 36 数据块失败会自动重发，不必手动干预）。\n"
            "确定停止？",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        worker.cancel_event.set()
        self.btn_stop.setEnabled(False)
        self.lbl_stage.setText("正在停止…")
        self._append_log("WARN", "用户请求停止刷写，正在等待当前帧结束…")

    def _on_progress(self, percent: int, text: str):
        self.pbar.setValue(percent)
        self.lbl_stage.setText(text)

    def _on_worker_log(self, text: str):
        self.txt_log.appendPlainText(text)
        self.txt_log.verticalScrollBar().setValue(
            self.txt_log.verticalScrollBar().maximum()
        )

    def _on_done(self, ok: bool, message: str):
        self._last_ok = ok
        self._elapsed_timer.stop()
        elapsed = time.monotonic() - self._started_at
        self.lbl_elapsed.setText(f"耗时 {elapsed:.1f} s")
        if ok:
            self.pbar.setValue(100)
            self.lbl_stage.setText("刷写完成")
            self._append_log("INFO", message)
            QMessageBox.information(
                self,
                "刷写完成",
                f"{message}\n\n"
                "请等待控制器重启，并在 BMS 监控页确认软件版本、"
                "故障码和采样数据正常。",
            )
        else:
            self.lbl_stage.setText("刷写失败 / 已停止")
            self._append_log("ERROR", message)
            if "Bootloader" in message:
                hints = (
                    "1. 保持供电，不要断电、不要拔 CAN 线。\n"
                    "2. 控制器已擦除、停在 Bootloader：确认 CAN 正常后直接"
                    "重新点击“开始刷写”，工具会从头完整刷一遍，不需要其它恢复动作。\n"
                    "3. 连续两次失败再检查架构、控制器 ID、CAN 通道、波特率和终端电阻。\n"
                )
            else:
                hints = (
                    "1. 核对架构、控制器 ID、CAN 通道和波特率。\n"
                    "2. 确认控制器已刷过 all/Boot，且能进入刷写模式。\n"
                    "3. 确认 BMSBoat/CANTest 没有同时占用 ZLG 设备。\n"
                    "4. 若是在“擦除前通信自检”就中止，控制器未被改动，可放心重试。\n"
                    "5. 检查终端电阻、接线和总线负载。\n"
                )
            QMessageBox.critical(
                self,
                "刷写失败",
                f"{message}\n\n排查建议：\n{hints}",
            )

    def _on_worker_finished(self):
        worker = self._worker
        if worker is not None:
            worker.deleteLater()
        self._worker = None
        self._set_running(False)
        self._update_buttons()
        if self._config_changed_locked:
            # 刷写期间改过 CAN 设置：旧连接参数已作废，结束后立刻断开，避免用旧参数继续连
            self._config_changed_locked = False
            self._append_log("WARN", "刷写已结束，CAN 设置已变更：断开旧连接，请按新配置重新连接")
            self._disconnect(note="CAN 设置已变更，请按新配置重新点击连接。")

    def _set_running(self, running: bool):
        self._flashing = running
        for widget in (
            self.cmb_tier,
            self.spin_id,
            self.chk_factory,
            self.edit_password,
            self.spin_timeout,
            self.btn_file,
            self.btn_help,
            self.chk_trace,
            self.spin_retry,
        ):
            widget.setEnabled(not running)
        if running:
            self.btn_start.setEnabled(False)
            self.btn_stop.setEnabled(True)
        else:
            self.btn_stop.setEnabled(False)
            self._on_tier_changed()
        self._refresh_conn_ui()
        self._update_buttons()

    def _update_buttons(self):
        if self._worker is not None and self._worker.isRunning():
            self.btn_start.setEnabled(False)
            return
        profile_ok = True
        try:
            self._build_profile()
        except ValueError:
            profile_ok = False
        self.btn_start.setEnabled(
            self._conn_state == STATE_CONNECTED
            and self._adapter is not None
            and self._image is not None
            and profile_ok
        )

    def _tick_elapsed(self):
        if self._worker is not None and self._worker.isRunning():
            elapsed = time.monotonic() - self._started_at
            self.lbl_elapsed.setText(f"耗时 {elapsed:.1f} s")

    def _append_log(self, level: str, message: str):
        stamp = time.strftime("%H:%M:%S")
        self.txt_log.appendPlainText(f"[{stamp}] [{level}] {message}")
        self.txt_log.verticalScrollBar().setValue(
            self.txt_log.verticalScrollBar().maximum()
        )

    def _clear_log(self):
        self.txt_log.clear()
        self._append_log("INFO", "日志已清空")

    def _show_help(self):
        QMessageBox.information(
            self,
            "固件刷写说明",
            "支持 S19（S1/S2/S3）固件，流程来自 BMSBoat v2.0.20。\n\n"
            "一级板：0x7F4 / 0x6F4（标准帧，固定 ID 244 = 0xF4，不可改）\n"
            "二级板：0x700+ID / 0x600+ID（标准帧，ID 1–255）\n"
            "二级工厂模式：0x700 / 0x600\n"
            "三级板：0x18DD00DF+ID×0x100 / 0x18DDDF00+ID（扩展帧）\n\n"
            "一/二级：10 02 → 27 05/06 → 3E 00（擦除前自检）→ 31 01 FF 01 → "
            "34/36/37 → 31 01 FF 0A → 11 01 → 重启确认\n"
            "三级：10 03 → 3E 00（自检）→ 31 01 FF 02 → 10 02 → 27 09/0A → "
            "31 01 FF 00（逐块）→ 34/36/37 → 31 01 F0 01（CRC32）→ 11 01\n\n"
            "稳定性措施：\n"
            "· 擦除前先做 3E 00 通信自检，自检不过就中止，控制器不会被擦除；\n"
            "· 每个 36 数据块失败（超时 / 控制器忙）会自动重发同一块，默认 3 次；\n"
            "· 批量下发被驱动少收时会自动降批大小重试；\n"
            "· 失败信息会带上阶段、块序号和地址，并提示是否已擦除。\n\n"
            "安全提示：刷写会先擦除程序，过程中断电可能导致控制器无法启动。"
            "若刷写中断在擦除/下载阶段，保持供电后重新点击开始刷写即可完整恢复。",
        )

    # ---------------- 生命周期 ----------------

    def can_close(self) -> bool:
        worker = self._worker
        if worker is None or not worker.isRunning():
            return True
        answer = QMessageBox.warning(
            self,
            "刷写仍在进行",
            "当前正在刷写控制器。退出程序会中断刷写，"
            "可能导致控制器停留在 Bootloader。\n\n确定退出？",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return False
        worker.cancel_event.set()
        return True

    def cleanup(self):
        release_device("flash")
        worker = self._worker
        if worker is not None and worker.isRunning():
            worker.cancel_event.set()
            worker.wait(3000)
        connect_worker = self._connect_worker
        if connect_worker is not None and connect_worker.isRunning():
            connect_worker.wait(3000)
            # 后台线程刚打开的设备还没交回主线程：在这里补关，避免设备句柄泄漏
            if self._manager is None and connect_worker.manager is not None:
                self._manager = connect_worker.manager
        if self._manager is not None:
            try:
                self._manager.shutdown()
            except Exception as exc:
                logger.warning("关闭刷写 CAN 失败: %s", exc)
        self._manager = None
        self._adapter = None
        self._connect_worker = None
