"""
ZLG USBCAN-II 驱动封装
基于 ControlCAN.dll 的 VCI API（32位Python专用）
"""

import ctypes
import logging
import os
import time
from typing import Dict, Optional
from dataclasses import dataclass

from bms_alarm_test.config.settings import BaudRate
from bms_alarm_test.can.controlcan_driver import (
    DriverProfile,
    USB_PROBE_FIND2,
    default_profile,
    load_profiles,
)
from shared.utils import get_log_dir

logger = logging.getLogger(__name__)

# ── 常量 ──
VCI_USBCAN2 = 4
VCI_USBCAN2A = 3
STATUS_OK = 1
STATUS_ERR = 0

# VCI_OpenDevice 返回值
ERR_DEVICE_NOT_FOUND = 0
ERR_DEVICE_OPENED = 2
ERR_DEVICE_OPEN_FAIL = 3

# BTR0/BTR1 波特率定时值（基于8MHz晶振）
_BAUDRATE_TIMING = {
    BaudRate.BAUD_10K:  (0x31, 0x1C),
    BaudRate.BAUD_20K:  (0x18, 0x1C),
    BaudRate.BAUD_50K:  (0x09, 0x1C),
    BaudRate.BAUD_100K: (0x04, 0x1C),
    BaudRate.BAUD_125K: (0x03, 0x1C),
    BaudRate.BAUD_250K: (0x01, 0x1C),
    BaudRate.BAUD_500K: (0x00, 0x1C),
    BaudRate.BAUD_800K: (0x00, 0x16),
    BaudRate.BAUD_1M:   (0x00, 0x14),
}

# ControlCAN.dll 搜索路径（优先有依赖文件的目录）
_DLL_SEARCH_PATHS = [
    r'D:\programfiles\JDI\BMS\ControlCAN.dll',
    r'D:\programfiles\CANTest\ControlCAN.dll',
    os.path.join(os.path.dirname(__file__), '..', '..', 'ControlCAN.dll'),
]

# 日志文件路径：与主程序一致，日志落在程序数据根目录（exe 同目录 / 项目根目录），
# 不能用模块相对路径——打包后模块在 _MEIPASS 临时目录里，退出即删。
_LOG_DIR = get_log_dir()
_LOG_FILE = os.path.join(_LOG_DIR, 'can_driver.log')


def _ensure_log_dir():
    """确保日志目录存在"""
    if not os.path.exists(_LOG_DIR):
        try:
            os.makedirs(_LOG_DIR)
        except OSError:
            pass


# ── VCI 数据结构 ──
class VCI_INIT_CONFIG(ctypes.Structure):
    _fields_ = [
        ('AccCode', ctypes.c_uint),
        ('AccMask', ctypes.c_uint),
        ('Reserved', ctypes.c_uint),
        ('Filter', ctypes.c_ubyte),
        ('Timing0', ctypes.c_ubyte),
        ('Timing1', ctypes.c_ubyte),
        ('Mode', ctypes.c_ubyte),
    ]


class VCI_INIT_CONFIG_EX(ctypes.Structure):
    _fields_ = [
        ('AccCode', ctypes.c_uint),
        ('AccMask', ctypes.c_uint),
        ('Reserved', ctypes.c_uint),
        ('Filter', ctypes.c_ubyte),
        ('Timing0', ctypes.c_ubyte),
        ('Timing1', ctypes.c_ubyte),
        ('Mode', ctypes.c_ubyte),
        ('CAN_NET', ctypes.c_ubyte),
    ]


class VCI_BOARD_INFO(ctypes.Structure):
    _fields_ = [
        ('hw_Version', ctypes.c_ushort),
        ('fw_Version', ctypes.c_ushort),
        ('dr_Version', ctypes.c_ushort),
        ('in_Version', ctypes.c_ushort),
        ('irq_Num', ctypes.c_ushort),
        ('can_Num', ctypes.c_ubyte),
        ('str_Serial_Num', ctypes.c_ubyte * 20),
        ('str_hw_Type', ctypes.c_ubyte * 40),
        ('reserved', ctypes.c_ushort * 4),
    ]


