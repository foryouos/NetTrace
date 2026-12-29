# NetTrace 跨平台兼容说明

目标：**不改动 WorkBuddy 侧任何运行文件**（`bin/`、`ui/app.html`、`mcp.json`、`.codebuddy-plugin/`、`workbuddy/` 全部保持原样），只补充各平台的清单与配置适配层，保持既有功能完全一致。

## 平台兼容矩阵

| 平台 | 采用规范 | 入口文件 | 工具命名 | 优先级 |
|---|---|---|---|---|
| **DeepSeek Harness (DSH)** | ① 根 `package.json` 声明 `dsh.bundle.patch` 的组合包 + 纯 Cordis 桥 `deepseek/mcp-bridge.mjs`；② Agent Plugins 1.0 / dspack-loader；③ 按需可选官方 `@deepseek-ai/dsh-mcp-client` 桥 | `package.json`、`cordis.patch.yml`、`deepseek/mcp-bridge.mjs`、`plugin.json`、`com.deepseek.dsh/manifest.json` | `mcp__nettrace__*`、`mcp__universal_netlist__*`；dspack 路径保留原工具名 | **最高** |
| **Cursor** | `.cursor/mcp.json` + `.cursor/skills/`；兼容 Agent Plugins 1.0 根 `plugin.json` | `plugin.json`、`platforms/install.py --target cursor` | `nettrace__*` / 原工具名 | 兼顾 |
| **OpenAI Codex** | `~/.codex/config.toml` `[mcp_servers.*]` + `~/.agents/skills/` | `platforms/install.py --target codex` | `nettrace__*` / 原工具名 | 兼顾 |
| **Google Antigravity** | `antigravity/plugin.json` + `antigravity/mcp_config.json` + `~/.gemini/config/skills/` | `antigravity/plugin.json` | `app__*` / `universal-netlist__*` | 兼顾 |
| **WorkBuddy** | `.codebuddy-plugin/plugin.json` + `mcp.json` + 侧栏扩展 | `workbuddy/install.py` | `mcp__nettrace-app__*` | 不变 |

## 为什么这样设计

1. **DSH 优先走根组合包（纯 Cordis 桥）**：DSH 插件管理器按 `package.json` 的 `dsh.bundle.patch` 识别组合包；缺少这一声明会报「这个包没有声明组合包，不能作为插件管理」。仓库根 `package.json` 现声明 `dsh.manifestVersion: 1` 与 `dsh.bundle.patch: ./cordis.patch.yml`，patch 激活 `dsh-nettrace`（`deepseek/mcp-bridge.mjs`）。该桥以自身 `import.meta.url` 解析 `bin/*.py`，零绝对路径、零额外依赖，通过 stdio JSON-RPC 连接两个既有 Python MCP server，按官方契约 `ctx.tools.register` 注册为 `mcp__<server>__<tool>`，并在 `ctx.effect()` 中释放子进程。分析逻辑仍只有 `bin/` 一份。
2. **同时兼容 dspack-loader（Agent Plugins 1.0）**：仓库根已有 `plugin.json`（`$schema: https://agent-plugins.org/schemas/1.0.0/plugin.schema.json`）、`skills/nettrace/SKILL.md` 与 `mcp.json`，正是 DSH `dspack-loader` 与跨 Agent 插件的公共格式；DSH 专属能力放在 `com.deepseek.dsh/manifest.json`。
3. **可选官方 MCP 桥**：`deepseek/cordis.patch.yml` + `platforms/install.py --target dsh` 提供基于 `@deepseek-ai/dsh-mcp-client`（0.1.5-rc.1+）的替代路径，适合已有该桥接插件的 profile。
3. **Skill 发现兼容**：`skills/nettrace/SKILL.md` 的 frontmatter 使用 `name: nettrace`（小写+连字符）与 `description`，符合 DSH 原生 Skill 规范；安装器将其复制到 `.dsh/skills/`（Rank 100/400）、`.agents/skills/`（Rank 200/500，Codex/Cursor/Claude/DSH 共用）、`.cursor/skills/`、`.gemini/config/skills/`。
4. **其它平台只做路径解析**：原 `mcp.json` 使用 WorkBuddy 的 `${PLUGIN_ROOT}` / `${PLUGIN_DATA}` 占位符；`platforms/install.py` 将其解析为各平台可识别的绝对路径，幂等写入对应配置文件。

## 安装方式

### DeepSeek Harness（优先）

