"""刷写核心离线自测（不接 CAN 硬件）。

运行：
    python -m flash._selftest
"""

from __future__ import annotations

import os
import tempfile
import zlib
from collections import deque
from pathlib import Path
from typing import Optional

from flash.errors import UdsError, UdsTimeout
from flash.isotp import IsoTpChannel
from flash.recorder import FlashRecorder
from flash.s19 import FirmwareBlock, FirmwareImage, S19Error, parse_s19_file
from flash.uds import (
    LEVEL1_CONTROLLER_ID,
    ControllerTier,
    UdsClient,
    crc32_bms,
    key_from_seed,
    resolve_profile,
)


def _srec(kind: str, address: int, data: bytes) -> str:
    address_length = {"S0": 2, "S1": 2, "S2": 3, "S3": 4, "S7": 4, "S9": 2}[kind]
    count = address_length + len(data) + 1
    raw = (
        bytes([count])
        + address.to_bytes(address_length, "big")
        + data
    )
    checksum = (~sum(raw)) & 0xFF
    return kind + (raw + bytes([checksum])).hex().upper()


def test_s19_parser():
    content = "\n".join(
        [
            _srec("S0", 0, b"TEST"),
            _srec("S3", 0x01000000, bytes(range(16))),
            _srec("S3", 0x01000010, bytes(range(16, 32))),
            _srec("S7", 0x01000000, b""),
        ]
    )
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "ok.s19"
        path.write_text(content, encoding="ascii")
        image = parse_s19_file(path)
        assert len(image.blocks) == 1, image.blocks
        assert image.blocks[0].start_address == 0x01000000
        assert image.blocks[0].size == 32
        assert image.total_bytes == 32
        assert image.crc32 == (zlib.crc32(bytes(range(32))) & 0xFFFFFFFF)

        bad = content.replace(
            _srec("S3", 0x01000010, bytes(range(16, 32))),
            _srec("S3", 0x01000010, bytes(range(16, 32)))[:-2] + "00",
        )
        bad_path = Path(tmp) / "bad.s19"
        bad_path.write_text(bad, encoding="ascii")
        try:
            parse_s19_file(bad_path)
        except S19Error:
            pass
        else:
            raise AssertionError("损坏的 S19 校验和没有被拒绝")


def test_key_and_crc():
    # 与 BMSBoat v2.0.20 UDSService.seedToKey / seedToKey3 的算法逐位对应。
    assert key_from_seed(bytes((1, 2, 3, 4)), False) == bytes.fromhex("70 10 0A 48")
    assert key_from_seed(bytes((1, 2, 3, 4)), True) == bytes.fromhex("72 10 0D 48")
    assert crc32_bms(b"123456789") == 0xCBF43926
    assert crc32_bms(bytes(range(32))) == (zlib.crc32(bytes(range(32))) & 0xFFFFFFFF)


