"""经典 CAN 上的 ISO-TP（ISO 15765-2）传输。

只实现刷写需要的功能：
  * 单帧 / 首帧 / 连续帧
  * 发送方向流控（BS / STmin）
  * 接收方向流控（BS=0）
  * 0x78 响应挂起

适配器只需提供 BMS 测试工程现有的 send(arbitration_id, data, extended_id)
和 receive(timeout) -> {'id': ..., 'data': ...} 接口。
"""

from __future__ import annotations

import logging
import time
from collections import deque
from typing import Callable, Optional, Protocol

from .errors import FlashCancelled, IsoTpError, UdsTimeout

_PCI_SF = 0x00
_PCI_FF = 0x10
_PCI_CF = 0x20
_PCI_FC = 0x30

_FS_CTS = 0
_FS_WAIT = 1
_FS_OVERFLOW = 2


class CanLink(Protocol):
    def send(self, arbitration_id: int, data: bytes, extended_id: bool = True) -> bool:
        ...

    def receive(self, timeout: float = 0.1) -> Optional[dict]:
        ...


class BatchCanLink(CanLink, Protocol):
    """可选能力：一次驱动调用发送多帧，用于连续帧批量下发。"""

    def send_batch(
        self, arbitration_id: int, frames, extended_id: bool = True
    ) -> int:
        ...


TraceCallback = Callable[[str, int, bytes], None]
LogCallback = Callable[[str, str], None]
# 无节流的逐帧回调：给现场记录器用（trace_cb 有预算，只喂界面）
FrameCallback = Callable[[str, int, bytes], None]


def decode_stmin(value: int) -> float:
    """把 ISO-TP STmin 编码转成秒。"""
    if value <= 0x7F:
        return value / 1000.0
    if 0xF1 <= value <= 0xF9:
        return (value - 0xF0) / 10000.0
    return 0.0


