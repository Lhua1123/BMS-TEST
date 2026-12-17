"""BMS UDS 刷写流程。

流程与 BMSBoat v2.0.20 的 UDSService 对齐：
  一级/二级：10 02 → 27 05/06 → 31 01 FF 01 → 34/36/37 → 31 01 FF 0A → 11 01
  三级：    10 03 → 31 01 FF 02 → 10 02 → 27 09/0A → 31 01 FF 00(逐块)
            → 34/36/37 → 31 01 F0 01(CRC32) → 11 01

一级/二级可选先发 10 03，兼容 2024 老版上位机的流程。
"""

from __future__ import annotations

import logging
import math
import time
import zlib
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Optional

from .errors import (
    FlashCancelled,
    FlashError,
    IsoTpError,
    UdsError,
    UdsNegativeResponse,
    UdsTimeout,
)
from .s19 import FirmwareImage

# 允许重试的否定响应码：控制器忙 / 安全访问延时未到。
# 0x73（块序号错误）只在「重发同一块」时按已接收处理，不在这里；
# 其它 NRC（会话不对、密钥错、超出范围…）重试没有意义，直接中止并报出。
_RETRY_NRC = frozenset({0x21, 0x37})

_NRC_TEXT = {
    0x10: "一般拒绝",
    0x11: "不支持该服务",
    0x12: "不支持该子功能",
    0x13: "报文长度错误",
    0x21: "忙，请重试",
    0x22: "条件不满足",
    0x24: "请求顺序错误",
    0x31: "请求超出范围",
    0x33: "安全访问被拒绝",
    0x35: "密钥无效",
    0x36: "尝试次数超限",
    0x37: "安全访问延时未到",
    0x70: "上传/下载被拒绝",
    0x71: "传输数据被中止",
    0x72: "编程失败",
    0x73: "块序号错误",
    0x78: "响应挂起",
    0x7E: "当前会话不支持该子功能",
    0x7F: "当前会话不支持该服务",
}

_KEYS = {
    "level2": bytes((0xAB, 0x41, 0x32, 0x79)),
    "level3": bytes((0xAC, 0x42, 0x33, 0x7A)),
}


class ControllerTier(Enum):
    LEVEL1 = "一级板"
    LEVEL2 = "二级板"
    LEVEL3 = "三级板"


# 一级板没有可自定义的 ID 字段，但它在总线上的地址正好等于二级板公式里的
# 0x700+0xF4 / 0x600+0xF4，也就是 ID = 244（0xF4）。界面上按 244 展示，
# 与 BMSBoat 里写死的 0x7F4 / 0x6F4 是同一件事。
LEVEL1_CONTROLLER_ID = 0xF4


@dataclass(frozen=True)
class ControllerProfile:
    tier: ControllerTier
    controller_id: int
    request_id: int
    response_id: int
    extended: bool
    factory_mode: bool = False

    @property
    def id_text(self) -> str:
        width = 8 if self.extended else 3
        return f"0x{self.request_id:0{width}X} / 0x{self.response_id:0{width}X}"


@dataclass(frozen=True)
class FlashResult:
    profile: ControllerProfile
    bytes_written: int
    blocks: int
    crc32: int
    elapsed: float
    retries: int = 0
    restarts: int = 0
    verified: Optional[bool] = None

    @property
    def summary(self) -> str:
        rate = self.bytes_written / self.elapsed / 1024.0 if self.elapsed > 0 else 0.0
        tail = ""
        if self.retries:
            tail += f"，自动重试 {self.retries} 次"
        if self.restarts:
            tail += f"，整轮重刷 {self.restarts} 次"
        if self.verified is True:
            tail += "，重启后已确认控制器响应"
        elif self.verified is False:
            tail += "，重启后未探测到控制器响应"
        return (
            f"刷写完成：{self.profile.tier.value} ID {self.profile.controller_id}，"
            f"{self.blocks} 块 / {self.bytes_written:,} 字节，"
            f"CRC32 0x{self.crc32:08X}，耗时 {self.elapsed:.1f}s"
            f"（平均 {rate:.1f} KB/s）{tail}"
        )


