# BMS测试工具整合版

基于 PyQt5 的 BMS（电池管理系统）测试工具，统一界面集成进制转换、CAN报文解析、L2/L3 BMS寄存器监控与协议配置编辑。

## 功能概览

| Tab | 核心功能 |
|-----|---------|
| **进制转换** | 二进制/八进制/十进制/十六进制/ASCII 互转，一键复制 |
| **CAN报文解析** | CAN ID 解析、数据帧解析、DBC 文件导入解码 |
| **BMS监控(L2/L3)** | 单个监控 Tab，左侧下拉切换 L2/L3 架构，Modbus RTU 轮询、寄存器实时监控、信号物理值解析、控制指令 |
| **报警测试** | 故障码测试、阈值测试、测试报告 |
| **协议核对** | 以 Excel 接收模板为标准，对离线 asc/blf 或实时 ZLG 报文做 ID/DLC/信号可解码自动核对 |
| **固件刷写** | 基于 UDS 的 S19 固件刷写，支持一级板 / 二级板 / 三级板，带安全访问、擦除、下载、校验、重启 |

### CAN 统一设置（报警测试 / 固件刷写共用）

- **入口**：主窗口右上角「⚙ CAN 设置」按钮（在「深色模式 / 浅色模式」按钮左侧）
- **可配置项**：
  - 设备类型：自动识别（按 `can_driver.json` 顺序尝试）、周立功 USBCAN-II、创芯 CANalyst-II 等驱动档案
  - 各物理通道波特率：CH1、CH2 独立选择（10k ~ 1M）
  - 固件刷写通道：CH1 或 CH2
- **报警测试**：「CAN 配置」按钮只保留对内 / 对外通道角色分配（联动切换，波特率不再在这里配），已连接时改设置会自动按新配置重连
- **固件刷写**：连接区只保留**一个状态按钮**——未连接（点击连接）/ 正在连接… / 已连接（点击断开）/ 连接失败（点击重试），失败原因直接显示在按钮下方；不再单独放通道、波特率下拉框，统一读取「CAN 设置」
- **持久化**：保存到 `bms_alarm_test/config/settings.json`（源码运行）或 exe 同目录 `settings.json`（打包运行），重启后沿用；连上后若改设置，固件刷写页会断开旧连接并提示按新配置重连（刷写进行中则等刷写结束后断开）
- **CAN 盒独占**：同一台 CAN 盒不能被两个页面同时连接；后连接的一方会提示先断开另一页（固件刷写进行中时拒绝让出，避免打断刷写）
- **新增代码**：`tabs/can_settings_dialog.py`（统一设置 / 通道角色弹窗）、`bms_alarm_test/can/device_arbiter.py`（进程内独占仲裁）

### 协议核对功能说明

- **判断标准**：内置编辑器生成的接收模板；可从 **DBC 导入** 或 **Excel 导入**，编辑后保存
- **DBC 导入**：默认将文档 ID `&0x1FFFFFFF` 映射为总线 ID（如 `0x98A3FFA1`→`0x18A3FFA1`），界面只展示总线 ID；「必须出现」默认否，由测试范围手改
- **模板编辑**：点「编辑模板…」打开弹窗，改报文 ID/名称/DLC/是否必须；选中报文后可用 Ctrl/Shift 多选删除信号；支持「按实报补齐缺失 ID」；点「应用」才写回主界面，「取消」放弃修改
- **报文来源**：离线 `.asc`/`.blf`/宽松 HEX `.txt`，或 ZLG 通道+波特率实时采集（收在「实时采集 ▾」折叠面板里）
- **核对规则**：协议外 ID、必须报文缺失、非必须报文缺失汇总警告、DLC 不一致、信号位段无法解码（Intel/Motorola 按 DBC 规则）；实报未命中任何协议模板报文、只命中按实报补齐 ID 时判异常
- **结果有效性**：更换模板、日志、来源或实时帧后会提示重新核对，不会沿用旧结果；结果摘要显示「模板命中 X/Y」
- **界面**：顶部三步流程条「① 核对标准 → ② 实报来源 → ③ 开始核对」，下方「核对结果」与「报文明细」左右并列，中间分隔条可拖动调整宽度
- **新增代码**：`protocol_check/` + `tabs/protocol_check_tab.py` + `tabs/protocol_template_dialog.py` + `tabs/protocol_check_ui.py`

