"""CAN 盒自检：换盒子 / 刷写不动的时候，先用它确认驱动和速度。

只做 OpenDevice -> ReadBoardInfo -> InitCAN -> StartCAN，默认**不发任何报文**；
加 --send-test 才会往总线上发测试帧（务必确认总线允许发）。

用法（必须用 32 位 Python，和主程序 same）：
    D:\\programfiles\\python312\\python.exe can_driver_probe.py
    D:\\programfiles\\python312\\python.exe can_driver_probe.py \
        --dll "D:\\...\\CAN分析仪资料20250618_顶配\\...\\二次开发库文件\\ControlCAN.dll" \
        --listen 3
    D:\\programfiles\\python312\\python.exe can_driver_probe.py --send-test --id 0x123 --count 200

输出含义：
    设备 = 能打开并读到板卡信息，驱动/接线正常
    收帧 > 0 = 总线有数据、波特率对
    批量发送 200 帧耗时/帧率 = 刷写速度上限参考（固件刷写靠连续帧批量下发）
"""
from __future__ import annotations

import argparse
import ctypes
import os
import sys
import time

VCI_USBCAN2 = 4
STATUS_OK = 1

_BAUD_TIMING = {
    "10k": (0x31, 0x1C), "20k": (0x18, 0x1C), "50k": (0x09, 0x1C),
    "100k": (0x04, 0x1C), "125k": (0x03, 0x1C), "250k": (0x01, 0x1C),
    "500k": (0x00, 0x1C), "800k": (0x00, 0x16), "1000k": (0x00, 0x14),
    "1m": (0x00, 0x14),
}


class VCI_BOARD_INFO(ctypes.Structure):
    _fields_ = [
        ('hw_Version', ctypes.c_ushort), ('fw_Version', ctypes.c_ushort),
        ('dr_Version', ctypes.c_ushort), ('in_Version', ctypes.c_ushort),
        ('irq_Num', ctypes.c_ushort), ('can_Num', ctypes.c_ubyte),
        ('str_Serial_Num', ctypes.c_ubyte * 20),
        ('str_hw_Type', ctypes.c_ubyte * 40),
        ('reserved', ctypes.c_ushort * 4),
    ]


class VCI_INIT_CONFIG(ctypes.Structure):
    _fields_ = [
        ('AccCode', ctypes.c_uint), ('AccMask', ctypes.c_uint),
        ('Reserved', ctypes.c_uint), ('Filter', ctypes.c_ubyte),
        ('Timing0', ctypes.c_ubyte), ('Timing1', ctypes.c_ubyte),
        ('Mode', ctypes.c_ubyte),
    ]


class VCI_CAN_OBJ(ctypes.Structure):
    _fields_ = [
        ('ID', ctypes.c_uint), ('TimeStamp', ctypes.c_uint),
        ('TimeFlag', ctypes.c_ubyte), ('SendType', ctypes.c_ubyte),
        ('RemoteFlag', ctypes.c_ubyte), ('ExternFlag', ctypes.c_ubyte),
        ('DataLen', ctypes.c_ubyte), ('Data', ctypes.c_ubyte * 8),
        ('Reserved', ctypes.c_ubyte * 3),
    ]


def _text(arr) -> str:
    return bytes(arr).split(b'\0')[0].decode('latin-1', 'replace').strip()


def find_default_dll() -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.environ.get('BMS_CAN_DLL', ''),
        os.path.join(here, 'ControlCAN.dll'),
        os.path.join(here, 'tools', 'ControlCAN.dll'),
        r'D:\programfiles\CANTest\ControlCAN.dll',
    ]
    for path in candidates:
        if path and os.path.exists(path):
            return path
    return ''