def crc32_bms(data: bytes) -> int:
    """BMSBoat CRC32.Bzip2_Update 的等价实现（标准反射 CRC-32）。"""
    return zlib.crc32(data) & 0xFFFFFFFF


def key_from_seed(seed: bytes, level3: bool = False) -> bytes:
    """BMSBoat 一级/二级（27 05/06）或三级（27 09/0A）的 Seed→Key。"""
    if len(seed) < 4:
        raise UdsError(f"Seed 长度不足 4 字节：{seed.hex(' ').upper()}")
    xor = _KEYS["level3" if level3 else "level2"]
    cal = bytes(seed[i] ^ xor[i] for i in range(4))
    key = bytes(
        (
            (cal[2] & 0xF0) | (cal[3] & 0xF2),
            (cal[3] & 0x00) | (cal[2] & 0x1E),
            (cal[0] & 0x0F) | (cal[1] & 0x3C),
            (cal[1] & 0xD0) | (cal[0] & 0x08),
        )
    )
    return key


def resolve_profile(
    tier: ControllerTier,
    controller_id: int,
    factory_mode: bool = False,
    password: str = "",
) -> ControllerProfile:
    if tier is ControllerTier.LEVEL1:
        if factory_mode:
            if controller_id != 0:
                raise ValueError("一级板工厂模式只允许控制器 ID = 0")
            if password != "888":
                raise ValueError("工厂模式权限密码错误（默认 888）")
            return ControllerProfile(
                tier=tier,
                controller_id=0,
                request_id=0x700,
                response_id=0x600,
                extended=False,
                factory_mode=True,
            )
        if controller_id not in (0, LEVEL1_CONTROLLER_ID):
            raise ValueError(
                "一级板控制器 ID 是固定的 "
                f"{LEVEL1_CONTROLLER_ID}（0x{LEVEL1_CONTROLLER_ID:02X}），不支持自定义"
            )
        return ControllerProfile(
            tier=tier,
            controller_id=LEVEL1_CONTROLLER_ID,
            request_id=0x700 + LEVEL1_CONTROLLER_ID,
            response_id=0x600 + LEVEL1_CONTROLLER_ID,
            extended=False,
        )

    if tier is ControllerTier.LEVEL2:
        if factory_mode:
            if controller_id != 0:
                raise ValueError("工厂模式只允许控制器 ID = 0")
            if password != "888":
                raise ValueError("工厂模式权限密码错误（默认 888）")
            return ControllerProfile(
                tier=tier,
                controller_id=0,
                request_id=0x700,
                response_id=0x600,
                extended=False,
                factory_mode=True,
            )
        if not 1 <= controller_id <= 255:
            raise ValueError("二级板控制器 ID 必须在 1–255 之间")
        return ControllerProfile(
            tier=tier,
            controller_id=controller_id,
            request_id=0x700 + controller_id,
            response_id=0x600 + controller_id,
            extended=False,
        )

    if tier is ControllerTier.LEVEL3:
        if factory_mode:
            if controller_id != 0:
                raise ValueError("三级板工厂模式只允许控制器 ID = 0")
            if password != "888":
                raise ValueError("工厂模式权限密码错误（默认 888）")
            return ControllerProfile(
                tier=tier,
                controller_id=0,
                request_id=0x18DD00DF,
                response_id=0x18DDDF00,
                extended=True,
                factory_mode=True,
            )
        if not 0 <= controller_id <= 255:
            raise ValueError("三级板控制器 ID 必须在 0–255 之间")
        return ControllerProfile(
            tier=tier,
            controller_id=controller_id,
            request_id=0x18DD00DF + controller_id * 0x100,
            response_id=0x18DDDF00 + controller_id,
            extended=True,
        )

    raise ValueError(f"未知控制器架构：{tier}")


ProgressCallback = Callable[[int, str], None]
LogCallback = Callable[[str, str], None]
TraceCallback = Callable[[str, int, bytes], None]