class VCI_ERR_INFO(ctypes.Structure):
    _fields_ = [
        ('ErrCode', ctypes.c_uint),
        ('Passive_ErrData', ctypes.c_ubyte * 3),
        ('Arv_Lost_ErrData', ctypes.c_ubyte),
    ]


class VCI_CAN_OBJ(ctypes.Structure):
    _fields_ = [
        ('ID', ctypes.c_uint),
        ('TimeStamp', ctypes.c_uint),
        ('TimeFlag', ctypes.c_ubyte),
        ('SendType', ctypes.c_ubyte),
        ('RemoteFlag', ctypes.c_ubyte),
        ('ExternFlag', ctypes.c_ubyte),
        ('DataLen', ctypes.c_ubyte),
        ('Data', ctypes.c_ubyte * 8),
        ('Reserved', ctypes.c_ubyte * 3),
    ]


class VCI_FILTER_RECORD(ctypes.Structure):
    _fields_ = [
        ('ExtFrame', ctypes.c_uint),
        ('Start', ctypes.c_uint),
        ('End', ctypes.c_uint),
    ]


# ── 兼容消息类 ──
class _CompatMessage:
    """兼容 can.Message 接口"""
    __slots__ = ('arbitration_id', 'data', 'is_extended_id', 'timestamp')

    def __init__(self, arbitration_id: int, data: bytes, is_extended_id: bool = True, timestamp: float = 0):
        self.arbitration_id = arbitration_id
        self.data = data
        self.is_extended_id = is_extended_id
        self.timestamp = timestamp


# ── 设备信息 ──
@dataclass
class ZLGDeviceInfo:
    device_type: str
    device_index: int
    channel_count: int
    serial_number: str
    hardware_version: str
    firmware_version: str


class ZLGAdapterError(Exception):
    pass