### 协议配置功能说明

- **可编辑字段**：地址、起始位、结束位、长度、精度(因子)、偏移、单位
- **自动联动**：起始位、结束位、长度 三值联动（改起始位→自动更新结束位；改结束位→自动更新长度；改长度→自动更新结束位）
- **只读字段**：信号名、类型（自动推断）
- **导入协议**：支持导入新 Excel 协议文件，替换当前协议配置（持久化保存，重启后仍有效）
- **恢复默认**：清除所有用户修改，回到启动时的初始协议配置
- **用户配置存储**：`protocol_user_config.json`，仅保存与默认值不同的字段，L2/L3 分离存储

### 协议配置存储

```
protocol_user_config.json
├── L2
│   └── signals
│       └── SignalName
│           ├── addr: 21
│           ├── bit_start: 0
│           ├── bit_length: 16
│           ├── factor: 0.1
│           ├── offset: -40
│           └── unit: "℃"
└── L3
    └── signals
        └── ...
```

仅记录用户修改过的字段，未修改的字段使用协议默认值。

### 固件刷写功能说明

协议移植自 **BMSBoat v2.0.20** 的 `UDSService` / `FirmwareUpgraderViewModel`，
并用 2024 老版上位机的 `ViewUpData` 交叉核对。

- **支持固件**：S19 / S-record（S1/S2/S3 数据记录），逐行校验和、地址重叠检查
- **控制器架构与 CAN ID**：
  - 一级板 普通模式：`0x7F4 / 0x6F4`，标准帧，固定 ID 244（`0xF4`），不可修改
  - 一级板 工厂模式：`0x700 / 0x600`，控制器 ID=0，权限密码 888
  - 二级板：`0x700+ID / 0x600+ID`，标准帧，ID 1–255
  - 二级板 工厂模式：`0x700 / 0x600`，控制器 ID=0，权限密码 888
  - 三级板：`0x18DD00DF+ID×0x100 / 0x18DDDF00+ID`，扩展帧
  - 三级板没有独立的工厂模式 ID；兜底刷写时把控制器 ID 设为 0，即
    `0x18DD00DF / 0x18DDDF00`
- **一/二级流程**：`10 02 → 27 05/06 → 31 01 FF 01 → 34/36/37 → 31 01 FF 0A → 11 01`
- **三级流程**：`10 03 → 31 01 FF 02 → 10 02 → 27 09/0A → 31 01 FF 00（逐块）→ 34/36/37 → 31 01 F0 01（CRC32）→ 11 01`
- **会话流程**：一/二级直接进入 `10 02` 编程会话；三级板固定先发 `10 03`
- **安全保护**：刷写前二次确认；显示文件地址范围、数据量、CRC32；刷写中禁止断开 CAN；退出时若仍在刷写会拦截并提示
- **CAN 连接**：设备类型 / 通道 / 波特率统一取自右上角「CAN 设置」；连接区只有一个状态按钮（未连接 / 正在连接 / 已连接 / 连接失败），连接过程在后台线程执行不卡界面
- **诊断**：可选显示 TX/RX 原始 CAN 报文；日志写入 `logs/bms_test.log`

> 刷写会先擦除控制器程序。刷写过程中请勿断电；若在擦除/下载阶段中断，
> 控制器可能停留在 Bootloader，必须保持供电并重新完整刷写。
>
> 首次使用建议先用原 BMSBoat 确认目标控制器能正常进入刷写模式，再在本工具上操作。

## 快速开始

```bash
pip install -r requirements.txt
python main.py
```

Windows 用户可直接双击 `run.bat` 静默启动（图形界面无终端窗口）；想完全不闪窗可双击 `run_silent.vbs`。启动报错时改用 `run_debug.bat` 查看控制台输出，日常运行日志见 `logs/bms_test.log`。

## 项目结构

