"""CAN 配置对话框。

两个弹窗共用一套视觉风格：
  * CanSettingsDialog      —— 主窗口右上角「CAN 设置」打开：设备类型 / 各通道波特率 / 固件刷写通道，
                              报警测试与固件刷写共用，保存到全局 Settings 并落盘。
  * CanChannelRoleDialog   —— 报警测试页「CAN 配置」打开：只分配对内 / 对外通道，
                              波特率统一在设置里改，这里不再重复配置。
"""

from __future__ import annotations

import logging
import os
from typing import Dict, List, Optional

from PyQt5.QtCore import Qt
from PyQt5.QtGui import QColor
from PyQt5.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

from bms_alarm_test.config.settings import BaudRate, Settings, get_global_settings
from shared.style import COLORS, combo_arrow_url, themed_qss

logger = logging.getLogger(__name__)

FONT_FAMILY = "Microsoft YaHei"

# 波特率下拉顺序（与驱动 BTR0/BTR1 表一致，从低到高）
BAUD_RATES: List[BaudRate] = [
    BaudRate.BAUD_10K,
    BaudRate.BAUD_20K,
    BaudRate.BAUD_50K,
    BaudRate.BAUD_100K,
    BaudRate.BAUD_125K,
    BaudRate.BAUD_250K,
    BaudRate.BAUD_500K,
    BaudRate.BAUD_800K,
    BaudRate.BAUD_1M,
]

AUTO_DEVICE_LABEL = "自动识别（推荐）"


def _tint(color: str, alpha: float) -> str:
    """把主题色转成半透明 rgba（用于悬停底色等）"""
    c = QColor(color)
    return f"rgba({c.red()}, {c.green()}, {c.blue()}, {alpha})"


