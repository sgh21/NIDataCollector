# LoadPlatformMotionControl

Windows 上位机，用于通过 ZMotion ECI3428 控制三轴负载平台。正式界面包含三轴
CSP 位置运动、单轴恒力矩 CST、实时遥测、EtherCAT 自动准备，以及工作坐标检查点和
恢复联锁。

## 硬件与网络

- 控制器：ECI3428，默认地址 `192.168.0.11`
- PC 有线网卡：建议使用 `192.168.0.14/24`
- 伺服：3 台 Inovance SV630NS2R8I
- 轴映射：轴 0/X、轴 1/Y、轴 2/Z
- 比例：X/Y `2000 counts/mm`，Z `4000 counts/mm`
- 电机额定转矩：`1.27 N·m`

完整机器参数位于 `config/machine.toml`。

## 环境与启动

要求 Windows x64、64 位 Python 3.11 和 Tk。推荐使用 Conda：

```powershell
conda env create -f environment.yml
conda activate lpmc
python run_ui.py
```

也可以在可编辑安装后运行 `lpmc-ui`。程序从仓库内
`vendor/zmotion/windows/x64/` 加载 `zauxdll.dll` 和 `zmotion.dll`，不会把厂商
DLL 安装到系统目录。

## 正式功能

- 连接后检查控制器身份，并按需在三轴禁能、`WDOG=0` 条件下准备 EtherCAT。
- 三轴相对/绝对位置运动，逐轴换算毫米、速度和加减速度。
- 单轴恒力矩 CST，包含命令链回读、平滑升矩/卸矩、位移/速度/实际转矩保护。
- X/Y/Z 实际转矩、绝对 MPOS、MPOS 估算速度和滤波加速度实时显示。
- 三轴工作原点、掉电前坐标恢复、中断运动坐标采用和工作坐标偏移恢复。

工作坐标状态保存在 Git 忽略的
`backups/runtime/coordinate_state.json`，同时维护上一版备份。不要把这两个文件当作
普通缓存删除；它们用于判断坐标连续性。控制器或驱动器真实掉电后，不得仅凭旧偏移
恢复机械位置，必须根据现场条件重新回零或设置工作原点。

## 安全边界

- 软件不是安全 PLC，也不能替代急停、硬限位、抱闸和机械防坠。
- 未确认限位、急停、轴方向和平台周围安全前，不得使能或运动。
- Z 轴进入 CST 前必须确认支撑、抱闸和防坠条件。
- 电机估算转矩不等于平台末端实际作用力；精确恒力需要外部力传感器闭环。
- 正式 UI 之外不要同时运行 ZDevelop 或其他写控制器客户端。

## 生产代码结构

```text
run_ui.py                 正式入口
config/machine.toml       机器与安全参数
src/lpmc/ui.py            正式界面和联锁编排
src/lpmc/position_task.py 受保护 CSP 位置任务
src/lpmc/torque_task.py   受保护恒力矩 CST 任务
src/lpmc/coordinates.py   工作坐标检查点
src/lpmc/ethercat.py      EtherCAT 准备流程
src/lpmc/controller.py    控制器领域接口
src/lpmc/native.py        厂商 x64 DLL 绑定
src/lpmc/realtime.py      实时遥测
```

清理前的测试、例程、调试 UI、手册和实机调试记录保存在 Git 标签
`pre-minimal-refactor-20260821` 中。