def test_profiles():
    p1 = resolve_profile(ControllerTier.LEVEL1, LEVEL1_CONTROLLER_ID)
    assert (p1.controller_id, p1.request_id, p1.response_id, p1.extended) == (
        0xF4,
        0x7F4,
        0x6F4,
        False,
    )
    assert p1.request_id - 0x700 == p1.controller_id
    assert p1.response_id - 0x600 == p1.controller_id

    try:
        resolve_profile(ControllerTier.LEVEL1, 1)
    except ValueError:
        pass
    else:
        raise AssertionError("一级板的非官方 ID 没有被拒绝")

    p1f = resolve_profile(ControllerTier.LEVEL1, 0, factory_mode=True, password="888")
    assert (p1f.request_id, p1f.response_id, p1f.extended) == (0x700, 0x600, False)

    p2 = resolve_profile(ControllerTier.LEVEL2, 3)
    assert (p2.request_id, p2.response_id, p2.extended) == (0x703, 0x603, False)

    p2f = resolve_profile(ControllerTier.LEVEL2, 0, factory_mode=True, password="888")
    assert (p2f.request_id, p2f.response_id) == (0x700, 0x600)

    # BMSBoat 的三级分支在工厂模式判断之前直接返回，因此三级没有独立的
    # 工厂模式 ID；ID=0 时就是 0x18DD00DF / 0x18DDDF00。
    p3f = resolve_profile(ControllerTier.LEVEL3, 0, factory_mode=True, password="888")
    assert (p3f.request_id, p3f.response_id, p3f.extended) == (
        0x18DD00DF,
        0x18DDDF00,
        True,
    )

    p3 = resolve_profile(ControllerTier.LEVEL3, 1)
    assert (p3.request_id, p3.response_id, p3.extended) == (
        0x18DD01DF,
        0x18DDDF01,
        True,
    )

    for tier in (ControllerTier.LEVEL1, ControllerTier.LEVEL2, ControllerTier.LEVEL3):
        try:
            resolve_profile(tier, 0, factory_mode=True, password="123")
        except ValueError:
            pass
        else:
            raise AssertionError(f"{tier.value} 工厂模式错误密码没有被拒绝")


class FakeEcuLink:
    """最小 ECU 模拟器：接收 ISO-TP 请求，返回单帧或多帧响应。"""

    def __init__(self, tx_id: int, rx_id: int):
        self.tx_id = tx_id
        self.rx_id = rx_id
        self.to_tester = deque()
        self.seq_errors = 0
        self._expected_total = 0
        self._buffer = bytearray()
        self._cf_seq = 1
        self._cf_count = 0
        self._bs = 0
        self._nrc_once = False
        self.batch_calls = 0
        self.received = deque()

    def send(self, arbitration_id: int, data: bytes, extended_id: bool = True) -> bool:
        assert arbitration_id == self.tx_id, hex(arbitration_id)
        pci = data[0] & 0xF0
        if pci == 0x00:
            length = data[0] & 0x0F
            self._handle(bytes(data[1 : 1 + length]))
        elif pci == 0x10:
            self._expected_total = ((data[0] & 0x0F) << 8) | data[1]
            self._buffer = bytearray(data[2:])
            self._cf_seq = 1
            self._cf_count = 0
            self._bs = 4  # 故意用非零 BS，测试等待下一帧流控
            self._queue_fc()
        elif pci == 0x20:
            seq = data[0] & 0x0F
            if seq != self._cf_seq:
                self.seq_errors += 1
            self._cf_seq = (self._cf_seq + 1) & 0x0F
            self._buffer.extend(data[1:])
            self._cf_count += 1
            if len(self._buffer) >= self._expected_total:
                self._handle(bytes(self._buffer[: self._expected_total]))
            elif self._cf_count % self._bs == 0:
                self._queue_fc()
        return True

    def send_batch(self, arbitration_id: int, frames, extended_id: bool = True) -> int:
        """模拟驱动的一次多帧下发，逐帧走寄存器模型，确保批量路径与逐帧路径等价。"""
        frames = list(frames)
        for frame in frames:
            self.batch_calls += 1
            self.send(arbitration_id, frame, extended_id)
        return len(frames)

    def receive(self, timeout: float = 0.1):
        if not self.to_tester:
            return None
        data = self.to_tester.popleft()
        return {"id": self.rx_id, "data": data}

    def _queue_fc(self):
        self.to_tester.append(bytes([0x30, self._bs, 0x00]) + b"\x00" * 5)

    def _queue_sf(self, payload: bytes):
        assert len(payload) <= 7
        self.to_tester.append(bytes([len(payload)]) + payload)

    def _queue_multiframe(self, payload: bytes):
        total = len(payload)
        self.to_tester.append(
            bytes([0x10 | (total >> 8), total & 0xFF]) + payload[:6]
        )
        offset = 6
        sequence = 1
        while offset < total:
            chunk = payload[offset : offset + 7]
            self.to_tester.append(
                bytes([0x20 | sequence]) + chunk + b"\x00" * (7 - len(chunk))
            )
            offset += len(chunk)
            sequence = (sequence + 1) & 0x0F

    def _handle(self, payload: bytes):
        self.received.append(payload)
        sid = payload[0]
        if sid == 0x34:
            if not self._nrc_once:
                self._nrc_once = True
                self._queue_sf(bytes([0x7F, 0x34, 0x78]))
            self._queue_sf(bytes([0x74, 0x20, 0x10, 0x00]))
        elif sid == 0x36:
            self._queue_sf(bytes([0x76, payload[1]]))
        elif sid == 0x22:
            self._queue_multiframe(bytes(range(12)))
        else:
            self._queue_sf(bytes([0x7F, sid, 0x11]))