```bash
# 方式 A（推荐）：直接在 DSH 插件页添加 https://github.com/foryouos/NetTrace.git
# 或命令行：dsh plugin --profile desktop add https://github.com/foryouos/NetTrace.git
# 根 package.json 已声明 dsh.bundle.patch，重启 dsh 后自动注册 40 个工具
python platforms/install.py --target dsh   # 另外部署原生 Skill 到 ~/.dsh/skills/

# 方式 B：dspack-loader（Agent Plugins 1.0，工具名保持原样）
# 在 DSH 中先安装 github:techdomain-labs/dspack-loader，再 /dspack add <repo>

# 方式 C：官方 @deepseek-ai/dsh-mcp-client 桥（可选，需替换绝对路径）
python platforms/install.py --target dsh
dsh plugin --profile web add @deepseek-ai/dsh-mcp-client
```

安装器会生成 `~/.dsh/nettrace/cordis.patch.yml`，并在 `~/.dsh/profiles/web/cordis.patch.yml` 存在时幂等合并 `# >>> nettrace:dsh` 标记块。若 DSH 版本低于 0.1.5-rc.1，只能用方式 B。

### Cursor

```bash
python platforms/install.py --target cursor            # 全局 ~/.cursor/mcp.json
python platforms/install.py --target cursor --project . # 项目级 .cursor/mcp.json + .cursor/skills/
```

### OpenAI Codex

```bash
python platforms/install.py --target codex
# 幂等写入 ~/.codex/config.toml 的 [mcp_servers.nettrace] 与 [mcp_servers.universal-netlist]
# 技能位于 ~/.agents/skills/nettrace/SKILL.md
```

### Antigravity

```bash
python platforms/install.py --target antigravity
# 插件清单 antigravity/plugin.json + antigravity/mcp_config.json 由 Antigravity 加载器展开占位符
```

### 一键全部平台

```bash
python platforms/install.py            # 仅写配置，不改动插件运行代码
python platforms/install.py --dry-run  # 预览将要写入的路径
```

## 更新检查（方案 A：检查 + 确认拉取）

所有平台统一「只检查、不擅自改代码；确认后才拉取」：

| 平台 | 检查 | 确认拉取 | 生效方式 |
|---|---|---|---|
| WorkBuddy | 顶栏「检查更新」徽章（自动检查一次，30 分钟缓存），或 `app_check_update` | 弹窗「确认拉取并同步」→ `app_apply_update` | 后端自动同步 `plugins/cache/.../1.1.2`，重启 WorkBuddy / 18765 服务与 MCP 进程 |
| DeepSeek Harness / Cursor / Codex / Antigravity | `python platforms/install.py --check-update` | `python platforms/install.py --apply-update --yes` | 拉取后自动刷新所选平台技能与 MCP 配置；DSH 重启 `dsh`，Cursor/Codex 重启宿主 |

安全约束：
- 检查阶段执行 `git fetch origin main --prune`，只读远端引用，不改工作区。
- 拉取阶段仅执行 `git pull --ff-only origin main`；工作区有未提交改动（`git status --porcelain` 非空）时直接拒绝，绝不自动 stash / merge / rebase。
- `app_apply_update` 与 `--apply-update --yes` 都属于**用户显式确认**操作；AI 不得在未获主人确认时调用。

## 保持功能不变的约束

- 所有分析/服务端/UI 逻辑仍只存在于 `bin/` 与 `ui/app.html`，一处维护、全平台复用。
- `platforms/install.py` 不联网、不写凭据、不删除既有配置；对 JSON / TOML / YAML 使用标记块或键值合并，重复执行结果一致。
- 在 DSH 中调用工具时，AI 仍按 `skills/nettrace/SKILL.md` 的规范优先使用 `bsp_engineer_review` 与 `bsp_verify_history`；工具名前缀由桥接器自动加上 `mcp__nettrace__`。
- WebUI 由 `bin/nettrace_server.py` 按需拉起（默认 `127.0.0.1:18765`），在支持 MCP Apps 的宿主（Cursor / WorkBuddy）可渲染交互面板；不支持的宿主仍可通过 MCP 文本/结构化结果正常使用全部分析能力。

## 规范来源

- DeepSeek Harness 官方：`deepseek-ai/deepseek-harness`；`@deepseek-ai/dsh-mcp-client`（0.1.5-rc.1+）；`dsh-package-manifest`（`dsh.manifestVersion: 1`、`dsh.bundle.patch`）。
- Agent Plugins 1.0：`https://agent-plugins.org/schemas/1.0.0/plugin.schema.json`（`plugin.json` + `skills/` + `mcp.json` + `com.deepseek.dsh/`）。
- Cursor MCP：`~/.cursor/mcp.json` / `.cursor/mcp.json`，支持 `${env:*}`、`${workspaceFolder}` 等插值。
- Codex：`~/.codex/config.toml` `[mcp_servers.*]`，技能发现 `~/.agents/skills/`。
- Antigravity：`~/.gemini/config/skills/`，插件清单 `antigravity/plugin.json`。