def _dialog_qss() -> str:
    """两个 CAN 弹窗共用样式；每次调用读取当前主题色（由 themed_qss 负责主题切换后刷新）"""
    try:
        arrow_url = combo_arrow_url()
    except Exception:
        arrow_url = ""
    return f"""
QDialog#canDialog {{
    background: {COLORS['bg_dark']};
}}
QLabel {{
    font-family: '{FONT_FAMILY}';
    font-size: 10pt;
    color: {COLORS['text']};
    background: transparent;
    padding: 0;
}}
QLabel#intro {{
    color: {COLORS['text_dim']};
    font-size: 9.5pt;
}}
QLabel#hint {{
    color: {COLORS['text_dim']};
    font-size: 9pt;
}}
QLabel#fieldLabel {{
    color: {COLORS['text_dim']};
}}
QGroupBox {{
    font-family: '{FONT_FAMILY}';
    font-size: 10pt;
    font-weight: bold;
    color: {COLORS['accent']};
    background: {COLORS['bg_panel']};
    border: 1px solid {COLORS['border']};
    border-radius: 6px;
    margin-top: 16px;
    padding: 0px;
}}
QGroupBox::title {{
    subcontrol-origin: margin;
    subcontrol-position: top left;
    left: 12px;
    padding: 0 6px;
    color: {COLORS['accent']};
    background: {COLORS['bg_dark']};
    letter-spacing: 0.5px;
}}
QComboBox {{
    background: {COLORS['bg_input']};
    color: {COLORS['text']};
    border: 1px solid {COLORS['border']};
    border-radius: 5px;
    padding: 2px 30px 2px 10px;
    min-height: 28px;
    max-height: 30px;
    font-family: '{FONT_FAMILY}';
    font-size: 10pt;
}}
QComboBox:hover {{
    border-color: {COLORS['accent']};
}}
QComboBox:focus {{
    border: 1px solid {COLORS['accent']};
    background: {COLORS['bg_panel']};
}}
QComboBox::drop-down {{
    border: none;
    border-left: 1px solid {COLORS['border']};
    border-top-right-radius: 5px;
    border-bottom-right-radius: 5px;
    width: 26px;
}}
QComboBox::down-arrow {{
    image: url({arrow_url});
    width: 10px;
    height: 10px;
}}
QFrame#chRow, QFrame#roleCard {{
    background: {COLORS['bg_input']};
    border: 1px solid {COLORS['border']};
    border-radius: 6px;
}}
QLabel#chBadge {{
    color: {COLORS['accent']};
    background: {COLORS['accent_dim']};
    border: 1px solid {COLORS['accent']};
    border-radius: 4px;
    padding: 2px 0;
    font-family: 'Consolas', '{FONT_FAMILY}';
    font-size: 9.5pt;
    font-weight: bold;
}}
QLabel#roleInner {{
    color: {COLORS['accent']};
    font-weight: bold;
}}
QLabel#roleOuter {{
    color: {COLORS['text']};
    font-weight: bold;
}}
QLabel#cardTitle {{
    font-weight: bold;
    font-size: 10.5pt;
}}
QLabel#cardSub {{
    color: {COLORS['text_dim']};
    font-size: 9pt;
}}
QLabel#roleSummary {{
    color: {COLORS['text']};
    background: {COLORS['accent_dim']};
    border: 1px solid {COLORS['border']};
    border-radius: 6px;
    padding: 8px 10px;
    font-family: 'Consolas', '{FONT_FAMILY}';
    font-size: 10pt;
    font-weight: bold;
}}
QPushButton#segBtn {{
    background: {COLORS['bg_panel']};
    color: {COLORS['text']};
    border: 1px solid {COLORS['border']};
    border-radius: 5px;
    padding: 5px 20px;
    min-height: 26px;
    min-width: 58px;
    font-family: 'Consolas', '{FONT_FAMILY}';
    font-size: 10pt;
    font-weight: bold;
}}
QPushButton#segBtn:hover {{
    border-color: {COLORS['accent']};
    color: {COLORS['accent']};
}}
QPushButton#segBtn:checked {{
    background: {COLORS['accent']};
    color: #ffffff;
    border-color: {COLORS['accent']};
}}
QPushButton#segBtn:checked:hover {{
    background: {COLORS['accent_hover']};
    border-color: {COLORS['accent_hover']};
    color: #ffffff;
}}
QPushButton#dlgCancel {{
    background: {COLORS['bg_panel']};
    color: {COLORS['text']};
    border: 1px solid {COLORS['border']};
    border-radius: 6px;
    padding: 6px 22px;
    min-height: 24px;
    font-family: '{FONT_FAMILY}';
    font-size: 10pt;
    font-weight: bold;
}}
QPushButton#dlgCancel:hover {{
    border-color: {COLORS['accent']};
    color: {COLORS['accent']};
}}
QPushButton#dlgSave {{
    background: {COLORS['accent']};
    color: #ffffff;
    border: 1px solid {COLORS['accent']};
    border-radius: 6px;
    padding: 6px 24px;
    min-height: 24px;
    font-family: '{FONT_FAMILY}';
    font-size: 10pt;
    font-weight: bold;
}}
QPushButton#dlgSave:hover {{
    background: {COLORS['accent_hover']};
    border-color: {COLORS['accent_hover']};
}}
"""