def test_isotp():
    link = FakeEcuLink(0x700, 0x600)
    channel = IsoTpChannel(link, 0x700, 0x600, False, timeout=1.0)

    response = channel.request(
        bytes((0x34, 0x00, 0x44))
        + (0x01000000).to_bytes(4, "big")
        + (0x100).to_bytes(4, "big")
    )
    assert response == bytes((0x74, 0x20, 0x10, 0x00)), response.hex()

    response = channel.request(bytes((0x36, 0x01)) + bytes(range(200)))
    assert response == bytes((0x76, 0x01)), response.hex()
    assert link.seq_errors == 0, link.seq_errors

    response = channel.request(bytes((0x22, 0xF1, 0x90)))
    assert response == bytes(range(12)), response.hex()


class FakeIso:
    """绕过 CAN，仅验证 UDS 服务调用顺序。"""

    def __init__(self, level3: bool):
        self.level3 = level3
        self.calls: list[bytes] = []
        # 与 2026-11-10 实测的 ECU 一致：34 回 4066 → 36 每块 4064 字节
        self.max_block = 4066

    def request(self, payload: bytes, timeout: float) -> bytes:
        self.calls.append(payload)
        sid = payload[0]
        if sid == 0x10:
            return bytes((0x50, payload[1]))
        if sid == 0x3E:
            return bytes((0x7E, payload[1] if len(payload) > 1 else 0))
        if sid == 0x27:
            if payload[1] in (0x05, 0x09):
                return bytes((0x67, payload[1])) + bytes((0x11, 0x22, 0x33, 0x44))
            return bytes((0x67, payload[1]))
        if sid == 0x31:
            return bytes((0x71,)) + payload[1:]
        if sid == 0x34:
            return bytes((0x74, 0x20, self.max_block >> 8, self.max_block & 0xFF))
        if sid == 0x36:
            return bytes((0x76, payload[1]))
        if sid == 0x37:
            return bytes((0x77,))
        if sid == 0x11:
            return bytes((0x51, 0x01))
        raise AssertionError(f"未模拟的服务 0x{sid:02X}")

    def services(self) -> list[int]:
        return [call[0] for call in self.calls]


class FlakyIso(FakeIso):
    """按计划在某个服务的第 N 次调用上失败，用来验证重试与降级逻辑。"""

    def __init__(
        self,
        level3: bool,
        fail_service: int = 0x36,
        fail_at: int = 2,
        times: int = 1,
        error: Optional[Exception] = None,
        negative: Optional[bytes] = None,
    ):
        super().__init__(level3)
        self.fail_service = fail_service
        self.fail_at = fail_at
        self.remaining = times
        self.error = error or UdsTimeout("模拟响应丢失")
        self.negative = negative
        self.seen = 0

    def request(self, payload: bytes, timeout: float) -> bytes:
        if payload[0] == self.fail_service:
            self.seen += 1
            if self.seen >= self.fail_at and self.remaining > 0:
                self.remaining -= 1
                self.calls.append(payload)
                if self.negative is not None:
                    return self.negative
                raise self.error
        return super().request(payload, timeout)


