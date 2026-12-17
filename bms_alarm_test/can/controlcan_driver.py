"""ControlCAN 驱动档案：同一套 VCI API，两种 CAN 盒。

主程序原先只认周立功 USBCAN-II。另一台盒子的驱动库（珠海创芯 CANalyst-II /
USBCAN-2A/2C，随资料包的"二次开发库文件/ControlCAN.dll"）导出同一套 VCI 接口，
但有几处不能直接互换，必须靠档案开关区分：

  * **VCI_FindUsbDevice 签名不同**：创芯是单参数 ``PVCI_BOARD_INFO1``，
    周立功老代码按 ``(数组, 数量)`` 两个参数调用会写穿调用方缓冲区。
    所以默认不调用（``usb_probe="none"``），只有明确支持时才用
    ``VCI_FindUsbDevice2``（``usb_probe="find2"``）。
  * **没有 VCI_StopCAN**，只有 VCI_ResetCAN —— 关闭通道时自动回退。
  * **VCI_Receive 的 WaitTime 是保留参数**（不阻塞），周立功那版会阻塞；
    适配器已经按"先查缓冲区再轮询"实现，两边都能跑。
  * **VCI_Transmit 多帧批量**时创芯建议单帧下发，驱动可能少收几帧 ——
    用 ``max_batch_frames`` 把每批压小，其余重试逻辑不变。
  * 创芯不支持 10K 以下波特率；常用波特率的 BTR0/BTR1 与周立功完全一致，
    波特率表不需要改。

零配置时行为和原来完全一样（只用周立功盒子、默认 DLL 搜索路径）。
要换成另一台盒子，在程序目录（源码：项目根；exe：exe 同目录）放
``can_driver.json``，见 ``can_driver.example.json``。
"""

from __future__ import annotations

import json
import logging
import os
import sys
from dataclasses import dataclass, field
from typing import List, Optional

logger = logging.getLogger(__name__)

# 打包进 exe 的创芯驱动库文件名（不能叫 ControlCAN.dll，会与周立功那份同名打架）
BUNDLED_CX_DLL_NAME = "ControlCAN_cx.dll"
# 驱动档案里 dll 写这个值表示"用 exe 内置的那份"
DLL_BUNDLED = "bundled"

# 周立功默认 DLL 搜索路径（原有行为，保持不动）
# 顺序很重要：先看程序目录（换机器时把厂家的 ControlCAN.dll 丢在 exe 旁边就能用），
# 再看周立功安装目录，最后才是打包进 exe 的那份。
def _app_dir() -> str:
    """程序数据根目录（exe 环境=exe 同目录，源码环境=项目根）；失败返回空串。"""
    try:
        from shared.utils import get_app_dir
        return get_app_dir()
    except Exception:
        return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


DEFAULT_DLL_SEARCH_PATHS = [
    os.path.join(_app_dir(), 'ControlCAN.dll'),
    r'D:\programfiles\JDI\BMS\ControlCAN.dll',
    r'D:\programfiles\CANTest\ControlCAN.dll',
    os.path.join(os.path.dirname(__file__), '..', '..', 'ControlCAN.dll'),
]

# usb_probe 取值
USB_PROBE_NONE = "none"      # 不枚举，直接 VCI_OpenDevice
USB_PROBE_FIND2 = "find2"    # 调 VCI_FindUsbDevice2(PVCI_BOARD_INFO[50])

CONFIG_FILENAME = "can_driver.json"


def config_path() -> str:
    """can_driver.json 的位置：与日志/数据库同一个程序根目录。"""
    try:
        from shared.utils import get_app_dir
        return os.path.join(get_app_dir(), CONFIG_FILENAME)
    except Exception:
        return os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
            CONFIG_FILENAME,
        )


@dataclass
class DriverProfile:
    """一台 CAN 盒（一套驱动库）的能力描述。

    dll 为空表示沿用 DEFAULT_DLL_SEARCH_PATHS 的老路径逻辑。
    """

    name: str = "周立功 USBCAN-II"
    dll: Optional[str] = None
    device_types: List[int] = field(default_factory=lambda: [4, 3])
    usb_probe: str = USB_PROBE_NONE
    # 16 而不是 0（不限）：创芯 CANalyst-II 会以 USBCAN-II 兼容模式被第一个档案
    # 打开，档案名仍是"周立功"，但硬件可能是创芯——创芯驱动大批量 VCI_Transmit
    # 会丢帧，故内置档案一律按 16 帧/批封顶（对真周立功只是稍慢，无副作用）。
    max_batch_frames: int = 16
    note: str = ""

    def __post_init__(self):
        self.device_types = [int(t) for t in (self.device_types or [4])]
        self.usb_probe = str(self.usb_probe or USB_PROBE_NONE).lower()
        if self.usb_probe not in (USB_PROBE_NONE, USB_PROBE_FIND2):
            logger.warning("未知 usb_probe=%s，按 none 处理", self.usb_probe)
            self.usb_probe = USB_PROBE_NONE
        self.max_batch_frames = max(0, int(self.max_batch_frames or 0))

    def describe(self) -> str:
        batch = "不限" if not self.max_batch_frames else f"{self.max_batch_frames} 帧/批"
        return (
            f"{self.name}（DLL={self.dll or '默认搜索路径'}，"
            f"设备类型={self.device_types}，枚举={self.usb_probe}，批量={batch}）"
        )