class _BaseCanDialog(QDialog):
    """居中显示 + 主题样式 + 底部按钮行，供两个 CAN 弹窗复用"""

    def __init__(self, parent, title: str, min_width: int):
        super().__init__(parent)
        self._centered = False
        self.setObjectName("canDialog")
        self.setWindowTitle(title)
        self.setModal(True)
        self.setMinimumWidth(min_width)
        themed_qss(self, _dialog_qss)

    def _make_footer(self, note_text: str, save_text: str = "保存设置") -> QHBoxLayout:
        footer = QHBoxLayout()
        footer.setSpacing(10)
        note = QLabel(note_text)
        note.setObjectName("hint")
        footer.addWidget(note, 1)

        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.setObjectName("dlgCancel")
        self.btn_cancel.setCursor(Qt.PointingHandCursor)
        self.btn_cancel.clicked.connect(self.reject)
        footer.addWidget(self.btn_cancel)

        self.btn_save = QPushButton(save_text)
        self.btn_save.setObjectName("dlgSave")
        self.btn_save.setCursor(Qt.PointingHandCursor)
        self.btn_save.setDefault(True)
        footer.addWidget(self.btn_save)
        return footer

    def showEvent(self, event):
        super().showEvent(event)
        if not self._centered:
            self._centered = True
            self.adjustSize()
            parent = self.parentWidget()
            if parent is not None:
                center = parent.window().frameGeometry().center()
                self.move(center.x() - self.width() // 2, center.y() - self.height() // 2)


class CanSettingsDialog(_BaseCanDialog):
    """统一 CAN 设置：设备类型 / 各通道波特率 / 固件刷写通道"""

    def __init__(self, parent=None, settings: Optional[Settings] = None):
        super().__init__(parent, "CAN 设置", 600)
        self._settings = settings or get_global_settings()
        self._profiles = self._load_profiles()
        self._baud_combos: Dict[int, QComboBox] = {}
        self._role_labels: Dict[int, QLabel] = {}
        self._build_ui()
        self._load_values()

    @staticmethod
    def _load_profiles():
        try:
            from bms_alarm_test.can.controlcan_driver import load_profiles
            return list(load_profiles())
        except Exception:
            logger.exception("读取 CAN 驱动档案失败")
            return []

    # ---------------- 界面 ----------------

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        intro = QLabel("报警测试与固件刷写共用这一套 CAN 硬件参数，在这里改一次，两边同时生效。")
        intro.setObjectName("intro")
        intro.setWordWrap(True)
        root.addWidget(intro)

        root.addWidget(self._build_device_group())
        root.addWidget(self._build_channels_group())
        root.addWidget(self._build_flash_group())
        root.addLayout(self._make_footer("保存后立即生效并记住，下次启动沿用。"))

        # 界面全部建好后再接信号，避免初始化过程中回调访问未创建的控件
        self.btn_save.clicked.connect(self._on_save)
        self.cmb_device.currentIndexChanged.connect(self._refresh_device_hint)
        self.cmb_flash.currentIndexChanged.connect(self._refresh_flash_preview)
        for combo in self._baud_combos.values():
            combo.currentIndexChanged.connect(self._refresh_flash_preview)

    def _build_device_group(self) -> QGroupBox:
        group = QGroupBox("设备类型")
        lay = QVBoxLayout(group)
        lay.setContentsMargins(14, 14, 14, 12)
        lay.setSpacing(8)

        row = QHBoxLayout()
        row.setSpacing(12)
        label = QLabel("CAN 盒")
        label.setObjectName("fieldLabel")
        label.setFixedWidth(76)
        self.cmb_device = QComboBox()
        self.cmb_device.addItem(AUTO_DEVICE_LABEL, "")
        for profile in self._profiles:
            self.cmb_device.addItem(profile.name, profile.name)
        row.addWidget(label)
        row.addWidget(self.cmb_device, 1)
        lay.addLayout(row)

        self.lbl_device_hint = QLabel("")
        self.lbl_device_hint.setObjectName("hint")
        self.lbl_device_hint.setWordWrap(True)
        lay.addWidget(self.lbl_device_hint)
        return group

    def _build_channels_group(self) -> QGroupBox:
        group = QGroupBox("通道与波特率")
        lay = QVBoxLayout(group)
        lay.setContentsMargins(14, 14, 14, 12)
        lay.setSpacing(8)

        for channel in (1, 2):
            lay.addWidget(self._build_channel_row(channel))

        hint = QLabel("波特率按物理通道保存；报警测试的「对内 / 对外」通道在报警测试页的「CAN 配置」里分配。")
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        lay.addWidget(hint)
        return group

    def _build_channel_row(self, channel: int) -> QFrame:
        row = QFrame()
        row.setObjectName("chRow")
        lay = QHBoxLayout(row)
        lay.setContentsMargins(12, 8, 12, 8)
        lay.setSpacing(10)

        badge = QLabel(f"CH{channel}")
        badge.setObjectName("chBadge")
        badge.setAlignment(Qt.AlignCenter)
        badge.setFixedWidth(52)
        lay.addWidget(badge)

        role = QLabel("")
        lay.addWidget(role, 1)

        caption = QLabel("波特率")
        caption.setObjectName("fieldLabel")
        lay.addWidget(caption)

        combo = QComboBox()
        combo.setMinimumWidth(118)
        for baud in BAUD_RATES:
            combo.addItem(str(baud), baud.value)
        lay.addWidget(combo)

        self._baud_combos[channel] = combo
        self._role_labels[channel] = role
        return row

    def _build_flash_group(self) -> QGroupBox:
        group = QGroupBox("固件刷写")
        lay = QVBoxLayout(group)
        lay.setContentsMargins(14, 14, 14, 12)
        lay.setSpacing(8)

        row = QHBoxLayout()
        row.setSpacing(12)
        label = QLabel("刷写通道")
        label.setObjectName("fieldLabel")
        label.setFixedWidth(76)
        self.cmb_flash = QComboBox()
        self.cmb_flash.setMinimumWidth(118)
        self.cmb_flash.addItem("CH1", 1)
        self.cmb_flash.addItem("CH2", 2)
        row.addWidget(label)
        row.addWidget(self.cmb_flash)
        row.addStretch(1)
        lay.addLayout(row)

        self.lbl_flash_preview = QLabel("")
        self.lbl_flash_preview.setObjectName("hint")
        self.lbl_flash_preview.setWordWrap(True)
        lay.addWidget(self.lbl_flash_preview)
        return group

    # ---------------- 数据 ----------------

    def _load_values(self):
        profile_name = self._settings.get_can_device_profile()
        index = self.cmb_device.findData(profile_name) if profile_name else 0
        if index < 0:
            index = 0
        self.cmb_device.setCurrentIndex(index)

        for channel in (1, 2):
            cfg = self._settings.get_can_config(channel)
            if cfg is not None:
                idx = self._baud_combos[channel].findData(cfg.baud_rate.value)
                if idx >= 0:
                    self._baud_combos[channel].setCurrentIndex(idx)

        idx = self.cmb_flash.findData(self._settings.get_flash_channel())
        if idx >= 0:
            self.cmb_flash.setCurrentIndex(idx)

        self._refresh_roles()
        self._refresh_device_hint()
        self._refresh_flash_preview()

    def _refresh_roles(self):
        inner = self._settings.get_inner_channel()
        for channel, label in self._role_labels.items():
            if channel == inner:
                label.setText("对内 · 故障注入（发送）")
                label.setObjectName("roleInner")
            else:
                label.setText("对外 · 监控回读（接收）")
                label.setObjectName("roleOuter")
            label.style().unpolish(label)
            label.style().polish(label)

    def _refresh_device_hint(self, *_args):
        self.lbl_device_hint.setText(self._device_hint_text(self.cmb_device.currentData() or ""))
        self._refresh_flash_preview()

    def _device_hint_text(self, name: str) -> str:
        if not name:
            if not self._profiles:
                return "未找到 can_driver.json 驱动档案，将按内置默认顺序尝试。"
            tried = " → ".join(p.name for p in self._profiles)
            return f"按顺序自动尝试：{tried}"
        profile = next((p for p in self._profiles if p.name == name), None)
        if profile is None:
            return "can_driver.json 中已找不到该设备类型，连接时会回退为自动识别。"
        if profile.dll:
            dll = os.path.basename(profile.dll)
        else:
            dll = "ControlCAN.dll（按默认路径搜索）"
        parts = [f"驱动库：{dll}"]
        if profile.device_types:
            parts.append("设备类型码：" + " / ".join(str(t) for t in profile.device_types))
        if profile.max_batch_frames:
            parts.append(f"批量上限：{profile.max_batch_frames} 帧/批")
        hint = "    ".join(parts)
        if profile.note:
            hint += f"\n{profile.note}"
        return hint

    def _refresh_flash_preview(self, *_args):
        if not hasattr(self, "lbl_flash_preview"):
            return
        name = self.cmb_device.currentData() or "自动识别"
        channel = int(self.cmb_flash.currentData() or 1)
        combo = self._baud_combos.get(channel)
        baud = combo.currentText() if combo is not None else "?"
        self.lbl_flash_preview.setText(
            f"固件刷写页点击连接时使用：{name} · CH{channel} · {baud}"
        )

    def _on_save(self):
        device = self.cmb_device.currentData() or ""
        bauds = {
            channel: BaudRate(int(self._baud_combos[channel].currentData()))
            for channel in (1, 2)
        }
        flash_channel = int(self.cmb_flash.currentData() or 1)
        ok = self._settings.update_can_settings(device, bauds, flash_channel)
        logger.info(
            "CAN 设置已保存: 设备类型=%s, CH1=%s, CH2=%s, 固件刷写通道=CH%s",
            device or "自动识别", bauds[1], bauds[2], flash_channel,
        )
        if not ok:
            QMessageBox.warning(
                self,
                "配置文件写入失败",
                "设置已在本次运行中生效，但写入配置文件失败，重启后可能恢复为旧值。\n"
                "详情见 logs/bms_test.log。",
            )
        self.accept()


class CanChannelRoleDialog(_BaseCanDialog):
    """报警测试通道角色：只分配对内 / 对外通道，波特率去统一设置里改"""

    def __init__(self, parent=None, settings: Optional[Settings] = None):
        super().__init__(parent, "CAN 通道角色", 500)
        self._settings = settings or get_global_settings()
        self._inner = self._settings.get_inner_channel()
        if self._inner not in (1, 2):
            self._inner = 1
        self._seg_buttons = {"inner": {}, "outer": {}}
        self._build_ui()
        self._refresh()

    @property
    def _outer(self) -> int:
        return 3 - self._inner

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        intro = QLabel(
            "报警测试需要两个物理通道：对内发送故障注入，对外接收 BMS 响应。\n"
            "选定其中一个，另一个会自动分配为相反角色。"
        )
        intro.setObjectName("intro")
        intro.setWordWrap(True)
        root.addWidget(intro)

        root.addWidget(self._build_role_card(
            "inner", "对内通道", "故障注入 · 报文发送"
        ))
        root.addWidget(self._build_role_card(
            "outer", "对外通道", "监控 · 响应回读"
        ))

        self.lbl_summary = QLabel("")
        self.lbl_summary.setObjectName("roleSummary")
        self.lbl_summary.setAlignment(Qt.AlignCenter)
        root.addWidget(self.lbl_summary)

        hint = QLabel("波特率已统一到主窗口右上角「CAN 设置」中调整，这里只分配通道角色。")
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        root.addWidget(hint)

        root.addLayout(self._make_footer("保存后立即生效；若已连接会自动按新通道重连。", "保存"))
        self.btn_save.clicked.connect(self._on_save)

    def _build_role_card(self, key: str, title: str, subtitle: str) -> QFrame:
        card = QFrame()
        card.setObjectName("roleCard")
        lay = QHBoxLayout(card)
        lay.setContentsMargins(14, 10, 14, 10)
        lay.setSpacing(12)

        texts = QVBoxLayout()
        texts.setSpacing(2)
        lbl_title = QLabel(title)
        lbl_title.setObjectName("cardTitle")
        lbl_sub = QLabel(subtitle)
        lbl_sub.setObjectName("cardSub")
        texts.addWidget(lbl_title)
        texts.addWidget(lbl_sub)
        lay.addLayout(texts, 1)

        for channel in (1, 2):
            btn = QPushButton(f"CH{channel}")
            btn.setObjectName("segBtn")
            btn.setCheckable(True)
            btn.setCursor(Qt.PointingHandCursor)
            btn.clicked.connect(lambda _checked, k=key, ch=channel: self._pick(k, ch))
            self._seg_buttons[key][channel] = btn
            lay.addWidget(btn)
        return card

    def _pick(self, key: str, channel: int):
        if key == "inner":
            self._inner = channel
        else:
            # 选对外 = 指定另一个通道为对内
            self._inner = 3 - channel
        self._refresh()

    def _baud_text(self, channel: int) -> str:
        cfg = self._settings.get_can_config(channel)
        if cfg is None:
            return "?"
        return str(cfg.baud_rate)

    def _refresh(self):
        for channel, btn in self._seg_buttons["inner"].items():
            btn.setChecked(channel == self._inner)
        for channel, btn in self._seg_buttons["outer"].items():
            btn.setChecked(channel == self._outer)
        self.lbl_summary.setText(
            f"对内 CH{self._inner} @ {self._baud_text(self._inner)}"
            f"      对外 CH{self._outer} @ {self._baud_text(self._outer)}"
        )

    def _on_save(self):
        if not self._settings.set_channel_roles(self._inner, self._outer):
            QMessageBox.warning(self, "保存失败", "通道角色设置失败，请查看日志。")
            return
        if not self._settings.save():
            QMessageBox.warning(
                self,
                "配置文件写入失败",
                "通道角色已在本次运行中生效，但写入配置文件失败，重启后可能恢复为旧值。",
            )
        logger.info("CAN 通道角色已保存: 对内=CH%s, 对外=CH%s", self._inner, self._outer)
        self.accept()
