"""刷写现场记录器。

一次刷写全过程（步骤日志 + 每一帧 CAN 报文）先写到 `logs/.flash_*.tmp`：

* 刷写成功 → 直接删掉，不占地方、不影响日志目录；
* 刷写失败 / 被停止 → 改名成 `logs/flash_失败_<时间戳>.log` 保留。

车间里偶发失败时，把右边这一个文件发回来就能复盘：哪一步、第几块、
哪个地址、哪一帧出的问题。记录器自身任何 IO 异常都必须吞掉——
现场记录不能成为刷写失败的原因。
"""

from __future__ import annotations

import os
import time
from datetime import datetime
from typing import Optional, Sequence

_TMP_PREFIX = ".flash_"
_STALE_SECONDS = 24 * 3600


class FlashRecorder:
    """把一次刷写写成一份可回传的现场日志。"""

    def __init__(
        self,
        log_dir: str,
        max_frames: int = 200_000,
        stamp: Optional[str] = None,
    ):
        self.log_dir = str(log_dir)
        self.max_frames = max(0, int(max_frames))
        self.stamp = stamp or datetime.now().strftime("%Y%m%d_%H%M%S")
        self.path: Optional[str] = None          # 当前临时文件
        self.frames = 0                          # 已记录帧数
        self.dropped_frames = 0                  # 超上限后丢弃的帧数
        self._fh = None
        self._started = 0.0
        self._closed = False

    # ---------- 生命周期 ----------

    @property
    def active(self) -> bool:
        return self._fh is not None and not self._closed

    def start(self, header: Sequence[str] = ()) -> bool:
        """开始记录；返回 False 表示记录不可用，调用方应当继续刷写。"""
        try:
            os.makedirs(self.log_dir, exist_ok=True)
            self._cleanup_stale()
            tmp = os.path.join(
                self.log_dir, f"{_TMP_PREFIX}{self.stamp}_{os.getpid()}.tmp"
            )
            self._fh = open(tmp, "w", encoding="utf-8", buffering=8192)
        except OSError:
            self._fh = None
            return False

        self.path = tmp
        self._started = time.monotonic()
        for line in header:
            self._write(line)
        self._write("")
        self._write("===== 报文开始 =====")
        return True

    def finish(self, ok: bool, message: str = "") -> Optional[str]:
        """结束记录。成功→删除并返回 None；失败→保留并返回正式文件路径。"""
        if self._fh is None or self._closed:
            return None
        self._closed = True
        self._write("===== 报文结束 =====")
        self._write("")
        self._write(f"结果：{'成功（已自动删除本记录）' if ok else '未完成'}")
        if message:
            self._write(f"说明：{message}")
        self._write(
            f"报文帧数：{self.frames}"
            + (f"（超上限丢弃 {self.dropped_frames} 帧）" if self.dropped_frames else "")
        )
        self._write(f"耗时：{self._elapsed():.1f} s")
        self._write(f"结束时间：{_now_text()}")
        try:
            self._fh.flush()
            self._fh.close()
        except OSError:
            pass
        self._fh = None

        tmp, self.path = self.path, None
        if tmp is None:
            return None
        if ok:
            try:
                os.remove(tmp)
            except OSError:
                pass
            return None
        return self._promote(tmp, message)

    # ---------- 记录 ----------

    def log(self, level: str, message: str) -> None:
        self._write(f"[{self._elapsed_text()}] [{level.upper()}] {message}")

    def frame(self, direction: str, frame_id: int, data: bytes) -> None:
        if self.frames >= self.max_frames:
            self.dropped_frames += 1
            return
        self.frames += 1
        hex_text = " ".join(f"{b:02X}" for b in data)
        self._write(f"[{self._elapsed_text()}] CAN {direction} 0x{frame_id:08X}  {hex_text}")
        if self.frames % 512 == 0:
            self._flush()

    # ---------- 内部 ----------

    def _promote(self, tmp: str, message: str) -> Optional[str]:
        status = "已停止" if "已停止" in message else "失败"
        base = os.path.join(self.log_dir, f"flash_{status}_{self.stamp}")
        target = f"{base}.log"
        index = 2
        while os.path.exists(target):
            target = f"{base}_{index}.log"
            index += 1
        try:
            os.replace(tmp, target)
        except OSError:
            # 改名失败就保留临时名，至少别把现场丢了
            return tmp if os.path.exists(tmp) else None
        return target

    def _write(self, text: str) -> None:
        if self._fh is None:
            return
        try:
            self._fh.write(text + "\n")
        except (OSError, ValueError):
            pass

    def _flush(self) -> None:
        if self._fh is None:
            return
        try:
            self._fh.flush()
        except (OSError, ValueError):
            pass

    def _elapsed(self) -> float:
        return max(0.0, time.monotonic() - self._started)

    def _elapsed_text(self) -> str:
        total = self._elapsed()
        minutes, seconds = divmod(total, 60.0)
        return f"{int(minutes):02d}:{seconds:06.3f}"

    def _cleanup_stale(self) -> None:
        """上次程序被强杀留下的临时文件，超过一天就清掉。"""
        try:
            now = time.time()
            for name in os.listdir(self.log_dir):
                if not name.startswith(_TMP_PREFIX):
                    continue
                full = os.path.join(self.log_dir, name)
                try:
                    if now - os.path.getmtime(full) > _STALE_SECONDS:
                        os.remove(full)
                except OSError:
                    continue
        except OSError:
            pass


def _now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")