```
BMS测试-整合版/
├── main.py                         # 入口，主窗口与 Tab 管理
├── requirements.txt                # 依赖列表
├── run.bat                         # Windows 快捷启动（静默，无终端窗口）
├── run_silent.vbs                  # 完全无窗口启动（双击此文件日常使用）
├── run_debug.bat                   # 带控制台启动（调试启动失败时用）
├── protocol_user_config.json       # 用户协议配置（L2/L3 分离存储）
│
├── shared/                         # 共享基础模块
│   ├── style.py                   # 统一样式系统（颜色、字体、QSS）
│   ├── modbus_comm.py             # Modbus RTU 串口通信封装
│   ├── modbus_parser.py           # Modbus 协议解析（单帧/批量）
│   ├── excel_parser.py            # Excel 协议文件解析器
│   └── table_style.py             # 全局表格规范：表头/行高/列宽与多选
│
├── tabs/                           # Tab 模块（每个 Tab 独立封装）
│   ├── convert_ascii_tab.py       # 进制转换标签页
│   ├── can_parser_tab.py          # CAN 报文解析标签页
│   ├── bms_monitor_tab.py         # L2/L3 BMS 监控标签页
│   ├── bms_alarm_test_tab.py      # 报警测试标签页
│   ├── protocol_check_tab.py      # 协议核对标签页（三步流程 + 核对结果）
│   ├── protocol_check_ui.py       # 协议核对共用 UI 常量与控件工厂
│   ├── protocol_template_dialog.py# 核对模板编辑弹窗
│   ├── protocol_config_dialog.py  # 协议配置编辑弹窗
│   ├── can_settings_dialog.py     # CAN 统一设置 / 通道角色弹窗
│   └── flash_tab.py               # 固件刷写标签页
│
├── flash/                          # UDS 固件刷写核心
│   ├── s19.py                     # S19/S-record 解析、校验和、连续块合并
│   ├── isotp.py                   # ISO-TP 单帧/多帧/流控/0x78
│   ├── uds.py                     # UDS 服务、安全访问、擦除/下载/校验/重启
│   ├── errors.py                  # 刷写异常类型
│   └── _selftest.py               # 不接硬件的自测
│
├── protocol_check/                 # CAN 协议核对引擎
│   ├── models.py                  # 帧/模板/异常模型
│   ├── excel_template.py          # Excel 接收模板读写
│   ├── log_parser.py              # ASC/BLF/HEX 解析
│   ├── checker.py                 # ID/DLC/信号核对
│   └── zlg_live.py                # ZLG 实时采集（独立开关）
│
├── l2_protocol/                    # L2 协议定义
│   ├── protocol_config.py         # L2 寄存器配置（从 Excel 自动生成）
│   └── *.xlsx                     # L2 原始协议 Excel
│
├── l3_protocol/                    # L3 协议定义
│   ├── protocol_config.py         # L3 寄存器配置（从 Excel 自动生成）
│   └── *.xlsx                     # L3 原始协议 Excel
│
└── convert_ascii/                  # 进制转换与 CAN 解析核心库
    ├── core/
    │   └── converter.py           # ASCII/进制转换核心算法
    ├── bms/
    │   └── bms_formatter.py       # BMS 数据格式化、DBC 解码
    └── gui/
        └── styles.py              # Convert_ASCII 模块独立样式
```

## 架构设计

### 启动流程（主界面先出，重页后台解析后分片构建）

启动先把主界面显示出来，把耗时的数据解析放到后台线程；重页等数据就绪后再在 GUI 线程分片建好：

1. `main()` 初始化 `QApplication`、应用样式、清理过期日志、初始化 CAN 驱动配置
2. `start_preload_tasks()` 启动单个后台线程，按顺序解析：openpyxl → L2/L3 协议配置 Excel → DBC → PID Excel（只做纯数据解析，不创建 QWidget、不碰 sqlite）
3. 显示 `StartupSplash` 进度窗；`MainWindow` 构造期间只同步建轻量页（进制转换 / 报文解析 / 固件刷写），重页（协议核对 / BMS监控 / 报警测试）先放"正在准备中…"加载占位
4. 轻量页就绪即 `showMaximized()` 显示主界面并关闭进度窗（约 0.5 秒内可见）
5. 主界面显示后：离屏预热轻量页；主窗口定时轮询后台任务，就绪一页建一页，建好即替换占位并补做预热。构造过程在关键节点调用 `pump_ui()` 让事件循环转一圈，期间界面可正常操作
6. 全部重页就绪后进入常规使用

关键约束：

