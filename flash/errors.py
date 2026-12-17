"""刷写模块异常。"""


class FlashError(Exception):
    """刷写相关错误的基类。"""


class S19Error(FlashError):
    """S19 文件格式错误。"""


class IsoTpError(FlashError):
    """ISO-TP 传输错误。"""


class UdsError(FlashError):
    """UDS 服务错误。"""


class UdsTimeout(UdsError):
    """等待控制器响应超时。"""


class UdsNegativeResponse(UdsError):
    """控制器返回否定响应。"""

    def __init__(self, service: int, nrc: int, text: str = ""):
        self.service = service
        self.nrc = nrc
        self.text = text
        super().__init__(
            f"控制器否定响应：服务 0x{service:02X}，"
            f"NRC 0x{nrc:02X}（{text or '未知原因'}）"
        )


class FlashCancelled(FlashError):
    """用户停止刷写。"""
