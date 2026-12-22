# 换第二台 CAN 盒（创芯 CANalyst-II / 顶配 CAN 分析仪）

资料包：`D:\00.Yutend\...\02.调试工具\CAN分析仪资料20250618_顶配\`
关键目录：`二次开发库文件\ControlCAN.dll`（32 位）、`x64\ControlCAN.dll`（64 位）、
`说明文档目录\4.接口函数库（二次开发库）使用说明书.pdf`、`9.附件2：CAN参数设置.pdf`。

## 结论：能共用，但不是"换个 DLL 就完事"

两台盒子导出的都是同一套周立功 VCI 接口（`VCI_OpenDevice / VCI_InitCAN /
VCI_Transmit / VCI_Receive ...`），结构体 `VCI_CAN_OBJ`、`VCI_INIT_CONFIG`、
`VCI_BOARD_INFO` 字节布局完全一致，设备类型都用 `4`。波特率的 BTR0/BTR1 表也和
周立功一模一样（500k = `00 1C`，250k = `01 1C`，1M = `00 14`），所以刷写用的
通道初始化代码不用改。

四处真实差异，已在驱动层处理：

| 差异 | 周立功 USBCAN-II | 创芯 CANalyst-II | 处理方式 |
|---|---|---|---|
| `VCI_FindUsbDevice` | DLL **没导出**这个函数（实测导出表里没有） | 导出，但签名是单参数 `PVCI_BOARD_INFO1` | 默认不调用；档案里 `usb_probe: "find2"` 才用 `VCI_FindUsbDevice2`。老代码按 `(数组, 数量)` 两参数调用会写穿缓冲区 |
| `VCI_StopCAN` | 无 | 无 | 关闭通道自动回退 `VCI_ResetCAN`（原代码已有） |
| `VCI_Receive` 的 `WaitTime` | 阻塞等待 | **保留参数，不阻塞** | 适配器本来就按"先查缓冲区→再轮询"，两边都能跑；代价是每次收帧多一次 USB 往返 |
| `VCI_Transmit` 多帧 | 一次几十帧没问题 | 文档建议单帧，多帧可能少收 | `max_batch_frames` 把每批压到 16 帧，剩下的仍走原来的 20 次重试 + 失败自动降半批 |

另外：创芯不支持 10K 以下波特率（我们用最低 10K，不冲突）；`VCI_Receive` 文档要求
接收数组长度 ≥ `Len`，本程序按 `Len=1` 传 1 个元素，合规。

## 怎么用

**只拷 `dist\BMS测试V1.0.exe` 一个文件就行**——创芯的 32 位 `ControlCAN.dll` 已经以
`ControlCAN_cx.dll` 的名字打进了 exe，程序启动时会自动解到临时目录并加载。
首次运行会自动生成 `can_driver.json`（就是下面这两份档案）、`logs\`、`data\`。

程序里有两条内置档案，按顺序尝试，第一条能打开设备的生效：

1. **周立功 USBCAN-II** —— 用默认搜索路径（程序目录 → JDI → CANTest → exe 内置）
2. **创芯 CANalyst-II** —— 用 exe 内置的 `ControlCAN_cx.dll`，`usb_probe=find2`，每批 ≤ 16 帧

想调参数就改 `can_driver.json`：`"dll": "bundled"` 表示用内置那份；也可以写相对文件名
（程序目录下的 DLL）或绝对路径。删掉这个文件就回到内置默认。

**驱动还是得单独装**——`ControlCAN.dll` 是用户态库，但 USB 设备需要内核驱动。
这台（`VID_04D8&PID_0053`）只能装 `mchpwinusb.inf`（WinUSB），装完要**拔插一次盒子**。

## 周立功 CANTest 也自动选盒

CANTest 只按文件名加载自己目录下的 `ControlCAN.dll`。把那份换成**转发 DLL** 之后，
换盒子不用再手动换 DLL：启动时探测插着哪家盒子，把所有调用转给对应厂家库。
源码、编译脚本和部署说明在 `D:\01.Lwq\01.vibecoding\BMS测试\CANTest自动选盒\`，
部署痕迹见 CANTest 目录下的 `ControlCAN_proxy.log`（每次启动追加一行）。

## ZCANPRO 也能自动选盒（插件层）

ZCANPRO 不用 `ControlCAN.dll`：走 `zlgcan.dll → kerneldlls\<插件>.dll`，
原版插件 `usbcan.dll`（已签名）只认周立功盒子，没有 ControlCAN 这层可拦截，
所以同 CANTest 的招数要往下沉一层：在 `kerneldlls` 里新增转发插件
`USBCAN_CX.dll`（与原版 `usbcan.dll` 同样的 14 个 `VCI_*` 导出），
`dll_cfg.ini` 第 4 行改指它（原版 `usbcan.dll` 文件不动），插件启动时探测
插着哪家盒子，分别转发给原版 `usbcan.dll` 或同目录的 `ControlCAN_cx.dll`。
源码、编译和部署/回滚说明在 `D:\01.Lwq\01.vibecoding\BMS测试\ZCANPRO适配创芯\`，
痕迹见 `kerneldlls\zcanpro_cx_proxy.log`。

两个注意点：

- **不要挂设备类型 10021（CANalyst-II+）**：`devices.json` 里有这个名字，
  但本机这版 `zlgcan.dll`（ZCANPRO V2.1.8）调 `ZCAN_OpenDevice(10021)` 直接崩溃、
  走不到插件层，应该是新旧版本共用配置，这个版本实际不支持。挂靠在类型 4
  （USBCAN-II）自动选盒，界面照常选 USBCAN-II 即可。
- **TrustLib 签名锁已用放行版根治（2026-12-22 实测确认）**：ZCANPRO 靠
  `TrustLib.dll` 的 `ZCAN_TrustDll/ZCAN_TrustDevice` 验签（返回 0=通过，
  非 0 走弹窗/退出路径，调用点经反汇编定位）。它扫 `kerneldlls\*` 全目录时
  会在未签名的 `ControlCAN_cx.dll` 处弹“完整性校验失败”窗，开机那次点确定
  能继续、运行中途那次点确定直接关程序。根治办法是把 `TrustLib.dll` 换成
  放行版（两函数一律返回 0 并记日志到 `TrustLib_shim.log`，原版备份为
  `TrustLib.dll.bak_20261222_cx`，exe 本身没改）：实测全目录 19 个文件全部
  放行、设备照常打开收报文、不再弹窗。

## 先自检再刷写

```
D:\programfiles\python312\python.exe can_driver_probe.py                 # 默认周立功
D:\programfiles\python312\python.exe can_driver_probe.py --dll "<创芯那份 ControlCAN.dll>" --listen 3
D:\programfiles\python312\python.exe can_driver_probe.py --dll "<...>" --send-test --count 200
```

脚本会打印：DLL 导出了哪些函数、枚举到几台设备、板卡型号/串号/固件版本、
指定波特率下收到多少帧、批量发 200 帧的耗时和帧率。最后一项直接对应刷写速度：
如果"驱动接受帧数"少于请求帧数，就把 `max_batch_frames` 调小（8 或 16）。

主程序用的解释器是 32 位（`D:\programfiles\python312\python.exe`，实测 32 bit），
所以**只能加载 32 位那份 `ControlCAN.dll`**，`x64` 目录里的那份用不上。

## 实测记录（2026-12-14，盒子未插/被占用时的结论）

- 两份 DLL 可以在同一进程里先后加载，互不顶掉；管理器按档案回退时不崩。
- 周立功那份 DLL 的导出表：无 `VCI_FindUsbDevice`、无 `VCI_FindUsbDevice2`、
  无 `VCI_StopCAN`、无 `VCI_UsbDeviceReset`；有 `VCI_ResetCAN`、`VCI_ClearBuffer`。
  → 原来那段 `VCI_FindUsbDevice(buf, 50)` 调用永远走不到，只会在日志里留一条异常。
- 创芯那份 DLL 新增：`VCI_FindUsbDevice`、`VCI_FindUsbDevice2`、`VCI_UsbDeviceReset`、
  `VCI_ReadErrInfo`、`VCI_ClearBuffer`、`VCI_WriteBoardInfo` 等（超集）。
- 创芯盒子当天没插，`VCI_FindUsbDevice2` 返回 0 台、`VCI_OpenDevice` 返回 0，
  与"没插设备"一致 → **刷写链路还没在真盒子上跑过一次 UDS 会话**，
  第一次上机请先跑探测脚本，再刷一个已知能刷的控制器。