- 延迟建页清单见 `main.DEFERRED_TAB_TASKS`（每页列出依赖的后台任务）；其余页启动时同步建好
- 后台解析结果缓存在 `shared/startup_preload.py`，GUI 建页用 `get_preloaded()` 取；取不到（未完成/失败/单独使用页面）时按原路径同步加载兜底
- 某页构建失败只让该页显示错误占位（含「重新加载本页」重试），其它页不受影响；重试走延迟建页流程
- 建页中途关闭窗口时，`shared/ui_pump.py` 的 `BuildAborted` 中止剩余构建（继承 `BaseException`，不会被构造里的 `except Exception` 吞掉）
- 预热用 `grab()` 离屏绘制，**全程不改变 currentIndex**，用户看不到任何自动翻页
- 启动进度窗仍保留：轻量页同步建完前需要可见反馈，否则会被误判成"点了没反应"而强杀

### Tab 隔离原则

每个标签页都是**完全独立**的 `QWidget` 子类：

- **类隔离**：独立类，无继承关系，互不引用
- **状态隔离**：在 `__init__` 中实例化自己的业务对象，不共享实例
- **样式隔离**：统一从 `shared/style.py` 导入 `COLORS`/`FONTS`，不依赖全局样式副作用
- **关闭隔离**：`main.py` 的 `closeEvent` 只对需要清理资源的 Tab 调用清理方法

### 新增 Tab 步骤

1. 在 `tabs/` 下创建新文件，如 `tabs/my_feature_tab.py`
2. 实现继承 `QWidget` 的类，在 `__init__` 中完成所有 UI 和业务初始化
3. 在 `main.py` 中加一个工厂函数并登记到 `TAB_SPECS`：
   ```python
   def _make_tab_my_feature():
       from tabs.my_feature_tab import MyFeatureTab
       return MyFeatureTab()

   TAB_SPECS = [
       # ...
       ("my_feature", "我的功能", _make_tab_my_feature),
   ]
   ```
   导入写在工厂函数内部，页签栏由 `MainWindow` 按 `TAB_SPECS` 统一排定；
   新页默认在启动阶段同步建好；若是耗时重页，把它加入 `DEFERRED_TAB_TASKS`
   并声明依赖的后台任务即可，无需改动其它 Tab。
4. **不需要修改任何现有 Tab 的代码**

### 开发约束

| 约定 | 说明 |
|------|------|
| 禁止模块级全局单例 | 所有业务对象在 `__init__` 中实例化 |
| 禁止跨 Tab 直接调用 | 通过信号/槽或主窗口转发通信 |
| 样式统一导入 | 使用 `COLORS`、`FONTS` 常量 |
| 串口资源独占 | 每个 Tab 独立实例化 `ModbusComm` |
| 清理逻辑自主负责 | 持有线程/定时器/串口的 Tab 自行实现 `cleanup()` |

## 核心模块说明

### BMS 监控 (`bms_monitor_tab.py`)

- 单个 Tab 支持 L2/L3 两种架构，左侧"架构类型"下拉即时切换（自动断开连接、重载协议、重建信号表格）
- Modbus RTU 轮询采集寄存器数据，自动解析为物理值
- 寄存器视图：9 个寄存器/行，可拖拽调整上下比例（QSplitter）
- 信号名列左对齐，其余列居中（自定义 Delegate 绘制）
- 支持控制指令下发

### 协议配置 (`protocol_config_dialog.py`)

- 弹窗式编辑，占屏幕 65%，支持最大化
- **9列表格展示**：信号名、地址、起始位、结束位、长度、精度、偏移、单位、类型
- 按地址升序排列，所有列居中对齐
- 修改过的单元格高亮显示（`#dbeafe`）
- 支持 Excel 协议文件导入，替换当前协议配置（持久化保存）
- 点击"恢复默认"清除所有用户修改，回到初始协议配置

### 协议配置存储

```
protocol_user_config.json
├── L2
│   └── signals
│       └── SignalName
│           ├── addr: 21
│           ├── bit_start: 0
│           ├── bit_length: 16
│           ├── factor: 0.1
│           ├── offset: -40
│           └── unit: "℃"
└── L3
    └── signals
        └── ...
```

L2/L3 配置分离存储，仅记录用户修改过的字段，未修改的字段使用协议默认值。

## Git 提交规范

- `feat:` 新功能
- `fix:` 修复 bug
- `style:` 样式调整
- `refactor:` 重构
- `docs:` 文档更新