def main() -> int:
    parser = argparse.ArgumentParser(description='CAN 盒自检（ControlCAN/VCI 接口）')
    parser.add_argument('--dll', default='', help='ControlCAN.dll 路径，默认找项目内那份')
    parser.add_argument('--device-type', type=int, default=VCI_USBCAN2,
                        help='设备类型，创芯/周立功两台盒子都用 4')
    parser.add_argument('--channel', type=int, default=1, help='逻辑通道 1 或 2')
    parser.add_argument('--baud', default='500k', help='波特率，如 250k/500k')
    parser.add_argument('--listen', type=float, default=2.0, help='收帧观察秒数，0=不收')
    parser.add_argument('--send-test', action='store_true', help='发送测试帧（默认不发）')
    parser.add_argument('--id', default='0x123', help='测试帧 ID（与 --send-test 配合）')
    parser.add_argument('--extended', action='store_true', help='测试帧用扩展帧')
    parser.add_argument('--count', type=int, default=200, help='批量发送帧数')
    parser.add_argument('--loopback', action='store_true',
                        help='用自发自收（环回）模式验证发送+接收通路，报文不出总线')
    args = parser.parse_args()

    print(f"Python {sys.version.split()[0]} {ctypes.sizeof(ctypes.c_void_p) * 8}bit")
    if ctypes.sizeof(ctypes.c_void_p) != 4:
        print("!! 这是 64 位 Python。主程序用 32 位，请改用 "
              r"D:\programfiles\python312\python.exe 跑本脚本")

    dll_path = args.dll or find_default_dll()
    if not dll_path or not os.path.exists(dll_path):
        print(f"!! 找不到 ControlCAN.dll：{dll_path!r}")
        return 2
    print(f"DLL  : {dll_path}")
    os.environ['PATH'] = os.path.dirname(dll_path) + os.pathsep + os.environ.get('PATH', '')
    dll = ctypes.WinDLL(dll_path)

    has = {name: hasattr(dll, name) for name in (
        'VCI_FindUsbDevice', 'VCI_FindUsbDevice2', 'VCI_StopCAN',
        'VCI_ResetCAN', 'VCI_ClearBuffer', 'VCI_UsbDeviceReset')}
    print("导出 : " + ', '.join(f"{k}={'有' if v else '无'}" for k, v in has.items()))

    if has.get('VCI_FindUsbDevice2'):
        arr = (VCI_BOARD_INFO * 50)()
        try:
            n = int(dll.VCI_FindUsbDevice2(arr))
            print(f"枚举 : 找到 {n} 台设备")
            for i in range(max(0, min(n, 50))):
                print(f"       设备{i}: 型号='{_text(arr[i].str_hw_Type)}' "
                      f"串号='{_text(arr[i].str_Serial_Num)}' CAN口={arr[i].can_Num}")
        except Exception as exc:
            print(f"枚举 : 失败 {exc}")

    dev_type = args.device_type
    ret = dll.VCI_OpenDevice(dev_type, 0, 0)
    print(f"打开 : VCI_OpenDevice(type={dev_type}) -> {ret}")
    if ret != STATUS_OK:
        print("!! 打不开：盒子没插 / 驱动没装 / 已被别的软件占用 / DLL 不是这台盒子的")
        return 3

    info = VCI_BOARD_INFO()
    if dll.VCI_ReadBoardInfo(dev_type, 0, ctypes.byref(info)) == STATUS_OK:
        print(f"型号 : {_text(info.str_hw_Type)}  串号 {_text(info.str_Serial_Num)}  "
              f"CAN口 {info.can_Num}  hw=0x{info.hw_Version:04X} "
              f"fw=0x{info.fw_Version:04X} drv=0x{info.dr_Version:04X} "
              f"in=0x{info.in_Version:04X}")

    timing = _BAUD_TIMING.get(args.baud.lower())
    if timing is None:
        print(f"!! 不支持的波特率 {args.baud}")
        dll.VCI_CloseDevice(dev_type, 0)
        return 4

    phys = args.channel - 1
    mode = 2 if args.loopback else 0   # 2 = 自发自收（环回），报文不出总线
    cfg = VCI_INIT_CONFIG(0x00000000, 0xFFFFFFFF, 0, 0, timing[0], timing[1], mode)
    ret = dll.VCI_InitCAN(dev_type, 0, phys, ctypes.byref(cfg))
    print(f"初始化: VCI_InitCAN(ch={phys}, {args.baud}{', 环回模式' if mode else ''}) -> {ret}")
    if ret != STATUS_OK:
        dll.VCI_CloseDevice(dev_type, 0)
        return 5
    ret = dll.VCI_StartCAN(dev_type, 0, phys)
    print(f"启动 : VCI_StartCAN(ch={phys}) -> {ret}")
    if ret != STATUS_OK:
        dll.VCI_CloseDevice(dev_type, 0)
        return 6

    if args.listen > 0:
        print(f"收帧 : 观察 {args.listen:.1f} s …")
        frames = 0
        shown = 0
        end = time.time() + args.listen
        buf = (VCI_CAN_OBJ * 64)()
        while time.time() < end:
            got = dll.VCI_Receive(dev_type, 0, phys, buf, 64, 0)
            if got and got > 0:
                for i in range(min(got, 64)):
                    obj = buf[i]
                    frames += 1
                    if shown < 10:
                        data = ' '.join(f"{obj.Data[j]:02X}" for j in range(min(obj.DataLen, 8)))
                        print(f"       {'扩展' if obj.ExternFlag else '标准'} "
                              f"0x{obj.ID:08X} [{data}]")
                        shown += 1
            else:
                time.sleep(0.005)
        rate = frames / args.listen if args.listen else 0
        print(f"       共收 {frames} 帧（{rate:.0f} 帧/秒）")
        if frames == 0:
            print("       !! 0 帧：波特率/CAN_H/CAN_L/终端电阻，或总线上本来就没人发")

    if args.loopback:
        frame_id = int(args.id, 0)
        obj = VCI_CAN_OBJ()
        obj.ID = frame_id
        obj.SendType = 1          # 单次发送，不等 ACK
        obj.ExternFlag = 1 if args.extended else 0
        obj.DataLen = 8
        for j in range(8):
            obj.Data[j] = (0xA0 + j) & 0xFF
        sent = dll.VCI_Transmit(dev_type, 0, phys, ctypes.byref(obj), 1)
        got = 0
        buf = (VCI_CAN_OBJ * 16)()
        deadline = time.time() + 1.0
        while time.time() < deadline and got == 0:
            n = dll.VCI_Receive(dev_type, 0, phys, buf, 16, 0)
            if n and n > 0:
                got = int(n)
                data = ' '.join(
                    f"{buf[0].Data[j]:02X}" for j in range(min(buf[0].DataLen, 8))
                )
                print(f"环回 : 收到 0x{buf[0].ID:08X} [{data}]  ✓ 发送+接收通路正常")
            else:
                time.sleep(0.01)
        if sent != 1:
            print(f"环回 : VCI_Transmit -> {sent}  ✗ 驱动拒绝了发送")
        if got == 0:
            print("环回 : 没收到自己发的帧  ✗ 环回模式下收发不通")

    if args.send_test:
        frame_id = int(args.id, 0)
        count = max(1, args.count)
        objs = (VCI_CAN_OBJ * count)()
        for i in range(count):
            obj = objs[i]
            obj.ID = frame_id
            obj.SendType = 0
            obj.RemoteFlag = 0
            obj.ExternFlag = 1 if args.extended else 0
            obj.DataLen = 8
            for j in range(8):
                obj.Data[j] = j & 0xFF
        started = time.perf_counter()
        sent = dll.VCI_Transmit(dev_type, 0, phys, objs, count)
        cost = time.perf_counter() - started
        print(f"发送 : 批量 {count} 帧 -> 驱动接受 {sent} 帧，{cost * 1000:.1f} ms "
              f"（{sent / cost if cost > 0 else 0:.0f} 帧/秒）")
        if sent != count:
            print("       !! 驱动少收了帧 → 说明这台盒子批量下发能力弱，"
                  "把 can_driver.json 的 max_batch_frames 调小（如 8/16）")

    if has.get('VCI_StopCAN'):
        dll.VCI_StopCAN(dev_type, 0, phys)
    elif has.get('VCI_ResetCAN'):
        dll.VCI_ResetCAN(dev_type, 0, phys)
    dll.VCI_CloseDevice(dev_type, 0)
    print("已关闭设备")
    return 0


if __name__ == '__main__':
    sys.exit(main())
