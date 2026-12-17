"""刷写传输吞吐离线基准（不接 CAN 硬件）。

用 2026-11-10 那次实测日志反推出的开销模型代替真实驱动：

    * 一次 VCI_Transmit（USB 往返）≈ 1.17 ms
    * 一帧 8 字节标准帧在 500 kbps 上 ≈ 0.23 ms

实测：64 个 4064 字节的 36 请求用了 52 s → 812 ms/块 → 1.40 ms/帧，
与「每帧一次 USB 往返」的模型吻合。

运行：
    python -m flash._bench_transfer
"""

from __future__ import annotations

import statistics
import time

from flash.isotp import IsoTpChannel

USB_CALL_S = 0.00117   # 一次驱动调用的固定开销
BUS_FRAME_S = 0.00023  # 500 kbps 下 8 字节帧的占线时间


def _delay(seconds: float) -> None:
    """精确等待：Windows 的 time.sleep 粒度约 1–2 ms，会把毫秒级模型算胖。"""
    end = time.perf_counter() + seconds
    while time.perf_counter() < end:
        pass


class TimingEcuLink:
    """按 USB + 总线开销模型计时的假 ECU，可选是否支持批量下发。"""

    BATCH = True

    def __init__(self, tx_id: int = 0x7A1, rx_id: int = 0x6A1, bs: int = 0, stmin: int = 0):
        self.tx_id = tx_id
        self.rx_id = rx_id
        self.bs = bs
        self.stmin = stmin
        self.queue: list[tuple[float, bytes]] = []
        self._expected = 0
        self._buffer = bytearray()
        self._cf_seq = 1
        self._cf_count = 0
        self.driver_calls = 0

    # ---- 驱动侧 ----
    def send(self, arbitration_id: int, data: bytes, extended_id: bool = True) -> bool:
        self.driver_calls += 1
        _delay(USB_CALL_S + BUS_FRAME_S)
        self._consume(data, time.monotonic())
        return True

    def send_batch(self, arbitration_id: int, frames, extended_id: bool = True) -> int:
        if not self.BATCH:
            for frame in frames:
                self.send(arbitration_id, frame, extended_id)
            return len(frames)
        frames = list(frames)
        self.driver_calls += 1
        start = time.monotonic()
        _delay(USB_CALL_S + BUS_FRAME_S * len(frames))
        for index, frame in enumerate(frames):
            self._consume(frame, start + USB_CALL_S + BUS_FRAME_S * (index + 1))
        return len(frames)

    def receive(self, timeout: float = 0.1):
        """模拟 ControlCAN：先等满 timeout，再查接收缓冲。"""
        if timeout > 0:
            _delay(timeout)
        now = time.monotonic()
        if self.queue and self.queue[0][0] <= now:
            _, data = self.queue.pop(0)
            return {"id": self.rx_id, "data": data}
        return None

    # ---- ECU 侧 ----
    def _consume(self, frame: bytes, ready_at: float) -> None:
        pci = frame[0] & 0xF0
        if pci == 0x10:
            self._expected = ((frame[0] & 0x0F) << 8) | frame[1]
            self._buffer = bytearray(frame[2:])
            self._cf_seq = 1
            self._cf_count = 0
            self.queue.append(
                (ready_at, bytes([0x30, self.bs, self.stmin]) + b"\x00" * 5)
            )
        elif pci == 0x20:
            self._cf_seq = (self._cf_seq + 1) & 0x0F
            self._buffer.extend(frame[1:])
            self._cf_count += 1
            if len(self._buffer) >= self._expected:
                self.queue.append(
                    (ready_at, bytes([0x02, 0x76, frame[0] & 0x0F]) + b"\x00" * 5)
                )
            elif self.bs and self._cf_count % self.bs == 0:
                self.queue.append(
                    (ready_at, bytes([0x30, self.bs, self.stmin]) + b"\x00" * 5)
                )


class PerFrameEcuLink(TimingEcuLink):
    """改造前的形态：驱动只有单帧 send。"""

    BATCH = False
    send_batch = None


def _measure(link, payload: bytes, rounds: int = 3) -> float:
    channel = IsoTpChannel(link, link.tx_id, link.rx_id, False, timeout=5.0)
    samples = []
    for _ in range(rounds):
        link.queue.clear()
        started = time.monotonic()
        channel.request(payload, timeout=5.0)
        samples.append(time.monotonic() - started)
    return statistics.median(samples)


def main() -> None:
    chunk = bytes((0x36, 0x01)) + bytes(4064)  # 与实测一致的 36 请求形状
    chunks = 64

    old = _measure(PerFrameEcuLink(), chunk)
    new = _measure(TimingEcuLink(), chunk)
    stmin = _measure(TimingEcuLink(stmin=0x0A), chunk, rounds=1)

    print(f"单块 4,072 字节请求（{chunks} 块 ≈ 262 KiB）")
    print(f"  逐帧下发      {old*1000:7.1f} ms/块 → 传输段约 {old*chunks:5.1f} s")
    print(f"  批量下发      {new*1000:7.1f} ms/块 → 传输段约 {new*chunks:5.1f} s"
          f"（{old/new:.2f}× 提速）")
    print(f"  STmin=10 ms   {stmin*1000:7.1f} ms/块 → 传输段约 {stmin*chunks:5.1f} s"
          f"（ECU 限速，批量无效）")
    print(f"  实测基线      812.5 ms/块 → 传输段 52.0 s")


if __name__ == "__main__":
    main()