class IsoTpChannel:
    def __init__(
        self,
        link: CanLink,
        tx_id: int,
        rx_id: int,
        extended: bool,
        timeout: float = 20.0,
        p2_extended: float = 20.0,
        cancel_event=None,
        trace_cb: Optional[TraceCallback] = None,
        record_cb: Optional[FrameCallback] = None,
        logger: Optional[logging.Logger] = None,
        log_cb: Optional[LogCallback] = None,
        batch_frames: int = 64,
        poll_interval: float = 0.002,
        trace_budget: int = 32,
        max_pending: int = 20,
    ):
        self.link = link
        self.tx_id = tx_id
        self.rx_id = rx_id
        self.extended = extended
        self.timeout = timeout
        self.p2_extended = p2_extended
        self.cancel_event = cancel_event
        self.trace_cb = trace_cb
        self.record_cb = record_cb
        self.logger = logger or logging.getLogger(__name__)
        self.log_cb = log_cb
        self._early: deque[bytes] = deque()
        # 连续帧批量下发：一次驱动调用塞多帧，省掉每帧一次 USB 往返。
        self.batch_frames = max(1, int(batch_frames))
        # 接收轮询粒度：原来 50 ms 会让每条 36 请求多等最多 50 ms。
        self.poll_interval = max(0.0005, float(poll_interval))
        # 连续帧跟踪预算：满屏 TX 会让界面线程被 3 万多条信号拖死。
        self.trace_budget = max(0, int(trace_budget))
        # 0x78（响应挂起）链上限：控制器卡死时不能无限等。
        self.max_pending = max(1, int(max_pending))
        self._trace_left = self.trace_budget
        self._trace_dropped = 0
        self.batch_backoffs = 0
        self._flow_bs: Optional[int] = None
        self._flow_stmin: Optional[int] = None

    # ---------- 公共入口 ----------

    def request(self, payload: bytes, timeout: Optional[float] = None) -> bytes:
        """发送一条 UDS 请求，返回完整 UDS 响应（不含 ISO-TP PCI）。"""
        if not payload:
            raise IsoTpError("UDS 请求为空")
        self._check_cancel()
        self._drain()
        self._early.clear()
        self._trace_left = self.trace_budget
        self._trace_dropped = 0
        deadline = time.monotonic() + (timeout if timeout is not None else self.timeout)
        self._send(payload)
        # 发送一条 4 KB 的 36 请求本身可能耗掉几秒（ECU 给 STmin 时），
        # 等待响应的 P2 必须从「最后一帧发完」开始算，否则会被自己发送时间吃掉。
        deadline = time.monotonic() + (
            timeout if timeout is not None else self.timeout
        )
        return self._receive_uds(deadline)

    def drain(self) -> None:
        self._drain()
        self._early.clear()

    # ---------- 发送 ----------

    def _send(self, payload: bytes) -> None:
        total = len(payload)
        if total <= 7:
            # BMSBoat 的 ZCanDriver 固定 can_dlc=8，单帧也用 0 补齐；
            # ISO-TP 的 SF 长度字段仍只声明有效负载长度。
            frame = (bytes([total]) + payload).ljust(8, b"\x00")
            self._tx(frame)
            return
        if total > 0xFFF:
            raise IsoTpError(
                f"ISO-TP 单条请求过长：{total} 字节，经典 CAN 上限 4095"
            )

        first = bytes([_PCI_FF | (total >> 8), total & 0xFF]) + payload[:6]
        self._tx(first)
        offset = 6
        sequence = 1
        deadline = time.monotonic() + self.timeout
        batch_available = callable(getattr(self.link, "send_batch", None))

        while offset < total:
            block_size, stmin = self._wait_flow_control(deadline)
            self._note_flow(block_size, stmin)
            remaining_frames = (total - offset + 6) // 7
            budget = (
                remaining_frames
                if block_size == 0
                else min(block_size, remaining_frames)
            )
            stmin_seconds = decode_stmin(stmin)

            if batch_available and stmin_seconds <= 0:
                # STmin=0 时允许把整个流控块（或 batch_frames 帧）一次性下发给驱动，
                # 总线上的帧间隔由控制器硬件按位速率自然形成。
                while budget > 0:
                    count = min(self.batch_frames, budget)
                    frames = []
                    for _ in range(count):
                        chunk = payload[offset : offset + 7]
                        # 最后一帧不补 0：厂家 Bootloader 按 CF 的 DLC 累计字节数，
                        # 补 0 会把它算进总长度（12 字节请求被算成 13）→ NRC 0x13。
                        # DLC=1+len(chunk) 时中间帧天然是 7 字节，只有尾帧变短。
                        frames.append(bytes([_PCI_CF | sequence]) + chunk)
                        offset += len(chunk)
                        sequence = (sequence + 1) & 0x0F
                    budget -= count
                    self._tx_batch(frames)
            else:
                for _ in range(budget):
                    if offset >= total:
                        break
                    chunk = payload[offset : offset + 7]
                    # 尾帧不补 0（同批量路径）：避免 Bootloader 把填充字节计入长度。
                    frame = bytes([_PCI_CF | sequence]) + chunk
                    self._tx(frame)
                    offset += len(chunk)
                    sequence = (sequence + 1) & 0x0F
                    if stmin_seconds > 0:
                        self._sleep(stmin_seconds)

            if offset < total:
                deadline = time.monotonic() + self.timeout

    def _tx_batch(self, frames: list[bytes]) -> None:
        if not frames:
            return
        self._check_cancel()
        for frame in frames:
            self._trace("TX", self.tx_id, frame)
            self._record("TX", self.tx_id, frame)
        try:
            sent = self.link.send_batch(
                self.tx_id, frames, extended_id=self.extended
            )
        except FlashCancelled:
            raise
        except Exception as exc:
            self._backoff_batch(len(frames))
            raise IsoTpError(f"批量发送 CAN 报文失败：{exc}") from exc
        if sent != len(frames):
            self._backoff_batch(len(frames))
            raise IsoTpError(
                f"批量发送未全部成功：请求 {len(frames)} 帧，驱动接受 {sent} 帧"
            )

    def _backoff_batch(self, count: int) -> None:
        """批量下发出错时把批大小减半，后续请求自动降速重试。

        已经发出去的连续帧无法回退，所以当前这块只能整块重发（由 UDS 层负责）。
        这里只保证「下次不会再撞同一堵墙」。
        """
        if self.batch_frames <= 1:
            return
        previous = self.batch_frames
        self.batch_frames = max(1, self.batch_frames // 2)
        self.batch_backoffs += 1
        text = (
            f"批量下发 {count} 帧出错，批大小 {previous} → {self.batch_frames}，"
            f"重试时自动降速"
        )
        self.logger.warning(text)
        if self.log_cb is not None:
            try:
                self.log_cb("WARN", text)
            except Exception:
                pass

    def _note_flow(self, block_size: int, stmin: int) -> None:
        """记录 ECU 的流控参数（BS / STmin），便于判断能不能批量下发。"""
        if self._flow_bs == block_size and self._flow_stmin == stmin:
            return
        self._flow_bs = block_size
        self._flow_stmin = stmin
        mode = "批量下发" if callable(getattr(self.link, "send_batch", None)) else "逐帧下发"
        if decode_stmin(stmin) > 0:
            mode = "逐帧下发（ECU 限速）"
        text = (
            f"ECU 流控：BS={'无限' if block_size == 0 else block_size}，"
            f"STmin=0x{stmin:02X}（{decode_stmin(stmin) * 1000.0:.2f} ms），"
            f"连续帧{mode}"
        )
        self.logger.info(text)
        if self.log_cb is not None:
            try:
                self.log_cb("INFO", text)
            except Exception:
                pass

    def _wait_flow_control(self, deadline: float) -> tuple[int, int]:
        while True:
            data = self._recv_frame(deadline)
            if data is None:
                raise UdsTimeout("等待 ECU 流控帧（FC）超时")
            pci = data[0] & 0xF0
            if pci != _PCI_FC:
                self._early.append(data)
                continue
            if len(data) < 3:
                raise IsoTpError("ECU 流控帧长度不足 3 字节")
            flow_status = data[0] & 0x0F
            if flow_status == _FS_CTS:
                return data[1], data[2]
            if flow_status == _FS_WAIT:
                deadline = time.monotonic() + self.p2_extended
                continue
            if flow_status == _FS_OVERFLOW:
                raise IsoTpError("ECU 接收缓冲区溢出（流控状态 2）")
            raise IsoTpError(f"ECU 返回未知流控状态：{flow_status}")

    def _send_flow_control(self) -> None:
        frame = bytes([_PCI_FC | _FS_CTS, 0, 0]) + b"\x00" * 5
        self._tx(frame)

    # ---------- 接收 ----------

    def _receive_uds(self, deadline: float) -> bytes:
        pending_count = 0
        started = time.monotonic()
        pending_budget = max(30.0, self.timeout * 3.0)
        while True:
            if self._early:
                data = self._early.popleft()
            else:
                data = self._recv_frame(deadline)
            if data is None:
                raise UdsTimeout("等待控制器 UDS 响应超时")

            message = self._reassemble(data, deadline)
            if message is None:
                continue

            if (
                len(message) >= 3
                and message[0] == 0x7F
                and message[2] == 0x78
            ):
                pending_count += 1
                # 0x78 链必须有上限：控制器卡在擦除里一直挂起时，
                # 不能无限等下去，否则一次刷写会永久僵住。
                if pending_count > self.max_pending:
                    raise UdsTimeout(
                        f"控制器连续 {pending_count} 次返回 0x78（响应挂起），"
                        f"判定为卡死"
                    )
                if time.monotonic() - started > pending_budget:
                    raise UdsTimeout(
                        f"控制器响应挂起超过 {pending_budget:.0f} 秒，判定为卡死"
                    )
                deadline = time.monotonic() + max(self.p2_extended, 5.0)
                self.logger.info(
                    "控制器返回 0x78（响应挂起），继续等待（第 %d 次）",
                    pending_count,
                )
                continue
            return message

    def _reassemble(self, data: bytes, deadline: float) -> Optional[bytes]:
        if not data:
            return None
        pci = data[0] & 0xF0

        if pci == _PCI_SF:
            length = data[0] & 0x0F
            start = 1
            if length == 0:
                if len(data) < 2:
                    raise IsoTpError("单帧长度字段不足")
                length = data[1]
                start = 2
            if length == 0 or len(data) < start + length:
                raise IsoTpError(
                    f"单帧声明 {length} 字节，实际只有 {max(0, len(data) - start)} 字节"
                )
            return data[start : start + length]

        if pci == _PCI_FF:
            if len(data) < 2:
                raise IsoTpError("首帧长度字段不足")
            total = ((data[0] & 0x0F) << 8) | data[1]
            if total <= 0:
                raise IsoTpError("首帧声明的总长度为 0")
            payload = bytearray(data[2:])
            self._send_flow_control()
            expected = 1
            while len(payload) < total:
                frame = self._recv_frame(deadline)
                if frame is None:
                    raise UdsTimeout(
                        f"接收多帧响应超时（已收 {len(payload)}/{total} 字节）"
                    )
                frame_pci = frame[0] & 0xF0
                if frame_pci != _PCI_CF:
                    if frame_pci == _PCI_FC:
                        continue
                    raise IsoTpError("多帧响应中混入了非连续帧")
                sequence = frame[0] & 0x0F
                if sequence != expected:
                    raise IsoTpError(
                        f"连续帧序号错误：期望 {expected}，收到 {sequence}"
                    )
                payload.extend(frame[1:])
                expected = (expected + 1) & 0x0F
            return bytes(payload[:total])

        return None

    def _recv_frame(self, deadline: float) -> Optional[bytes]:
        while True:
            self._check_cancel()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                message = self.link.receive(timeout=min(self.poll_interval, remaining))
            except FlashCancelled:
                raise
            except Exception as exc:
                raise IsoTpError(f"读取 CAN 报文失败：{exc}") from exc
            if not message:
                continue
            try:
                frame_id = int(message.get("id", 0))
                data = bytes(message.get("data", b""))
            except Exception:
                continue
            if frame_id != self.rx_id or not data:
                continue
            self._trace("RX", frame_id, data)
            self._record("RX", frame_id, data)
            return data

    def _drain(self) -> None:
        for _ in range(64):
            try:
                message = self.link.receive(timeout=0)
            except Exception:
                return
            if not message:
                return

    # ---------- 工具 ----------

    def _tx(self, data: bytes) -> None:
        self._check_cancel()
        if len(data) > 8:
            raise IsoTpError(f"CAN 帧超过 8 字节：{len(data)}")
        try:
            ok = self.link.send(self.tx_id, data, extended_id=self.extended)
        except FlashCancelled:
            raise
        except Exception as exc:
            raise IsoTpError(f"发送 CAN 报文失败：{exc}") from exc
        if not ok:
            raise IsoTpError(
                f"发送 CAN 报文失败（ID 0x{self.tx_id:08X}，"
                f"数据 {data.hex(' ').upper()}）"
            )
        self._trace("TX", self.tx_id, data)
        self._record("TX", self.tx_id, data)

    def _trace(self, direction: str, frame_id: int, data: bytes) -> None:
        if self.trace_cb is None:
            return
        if self.trace_budget:
            if self._trace_left <= 0:
                self._trace_dropped += 1
                return
            self._trace_left -= 1
            if self._trace_left == 0:
                self.logger.info(
                    "报文跟踪已达单请求上限 %d 帧，后续帧不再显示",
                    self.trace_budget,
                )
        try:
            self.trace_cb(direction, frame_id, data)
        except Exception:
            pass

    def _record(self, direction: str, frame_id: int, data: bytes) -> None:
        """逐帧喂给现场记录器：不受 trace_budget 限制，异常一律吞掉。"""
        if self.record_cb is None:
            return
        try:
            self.record_cb(direction, frame_id, data)
        except Exception:
            pass

    def _sleep(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while True:
            self._check_cancel()
            remaining = end - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.01, remaining))

    def _check_cancel(self) -> None:
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise FlashCancelled("用户已停止刷写")