def default_profile() -> DriverProfile:
    return DriverProfile()


def bundled_cx_dll() -> Optional[str]:
    """打包进 exe（或放在项目根）的创芯 ControlCAN.dll 路径；没有就返回 None。"""
    candidates = []
    meipass = getattr(sys, '_MEIPASS', None)
    if meipass:
        candidates.append(os.path.join(meipass, BUNDLED_CX_DLL_NAME))
    # 源码运行：项目根；打包运行：_MEIPASS 根（已在上面的候选里）
    candidates.append(os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        BUNDLED_CX_DLL_NAME,
    ))
    for path in candidates:
        if os.path.exists(path):
            return path
    return None


def _default_profiles() -> List[DriverProfile]:
    """没有任何配置文件时内置的档案：先周立功，再 exe 自带的创芯库。

    这样换机器只拷 exe 也能认两种盒子，不用用户写配置。
    """
    profiles = [DriverProfile()]
    cx_dll = bundled_cx_dll()
    if cx_dll:
        profiles.append(DriverProfile(
            name="创芯 CANalyst-II（exe 内置驱动库）",
            dll=cx_dll,          # 已经是解出来的真实路径，不能写 "bundled" 字面量
            device_types=[4],
            usb_probe=USB_PROBE_FIND2,
            max_batch_frames=16,
            note="驱动库随 exe 打包，无需另装 ControlCAN.dll",
        ))
    return profiles


def _resolve_dll(dll: Optional[str]) -> Optional[str]:
    """把档案里的 dll 值解析成真实路径。

    * ``"bundled"``  -> exe 内置那份创芯库
    * 相对文件名     -> 程序目录下的同名文件（方便把厂家 DLL 丢在 exe 旁边）
    * 绝对路径       -> 原样返回
    """
    if not dll:
        return None
    if str(dll).lower() == DLL_BUNDLED:
        path = bundled_cx_dll()
        if not path:
            logger.warning("档案要求使用内置驱动库，但没找到 %s", BUNDLED_CX_DLL_NAME)
        return path
    dll = str(dll)
    if os.path.isabs(dll):
        return dll
    return os.path.join(_app_dir(), dll)


def _profile_from_dict(data: dict) -> DriverProfile:
    if not isinstance(data, dict):
        raise ValueError("档案必须是 JSON 对象")
    return DriverProfile(
        name=str(data.get("name") or "自定义 CAN 盒"),
        dll=_resolve_dll(data.get("dll")),
        device_types=data.get("device_types") or [4],
        usb_probe=data.get("usb_probe") or USB_PROBE_NONE,
        max_batch_frames=data.get("max_batch_frames") or 0,
        note=str(data.get("note") or ""),
    )


def ensure_default_config(path: Optional[str] = None) -> Optional[str]:
    """首次运行生成 can_driver.json，方便用户看到并改批量上限。

    已经有配置文件、或目录不可写时安静跳过——内置档案本身够用。
    """
    path = path or config_path()
    if os.path.exists(path):
        return None
    data = {
        "_说明": "首次运行自动生成。改完重启程序生效；删掉此文件则回到内置默认。",
        "profiles": [
            {
                "name": "周立功 USBCAN-II",
                "device_types": [4, 3],
                "usb_probe": USB_PROBE_NONE,
                "max_batch_frames": 16,
            },
            {
                "name": "创芯 CANalyst-II（顶配 CAN 分析仪）",
                "dll": DLL_BUNDLED,
                "device_types": [4],
                "usb_probe": USB_PROBE_FIND2,
                "max_batch_frames": 16,
                "note": "驱动库随 exe 打包；要换成厂家目录里那份，把 dll 改成绝对路径",
            },
        ],
    }
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        logger.info("已生成默认 CAN 驱动配置: %s", path)
        return path
    except Exception as exc:
        logger.warning("生成 CAN 驱动配置失败（不影响使用）: %s", exc)
        return None


def load_profiles(path: Optional[str] = None) -> List[DriverProfile]:
    """读取驱动档案列表；没有配置文件时用内置档案（周立功 + 内置创芯库）。

    支持两种写法：
        {"profiles": [{...}, {...}]}   —— 按顺序尝试，第一个能打开设备的生效
        {...}                          —— 单个档案的简写
    """
    path = path or config_path()
    if not os.path.exists(path):
        profiles = _default_profiles()
        logger.info("未找到 %s，使用内置驱动档案（%d 个）", path, len(profiles))
        for profile in profiles:
            logger.info("  驱动档案: %s", profile.describe())
        return profiles

    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as exc:
        logger.error("读取 %s 失败，改用内置驱动档案: %s", path, exc)
        return _default_profiles()

    raw_list = data.get("profiles") if isinstance(data, dict) and "profiles" in data else [data]
    profiles: List[DriverProfile] = []
    for item in raw_list or []:
        try:
            profiles.append(_profile_from_dict(item))
        except Exception as exc:
            logger.warning("忽略无效的驱动档案 %r: %s", item, exc)

    if not profiles:
        logger.warning("%s 里没有有效档案，改用内置驱动档案", path)
        return _default_profiles()

    logger.info("已加载 %d 个 CAN 驱动档案（%s）", len(profiles), path)
    for profile in profiles:
        logger.info("  驱动档案: %s", profile.describe())
    return profiles