class RollbackIso(FakeIso):
    """第一次 36 丢响应，重发时控制器回 0x73（该块其实已收到）。"""

    def __init__(self, level3: bool):
        super().__init__(level3)
        self.seen_36 = 0

    def request(self, payload: bytes, timeout: float) -> bytes:
        if payload[0] == 0x36:
            self.seen_36 += 1
            if self.seen_36 == 2:
                self.calls.append(payload)
                raise UdsTimeout("模拟响应丢失")
            if self.seen_36 == 3:
                self.calls.append(payload)
                return bytes((0x7F, 0x36, 0x73))
        return super().request(payload, timeout)


class NoResponseIso(FakeIso):
    """指定服务永远没有响应（模拟控制器死机 / 线束断开）。"""

    def __init__(self, level3: bool, silent_service: int):
        super().__init__(level3)
        self.silent_service = silent_service

    def request(self, payload: bytes, timeout: float) -> bytes:
        if payload[0] == self.silent_service:
            self.calls.append(payload)
            raise UdsTimeout(f"模拟服务 0x{payload[0]:02X} 无响应")
        return super().request(payload, timeout)


class FastUdsClient(UdsClient):
    def _sleep(self, seconds: float):
        return


def _client(iso, tier, controller_id, **kwargs):
    """默认把各种等待压到 0，让稳定性用例跑得快。"""
    params = dict(
        command_gap=0,
        transfer_gap=0,
        reboot_wait=0,
        retry_delay=0,
        verify_interval=0.001,
        max_retries=3,
        restart_delay=0,
    )
    params.update(kwargs)
    return FastUdsClient(iso, resolve_profile(tier, controller_id), **params)


def _make_image(blocks: list[tuple[int, bytes]]) -> FirmwareImage:
    return FirmwareImage(
        path=Path("test.s19"),
        records=(),
        blocks=tuple(FirmwareBlock(address, data) for address, data in blocks),
        header="TEST",
        ignored_lines=0,
    )


def test_uds_level2():
    iso = FakeIso(False)
    client = _client(iso, ControllerTier.LEVEL2, 2)
    image = _make_image([(0x01000000, bytes(range(256)) * 20)])
    result = client.run_flash(image)
    services = [call[0] for call in iso.calls]
    # 10 02 → 27 05/06 → 3E 00（擦除前自检）→ 31（擦除）→ 34
    assert services[0:5] == [0x10, 0x27, 0x27, 0x3E, 0x31], services
    # 31（校验）→ 11 → 10 01（重启后确认）
    assert services[-3:] == [0x31, 0x11, 0x10], services
    assert result.bytes_written == 5120
    assert 0x36 in services
    assert result.verified is True


def test_uds_level3():
    iso = FakeIso(True)
    client = _client(iso, ControllerTier.LEVEL3, 3)
    image = _make_image(
        [
            (0x08008000, bytes(range(32))),
            (0x08010000, bytes(range(64))),
        ]
    )
    result = client.run_flash(image)
    services = [call[0] for call in iso.calls]
    assert services[0:6] == [0x10, 0x3E, 0x31, 0x10, 0x27, 0x27], services
    erase_calls = [
        call for call in iso.calls if call[0] == 0x31 and call[1:4] == b"\x01\xFF\x00"
    ]
    assert len(erase_calls) == 2
    crc_call = [
        call for call in iso.calls if call[0] == 0x31 and call[1:4] == b"\x01\xF0\x01"
    ]
    assert len(crc_call) == 1
    expected_crc = crc32_bms(bytes(range(32)) + bytes(range(64)))
    assert crc_call[0][4:] == expected_crc.to_bytes(4, "big")
    assert result.bytes_written == 96
    assert result.verified is True


# ---------------- 稳定性：不能把刷写搞失败 ----------------

class EchoTesterPresentIso(FakeIso):
    """SBICU 那类控制器：3E 00 回 3E 11 00（回显式应答），不是标准的 7E。"""

    def request(self, payload: bytes, timeout: float) -> bytes:
        if payload[:1] == b"\x3e":
            self.calls.append(payload)
            return bytes((0x3E, 0x11, 0x00))
        return super().request(payload, timeout)