class UdsClient:
    def __init__(
        self,
        iso,
        profile: ControllerProfile,
        timeout: float = 20.0,
        command_gap: float = 0.03,
        transfer_gap: float = 0.002,
        reboot_wait: float = 2.0,
        compat_extended_first: bool = False,
        max_retries: int = 3,
        retry_delay: float = 0.15,
        retry_timeout_cap: float = 5.0,
        auto_restart: int = 1,
        restart_delay: float = 3.0,
        precheck: bool = True,
        verify_after_reboot: bool = True,
        verify_interval: float = 0.5,
        progress_cb: Optional[ProgressCallback] = None,
        log_cb: Optional[LogCallback] = None,
        trace_cb: Optional[TraceCallback] = None,
        cancel_event=None,
        logger: Optional[logging.Logger] = None,
    ):
        self.iso = iso
        self.profile = profile
        self.timeout = timeout
        self.command_gap = command_gap
        self.transfer_gap = transfer_gap
        self.reboot_wait = reboot_wait
        self.compat_extended_first = compat_extended_first
        # 稳定性相关的三档：请求重试、擦除前自检、重启后确认。
        self.max_retries = max(0, int(max_retries))
        self.retry_delay = max(0.0, float(retry_delay))
        # 重试时改用更短的等待窗口：控制器真死了就不该再按 20 s 干等。
        self.retry_timeout_cap = max(0.5, float(retry_timeout_cap))
        # 整轮自动重刷：传输中途失败不必人工点第二次。
        self.auto_restart = max(0, int(auto_restart))
        self.restart_delay = max(0.0, float(restart_delay))
        self.precheck = bool(precheck)
        self.verify_enabled = bool(verify_after_reboot)
        self.verify_interval = max(0.0, float(verify_interval))
        self.progress_cb = progress_cb
        self.log_cb = log_cb
        self.trace_cb = trace_cb
        self.cancel_event = cancel_event
        self.logger = logger or logging.getLogger(__name__)
        self._last_progress = -1
        self._phase = "初始化"
        self._erased = False
        self._erase_started = False
        self.retries = 0
        self.restarts = 0
        self.verified: Optional[bool] = None

    # ---------- 对外主流程 ----------

    def run_flash(self, image: FirmwareImage) -> FlashResult:
        started = time.monotonic()
        self._check_cancel()
        self._log(
            "INFO",
            f"控制器：{self.profile.tier.value}，ID {self.profile.controller_id}，"
            f"CAN {self.profile.id_text}",
        )
        self._log("INFO", f"固件：{image.path.name}，{image.summary()}")
        link = getattr(self.iso, "link", None)
        if callable(getattr(link, "send_batch", None)):
            self._log(
                "INFO",
                f"连续帧批量下发已启用（每批 ≤ "
                f"{getattr(self.iso, 'batch_frames', 64)} 帧）",
            )
        elif link is not None:
            self._log(
                "WARN",
                "当前链路不支持批量下发，连续帧只能逐帧发送，刷写会明显变慢",
            )
        if image.ignored_lines:
            self._log("WARN", f"文件中有 {image.ignored_lines} 行非 S-record 内容，已忽略")
        if self.max_retries:
            self._log(
                "INFO",
                f"传输失败自动重试：最多 {self.max_retries} 次（间隔 "
                f"{self.retry_delay * 1000:.0f} ms）",
            )
        if self.auto_restart:
            self._log(
                "INFO",
                f"单块重试用尽后自动整轮重刷：{self.auto_restart} 次"
                f"（间隔 {self.restart_delay:.0f} s）",
            )

        self._progress(0, "准备刷写")
        attempts = 1 + max(0, int(self.auto_restart))
        for attempt in range(attempts):
            try:
                if self.profile.tier is ControllerTier.LEVEL3:
                    self._run_level3(image)
                else:
                    self._run_level12(image)
                break
            except FlashCancelled:
                raise
            except Exception as exc:  # 任何异常都要带上阶段信息后处理
                if attempt == attempts - 1:
                    raise UdsError(self._failure_text(exc)) from exc
                self.restarts += 1
                self._log(
                    "WARN",
                    f"刷写中断（{exc}），{self.restart_delay:.0f} s 后从 "
                    f"10 02 开始整轮重刷（第 {self.restarts}/{self.auto_restart} 次）",
                )
                self._progress(
                    max(1, self._last_progress),
                    f"中断，{self.restart_delay:.0f} s 后整轮重刷"
                    f"（{self.restarts}/{self.auto_restart}）",
                )
                self._resync()
                time.sleep(self.restart_delay)

        self._progress(100, "刷写完成")
        elapsed = time.monotonic() - started
        result = FlashResult(
            profile=self.profile,
            bytes_written=image.total_bytes,
            blocks=len(image.blocks),
            crc32=image.crc32,
            elapsed=elapsed,
            retries=self.retries,
            restarts=self.restarts,
            verified=self.verified,
        )
        self._log("INFO", result.summary)
        return result

    def _run_level12(self, image: FirmwareImage) -> None:
        if self.compat_extended_first:
            self._set_phase("进入扩展会话")
            self._progress(3, "进入扩展会话")
            self.enter_session(0x03, delay=0.05)

        self._set_phase("进入编程会话")
        self._progress(6, "进入编程会话")
        self.enter_session(0x02, delay=1.5)

        self._set_phase("安全访问")
        self._progress(12, "安全访问")
        self.security_access(level3=False)

        if self.precheck:
            self._progress(15, "擦除前通信自检")
            self.probe_session()

        self._set_phase("擦除应用区")
        self._progress(18, "擦除应用区")
        self._erase_started = True
        self.erase_memory(level3=False)
        self._erased = True

        self._download_blocks(image, 22, 88)

        self._set_phase("数据校验")
        self._progress(91, "数据校验")
        self.validate_level2()

        self._set_phase("重启控制器")
        self._progress(95, "重启控制器")
        self.reboot()
        self.verify_after_reboot()

    def _run_level3(self, image: FirmwareImage) -> None:
        self._set_phase("进入扩展会话")
        self._progress(3, "进入扩展会话")
        self.enter_session(0x03, delay=0.05)

        if self.precheck:
            self._progress(5, "擦除前通信自检")
            self.probe_session()

        self._set_phase("擦除控制器内存")
        self._progress(7, "擦除控制器内存")
        self._erase_started = True
        self.erase_memory(level3=True)
        self._erased = True

        self._set_phase("进入编程会话")
        self._progress(11, "进入编程会话")
        self.enter_session(0x02, delay=1.5)

        self._set_phase("安全访问")
        self._progress(16, "安全访问")
        self.security_access(level3=True)

        blocks = image.blocks
        for index, block in enumerate(blocks):
            percent = 18 + int(10 * index / max(1, len(blocks)))
            self._set_phase(f"擦除地址块 {index + 1}/{len(blocks)}")
            self._progress(percent, f"擦除地址块 {index + 1}/{len(blocks)}")
            self._erase_started = True
            self.erase_address(block.start_address, block.size)

        self._download_blocks(image, 30, 88)

        self._set_phase("CRC32 数据校验")
        self._progress(91, "CRC32 数据校验")
        self.validate_level3(crc32_bms(image.data_bytes))

        self._set_phase("重启控制器")
        self._progress(95, "重启控制器")
        self.reboot()
        self.verify_after_reboot()

    # ---------- UDS 服务 ----------

    def enter_session(self, mode: int, delay: float = 0.0) -> None:
        if mode not in (0x01, 0x02, 0x03):
            raise ValueError(f"不支持的会话类型：0x{mode:02X}")
        self._request_r(0x10, bytes([mode]))
        labels = {0x01: "默认会话", 0x02: "编程会话", 0x03: "扩展会话"}
        self._log("INFO", f"已进入{labels[mode]}")
        if delay:
            self._sleep(delay)
        else:
            self._gap()

    def security_access(self, level3: bool = False) -> None:
        request_sub = 0x09 if level3 else 0x05
        send_sub = 0x0A if level3 else 0x06
        response = self._request_r(0x27, bytes([request_sub]))
        if len(response) < 6:
            raise UdsError(
                f"Seed 响应长度不足：{response.hex(' ').upper()}"
            )
        seed = response[2:6]
        self._log("INFO", f"收到 Seed：{seed.hex(' ').upper()}")
        key = key_from_seed(seed, level3=level3)
        self._request_r(0x27, bytes([send_sub]) + key)
        self._log("INFO", f"安全访问通过（Key {key.hex(' ').upper()}）")
        self._gap()

    def erase_memory(self, level3: bool = False) -> None:
        routine = 0x02 if level3 else 0x01
        self._request_r(0x31, bytes((0x01, 0xFF, routine)), timeout=self.timeout)
        self._log("INFO", "内存擦除完成")
        self._gap()

    def erase_address(self, address: int, size: int) -> None:
        if size <= 0:
            raise UdsError("擦除长度必须大于 0")
        params = (
            bytes((0x01, 0xFF, 0x00))
            + address.to_bytes(4, "big")
            + size.to_bytes(4, "big")
        )
        self._request_r(0x31, params, timeout=self.timeout)
        self._log(
            "INFO",
            f"地址擦除完成：0x{address:08X}，{size:,} 字节",
        )
        self._gap()

    def request_download(self, address: int, size: int) -> int:
        if size <= 0:
            raise UdsError("下载长度必须大于 0")
        params = (
            bytes((0x00, 0x44))
            + address.to_bytes(4, "big")
            + size.to_bytes(4, "big")
        )
        response = self._request_r(0x34, params, timeout=self.timeout)
        if len(response) < 4:
            raise UdsError(
                f"34 响应长度不足：{response.hex(' ').upper()}"
            )
        length_format = response[1]
        size_bytes = (length_format >> 4) & 0x0F
        if size_bytes == 0:
            size_bytes = 4
        if len(response) < 2 + size_bytes:
            raise UdsError(
                f"34 响应缺少最大块长度：{response.hex(' ').upper()}"
            )
        max_block_length = int.from_bytes(
            response[2 : 2 + size_bytes], "big"
        )
        if max_block_length < 3:
            raise UdsError(
                f"ECU 返回的最大块长度无效：{max_block_length}"
            )
        if max_block_length > 0xFFF:
            self._log(
                "WARN",
                f"ECU 返回最大块长度 {max_block_length}，"
                f"按经典 CAN ISO-TP 上限 4095 处理",
            )
            max_block_length = 0xFFF
        self._log(
            "INFO",
            f"ECU 接受下载请求：0x{address:08X}，{size:,} 字节，"
            f"最大块长度 {max_block_length}",
        )
        self._gap()
        return max_block_length

    def transfer_data(self, sequence: int, data: bytes) -> None:
        """发送一块 36 数据；传输失败自动重发同一块序号。

        重发的语义：如果上一块其实已被控制器接收、只是响应丢了，重发时控制器
        会回 NRC 0x73（块序号错误，它已经在等下一块）——这种情况按「已接收」
        处理并继续，否则会把一次成功的刷写误判成失败。
        """
        if not data:
            raise UdsError("36 传输数据为空")
        seq = sequence & 0xFF
        attempts = self.max_retries + 1
        last_error: Optional[Exception] = None

        for attempt in range(attempts):
            try:
                attempt_timeout = self.timeout
                if attempt > 0:
                    attempt_timeout = min(self.timeout, self.retry_timeout_cap)
                response = self._request(
                    0x36, bytes([seq]) + data, timeout=attempt_timeout
                )
            except FlashCancelled:
                raise
            except UdsNegativeResponse as exc:
                if exc.nrc == 0x73 and attempt > 0:
                    self._log(
                        "WARN",
                        f"重发块 {seq} 时控制器回 0x73（序号错误）："
                        f"说明该块已正确接收，继续下一块",
                    )
                    return
                if exc.nrc not in _RETRY_NRC or attempt == attempts - 1:
                    raise
                last_error = exc
            except (UdsTimeout, IsoTpError) as exc:
                if attempt == attempts - 1:
                    raise
                last_error = exc
            else:
                if len(response) >= 2 and response[1] != seq:
                    raise UdsError(
                        f"36 块序号回显不一致：发送 {seq}，返回 {response[1]}"
                    )
                return

            self.retries += 1
            self._log(
                "WARN",
                f"块 {seq} 第 {attempt + 1}/{attempts} 次发送失败（{last_error}），"
                f"{self.retry_delay * 1000:.0f} ms 后重发同一块",
            )
            self._resync()
            self._sleep(self.retry_delay)

        if last_error is not None:
            raise last_error

    def request_transfer_exit(self) -> None:
        try:
            self._request_r(0x37, b"", timeout=self.timeout)
        except UdsNegativeResponse as exc:
            if exc.nrc not in (0x24, 0x22):
                raise
            # 控制器认为「没有正在进行的传输」：可能是它自己已经收尾。
            # 后面的 31 01 FF 0A / CRC32 校验才是数据是否正确的判据，
            # 这里不把它当成失败，只警告。
            self._log(
                "WARN",
                f"结束传输（37）返回 NRC 0x{exc.nrc:02X}（{exc.text}），"
                f"按控制器已收尾处理，继续做数据校验",
            )
        self._log("INFO", "下载传输结束（37）")
        self._gap()

    def validate_level2(self) -> None:
        self._request_r(0x31, bytes((0x01, 0xFF, 0x0A)), timeout=self.timeout)
        self._log("INFO", "数据校验完成（31 01 FF 0A）")
        self._gap()

    def validate_level3(self, crc: int) -> None:
        params = bytes((0x01, 0xF0, 0x01)) + crc.to_bytes(4, "big")
        self._request_r(0x31, params, timeout=self.timeout)
        self._log("INFO", f"数据校验完成（CRC32 0x{crc:08X}）")
        self._gap()

    def probe_session(self) -> bool:
        """擦除前的通信自检：确认链路和会话还活着。

        判据是"控制器有没有回话"，不是非要 SID 等于 0x7E：
          * ``7E 00``  —— ISO 14229 标准正响应
          * ``3E 11``  —— 回显式应答，部分控制器（SBICU 等）用它表示"在线"，
                         2026-12-11 的 SBICU 刷写就是被这条判据误拦的
          * 其它 SID   —— 有回应说明会话没断，按通过处理并留警告
          * 否定响应    —— 控制器不支持 3E 也算链路正常，按通过处理并留警告
        只有完全没有回应（超时 / 传输层失败）才中止，控制器一个字节都不会被擦掉。
        """
        self._set_phase("擦除前通信自检")
        try:
            response = self._request_r(0x3E, b"\x00", timeout=min(self.timeout, 3.0))
        except UdsNegativeResponse as exc:
            self._log(
                "WARN",
                f"擦除前通信自检收到否定响应（{exc}）：控制器不认 3E 00，"
                f"但链路有回应，按通过处理",
            )
            return True
        except FlashError as exc:
            raise UdsError(
                f"擦除前通信自检失败（{exc}），已中止，未擦除控制器"
            ) from exc

        if not response:
            raise UdsError("擦除前通信自检没有拿到响应，已中止，未擦除控制器")

        text = response.hex(" ").upper()
        if response[0] == 0x7E:
            self._log("INFO", f"擦除前通信自检通过（3E 00 → {text}）")
        elif response[0] == 0x3E:
            self._log(
                "INFO",
                f"擦除前通信自检通过（3E 00 → {text}，回显式应答，厂家自定）",
            )
        else:
            self._log(
                "WARN",
                f"擦除前通信自检响应不是 7E（3E 00 → {text}），"
                f"但链路有回应，按通过处理",
            )
        return True

    def reboot(self) -> None:
        self._log("INFO", "发送重启命令 11 01")
        try:
            self._request(0x11, b"\x01", timeout=2.0)
        except UdsTimeout:
            self._log(
                "WARN",
                "未收到重启响应，控制器可能已复位；按成功处理",
            )
        self._progress(98, "等待控制器重启")
        # 重启命令发出后刷写本身已经完成，这段时间不应再响应“停止”，
        # 否则会把一次成功刷写误报成用户取消。
        if self.reboot_wait > 0:
            time.sleep(self.reboot_wait)
        self._log("INFO", "重启等待结束")

    def verify_after_reboot(
        self, attempts: int = 6, interval: Optional[float] = None
    ) -> bool:
        """重启后确认控制器是否已跑起来（默认会话可响应）。

        只作为证据，不作为失败判据：确认不到就提示去监控页人工确认。
        """
        if not self.verify_enabled:
            return False
        if interval is None:
            interval = self.verify_interval
        self._set_phase("重启后确认")
        self._progress(99, "确认控制器重启")
        for index in range(attempts):
            # 刷写已经结束，这里不再响应“停止”，否则会把成功刷写误报成取消。
            time.sleep(interval)
            try:
                response = self._request(0x10, b"\x01", timeout=1.0)
            except FlashError:
                continue
            if response and response[0] == 0x50:
                self._log(
                    "INFO",
                    f"控制器重启完成，默认会话已响应（第 {index + 1} 次探测）",
                )
                self.verified = True
                return True
        self.verified = False
        self._log(
            "WARN",
            "重启后未探测到控制器响应（可能仍在启动或已进入休眠）；"
            "请在 BMS 监控页确认软件版本与采样数据",
        )
        return False

    # ---------- 下载 ----------

    def _download_blocks(
        self,
        image: FirmwareImage,
        percent_start: int,
        percent_end: int,
    ) -> None:
        total_bytes = max(1, image.total_bytes)
        sent_bytes = 0
        last_percent = -1

        for block_index, block in enumerate(image.blocks):
            self._check_cancel()
            self._set_phase(f"下载块 {block_index + 1}/{len(image.blocks)}")
            self._log(
                "INFO",
                f"下载块 {block_index + 1}/{len(image.blocks)}："
                f"0x{block.start_address:08X}，{block.size:,} 字节",
            )
            max_block_length = self.request_download(
                block.start_address, block.size
            )
            chunk_size = max_block_length - 2
            chunk_count = math.ceil(block.size / chunk_size)

            for chunk_index in range(chunk_count):
                self._check_cancel()
                offset = chunk_index * chunk_size
                chunk = block.data[offset : offset + chunk_size]
                self._set_phase(
                    f"传输块 {chunk_index + 1}/{chunk_count}"
                    f"（固件第 {block_index + 1}/{len(image.blocks)} 块）"
                )
                try:
                    self.transfer_data(chunk_index + 1, chunk)
                except FlashCancelled:
                    raise
                except FlashError as exc:
                    raise UdsError(
                        f"{exc}｜位置：固件第 {block_index + 1}/"
                        f"{len(image.blocks)} 块，块序号 {chunk_index + 1}/"
                        f"{chunk_count}，地址 0x{block.start_address + offset:08X}"
                    ) from exc
                sent_bytes += len(chunk)

                percent = percent_start + int(
                    (percent_end - percent_start) * sent_bytes / total_bytes
                )
                percent = min(percent_end, max(percent_start, percent))
                if percent != last_percent:
                    last_percent = percent
                    self._progress(
                        percent,
                        f"传输固件 {sent_bytes:,}/{total_bytes:,} 字节",
                    )
                if (
                    chunk_index == 0
                    or chunk_index == chunk_count - 1
                    or (chunk_index + 1) % 16 == 0
                ):
                    self._log(
                        "INFO",
                        f"  传输 {chunk_index + 1}/{chunk_count} 块，"
                        f"整体 {percent}%",
                    )
                if self.transfer_gap > 0:
                    self._sleep(self.transfer_gap)

            self.request_transfer_exit()

        if sent_bytes != total_bytes:
            raise UdsError(
                f"下载字节数不一致：计划 {total_bytes}，实际 {sent_bytes}"
            )

    # ---------- 基础请求 ----------

    def _request_r(
        self,
        service: int,
        params: bytes = b"",
        timeout: Optional[float] = None,
        retries: Optional[int] = None,
    ) -> bytes:
        """带重试的请求：只对传输层失败和 NRC 0x21/0x37 重试。

        会话/密钥/范围类否定响应重试没有意义，直接抛出，避免把真实错误
        用重试掩盖成"偶发通讯问题"。
        """
        limit = self.max_retries if retries is None else max(0, retries)
        attempts = limit + 1
        last_error: Optional[Exception] = None

        for attempt in range(attempts):
            try:
                attempt_timeout = timeout
                if attempt > 0:
                    base = timeout if timeout is not None else self.timeout
                    attempt_timeout = min(base, self.retry_timeout_cap)
                return self._request(service, params, timeout=attempt_timeout)
            except FlashCancelled:
                raise
            except UdsNegativeResponse as exc:
                if exc.nrc not in _RETRY_NRC or attempt == attempts - 1:
                    raise
                last_error = exc
            except (UdsTimeout, IsoTpError) as exc:
                if attempt == attempts - 1:
                    raise
                last_error = exc

            self.retries += 1
            self._log(
                "WARN",
                f"服务 0x{service:02X} 第 {attempt + 1}/{attempts} 次失败"
                f"（{last_error}），{self.retry_delay * 1000:.0f} ms 后重试",
            )
            self._resync()
            self._sleep(self.retry_delay)

        if last_error is not None:
            raise last_error
        raise UdsError(f"服务 0x{service:02X} 重试后仍失败")

    def _resync(self) -> None:
        """重试前把总线上残留的响应帧清掉，避免下一次请求读到上一次的尾巴。"""
        try:
            self.iso.drain()
        except FlashCancelled:
            raise
        except Exception as exc:
            self.logger.debug("重试前清空接收缓冲失败：%s", exc)

    def _set_phase(self, text: str) -> None:
        self._phase = text

    def _failure_text(self, exc: Exception) -> str:
        parts = [f"{exc}", f"阶段：{self._phase}"]
        if self._erased:
            parts.append(
                "控制器已完成擦除，当前停在 Bootloader：请保持供电、不要断电，"
                "排查后直接重新完整刷写（无需其它恢复动作）"
            )
        elif self._erase_started:
            parts.append(
                "擦除请求已发出但没有拿到完成响应：控制器可能已被部分擦除。"
                "按 Bootloader 处理——请保持供电、不要断电，直接重新完整刷写"
            )
        if self.retries:
            parts.append(f"本次已自动重试 {self.retries} 次")
        if self.restarts:
            parts.append(f"已整轮重刷 {self.restarts} 次")
        return "｜".join(parts)

    def _request(
        self,
        service: int,
        params: bytes = b"",
        timeout: Optional[float] = None,
    ) -> bytes:
        self._check_cancel()
        payload = bytes([service]) + params
        try:
            response = self.iso.request(
                payload,
                timeout if timeout is not None else self.timeout,
            )
        except UdsTimeout:
            raise UdsTimeout(
                f"等待控制器响应超时（服务 0x{service:02X}，"
                f"{timeout if timeout is not None else self.timeout:.0f} 秒）"
            ) from None
        except (FlashCancelled, IsoTpError):
            raise
        except Exception as exc:
            raise UdsError(
                f"服务 0x{service:02X} 通信失败：{exc}"
            ) from exc

        if not response:
            raise UdsError(f"服务 0x{service:02X} 返回空响应")
        if response[0] == 0x7F:
            nrc = response[2] if len(response) >= 3 else 0
            raise UdsNegativeResponse(
                service, nrc, _NRC_TEXT.get(nrc, "未知原因")
            )
        expected = (service + 0x40) & 0xFF
        if response[0] != expected:
            # TesterPresent 允许"回显式应答"：部分控制器（SBICU 等）不解 0x7E，
            # 直接回显请求 SID 加自己的一位状态（3E 11 00）。这仍然是正响应，
            # 只是不符合 ISO 14229 的 +0x40 约定，不能当通信故障。
            if service == 0x3E and response[0] == 0x3E:
                return response
            raise UdsError(
                f"服务 0x{service:02X} 响应 SID 异常："
                f"期望 0x{expected:02X}，收到 "
                f"{response.hex(' ').upper()}"
            )
        return response

    def _gap(self) -> None:
        if self.command_gap > 0:
            self._sleep(self.command_gap)

    def _sleep(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while True:
            self._check_cancel()
            remaining = end - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.02, remaining))

    def _check_cancel(self) -> None:
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise FlashCancelled("用户已停止刷写")

    def _progress(self, percent: int, text: str) -> None:
        percent = max(0, min(100, int(percent)))
        if percent == self._last_progress and text == getattr(
            self, "_last_progress_text", ""
        ):
            return
        self._last_progress = percent
        self._last_progress_text = text
        if self.progress_cb is not None:
            try:
                self.progress_cb(percent, text)
            except Exception:
                pass

    def _log(self, level: str, message: str) -> None:
        log_fn = {
            "DEBUG": self.logger.debug,
            "INFO": self.logger.info,
            "WARN": self.logger.warning,
            "ERROR": self.logger.error,
        }.get(level.upper(), self.logger.info)
        log_fn(message)
        if self.log_cb is not None:
            try:
                self.log_cb(level.upper(), message)
            except Exception:
                pass
