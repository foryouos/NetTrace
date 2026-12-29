# NetTrace · 原理图链路透视插件

**NetTrace** 是一款专为软件与硬件工程师打造的原理图跨页链路透视插件，自动集成开源 [universal-netlist](https://github.com/IntelligentElectron/universal-netlist) MCP 服务（若本地已安装则直接零配置复用，未安装时自动拉取安装）。

## 核心功能
- **拖拽即用**：支持直接将 Cadence OrCAD (`.DSN`)、Altium (`.PrjPcb`)、KiCad 原理图文件拖入插件左侧功能区解析。
- **全对外接口自动识别**：自动识别并列出 eDP、MiniDP、USB Type-C、USB 2.0/3.0、RS232/UART 串口、千兆网口 (LAN)、MIPI CSI 摄像头、电容触摸屏、钱箱控制、音频与电源接口；射频天线座（ANT1/ANT2、GPS_ANT、NFC_ANT 等）不再作为孤立天线罗列，自动按所服务的模块归并为 **WiFi/蓝牙、GPS 定位、NFC 近场通信** 功能项——左侧追踪模块到 SoC 的通信/控制/供电链路（含 BSP 引脚复用审图），右侧呈现射频馈电匹配网络至天线前端。
- **跨页全链路穿透至 SoC**：自动穿过耦合电容、共模电感、ESD 防护阵列、转换/桥接芯片（如 `CS5523` MIPI→eDP、`FE8.1` USB Hub、`CP2102N`、`SP3243`、`AN8801RIN`、`RT1715`、`AM84B`）、负载开关/LDO/升压芯片及双级 MOSFET 电平转换电路，直至主控 SoC。
- **软件工程师视角标注**：清晰标注每一个控制引脚的 **GPIO 编号、SoC Ball 脚位、背光供电电压/使能 `BL_EN`/调光 `PWM`**。
- **自动化 ERC 与硬件错误标注**：自动检出并高亮差分信号极性反接、ESD/芯片未接地 (`NC`)、单端悬空死网 (`single_pin`)、原理图符号无网表引脚及非标高压复用风险。
- **BSP 工程师 Agent（驱动调试视角）**：内置 `bsp-engineer` 角色，可按接口输出「关键 / 注意 / 提示」三级特别注意 PIN 脚与功能（含影响与 BSP 动作）、`SoC 脚 → 转换/电平转换电路 → 器件引脚` 的驱动关联关系、Bring-up 顺序（供电 → 时钟 → 使能 → pinmux → 控制器 → 桥片 → 中断 → 验证）、驱动栈与自检清单；WebUI 右侧面板可一键展开，AI 侧可调用 `bsp_engineer_review` 工具或 `open_nettrace(agent="bsp")`。
- **拟真接口面板与引脚映射**：接口卡片与画布端子按真实物理连接器绘制（RJ45 / Type-C / USB-A / MiniDP / FPC / DB9 / DC 等），顶边扩展 `Z-72` 把链路信号按真实针号映射到物理针位并同色点亮。
- **转换芯片控件与引脚短标注**：放大中间转换芯片卡片，按芯片分组把上游与接口侧信号线逐条连到芯片左右引脚，并在接口端与芯片端标注 ≤5 字引脚含义（供电、高速数据、AUX通道、配置总线、背光使能、热插拔、中断等）。
- **历史记录与 Agent 二次确认**：首次进入页面时右侧直接呈现「历史上传记录」面板；进入后顶栏「更换文件」旁的「历史记录 ▾」下拉同样可查看历史原理图（时间、大小、缓存状态），点击即可二次查看；加载缓存后 BSP 工程师 Agent 自动从缓存网表重新解析并逐项比对首次结论，一致则确认准确无误，有差异则刷新视图并列出变化。

## 在 WorkBuddy 中使用

支持把 NetTrace 接入 WorkBuddy 桌面端侧栏（Windows，实测 5.13.2），侧栏入口名为 **「链路透视」**。

**方式一：交给 WorkBuddy AI 一键部署（推荐）**

把仓库 clone 到任意目录后，直接对 WorkBuddy 说一句话即可（脚本可重复执行、幂等）：

> 帮我运行 `<仓库路径>/workbuddy/install.py` 安装 NetTrace 插件，装完告诉我下一步怎么启用。

**方式二：手动执行脚本**

```bash
git clone https://github.com/foryouos/NetTrace.git
python NetTrace/workbuddy/install.py
```

脚本会自动：复制插件包到本地市场与缓存 → 注册插件与全局 MCP（含 `mcp-approvals.json` 信任）→ 安装 `extensions-dev/nettrace` 侧栏扩展。
若本机未安装 `universal-netlist` 解析引擎，首次解析原理图时会自动按官方安装脚本下载，无需手动预装。

**安装后启用（仅需一次）**

1. **彻底退出并重新打开 WorkBuddy**；
2. 首次安装：在左侧「更多 / 发现 → 自定义菜单」找到 **「链路透视」** 拖到左侧栏即可常驻（升级改名后原固定位置会自动保留并显示新名称与图标）；
3. 点击「链路透视」即可打开面板；也可以在对话中拖入 `.DSN` 或说「用 NetTrace 分析 xxx.DSN」调用技能。

适配细节与踩坑记录见 [docs/WORKBUDDY.md](docs/WORKBUDDY.md)。

## 跨平台兼容（DeepSeek Harness 优先）

在保持 WorkBuddy 功能完全不变的前提下，仓库同时提供 DeepSeek Harness（官方 MCP 桥 + Agent Plugins 1.0 + 原生 Skill）、Cursor、OpenAI Codex、Google Antigravity 的清单与配置适配：

```bash
# DeepSeek Harness 插件页直接添加 https://github.com/foryouos/NetTrace.git
# 根 package.json 已声明 dsh.bundle.patch，自动注册 40 个 mcp__nettrace__* / mcp__universal_netlist__* 工具
python platforms/install.py --target dsh    # 另外部署原生 Skill
python platforms/install.py --target all    # 全部平台，只写配置、不改动运行代码
```

工具与技能仍由同一套 `bin/` + `ui/app.html` 提供，一处维护、全平台复用。详见 [docs/CROSS_PLATFORM.md](docs/CROSS_PLATFORM.md)。