def test_precheck_accepts_echo_tester_present():
    """回显式 3E 应答不能把刷写拦在擦除之前（2026-12-11 SBICU 失败根因）。"""
    iso = EchoTesterPresentIso(True)
    client = _client(iso, ControllerTier.LEVEL3, 2)
    image = _make_image([(0x08008000, bytes(256))])
    result = client.run_flash(image)
    assert 0x31 in iso.services(), "回显式应答后没有继续擦除"
    assert result.bytes_written == 256


def test_precheck_blocks_erase():
    """擦除前自检失败必须在擦除之前中止，控制器一个字节都不动。"""
    iso = NoResponseIso(False, silent_service=0x3E)
    client = _client(iso, ControllerTier.LEVEL2, 2)
    image = _make_image([(0x01000000, bytes(256))])
    try:
        client.run_flash(image)
    except UdsError as exc:
        text = str(exc)
        assert "擦除前通信自检失败" in text, text
        assert "未擦除" in text, text
    else:
        raise AssertionError("自检失败却没有中止刷写")
    assert 0x31 not in iso.services(), "自检失败后仍然发出了擦除请求"


def test_retry_recovers():
    """丢一次响应后自动重发同一块，刷写必须照常成功。"""
    iso = FlakyIso(False, fail_service=0x36, fail_at=2, times=1)
    iso.max_block = 258
    client = _client(iso, ControllerTier.LEVEL2, 2, max_retries=3)
    image = _make_image([(0x01000000, bytes(range(256)) * 8)])
    result = client.run_flash(image)
    assert result.retries == 1, result.retries
    chunks = [call for call in iso.calls if call[0] == 0x36]
    # 同一块被发了两次，且序号相同（不是跳过，也不是重排）
    assert chunks[1][1] == chunks[2][1] == 2, [c[1] for c in chunks]
    assert result.bytes_written == 2048


def test_retry_exhausted_reports_phase():
    """重试用尽后必须报出阶段/块号，并提示控制器停在 Bootloader。"""
    iso = FlakyIso(False, fail_service=0x36, fail_at=2, times=999)
    iso.max_block = 258
    client = _client(iso, ControllerTier.LEVEL2, 2, max_retries=2)
    image = _make_image([(0x01000000, bytes(1024))])
    try:
        client.run_flash(image)
    except UdsError as exc:
        text = str(exc)
        assert "阶段：" in text, text
        assert "块序号" in text, text
        assert "Bootloader" in text, text
        assert "自动重试" in text, text
    else:
        raise AssertionError("连续失败却报成功")


def test_duplicate_block_is_accepted():
    """重发时控制器回 0x73（该块已收到）要按成功继续，不能误判失败。"""
    iso = RollbackIso(False)
    iso.max_block = 258
    client = _client(iso, ControllerTier.LEVEL2, 2, max_retries=3)
    image = _make_image([(0x01000000, bytes(range(256)) * 8)])
    result = client.run_flash(image)
    assert result.retries == 1, result.retries
    assert result.bytes_written == 2048


