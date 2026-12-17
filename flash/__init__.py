"""BMS 固件刷写核心。

协议参考 BMSBoat v2.0.20 的 UDSService / FirmwareUpgraderViewModel，
并用 2024 老版上位机的 ViewUpData 交叉核对。
"""

from .s19 import FirmwareBlock, FirmwareImage, S19Error, S19Record, parse_s19_file
from .uds import (
    ControllerProfile,
    ControllerTier,
    FlashResult,
    UdsClient,
    key_from_seed,
    resolve_profile,
    crc32_bms,
)

__all__ = [
    "FirmwareBlock",
    "FirmwareImage",
    "S19Error",
    "S19Record",
    "parse_s19_file",
    "ControllerProfile",
    "ControllerTier",
    "FlashResult",
    "UdsClient",
    "key_from_seed",
    "resolve_profile",
    "crc32_bms",
]
