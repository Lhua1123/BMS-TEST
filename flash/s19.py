"""S19 / S-record 固件解析。

只把 S1/S2/S3 数据记录当作可下载数据，S0/S5/S7/S8/S9 只做展示和结束标记。
与 BMSBoat 的 ModelFirmwareInfo 一样，把地址连续的记录合并成块；额外做了
逐行校验和、地址重叠和空块检查，避免把损坏文件写进控制器。
"""

from __future__ import annotations

import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

from .errors import S19Error

_ADDRESS_LENGTH = {
    "S0": 2,
    "S1": 2,
    "S2": 3,
    "S3": 4,
    "S5": 2,
    "S6": 3,
    "S7": 4,
    "S8": 3,
    "S9": 2,
}

_DATA_TYPES = {"S1", "S2", "S3"}


@dataclass(frozen=True)
class S19Record:
    line_no: int
    kind: str
    address: int
    data: bytes
    checksum: int
    checksum_ok: bool

    @property
    def is_data(self) -> bool:
        return self.kind in _DATA_TYPES


@dataclass(frozen=True)
class FirmwareBlock:
    start_address: int
    data: bytes

    @property
    def size(self) -> int:
        return len(self.data)

    @property
    def end_address(self) -> int:
        return self.start_address + self.size


@dataclass(frozen=True)
class FirmwareImage:
    path: Path
    records: tuple[S19Record, ...]
    blocks: tuple[FirmwareBlock, ...]
    header: str
    ignored_lines: int

    @property
    def total_bytes(self) -> int:
        return sum(block.size for block in self.blocks)

    @property
    def start_address(self) -> int:
        return self.blocks[0].start_address if self.blocks else 0

    @property
    def end_address(self) -> int:
        return self.blocks[-1].end_address if self.blocks else 0

    @property
    def data_bytes(self) -> bytes:
        return b"".join(block.data for block in self.blocks)

    @property
    def crc32(self) -> int:
        return zlib.crc32(self.data_bytes) & 0xFFFFFFFF

    @property
    def data_record_count(self) -> int:
        return sum(1 for record in self.records if record.is_data)

    def summary(self) -> str:
        return (
            f"{len(self.blocks)} 块，{self.total_bytes:,} 字节，"
            f"地址 0x{self.start_address:08X}–0x{self.end_address:08X}，"
            f"CRC32 0x{self.crc32:08X}"
        )


def _parse_record(line: str, line_no: int) -> S19Record:
    if len(line) < 4:
        raise S19Error(f"第 {line_no} 行过短：{line!r}")

    kind = line[:2].upper()
    if kind not in _ADDRESS_LENGTH:
        raise S19Error(f"第 {line_no} 行不支持的记录类型：{kind}")

    try:
        count = int(line[2:4], 16)
    except ValueError as exc:
        raise S19Error(f"第 {line_no} 行记录长度不是十六进制：{line[2:4]!r}") from exc

    address_length = _ADDRESS_LENGTH[kind]
    if count < address_length + 1:
        raise S19Error(
            f"第 {line_no} 行记录长度 {count} 小于地址+校验所需长度 "
            f"{address_length + 1}"
        )

    expected_chars = 4 + count * 2
    if len(line) != expected_chars:
        raise S19Error(
            f"第 {line_no} 行长度与记录长度不一致："
            f"记录应为 {expected_chars} 字符，实际 {len(line)}"
        )

    try:
        raw = bytes.fromhex(line[2:])
    except ValueError as exc:
        raise S19Error(f"第 {line_no} 行包含非十六进制字符") from exc

    address = int.from_bytes(raw[1 : 1 + address_length], "big")
    data = raw[1 + address_length : -1]
    checksum = raw[-1]
    checksum_ok = (sum(raw) & 0xFF) == 0xFF
    return S19Record(
        line_no=line_no,
        kind=kind,
        address=address,
        data=data,
        checksum=checksum,
        checksum_ok=checksum_ok,
    )


def _merge_blocks(records: Sequence[S19Record]) -> tuple[FirmwareBlock, ...]:
    data_records = sorted(
        (record for record in records if record.is_data and record.data),
        key=lambda record: (record.address, record.line_no),
    )
    if not data_records:
        raise S19Error("文件里没有 S1/S2/S3 可下载数据")

    blocks: list[FirmwareBlock] = []
    current_address = data_records[0].address
    current_data = bytearray(data_records[0].data)
    current_end = current_address + len(current_data)

    for record in data_records[1:]:
        record_end = record.address + len(record.data)
        if record.address == current_end:
            current_data.extend(record.data)
            current_end = record_end
            continue
        if record.address < current_end:
            raise S19Error(
                f"第 {record.line_no} 行地址 0x{record.address:08X} "
                f"与上一块（结束于 0x{current_end:08X}）重叠"
            )
        blocks.append(FirmwareBlock(current_address, bytes(current_data)))
        current_address = record.address
        current_data = bytearray(record.data)
        current_end = record_end

    blocks.append(FirmwareBlock(current_address, bytes(current_data)))
    return tuple(blocks)


def parse_s19_file(path: str | Path) -> FirmwareImage:
    file_path = Path(path)
    try:
        lines = file_path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError as exc:
        raise S19Error(f"无法读取文件：{file_path}（{exc}）") from exc

    records: list[S19Record] = []
    ignored = 0
    for line_no, raw_line in enumerate(lines, 1):
        line = raw_line.strip()
        if not line:
            continue
        if not line.upper().startswith("S"):
            ignored += 1
            continue
        record = _parse_record(line, line_no)
        if not record.checksum_ok:
            raise S19Error(
                f"第 {line_no} 行校验和错误（记录 0x{record.checksum:02X}）"
            )
        records.append(record)

    if not records:
        raise S19Error("文件里没有 S-record")

    blocks = _merge_blocks(records)
    header = ""
    for record in records:
        if record.kind == "S0" and record.data:
            header = record.data.decode("utf-8", errors="replace").strip("\x00 ")
            break
    if not header:
        header = file_path.stem

    return FirmwareImage(
        path=file_path,
        records=tuple(records),
        blocks=blocks,
        header=header,
        ignored_lines=ignored,
    )