class ZLGAdapter:
    """ZLG USBCAN 单个通道适配器（只负责初始化/关闭自己的通道）"""

    def __init__(
        self,
        channel: int = 0,
        baudrate: BaudRate = BaudRate.BAUD_500K,
        profile: Optional[DriverProfile] = None,
    ):
        self.channel = channel
        self.baudrate = baudrate
        self.is_connected = False
        self.device_info: Optional[ZLGDeviceInfo] = None
        # 驱动档案：决定这个通道能不能批量发送、用哪个 DLL（由 Manager 在开设备后写入）
        self.profile: DriverProfile = profile or default_profile()

        self._dll = None
        self._dev_type = VCI_USBCAN2
        self._dev_index = 0

    def _load_dll(self, profile: Optional[DriverProfile] = None):
        """加载 ControlCAN.dll，多种回退策略（档案里指定了 DLL 就优先用它）"""
        if self._dll is not None:
            return
        import ctypes, os
        profile = profile or self.profile
        candidates = ([profile.dll] if profile.dll else []) + list(_DLL_SEARCH_PATHS)
        loaders = [
            lambda p: ctypes.WinDLL(p),
            lambda p: ctypes.cdll.LoadLibrary(p),
        ]
        last_err = None
        for path in candidates:
            if not os.path.exists(path):
                logger.debug(f"ControlCAN.dll 不存在: {path}")
                continue
            dll_dir = os.path.dirname(path)
            if dll_dir not in os.environ.get('PATH', ''):
                os.environ['PATH'] = dll_dir + os.pathsep + os.environ.get('PATH', '')
            for i, loader in enumerate(loaders):
                try:
                    self._dll = loader(path)
                    logger.info(f"ControlCAN.dll 加载成功({i}): {path}")
                    return
                except Exception as e:
                    last_err = e
                    logger.debug(f"ControlCAN.dll 加载方式{i}失败: {path}, {e}")
        raise ZLGAdapterError(
            f"无法加载 ControlCAN.dll（最后错误: {last_err}）"
        )

    def init_channel(self, dll, dev_type, dev_index) -> bool:
        """初始化单个CAN通道（设备已由 Manager 打开）"""
        self._dll = dll
        self._dev_type = dev_type
        self._dev_index = dev_index

        btr0, btr1 = _BAUDRATE_TIMING.get(self.baudrate, (0x00, 0x1C))

        cfg = VCI_INIT_CONFIG()
        cfg.AccCode = 0x00000000
        cfg.AccMask = 0xFFFFFFFF
        cfg.Filter = 0
        cfg.Timing0 = btr0
        cfg.Timing1 = btr1
        cfg.Mode = 0

        ret = self._dll.VCI_InitCAN(self._dev_type, self._dev_index, self.channel, ctypes.byref(cfg))
        if ret != STATUS_OK:
            raise ZLGAdapterError(f"VCI_InitCAN 通道{self.channel} 失败，返回={ret}")

        ret = self._dll.VCI_StartCAN(self._dev_type, self._dev_index, self.channel)
        if ret != STATUS_OK:
            stop_fn = getattr(self._dll, 'VCI_StopCAN', None) or self._dll.VCI_ResetCAN
            stop_fn(self._dev_type, self._dev_index, self.channel)
            raise ZLGAdapterError(f"VCI_StartCAN 通道{self.channel} 失败，返回={ret}")

        self.is_connected = True
        logger.info(f"CAN通道{self.channel}启动成功 (波特率={self.baudrate})")
        return True

    def close_channel(self):
        """关闭单个通道"""
        try:
            if self._dll and self.is_connected:
                if hasattr(self._dll, 'VCI_StopCAN'):
                    self._dll.VCI_StopCAN(self._dev_type, self._dev_index, self.channel)
                else:
                    self._dll.VCI_ResetCAN(self._dev_type, self._dev_index, self.channel)
                logger.info(f"CAN通道{self.channel}已停止")
        except Exception as e:
            logger.warning(f"关闭通道{self.channel}异常: {e}")
        finally:
            self.is_connected = False

    @staticmethod
    def _fill_obj(msg: 'VCI_CAN_OBJ', arbitration_id: int, data: bytes, extended_id: bool) -> None:
        msg.ID = arbitration_id
        msg.SendType = 0
        msg.RemoteFlag = 0
        msg.ExternFlag = 1 if extended_id else 0
        msg.DataLen = min(len(data), 8)
        for i in range(msg.DataLen):
            msg.Data[i] = data[i]

    def send(self, arbitration_id: int, data: bytes, extended_id: bool = True) -> bool:
        if not self.is_connected:
            raise ZLGAdapterError("未连接")

        msg = VCI_CAN_OBJ()
        self._fill_obj(msg, arbitration_id, data, extended_id)

        # 每帧都走一次 VCI_Transmit 时约 1 ms/帧（USB 全速帧节拍），
        # 日志字符串拼接必须放在级别判断之后，否则每帧都会付出格式化开销。
        if logger.isEnabledFor(logging.DEBUG):
            data_hex = ' '.join(f'{msg.Data[i]:02X}' for i in range(msg.DataLen))
            logger.debug(f"[ZLGAdapter] 发送报文: ID=0x{arbitration_id:08X} "
                         f"帧={'扩展' if extended_id else '标准'} "
                         f"数据=[{data_hex}] 长度={msg.DataLen}")

        ret = self._dll.VCI_Transmit(self._dev_type, self._dev_index, self.channel, ctypes.byref(msg), 1)
        if not ret:
            logger.warning(
                f"[ZLGAdapter] VCI_Transmit 返回={ret}, 报文发送失败 "
                f"(物理通道{self.channel}, ID=0x{arbitration_id:08X})。"
                f"若持续失败：核对对内CAN是否接到本物理通道、波特率是否匹配、总线是否空闲"
            )
        return ret > 0

    def send_batch(self, arbitration_id: int, frames, extended_id: bool = True) -> int:
        """一次 VCI_Transmit 发送多帧（ISO-TP 连续帧批量下发）。

        USBCAN-II 每次 VCI_Transmit 的 USB 往返约 1 ms，单帧发送时这条开销
        远大于帧本身的 0.23 ms 总线时间；打包后整包只付一次往返。
        返回驱动接受（已入硬件发送缓冲）的帧数，0 表示全部失败。

        驱动发送缓冲满时 VCI_Transmit 会少收几帧。少收的帧并没有进硬件，
        因此对「剩余部分」重试是安全的：这里最多重试 20 次（约 40 ms），
        尽量把整批送进去，最后仍不完整才向上报错。
        """
        if not self.is_connected:
            raise ZLGAdapterError("未连接")
        frames = list(frames)
        total = len(frames)
        if total == 0:
            return 0

        # 有的盒子（如创芯 CANalyst-II）不建议一次塞太多帧，驱动会少收。
        # 按档案切成小批，每批仍走原来的重试逻辑，对外仍然是"要么全发、要么报错"。
        cap = int(getattr(self.profile, "max_batch_frames", 0) or 0) or total

        accepted = 0
        while accepted < total:
            chunk = frames[accepted:accepted + cap]
            done = 0
            for _ in range(20):
                pending = chunk[done:]
                if not pending:
                    break
                msgs = (VCI_CAN_OBJ * len(pending))()
                for index, data in enumerate(pending):
                    self._fill_obj(msgs[index], arbitration_id, data, extended_id)
                ret = self._dll.VCI_Transmit(
                    self._dev_type, self._dev_index, self.channel, msgs, len(pending)
                )
                if ret and ret > 0:
                    done += int(ret)
                    if done >= len(chunk):
                        break
                time.sleep(0.002)
            accepted += done
            if done < len(chunk):
                break

        if accepted != total:
            logger.warning(
                f"[ZLGAdapter] 批量发送 {total} 帧只接受 {accepted} 帧 "
                f"(物理通道{self.channel}, ID=0x{arbitration_id:08X}，"
                f"每批上限{cap if cap else '不限'}帧)；"
                f"若反复出现请降低 batch_frames 或 can_driver.json 的 max_batch_frames"
            )
        return accepted

    def recv(self, timeout: float = 0.1):
        """接收一条CAN报文（兼容 can_listener 接口）"""
        buf_count = self._dll.VCI_GetReceiveNum(self._dev_type, self._dev_index, self.channel)
        if buf_count > 0:
            logger.debug(f"[ZLGAdapter] CH{self.channel} 接收缓冲区内有 {buf_count} 条报文")
        result = self.receive(timeout=timeout)
        if result is None:
            return None
        return _CompatMessage(
            arbitration_id=result['id'],
            data=result['data'],
            is_extended_id=result.get('eff', True),
            timestamp=result.get('timestamp', 0),
        )

    def receive(self, timeout: float = 0.1) -> Optional[dict]:
        if not self.is_connected:
            return None

        buf_count = self._dll.VCI_GetReceiveNum(self._dev_type, self._dev_index, self.channel)
        if buf_count == 0 and timeout > 0:
            time.sleep(timeout)
            buf_count = self._dll.VCI_GetReceiveNum(self._dev_type, self._dev_index, self.channel)

        if buf_count > 0:
            count = min(buf_count, 1)
            msgs = (VCI_CAN_OBJ * count)()
            actual = self._dll.VCI_Receive(self._dev_type, self._dev_index, self.channel, ctypes.byref(msgs), count, int(timeout * 1000))
            if actual > 0:
                m = msgs[0]
                return {
                    'id': m.ID,
                    'data': bytes(m.Data[:m.DataLen]),
                    'eff': m.ExternFlag == 1,
                    'timestamp': m.TimeStamp / 1000.0 if m.TimeFlag else 0,
                }
        return None

    def set_baud_rate(self, channel: int, baud_rate: BaudRate) -> bool:
        self.baudrate = baud_rate
        return True

    def test_connection(self, channel: int) -> bool:
        return self.is_connected

    def get_status(self) -> Dict:
        return {
            "connected": self.is_connected,
            "channel": self.channel,
            "baudrate": self.baudrate.value,
            "driver": self.profile.name,
            "device_info": str(self.device_info) if self.device_info else "Unknown",
        }


