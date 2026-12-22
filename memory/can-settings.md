# CAN 配置统一（设备类型 / 通道 / 波特率）

报警测试与固件刷写共用一套 CAN 硬件配置，入口在主窗口右上角「⚙ CAN 设置」（在主题切换按钮左侧）。

## 数据流

- 唯一存储：全局 `Settings`（`bms_alarm_test/config/settings.py`）
  - `can_device_profile`：`can_driver.json` 里的档案名；空串 = 自动识别（按顺序尝试全部档案）
  - `channel1_params.baud_rate` / `channel2_params.baud_rate`：各物理通道波特率
  - `flash_channel`：固件刷写使用 CH1 / CH2
  - `flash_last_dir`：上次选固件的目录（文件对话框初始路径，跨重启记忆）；用 `set_flash_last_dir()` 只落盘、**不发** `_notify_changed()`——发通知会让已连接的固件页误以为 CAN 设置变了而断开连接。目录不存在时回退用户主目录。
  - `inner_channel` / `outer_channel`：报警测试的对内 / 对外角色（仍在报警页「CAN 配置」里分配）
- 批量写入用 `Settings.update_can_settings(profile, {ch: baud}, flash_channel)`：一次落盘、只发一次 `_notify_changed()`，各页面在回调里各自联动。
- 打包后 `settings.json` 必须落在 exe 同目录（`get_app_dir()`）；源码运行为 `bms_alarm_test/config/settings.json`。
  `_MEIPASS` 是临时目录，写在那里退出即丢（见 `Settings._default_config_path`）。

## 后端

- `ZLGAdapterManager(profile_name)`：按选定设备类型筛选 `load_profiles()` 的档案（只留同名档案）；名字找不到回退自动。
  `device_opened` 属性 + `last_error`：区分「没找到盒子/驱动加载失败」与「设备已打开但通道初始化失败」，供界面展示失败原因。
- `CANManager.initialize()` 每次连接/重连都按当前设置重建 `ZLGAdapterManager`（设备类型可热改）；`start()` 把 `last_error` 写进各通道 `CANStatus.last_error`，报警页连接失败可直接显示。
- `flash/_CanConnectWorker`（在 `tabs/flash_tab.py`）：后台线程打开设备，避免「连接中」被 1 秒的打开耗时卡住。

## 界面约定

- 主窗口主题按钮左侧是 `corner_bar`（透明容器），包含 `can_settings_btn`（QPainter 画的齿轮图标 + 文字）+ `theme_btn`。
- `tabs/can_settings_dialog.py`：
  - `CanSettingsDialog`：设备类型 / 通道与波特率 / 固件刷写通道；保存调用 `update_can_settings`
  - `CanChannelRoleDialog`：报警页「CAN 配置」只分配对内/对外角色（两排 CH1/CH2 段选联动，一个选定另一个自动取反），波特率只读展示
- 报警测试页顶部：连接/断开/CAN 配置三个按钮保留，右侧新增状态胶囊（未连接/连接中…/重连中…/已连接 · CH1,CH2/连接失败/不可用），呼吸灯保留。
- 固件刷写页连接区：只有一个 `btn_conn`，四态 `STATE_IDLE/CONNECTING/CONNECTED/FAILED`：
  - 未连接=蓝「● 未连接 · 点击连接」；连接中=浅蓝不可点「● 正在连接…」；已连接=绿「● 已连接 · 点击断开」；连接失败=红描边「● 连接失败 · 点击重试」
  - 下方 `lbl_conn_detail` 显示配置摘要 / 设备信息 / 失败原因；不再弹连接失败 QMessageBox
  - 刷写期间按钮禁用显示「● 已连接 · 刷写中…」
- 设置变化联动：
  - 报警页：设备类型/波特率/角色变化且已连接 → 同步 `reconnect()`；只改刷写通道不重连。
  - 固件页：未连接/失败只刷新摘要；已连接 → 自动断开旧连接并提示重连；刷写中 → 打标记，刷写结束自动断开。

## CAN 盒独占仲裁（`bms_alarm_test/can/device_arbiter.py`）

- 原因：同一进程里 VCI_OpenDevice 会互相顶掉（后开的一方先 VCI_CloseDevice），两个页面同时连会静默破坏前一个连接，甚至打断刷写。
- 连接开始即 `acquire(name, label, release)`；连接失败/断开/清理时 `release(name)`。
- 另一页连接时 `busy_owner(自己)` 非空 → 弹窗确认 → 调对方 `release()`：
  - 报警测试让出：断开并返回 True；正在连接中返回 False。
  - 固件刷写让出：已连接则断开（`_disconnect(note=...)`）返回 True；**刷写中/连接中返回 False**（报警页提示「无法断开」）。
