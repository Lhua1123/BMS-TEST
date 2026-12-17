"""进程内 CAN 盒独占仲裁。

报警测试与固件刷写共用同一台 ZLG CAN 盒。VCI 驱动在同一进程里重复打开/关闭会互相
顶掉（后连接的一方打开设备时会先把前一个连接关掉），所以同一时刻只允许一个页面持有
CAN 盒：后连接的一方先询问用户，确认后让对方释放，再继续自己的连接。
"""

from typing import Callable, Dict, Optional, Tuple

# name -> (页面显示名, 释放回调：返回 True 表示已让出 / False 表示当前无法断开)
_owners: Dict[str, Tuple[str, Callable[[], bool]]] = {}


def acquire(name: str, label: str, release: Callable[[], bool]) -> None:
    """登记某个页面正在占用 CAN 盒（连接开始即登记，避免两边同时连接）"""
    _owners[name] = (label, release)


def release(name: str) -> None:
    """释放登记（断开连接、连接失败或页面清理时调用）"""
    _owners.pop(name, None)


def busy_owner(exclude: str) -> Optional[Tuple[str, str, Callable[[], bool]]]:
    """返回除自己之外的占用者 (name, label, release)；空闲返回 None"""
    for name, (label, release_fn) in _owners.items():
        if name != exclude:
            return name, label, release_fn
    return None