class ZLGAdapterManager:
    """管理物理设备（只开一次 VCI_OpenDevice，关闭时一起关）

    支持多套驱动档案（can_driver.json）：按顺序尝试，第一个能打开设备的生效。
    没有配置文件时只有默认的周立功档案，行为与原来一致。
    """

    # 设备类型 → 名字（实际尝试顺序由驱动档案的 device_types 决定）
    DEVICE_TYPE_NAMES = {
        3: "USBCAN-IIA",
        4: "USBCAN-II",
    }

    def __init__(self, profile_name: Optional[str] = None):
        self.adapters: Dict[int, ZLGAdapter] = {}
        self._dll = None
        self._dev_type = VCI_USBCAN2
        self._dev_type_name = "USBCAN-II"
        self._dev_index = 0
        self._device_opened = False
        self.last_error = ""
        self._profiles = self._select_profiles(profile_name)
        self._profile: DriverProfile = self._profiles[0]
        self._dll_path = ""

    @staticmethod
    def _select_profiles(profile_name: Optional[str]):
        """按「CAN 设置」里选定的设备类型收窄驱动档案；空/找不到则按顺序全部尝试"""
        profiles = load_profiles()
        name = (profile_name or "").strip()
        if not name:
            return profiles
        matched = [p for p in profiles if p.name == name]
        if matched:
            logger.info(f"[Manager] 设备类型已指定：{name}")
            return matched
        logger.warning(
            f"[Manager] CAN 设置里的设备类型「{name}」不在 can_driver.json 中，回退为自动识别"
        )
        return profiles

    @property
    def device_opened(self) -> bool:
        """物理设备是否已成功打开（用于区分「没找到盒子」与「通道初始化失败」）"""
        return self._device_opened

    @property
    def profile(self) -> DriverProfile:
        """当前生效的驱动档案"""
        return self._profile

    def initialize(self) -> bool:
        return True

    def _load_dll(self, profile: Optional[DriverProfile] = None) -> bool:
        """按驱动档案加载 ControlCAN.dll；档案没指定 DLL 时走原来的搜索路径。"""
        profile = profile or self._profile
        candidates = ([profile.dll] if profile.dll else []) + list(_DLL_SEARCH_PATHS)
        loaders = [
            lambda p: ctypes.WinDLL(p),
            lambda p: ctypes.cdll.LoadLibrary(p),
        ]
        last_err = None
        for path in candidates:
            if not os.path.exists(path):
                logger.debug(f"[Manager] ControlCAN.dll 不存在: {path}")
                continue
            dll_dir = os.path.dirname(path)
            if dll_dir not in os.environ.get('PATH', ''):
                os.environ['PATH'] = dll_dir + os.pathsep + os.environ.get('PATH', '')
            for i, loader in enumerate(loaders):
                try:
                    self._dll = loader(path)
                    self._dll_path = path
                    logger.info(
                        f"[Manager] ControlCAN.dll 加载成功({i}): {path}"
                        f"（档案：{profile.name}）"
                    )
                    return True
                except Exception as e:
                    last_err = e
                    logger.debug(f"[Manager] 加载方式{i}失败: {path}, {e}")
        logger.error(
            f"[Manager] 无法加载 ControlCAN.dll"
            f"（档案 {profile.name}，最后错误: {last_err}）"
        )
        return False

    def _find_usb_device(self) -> int:
        """枚举设备：只有档案声明支持时才调用（签名在不同驱动里不一样）"""
        probe = getattr(self._profile, 'usb_probe', 'none')
        if probe != USB_PROBE_FIND2:
            # 周立功 ControlCAN.dll 根本没导出这个函数；创芯的是单参数
            # PVCI_BOARD_INFO1，按老代码 (数组, 数量) 两参数调用会写穿缓冲区。
            logger.info("[Manager] 该驱动档案不做 USB 枚举，直接尝试 VCI_OpenDevice")
            return -1

        fn = getattr(self._dll, 'VCI_FindUsbDevice2', None)
        if fn is None:
            logger.warning("[Manager] 档案要求 VCI_FindUsbDevice2，但 DLL 未导出")
            return -1
        try:
            buf_size = 50
            buf = (VCI_BOARD_INFO * buf_size)()
            count = int(fn(buf))
            logger.info(f"[Manager] VCI_FindUsbDevice2: 找到 {count} 个USB设备")
            for i in range(max(0, min(count, buf_size))):
                info = buf[i]
                serial = ''.join(chr(c) for c in info.str_Serial_Num if c > 0)
                hw_type = ''.join(chr(c) for c in info.str_hw_Type if c > 0).strip()
                logger.info(f"[Manager] 设备{i}: 类型={hw_type}, 串号={serial}, CAN口={info.can_Num}")
            return count
        except Exception as e:
            logger.warning(f"[Manager] VCI_FindUsbDevice2 异常: {e}")
            return -1

    def _try_open_device(self, dev_type, dev_type_name, dev_index=0) -> bool:
        """尝试用指定设备类型打开设备"""
        ret = self._dll.VCI_OpenDevice(dev_type, dev_index, 0)
        if ret == STATUS_OK:
            self._dev_type = dev_type
            self._dev_type_name = dev_type_name
            self._dev_index = dev_index
            logger.info(f"[Manager] VCI_OpenDevice 成功 (类型={dev_type_name}, 索引={dev_index})")
            return True

        logger.warning(f"[Manager] VCI_OpenDevice 失败 (类型={dev_type_name}, 索引={dev_index}), 返回={ret}")
        return False

    def _open_device(self) -> bool:
        """打开物理设备（按驱动档案依次尝试，只执行一次）"""
        if self._device_opened:
            return True

        self.last_error = ""
        loaded_any = False
        for profile in self._profiles:
            self._profile = profile
            if not self._load_dll(profile):
                continue
            loaded_any = True

            # 尝试检测USB设备（档案声明不支持就不调，避免签名不符写穿缓冲区）
            found = self._find_usb_device()
            if found == 0:
                logger.warning("[Manager] 驱动没枚举到USB设备，仍直接尝试 VCI_OpenDevice")
            elif found < 0:
                logger.info("[Manager] 跳过USB枚举，直接尝试 VCI_OpenDevice")

            # 关闭之前可能残留的打开状态
            try:
                self._dll.VCI_CloseDevice(VCI_USBCAN2, 0)
                time.sleep(0.2)
            except Exception:
                pass

            for dev_type in profile.device_types:
                dev_type_name = self.DEVICE_TYPE_NAMES.get(dev_type, f"TYPE{dev_type}")
                if not self._try_open_device(dev_type, dev_type_name):
                    continue

                self._device_opened = True

                # 读取设备信息
                board_info = self._read_board_info()
                if board_info:
                    for adapter in self.adapters.values():
                        if adapter.device_info is None:
                            adapter.device_info = board_info

                # 把生效的档案同步给已创建的通道（决定批量帧上限）
                for adapter in self.adapters.values():
                    adapter.profile = profile

                logger.info(
                    f"[Manager] 使用驱动：{board_info.device_type if board_info else profile.name}"
                    f"（DLL={self._dll_path}）"
                )
                return True

            logger.warning(f"[Manager] 档案 {profile.name} 打不开设备，尝试下一个档案")

        # 全部失败：档案/指针回落到第一个，避免上层读到"最后尝试的那个"假象
        if len(self._profiles) > 1:
            self._profile = self._profiles[0]

        # 所有档案都失败：记录一句可展示给用户的结论，并检查常见原因
        if not loaded_any:
            self.last_error = "无法加载 CAN 驱动库（ControlCAN.dll 缺失或被占用）"
        else:
            tried = "、".join(p.name for p in self._profiles)
            self.last_error = f"未找到可用 CAN 盒（已尝试：{tried}）"
        logger.error("[Manager] 所有驱动档案都无法打开设备，可能原因：")
        logger.error("  1. CAN 盒未插好 / 驱动未安装 → 设备管理器里应能看到对应设备")
        logger.error("  2. 设备已被其他软件占用 → 请关闭 CANTest / ZCANPRO / 其它页签")
        logger.error("  3. 换了一台盒子但 can_driver.json 没指向它的 ControlCAN.dll")
        logger.error("  4. 需要管理员权限 → 请右键以管理员身份运行")
        return False

    def _close_device(self):
        """关闭物理设备（只执行一次）"""
        if not self._device_opened or not self._dll:
            return
        try:
            self._dll.VCI_CloseDevice(self._dev_type, self._dev_index)
            logger.info("[Manager] VCI_CloseDevice 成功")
        except Exception as e:
            logger.warning(f"[Manager] VCI_CloseDevice 异常: {e}")
        finally:
            self._device_opened = False

    def create_adapter(self, channel: int, baudrate: BaudRate = BaudRate.BAUD_500K) -> ZLGAdapter:
        """创建适配器，channel 为逻辑通道号(1,2)，内部映射到物理通道(0,1)"""
        phys_channel = channel - 1  # 逻辑通道1→物理0, 逻辑通道2→物理1
        if phys_channel in self.adapters:
            adapter = self.adapters[phys_channel]
            adapter.profile = self._profile
            # 复用时同步波特率，避免重连后沿用旧配置
            if adapter.baudrate != baudrate:
                logger.info(f"通道{channel}适配器复用，波特率更新: {adapter.baudrate} -> {baudrate}")
                adapter.baudrate = baudrate
            return adapter
        adapter = ZLGAdapter(channel=phys_channel, baudrate=baudrate, profile=self._profile)
        self.adapters[phys_channel] = adapter
        return adapter

    def get_adapter(self, channel: int) -> Optional[ZLGAdapter]:
        """获取适配器，channel 为逻辑通道号(1,2)"""
        phys_channel = channel - 1
        return self.adapters.get(phys_channel)

    def open_and_init_all(self, channels_config: Dict[int, BaudRate]) -> Dict[int, Optional[ZLGAdapter]]:
        """统一打开设备并初始化所有通道"""
        results: Dict[int, Optional[ZLGAdapter]] = {}

        if not self._open_device():
            for ch in channels_config:
                results[ch] = None
            return results

        board_info = self._read_board_info()

        for ch, baudrate in channels_config.items():
            try:
                adapter = self.create_adapter(ch, baudrate)
                if board_info:
                    adapter.device_info = board_info
                adapter.init_channel(self._dll, self._dev_type, self._dev_index)
                results[ch] = adapter
            except Exception as e:
                logger.warning(f"通道{ch}初始化失败: {e}")
                results[ch] = None

        return results

    def _read_board_info(self) -> Optional[ZLGDeviceInfo]:
        try:
            info = VCI_BOARD_INFO()
            ret = self._dll.VCI_ReadBoardInfo(self._dev_type, self._dev_index, ctypes.byref(info))
            if ret == STATUS_OK:
                serial = ''.join(chr(c) for c in info.str_Serial_Num if c > 0)
                hw = info.hw_Version
                fw = info.fw_Version
                device_info = ZLGDeviceInfo(
                    device_type=self._dev_type_name,
                    device_index=self._dev_index,
                    channel_count=info.can_Num,
                    serial_number=serial,
                    hardware_version=f"V{hw >> 8}.{hw & 0xFF:02x}",
                    firmware_version=f"V{fw >> 8}.{fw & 0xFF:02x}",
                )
                logger.info(f"[Manager] 设备信息: {device_info}")
                return device_info
        except Exception as e:
            logger.warning(f"[Manager] 读取设备信息失败: {e}")
        return None

    def stop_can(self):
        for adapter in self.adapters.values():
            adapter.close_channel()
        self._close_device()

    def shutdown(self):
        self.stop_can()
        self.adapters.clear()
        self._dll = None


def _setup_file_logging():
    """配置文件日志（仅当根 logger 尚无文件输出时添加，避免与 main.py 重复写日志）"""
    try:
        # 若根 logger 已挂载任意 FileHandler（如 main.py 已配置 bms_test.log），
        # 则不再添加本模块的 can_driver.log handler，避免每条日志重复写两遍。
        root_logger = logging.getLogger()
        for h in root_logger.handlers:
            if isinstance(h, logging.FileHandler):
                logger.debug(f"根 logger 已有文件处理器 {h.baseFilename}，跳过 can_driver.log 独立配置")
                return
        _ensure_log_dir()
        file_handler = logging.FileHandler(_LOG_FILE, encoding='utf-8', mode='w')
        file_handler.setLevel(logging.DEBUG)
        formatter = logging.Formatter(
            '%(asctime)s [%(levelname)-5s] %(name)s: %(message)s',
            datefmt='%H:%M:%S'
        )
        file_handler.setFormatter(formatter)
        root_logger.addHandler(file_handler)
        logger.info(f"文件日志已配置: {_LOG_FILE}")
    except Exception as e:
        print(f"配置文件日志失败: {e}")


_setup_file_logging()
