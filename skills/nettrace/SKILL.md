---
name: nettrace
description: 打开并使用 NetTrace 原理图链路透视插件分析 Cadence OrCAD (.DSN)、Altium、KiCad 原理图的对外接口（eDP、MiniDP、USB、串口、网口、Camera、Touch、WiFi/蓝牙、GPS 定位、NFC 等，射频天线自动归并到对应无线功能模块），跨页追踪至主控 SoC 的完整信号链路、转换芯片、电源/背光控制、精确 GPIO 编号及 ERC 硬件连接异常诊断；内置 BSP 工程师 Agent 角色，按驱动调试视角给出特别注意事项、关联关系与 bring-up 顺序。
---

# NetTrace · 原理图链路透视技能

当用户希望查看、分析或审查 `.DSN` 等硬件原理图中的对外接口（如 eDP、MiniDP、USB、Type-C、UART/RS232/RS485 串口、以太网口、Camera、触摸屏、钱箱控制、供电等）、查找 GPIO 控制引脚编号、梳理背光或电源时序，或检查硬件连接错误（极性接反、未接地、单端悬空、引脚冲突）时，激活此技能。

## 核心工作流

1. **打开可视化 WebUI 插件面板**：
   - 优先调用全局 MCP 连接器 `nettrace-app` 的 `open_nettrace` 工具（工具名通常为 `mcp__nettrace-app__open_nettrace`；若使用插件自带连接器则为 `mcp__app__open_nettrace`）并传入可选 `dsn_path` 和 `interface_id`，呈现交互式原理图链路图。面板与左侧栏扩展共享同一个后台引擎：用户在面板拖入文件后解析在后台持续进行，切换到其它对话再切回会自动恢复当前进度或结果。
   - 用户也可以直接将 `.DSN` 文件拖入插件左侧虚线框内自动解析。

2. **自动化跨页链路追踪与 AI 辅助审图**：
   - 调用 `analyze_dsn_interfaces` 获取整板所有对外接口清单、跨页范围、GPIO 控制数与 ERC 告警统计（射频天线座已按服务的芯片自动归并为 WiFi/蓝牙、GPS 定位、NFC 功能项；其 `lanes` 为模块至天线座的射频馈电，`upstreamLanes` 为模块与 SoC 的主控/通信/控制链路）。
   - 调用 `trace_interface_chain` 获取特定接口（如 `EDP`、`MINIDP1`、`USB-C2`、`COM1`）从接口座子经过 ESD 保护、耦合电容/共模电感、桥接转换芯片（如 MIPI→eDP `CS5523`、USB Hub `FE8.1`、USB→UART `CP2102N`、PD 芯片 `RT1715`）、负载开关/LDO/升压芯片、MOSFET 电平转换直至主控 SoC 的完整拓扑。
   - 如需进一步底层网表核查，可直接调用本插件自动集成的 `universal-netlist` 连接器工具（`query_component`、`query_xnet_by_pin`、`query_page`、`run_erc`、`render_page`；WorkBuddy 中通常显示为 `mcp__universal-netlist__<工具名>`）。该连接器为本地 stdio 进程，无授权步骤；若提示未连接，请告知用户检查本机 `universal-netlist` 是否已安装。
   - **BSP 工程师 Agent（驱动调试视角，必做）**：调用 `bsp_engineer_review`（参数 `dsn_path` + `interface_id`）让插件内置的「BSP 工程师 Agent」角色输出审图结论；或在 `open_nettrace` 中传 `agent="bsp"` 直接在 WebUI 打开右侧审图面板。AI 分析原理图时应以该角色的输出为主线回答问题，内容包含：
     - **特别注意的 PIN 脚 / 功能**（分 `关键 / 注意 / 提示` 三级）：每条含影响与具体 BSP 动作（pinctrl 复用、有效电平、`#` 后缀关断脚注意、regulator-fixed/dts 建模、量测验证方法）。
     - **驱动视角关联关系**：`SoC 脚 (Ball) --经 转换/电平转换电路--> 器件引脚`，标注角色（芯片使能 / 复位 / 中断 / 模式选择 / 配置总线 / 供电使能等）、是否功能脚复用为 GPIO、是否低有效。
     - **Bring-up 调试顺序**：供电 → 时钟/复位 → 使能/模式 → pinmux → 控制器 → 桥片/PHY → 中断 → 功能验证，每步附验证命令与验收点。
     - **驱动栈与自检清单**：SoC 控制器（如 GMAC、eDP/DP TX、UARTn、SPIMn、USB）与中间芯片各自对应的 Linux 驱动、以及可勾选的验收清单。
     面板内点击「特别注意」卡片会同时高亮画布上对应 lane 与器件；回答时优先引用 Agent 给出的分级结论与动作，不要只罗列网络名。
   - **历史二次查看与二次确认（必须）**：用户从顶栏「更换文件」旁的「历史记录 ▾」下拉重新打开既往原理图时，先按缓存加载（`app_load_dsn`），随后**必须调用 `bsp_verify_history`（参数 `dsn_path` + `interface_id`）**让 BSP 工程师 Agent 对历史数据做二次确认：从缓存网表重新解析链路，逐项比对控制脚、转换芯片、接口/上游链路、ERC 与特别注意项；一致则给出「二次确认通过」结论，发现差异则以最新结果刷新当前视图并在回答中说明变化。不得仅凭旧缓存直接下结论。

3. **插件更新检查（方案 A）**：
   - 当用户问「插件有没有新版本 / 是否需要更新」时，调用 `app_check_update`（只读 `git fetch`，30 分钟缓存；`force=true` 强制检查），并汇报落后提交数、工作区是否干净、运行缓存同步状态。
   - **必须在用户明确确认后**才可调用 `app_apply_update`（仅执行 `git pull --ff-only origin main` 并同步运行缓存；工作区脏时拒绝）；禁止擅自拉取或重启后台服务。
   - 其它平台（DeepSeek Harness / Cursor / Codex / Antigravity）使用 `python platforms/install.py --check-update` 与 `--apply-update --yes`，详见 `docs/CROSS_PLATFORM.md`。

4. **面向软件工程师的关键输出规范**：
   - 明确列出每个控制信号的 **SoC GPIO 编号、Ball 脚位号、网络名、有效电平极性**（注意区分单级 NMOS 反相与双级 NMOS 同相电平转换）。
   - 对显示接口明确标注 **屏供电（如 3.3V 负载开关及使能 GPIO）、桥片供电（如 1.8V LDO 及使能 GPIO）、背光供电电压/保险丝/升压芯片、背光使能 `BL_EN` GPIO、背光调光 `PWM` 通道**。
   - 对检出的 **ERC 与连接风险**（差分 P/N 极性反接、ESD 或芯片未接地 `NC`、单端死网 `single_pin`、符号无网表引脚、非标高压复用）给出清晰的软件/硬件排查建议。

## 标签与 GPIO 编号规则

- 引脚功能胶囊与标签严格按实际追踪落点判定（桥片型号与引脚角色 + SoC 复用功能 + 接口类型），显示器的 `EDP_TX*` 等高速线不会误判为串口；MiniDP 定制串口仅在引脚网络确实进入 RS232/UART 收发芯片（如 SP3243）时识别。
- 左下角「主控控制引脚映射」统一显示标准 GPIO 编号（如 `GPIO2_B0`，对应 Linux 全局编号 `#72`）及 Ball 坐标与角色；JCOM 类多通道串口按收发芯片内部通道配对隔离（`DIN↔DOUT`、`RIN↔ROUT`），共享收发芯片的不同 COM 口互不串扰。
