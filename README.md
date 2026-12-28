# NetTrace · 原理图链路透视插件

**NetTrace** 是一款专为软件与硬件工程师打造的原理图跨页链路透视插件，自动集成开源 [universal-netlist](https://github.com/IntelligentElectron/universal-netlist) MCP 服务（若本地已安装则直接零配置复用，未安装时自动拉取安装）。

## 核心功能
- **拖拽即用**：支持直接将 Cadence OrCAD (`.DSN`)、Altium (`.PrjPcb`)、KiCad 原理图文件拖入插件左侧功能区解析。
- **全对外接口自动识别**：自动识别并列出 eDP、MiniDP、USB Type-C、USB 2.0/3.0、RS232/UART 串口、千兆网口 (LAN)、MIPI CSI 摄像头、电容触摸屏、钱箱控制、音频与电源接口。
- **跨页全链路穿透至 SoC**：自动穿过耦合电容、共模电感、ESD 防护阵列、转换/桥接芯片（如 `CS5523` MIPI→eDP、`FE8.1` USB Hub、`CP2102N`、`SP3243`、`AN8801RIN`、`RT1715`、`AM84B`）、负载开关/LDO/升压芯片及双级 MOSFET 电平转换电路，直至主控 SoC。
- **软件工程师视角标注**：清晰标注每一个控制引脚的 **GPIO 编号、SoC Ball 脚位、背光供电电压/使能 `BL_EN`/调光 `PWM`**。
- **自动化 ERC 与硬件错误标注**：自动检出并高亮差分信号极性反接、ESD/芯片未接地 (`NC`)、单端悬空死网 (`single_pin`)、原理图符号无网表引脚及非标高压复用风险。

## 在 WorkBuddy 中使用

支持把 NetTrace 作为本地侧栏扩展接入 WorkBuddy 桌面端（Windows，实测 5.13.2）：

```powershell
python workbuddy/install.py
```

安装后彻底重启 WorkBuddy，在左侧「发现 → 自定义菜单」把「NetTrace 原理图透视」拖到左侧栏即可常驻打开。
适配细节与踩坑记录见 [docs/WORKBUDDY.md](docs/WORKBUDDY.md)。
