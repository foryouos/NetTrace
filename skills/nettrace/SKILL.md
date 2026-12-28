---
name: nettrace
description: 打开并使用 NetTrace 原理图链路透视插件分析 Cadence OrCAD (.DSN)、Altium、KiCad 原理图的对外接口（eDP、MiniDP、USB、串口、网口、Camera、Touch 等），跨页追踪至主控 SoC 的完整信号链路、转换芯片、电源/背光控制、精确 GPIO 编号及 ERC 硬件连接异常诊断。
---

# NetTrace · 原理图链路透视技能

当用户希望查看、分析或审查 `.DSN` 等硬件原理图中的对外接口（如 eDP、MiniDP、USB、Type-C、UART/RS232/RS485 串口、以太网口、Camera、触摸屏、钱箱控制、供电等）、查找 GPIO 控制引脚编号、梳理背光或电源时序，或检查硬件连接错误（极性接反、未接地、单端悬空、引脚冲突）时，激活此技能。

## 核心工作流

1. **打开可视化 WebUI 插件面板**：
   - 优先调用全局 MCP 连接器 `nettrace-app` 的 `open_nettrace` 工具（工具名通常为 `mcp__nettrace-app__open_nettrace`；若使用插件自带连接器则为 `mcp__app__open_nettrace`）并传入可选 `dsn_path` 和 `interface_id`，呈现交互式原理图链路图。面板与左侧栏扩展共享同一个后台引擎：用户在面板拖入文件后解析在后台持续进行，切换到其它对话再切回会自动恢复当前进度或结果。
   - 用户也可以直接将 `.DSN` 文件拖入插件左侧虚线框内自动解析。

2. **自动化跨页链路追踪与 AI 辅助审图**：
   - 调用 `analyze_dsn_interfaces` 获取整板所有对外接口清单、跨页范围、GPIO 控制数与 ERC 告警统计。
   - 调用 `trace_interface_chain` 获取特定接口（如 `EDP`、`MINIDP1`、`USB-C2`、`COM1`）从接口座子经过 ESD 保护、耦合电容/共模电感、桥接转换芯片（如 MIPI→eDP `CS5523`、USB Hub `FE8.1`、USB→UART `CP2102N`、PD 芯片 `RT1715`）、负载开关/LDO/升压芯片、MOSFET 电平转换直至主控 SoC 的完整拓扑。
   - 如需进一步底层网表核查，可直接调用本插件自动集成的 `universal-netlist` 连接器工具（`query_component`、`query_xnet_by_pin`、`query_page`、`run_erc`、`render_page`；WorkBuddy 中通常显示为 `mcp__universal-netlist__<工具名>`）。该连接器为本地 stdio 进程，无授权步骤；若提示未连接，请告知用户检查本机 `universal-netlist` 是否已安装。

3. **面向软件工程师的关键输出规范**：
   - 明确列出每个控制信号的 **SoC GPIO 编号、Ball 脚位号、网络名、有效电平极性**（注意区分单级 NMOS 反相与双级 NMOS 同相电平转换）。
   - 对显示接口明确标注 **屏供电（如 3.3V 负载开关及使能 GPIO）、桥片供电（如 1.8V LDO 及使能 GPIO）、背光供电电压/保险丝/升压芯片、背光使能 `BL_EN` GPIO、背光调光 `PWM` 通道**。
   - 对检出的 **ERC 与连接风险**（差分 P/N 极性反接、ESD 或芯片未接地 `NC`、单端死网 `single_pin`、符号无网表引脚、非标高压复用）给出清晰的软件/硬件排查建议。
