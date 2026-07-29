# LoadPlatformMotionControl

三轴运动平台的 Python SDK 与安全调试界面。PC 通过普通 Ethernet 连接
ZMotion ECI3428，ECI3428 作为 EtherCAT 主站控制三台汇川 SV630NS2R8I。

## 当前已确认配置

- 控制器：ECI3428，`192.168.0.11`，固件 `20170813`。
- 正常运行配置为三个 EtherCAT 节点 Operational，映射为轴 0/1/2，`ATYPE=65`、
  `AXIS_ADDRESS=1/2/3`、`DRIVE_PROFILE=30`。现场确认这些在线设置在整机断电后需要
  重新建立，因此控制型连接会按下述安全流程自动恢复，而不再依赖手工输入 ZDevelop 命令。
- 轴映射：轴 0 正向 = X+，轴 1 正向 = Y+，轴 2 正向 = Z+。
- 三个电机额定转矩均为 `1.27 N·m`。
- 实测三轴位置比例：`1000 counts = 0.5 mm`，即 `2000 counts/mm`。
- 控制器 `UNITS` 保持为 1；毫米换算在 Python 层完成，避免改变已有坐标与限位语义。

上述值保存在 [`config/machine.toml`](config/machine.toml)。在建立回零点之前，
UI 中的“绝对毫米位置”只是控制器坐标除以 2000，并非机械绝对坐标。

## 环境与启动

```powershell
conda env create -f environment.yml
conda activate lpmc
python run_ui.py
```

也可以在可编辑安装后运行 `lpmc-ui`。厂家 x64 DLL 固定从
`vendor/zmotion/windows/x64/` 加载，不写入 Conda 或 Windows 全局目录。

## UI 功能

- 控制型连接会先检查 EtherCAT 是否已经完整就绪；就绪时零写入继续，否则只在
  `WDOG=0` 且三轴全部禁能时执行停止、扫描、精确节点身份校验、固定轴映射和总线启动。
  该流程不会开启 WDOG、使能轴、清零坐标、运动或修改驱动器 SDO/UNITS。节点数量、
  身份或状态不符时连接失败并保持安全状态。旧 ECI3428 固件对 `SLOT_*` 返回
  `ZAux_DirectCommand` 错误 3205，因此三条固定生命周期命令使用手册规定的缓冲
  `ZAux_Execute`，且扫描只触发一次后转为只读轮询。
- 位置控制支持相对/绝对方式，以及 `counts`/`mm` 两种输入。相对模式使用明确的
  X±/Y±/Z± 按钮且不要求绝对软边界；绝对模式要求确认 DPOS 坐标基准和软件边界，
  实际位移在任务预检读取最新 DPOS 后计算。
- 切换位置单位时，步幅/目标、速度、加速度、减速度和绝对边界会同步换算；切换
  力矩单位或保护单位时，目标力矩及位移/速度保护值也会同步换算。空边界保持为空，
  任一字段非法时整组切换被拒绝，不会把同一字符串重新解释成另一单位。
- 位置与力矩分别在各自输入面板下解锁；切换轴、切换位置模式或断开连接会重新锁定。
  停止、力矩归零和三轴软件安全停止始终不要求解锁。
- 每次位置运动使用受保护 CSP 任务：预检、力矩监视、位移监视、超时、停止、
  去使能、`WDOG=0` 和参数恢复。
- 力矩目标支持 `%` 和 `N·m`；按 `1.27 N·m` 额定值转换。
- CST 的目标是电机转矩而不是位移或速度；最大速度字段只是驱动器和 PC 两侧的限速。
  实机已确认 X 轴 10% 命令的 `DAC/0x6071/0x6077` 均跟随，但反馈位移只有约
  `0.095 mm`，说明该转矩接近丝杠预紧/静摩擦的起动门槛，不是命令链未输出。
- 力矩任务进入 CST 前快照配置，先用 1% 或更低的探测命令核对 ECI3428 `DAC` 与
  SV630N 目标转矩 `0x6071`；目标对象不跟随时禁止继续升高力矩并执行完整清理。
  验证通过后按限定斜率的 S 曲线升到用户目标；只有目标 `DAC` 与 `0x6071` 连续确认
  到达后才开始保持计时。保持阶段维持恒定的目标电机转矩命令，不再根据速度自动减矩。
  保持到时后按独立卸矩速率平滑降到零；用户停止、超位移、超速度、超实际力矩、报警或
  模式异常则立即进入安全清理。任务始终监控 `0x6077`、`MPOS`、`MSPEED`、驱动报警和
  模式，退出时清零、去使能、关闭 WDOG，并恢复原 CSP/SDO 配置。
- 力矩面板只填写物理最大速度，不再暴露 `0x607F` 原始值。程序基于已确认的
  `10000 command counts/电机转` 自动计算 SV630N `0x2007:14/15` rpm 限制与
  `0x607F`，写后回读，任务退出时恢复原值。当前 `1 mm/s = 2000 counts/s`
  对应 `12 rpm` 和 `0x607F=209715`。