def test_auto_restart_recovers():
    """单块重试用尽后，整轮自动重刷一次应当把这次刷写救回来。"""

    class RestartOnceIso(FakeIso):
        """第一轮的第 3 块永远失败，第二轮开始完全正常。"""

        def __init__(self, level3: bool):
            super().__init__(level3)
            self.round = 1
            self.seen_36 = 0

        def request(self, payload: bytes, timeout: float) -> bytes:
            if payload[0] == 0x10 and payload[1] == 0x02:
                # 第二次收到 10 02 说明工具在整轮重刷
                if self.seen_36:
                    self.round += 1
                    self.seen_36 = 0
            if payload[0] == 0x36:
                self.seen_36 += 1
                if self.round == 1 and payload[1] == 3:
                    self.calls.append(payload)
                    raise UdsTimeout("模拟第一轮第 3 块卡死")
            return super().request(payload, timeout)

    iso = RestartOnceIso(False)
    iso.max_block = 258
    client = _client(iso, ControllerTier.LEVEL2, 2, max_retries=1, auto_restart=1)
    image = _make_image([(0x01000000, bytes(range(256)) * 8)])
    result = client.run_flash(image)
    assert result.restarts == 1, result.restarts
    assert "整轮重刷 1 次" in result.summary, result.summary
    erases = [
        call for call in iso.calls if call[0] == 0x31 and call[1:4] == b"\x01\xFF\x01"
    ]
    assert len(erases) == 2, "整轮重刷应重新擦除一次"


def test_pending_chain_is_bounded():
    """0x78 挂起链必须有上限，否则控制器卡死会把刷写永久挂住。"""

    class PendingLink(FakeEcuLink):
        def _handle(self, payload):
            self.received.append(payload)
            for _ in range(6):  # 连续挂起，模拟控制器卡在擦除里
                self._queue_sf(bytes((0x7F, payload[0], 0x78)))

    link = PendingLink(0x700, 0x600)
    channel = IsoTpChannel(
        link, 0x700, 0x600, False, timeout=1.0, max_pending=3
    )
    try:
        channel.request(bytes((0x36, 0x01)) + bytes(20), timeout=1.0)
    except UdsTimeout as exc:
        assert "0x78" in str(exc), str(exc)
    else:
        raise AssertionError("0x78 挂起链没有被限制")


def test_transfer_exit_tolerates_nrc():
    """37 回 NRC 0x24 说明控制器已自行收尾，不能因此判刷写失败。"""

    class ExitNrcIso(FakeIso):
        def request(self, payload, timeout):
            if payload[0] == 0x37:
                self.calls.append(payload)
                return bytes((0x7F, 0x37, 0x24))
            return super().request(payload, timeout)

    iso = ExitNrcIso(False)
    client = _client(iso, ControllerTier.LEVEL2, 2)
    image = _make_image([(0x01000000, bytes(256))])
    result = client.run_flash(image)
    assert result.bytes_written == 256
    assert 0x31 in iso.services(), "37 报 0x24 后仍然要做数据校验"


def test_erase_failure_is_reported_as_uncertain():
    """擦除请求发出但没拿到完成响应时，必须按「可能已部分擦除」提示。"""

    class EraseFailIso(FakeIso):
        def request(self, payload, timeout):
            if payload[0] == 0x31 and payload[1:4] == b"\x01\xFF\x01":
                self.calls.append(payload)
                return bytes((0x7F, 0x31, 0x72))
            return super().request(payload, timeout)

    iso = EraseFailIso(False)
    client = _client(iso, ControllerTier.LEVEL2, 2, auto_restart=1)
    image = _make_image([(0x01000000, bytes(256))])
    try:
        client.run_flash(image)
    except UdsError as exc:
        text = str(exc)
        assert "擦除请求已发出" in text, text
        assert "Bootloader" in text, text
        assert "整轮重刷 1 次" in text, text
    else:
        raise AssertionError("擦除失败却报成功")
    assert 0x34 not in iso.services(), "擦除没成功就不该开始下载"


def test_recorder_keeps_failure_log():
    """失败要留下现场日志；成功后必须删掉，不能越攒越多。"""
    with tempfile.TemporaryDirectory() as tmp:
        rec = FlashRecorder(tmp, stamp="20261110_170000")
        assert rec.start(["===== 固件刷写现场记录 =====", "控制器：二级板，ID 161"])
        rec.log("INFO", "已进入编程会话")
        rec.frame("TX", 0x000007A1, bytes.fromhex("02 3E 00"))
        path = rec.finish(False, "控制器否定响应：服务 0x31，NRC 0x72")
        assert path and os.path.exists(path), path
        assert os.path.basename(path) == "flash_失败_20261110_170000.log", path
        text = Path(path).read_text(encoding="utf-8")
        assert "已进入编程会话" in text
        assert "CAN TX 0x000007A1  02 3E 00" in text
        assert "结果：未完成" in text
        assert "NRC 0x72" in text
        assert not [n for n in os.listdir(tmp) if n.endswith(".tmp")], os.listdir(tmp)


