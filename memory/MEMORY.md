# 项目记忆索引

> 详细主题见各文件；本文件只做入口，保持精简。

## 用户偏好

- **永远用中文回答用户**：所有回复、解释、总结一律用中文（代码、命令、文件路径、标识符保持原样）。

## 主题

- [报警测试 SysFailSta 读取问题](alarm-sysfailsta.md) — 根因/修法/遗留 CAN ID 不匹配、通道配置、验证方式
- [阈值测试触发/解除协议](threshold-protocol.md) — DAPP_ThresholdSet 5帧布局、Mode=1、帧间隔、触发/解除同侧规则
- [阈值测试对外验证全失败](outer-readback.md) — 对外CH无报文、阈值页缺对外回读开关、CH1 Rx=0 排查口径
- [界面样式](ui-style.md) — 表格行内按钮被 item 内边距裁切、分割器上下贴死的根因与修法；按钮行自适应宽度；两测试页以阈值页为基准统一
- [CAN 配置统一](can-settings.md) — 右上角「CAN 设置」统一设备类型/波特率/刷写通道；报警页只留通道角色；固件页单一状态按钮；CAN 盒独占仲裁
- [CAN 盒兼容（第二台盒子）](../docs/can-driver-compat.md) — 创芯 CANalyst-II 与周立功的四处差异、can_driver.json 档案、can_driver_probe.py 自检
- ZCANPRO 适配创芯说明在 LifeOS：`D:\01.Lwq\04.Study\LifeOS\03-工作\鱼腾东BMS\ZCANPRO适配创芯说明.md`（GitHub `Lhua1123/Study` 仓库同路径，2026-12-22 提交 69c6975；换电脑重装 ZCANPRO 时直接读那份部署/回滚）