- UI 以 2×2 Canvas 同时绘制 XYZ 实际力矩、编码器绝对位置、反馈速度和反馈加速度，
  单位分别为 N·m、mm、mm/s 和 mm/s²。位置始终直接按 `MPOS / counts_per_mm`
  绘制；启动新任务不会清空历史或重设零点，手动“清空曲线”也只清除显示历史。
  旧 ECI3428 的瞬时 `MSPEED` 在静止时可能以量化值正负跳变，因此原始值只保留用于
  诊断，不再直接绘图。显示速度由约 0.2 s 的绝对 `MPOS` 滚动窗口估算并低通滤波；
  窗口内位置波动不超过 2 counts（当前为 0.001 mm）时速度和加速度归零。显示加速度
  从滤波速度按真实帧间隔差分并再次低通滤波。该处理只影响曲线显示，不修改位置或
  力矩任务使用的原始反馈和硬速度保护。
  采样线程目标 50 Hz，绘制约 30 FPS，使用 Tk Canvas 环形缓冲区，不依赖
  Matplotlib。界面同时显示帧号、读取耗时、
  `%` 和驱动器原始 `‰`；读取失败或数据停滞会明确报错，不再把旧直线当成有效零值。
  守护任务运行时，任务轴直接复用状态机已读取的 `0x6077`，其余轴使用
  `ZAux_BusCmd_GetDriveTorque`；界面会明确标注来源，避免快速接口持续返回 0 时掩盖
  任务轴的真实转矩变化。禁能且静止时三个原始值持续为 `0‰`，曲线保持水平属于正常反馈。

正式 UI 的力矩调试默认值保存在 `machine.toml`：目标 `20%`（`0.254 N·m`）、
实际力矩保护 `50%`、S 曲线最大升矩速率 `5%/s`、卸矩速率 `100%/s`、目标保持 `8 s`、
最大位移 `5 mm`、硬速度保护 `20 mm/s`。这些只是基于
X 轴 10% 实机结果制定的调试起点，不是已认证的设备安全参数；
程序硬上限仍独立保持为目标/实际力矩 `100%`、位移 `50 mm`、速度 `20 mm/s`、
目标保持时间 `30 s`，单段升矩/卸矩曲线最长 `30 s`。

恒力矩任务是约 50 Hz 的 PC 侧守护逻辑，不是驱动器内部安全功能。恒定电机转矩不等于
恒定末端作用力；弹簧只能缓和接触后的力变化，未接触或外载不足时轴仍可能持续加速。
急停、驱动器限速、PC 硬阈值、机械限位和 Z 轴防坠仍必须保留。要实现真实恒力加载，
应读取末端力传感器并建立外环，当前恒力矩模式只用于前期调试。

## 单位换算

```python
from lpmc.conversion import (
    counts_to_mm,
    mm_to_counts,
    torque_nm_to_per_mille,
    torque_per_mille_to_nm,
)

assert counts_to_mm(1000, 2000) == 0.5
assert mm_to_counts(0.5, 2000) == 1000
assert torque_per_mille_to_nm(100, 1.27) == 0.127  # 10%
assert torque_nm_to_per_mille(0.127, 1.27) == 100
```

SV630N/ZMotion 力矩接口以额定转矩千分比表示：`1000‰ = 100% = 1.27 N·m`。
正负号表示力矩方向。

## 独立例程

- `examples/01_read_status.py`：连接、三节点和三轴只读诊断。
- `examples/02_position_move.py`：按原始 counts 执行受保护绝对位置运动。
- `examples/03_read_torque.py`：读取 X/Y/Z 实际力矩并输出 ‰、% 和 N·m。
- `examples/04_torque_mode.py`：使用完整安全状态机执行单轴恒力矩 CST 任务。
- `examples/07_move_physical.py`：按毫米执行受保护相对/绝对位置运动。
- `examples/05_backup_readonly.py`：保存只读 JSON 状态快照。
- `examples/06_identify_axis.py`：保留的轴方向辨识工具。

写操作例程 02/04/06/07 在连接后使用与 UI 相同的自动 EtherCAT 准备流程，并要求
显式 `--arm` 口令。只读例程 01/03/05 保持严格只读，不会自动扫描、映射或启动总线。
查看参数：

```powershell
python examples/03_read_torque.py --help
python examples/04_torque_mode.py --help
python examples/07_move_physical.py --help
```

## 代码结构

```text
src/lpmc/native.py                 ctypes 与仓库内 x64 DLL
src/lpmc/controller.py             类型化连接、诊断、位置、SDO 和力矩 API
src/lpmc/ethercat.py               禁能、幂等的 EtherCAT 自动准备状态机
src/lpmc/conversion.py             counts/mm、转速/0x607F 与 ‰/%/N·m 换算
src/lpmc/ui_units.py               UI 输入字段的原子单位同步换算
src/lpmc/commissioning.py          受保护 CSP 位置任务
src/lpmc/torque_commissioning.py   受保护 CST 力矩状态机
src/lpmc/realtime.py               50 Hz 三轴力矩/运动遥测与加速度估算
src/lpmc/ui.py                     Tkinter 2×2 Canvas 调试界面
config/machine.toml                已确认机器配置
```

## 安全边界

- PC 侧保护不是安全等级功能，不能代替急停、硬限位、抱闸、防坠和机械保护。
- Z 轴进入力矩模式前必须具备机械支撑/防坠；UI 会二次确认，但这不构成保证。
- 电机转矩不是平台轴向力。当前只实现百分比与电机转矩 N·m 的换算。
- 后续轴向力需要丝杠导程、传动比、效率、摩擦、重力方向和外部测力标定；精确
  恒力应使用力传感器闭环。
- 运行本 UI 时不要让 ZDevelop 或其他客户端同时下发写命令。

API 语义以 `doc/ZMotion PC函数库编程手册 V2.1.4.pdf` 为基准，厂家例程只作参考。
