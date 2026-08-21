# LoadPlatformMotionControl 项目说明

## 协作规则

- 每次任务开始前先阅读本文件。
- 任何代码、依赖环境或设备配置修改前，先给出完整方案并等待用户确认；用户明确授权
  直接执行时除外。
- 不连接或写入实际设备，除非用户明确要求并确认现场安全条件。
- 每次任务结束报告 token 消耗；接口无法提供精确统计时必须明确说明。
- 每次任务结束询问是否把本轮新认知加入本文件。
- 厂商 DLL 必须保存在项目 `vendor/` 内，不依赖全局路径。
- 下载第三方或厂家文件时，记录来源、原始文件名、保存位置、架构、版本和 SHA-256。

## 当前硬件事实

- 控制器：ZMotion ECI3428，IP `192.168.0.11`，已知固件 `20170813`。
- PC 有线网卡基准：`192.168.0.14/24`。
- 三台驱动器：Inovance SV630NS2R8I，EtherCAT 轴 0/1/2 对应 X/Y/Z。
- 轴正方向：轴 0/X+、轴 1/Y+、轴 2/Z+。
- `UNITS=1`；X/Y `2000 counts/mm`，Z `4000 counts/mm`。
- 三轴 `0x6091:02=10000`，即每电机转的外部位置指令计数为 10000。
- 三个电机额定转矩均为 `1.27 N·m`。
- EtherCAT 固定槽位 0，节点身份和映射以 `config/machine.toml` 为准；正常位置模式为
  `ATYPE=65`、`DRIVE_PROFILE=30`。

## 正式运行结构

- 唯一入口：`run_ui.py` / `lpmc-ui`。
- `ui.py`：正式 Tk UI、联锁和任务编排。
- `position_task.py`：单轴受保护 CSP 位置任务。
- `torque_task.py`：单轴恒力矩 CST 状态机。
- `coordinates.py`：工作坐标检查点、运动标记、坐标连续性和偏移恢复。
- `ethercat.py`：三轴禁能和 `WDOG=0` 条件下的 EtherCAT 幂等准备。
- `controller.py` / `native.py`：领域接口和仓库内 x64 厂商 DLL 绑定。
- `realtime.py`：50 Hz 遥测；显示速度由 MPOS 窗口估算，安全守护仍读取原始反馈。

清理前的测试、例程、调试 UI、厂家手册和开发记录位于 Git 标签
`pre-minimal-refactor-20260821`。当前 HEAD 只维护正式运行主线。

## 坐标状态

- Git 忽略的 `backups/runtime/coordinate_state.json` 和 `.bak` 是安全相关运行状态，
  不是普通临时文件。
- 运动命令下发前先持久化 `motion_in_progress`；三轴安全静止并通过稳定检查后才保存
  `stable`。
- 控制器/驱动器未掉电时，可按保存的 `DPOS-drive_actual` 和
  `MPOS-drive_actual` 偏移重建工作坐标连续性。
- 若控制器或任一驱动器真实掉电、重启或机械位置可能滑移，禁止仅凭旧偏移恢复；必须
  机械回零或重新设置工作原点。

## 安全约束

- 未确认急停、正负限位、原点、驱动报警、抱闸和机械行程前，不允许使能或运动。
- 位置运动保留单次位移、速度、加减速度、实际转矩、保持时间和显式软边界保护。
- CST 保留命令链回读、驱动内部速度限制、PC 速度/位移/实际转矩保护，以及所有退出
  路径的力矩清零、轴禁能、`WDOG=0` 和原 CSP/SDO 配置恢复。
- Z 轴 CST 必须显式确认机械支撑、抱闸和防坠条件。
- 电机估算转矩不等于末端作用力；精确恒力需要结合传动参数和外部力传感器闭环。
- 同一时间只允许一个写控制器客户端；正式 UI 运行时关闭 ZDevelop 等其他客户端。

## 厂商运行库

- `vendor/zmotion/windows/x64/zauxdll.dll`：版本 `2.1.1.0`，SHA-256
  `D61011B39E0CDB79BB4C89AE497844E27871B993CC1B408E5A12E428063883F5`。
- `vendor/zmotion/windows/x64/zmotion.dll`：版本 `4.8.6.64`，SHA-256
  `A6938DEDC08352F749C1E551B2945D0BD9EDE5647D9FBF9B6824A593BC9DE4FE`。
- DLL 来源和加载方式见 `vendor/zmotion/SOURCE.md`。