def test_recorder_drops_success_log():
    with tempfile.TemporaryDirectory() as tmp:
        rec = FlashRecorder(tmp, stamp="20261110_170001")
        assert rec.start(["header"])
        rec.log("INFO", "刷写完成")
        assert rec.finish(True, "刷写完成") is None
        assert os.listdir(tmp) == [], os.listdir(tmp)


def test_recorder_caps_frames():
    with tempfile.TemporaryDirectory() as tmp:
        rec = FlashRecorder(tmp, max_frames=2, stamp="20261110_170002")
        rec.start(["header"])
        for index in range(5):
            rec.frame("TX", 0x000007A1, bytes((index,)))
        path = rec.finish(False, "挂了")
        text = Path(path).read_text(encoding="utf-8")
        assert text.count("CAN TX") == 2, text
        assert "丢弃 3 帧" in text, text


def test_recorder_captures_every_frame():
    """记录器要拿到全部帧（含 ECU 的流控和响应），不能被界面 trace 预算截断。"""
    link = FakeEcuLink(0x700, 0x600)
    frames = []
    channel = IsoTpChannel(
        link, 0x700, 0x600, False, timeout=1.0, trace_budget=0,
        record_cb=lambda direction, frame_id, data: frames.append(
            (direction, frame_id, data)
        ),
    )
    payload = bytes((0x36, 0x01)) + bytes(100)
    assert channel.request(payload, timeout=1.0) == bytes((0x76, 0x01))
    tx = [item for item in frames if item[0] == "TX"]
    rx = [item for item in frames if item[0] == "RX"]
    assert len(tx) == 1 + (len(payload) - 6 + 6) // 7, len(tx)
    assert rx, "ECU 侧流控/响应也必须进现场日志"


def test_batch_backoff():
    """批量下发失败要让 ISO-TP 自动降批大小，并在重试后完成整块。"""

    class DroppyBatchLink(FakeEcuLink):
        def __init__(self, tx_id, rx_id):
            super().__init__(tx_id, rx_id)
            self.drops_left = 1

        def send_batch(self, arbitration_id, frames, extended_id=True):
            if self.drops_left:
                self.drops_left -= 1
                return 0
            return super().send_batch(arbitration_id, frames, extended_id)

    link = DroppyBatchLink(0x700, 0x600)
    channel = IsoTpChannel(link, 0x700, 0x600, False, timeout=2.0, batch_frames=64)
    client = FastUdsClient(
        channel, resolve_profile(ControllerTier.LEVEL2, 2),
        command_gap=0, transfer_gap=0, reboot_wait=0, retry_delay=0,
        verify_interval=0.001, max_retries=2, precheck=False,
        verify_after_reboot=False,
    )
    payload = bytes(range(256)) * 12
    client.transfer_data(1, payload)
    assert link.received[-1] == bytes((0x36, 0x01)) + payload
    assert channel.batch_backoffs == 1, channel.batch_backoffs
    assert channel.batch_frames == 32, channel.batch_frames


def test_verify_after_reboot_is_advisory():
    """重启后探测不到响应只警告，不能把刷写判成失败。"""
    iso = NoResponseIso(False, silent_service=0x10)

    class OkOtherwise(NoResponseIso):
        def request(self, payload, timeout):
            if payload[0] == 0x10 and payload[1] == 0x02:
                self.calls.append(payload)
                return bytes((0x50, 0x02))
            return super().request(payload, timeout)

    iso = OkOtherwise(False, silent_service=0x10)
    client = _client(iso, ControllerTier.LEVEL2, 2)
    image = _make_image([(0x01000000, bytes(256))])
    result = client.run_flash(image)
    assert result.verified is False, result.verified
    assert "未探测到控制器响应" in result.summary


