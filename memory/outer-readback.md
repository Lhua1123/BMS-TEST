# 阈值测试「对外验证」全失败（对外 CAN 无报文）

## 现象
阈值测试整批 FAIL；每个等级的检查项里，对内 SysFailSta / ErrTab / 内部 specific 全通过，
只有「对外SysFailSta验证」「外部specific验证」「外部Warning汇总验证」实际值=None。

## 根因（2026-10-30 日志）
- `停止监听CH1, 共收到0条报文`；同场 CH2 收到 258948 条 → 对外通道一帧都没有。
- 对外缓存 dump 为空（`BMS_Msg01 所有信号={}`），与解码/信号名无关。
- 阈值页此前没有「读取对外报文」开关，`ThresholdTestEngine` 恒按 `read_outer=True` 验证；
  对外 CAN 未接线或波特率不符时，每个等级都必然失败（故障码页有该开关，故 87 条故障测试能 PASS）。
- 结论：不是回读逻辑问题，对内回读路径（DBC 名 + 回读配置兜底）工作正常。

## 修法
- `ThresholdTestEngine.read_outer_messages` / `FaultTestEngine.read_outer_messages` 默认 False；
  两个测试页的「读取对外报文（对外验证）」均默认不勾选，需要对外判定时手动勾选。
  start / 单步 / 行内设置·清除前把勾选同步到引擎；勾选但对外通道 Rx=0 时阈值页日志给出 WARNING。
- 修正 CAN 配置日志把 CH1 波特率标到对内通道的问题（通道角色可对调），
  以及 `describe_channel_roles()` 的 `500kk` 重复单位。

## 排查口径
- 对外验证依赖 CH1 真实收到 `BMS_Msg01` / `BMS_Msg15`（硬件 ID 0x18A3F1A1 / 0x18B2F1A1 等）。
- 台架没接对外 CAN 时保持默认（不勾选）；接了但 Rx 仍为 0，先核对 CH1 波特率与接线，而不是查回读代码。

## 关联文件
- `bms_alarm_test/engine/threshold_engine.py`
- `bms_alarm_test/ui/threshold_panel.py`
- `bms_alarm_test/can/can_listener.py`（Rx 计数）、`can_manager.py`（`describe_channel_roles`）
- `tabs/bms_alarm_test_tab.py`（CAN 配置日志）