class PerFrameLink(FakeEcuLink):
    """不支持批量下发的驱动（旧适配器 / 第三方链路）。"""

    send_batch = None


def test_batch_transfer():
    """批量下发与逐帧下发必须拼出完全相同的 ECU 侧负载。"""
    payload = bytes((0x36, 0x01)) + bytes(range(256)) * 12  # 3074 字节
    assert len(payload) == 3074
    cf_frames = (len(payload) - 6 + 6) // 7  # 439

    batched = FakeEcuLink(0x700, 0x600)
    channel = IsoTpChannel(batched, 0x700, 0x600, False, timeout=1.0)
    assert channel.request(payload, timeout=1.0) == bytes((0x76, 0x01))
    assert batched.seq_errors == 0, batched.seq_errors
    assert batched.received[-1] == payload, "批量路径拼包内容不一致"
    assert batched.batch_calls == cf_frames, (batched.batch_calls, cf_frames)

    per_frame = PerFrameLink(0x700, 0x600)
    channel2 = IsoTpChannel(per_frame, 0x700, 0x600, False, timeout=1.0)
    assert channel2.request(payload, timeout=1.0) == bytes((0x76, 0x01))
    assert per_frame.seq_errors == 0, per_frame.seq_errors
    assert per_frame.received[-1] == payload, "逐帧路径拼包内容不一致"
    assert per_frame.batch_calls == 0


def test_stmin_path():
    """ECU 要求 STmin 时必须退回逐帧发送，不能批量下发。"""

    class StminLink(FakeEcuLink):
        def _queue_fc(self):
            self.to_tester.append(bytes([0x30, 0x00, 0x0A]) + b"\x00" * 5)

    link = StminLink(0x700, 0x600)
    channel = IsoTpChannel(link, 0x700, 0x600, False, timeout=2.0)
    payload = bytes((0x36, 0x01)) + bytes(70)
    assert channel.request(payload, timeout=2.0) == bytes((0x76, 0x01))
    assert link.batch_calls == 0, "STmin>0 时不应走批量下发"
    assert link.received[-1] == payload


def test_batch_bs_respected():
    """BS 必须仍然被遵守：BS=4 时每 4 帧就要等一次流控。"""

    class BsLink(FakeEcuLink):
        pass

    link = BsLink(0x700, 0x600)
    channel = IsoTpChannel(link, 0x700, 0x600, False, timeout=1.0, batch_frames=64)
    payload = bytes((0x36, 0x02)) + bytes(500)
    assert channel.request(payload, timeout=1.0) == bytes((0x76, 0x02))
    assert link.seq_errors == 0, link.seq_errors
    assert link.received[-1] == payload


def main():
    tests = [
        test_s19_parser,
        test_key_and_crc,
        test_profiles,
        test_isotp,
        test_batch_transfer,
        test_batch_bs_respected,
        test_stmin_path,
        test_uds_level2,
        test_uds_level3,
        test_precheck_accepts_echo_tester_present,
        test_precheck_blocks_erase,
        test_retry_recovers,
        test_retry_exhausted_reports_phase,
        test_duplicate_block_is_accepted,
        test_auto_restart_recovers,
        test_pending_chain_is_bounded,
        test_transfer_exit_tolerates_nrc,
        test_erase_failure_is_reported_as_uncertain,
        test_recorder_keeps_failure_log,
        test_recorder_drops_success_log,
        test_recorder_caps_frames,
        test_recorder_captures_every_frame,
        test_batch_backoff,
        test_verify_after_reboot_is_advisory,
    ]
    for test in tests:
        test()
        print(f"PASS {test.__name__}")
    print(f"全部通过：{len(tests)} 项")


if __name__ == "__main__":
    main()
