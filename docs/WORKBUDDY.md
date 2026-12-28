# 在 WorkBuddy 中接入 NetTrace（本地侧栏扩展）

本文记录把 NetTrace 接入 WorkBuddy 桌面端（实测 5.13.2 / Windows）的完整做法与踩坑经验。
**本仓库即 WorkBuddy 本地插件源**，固定在 `~/.workbuddy/plugins/marketplaces/workbuddy-plugins-local/nettrace`，
仓库根目录直接就是插件包（保留 `.git`，可直接 `git pull` 更新）。产物分为三部分，由 `workbuddy/install.py` 同步安装：

| 部分 | 作用 | 安装位置（`~/.workbuddy`，除非另注） |
|---|---|---|
| 本地插件 | 技能 `nettrace` + 两个 MCP 服务（`app` / `universal-netlist`） | 仓库根即源 `plugins/marketplaces/workbuddy-plugins-local/nettrace`；运行副本同步到 `plugins/cache/workbuddy-plugins-local/nettrace/<version>` |
| 全局 MCP | 让会话真正能调用 `nettrace_app` 工具 | `~/.workbuddy/mcp.json` → `mcpServers.nettrace-app` |
| 本地 UI 扩展 | 左侧栏常驻入口 + 嵌入 NetTrace WebUI | `extensions-dev/nettrace`，WebUI 服务监听 `127.0.0.1:18765` |

## 一键安装

```powershell
python workbuddy/install.py
```

脚本是幂等的：校验仓库位置 → 同步插件到 `plugins/cache` → 注册本地市场 → 写入客户端安装态 →
全局 MCP 挂载 → 写入 `extensions-dev/nettrace` → 生成自启脚本并拉起后台 WebUI → 打印结果。
完成后**彻底退出并重新打开 WorkBuddy**，再把左侧「发现 → 自定义菜单（更多）」里的
**NetTrace 原理图透视** 拖到左侧栏即可常驻。

环境变量：

- `WORKBUDDY_CONFIG_DIR`：覆盖 `~/.workbuddy`。
- `WORKBUDDY_WB_SDK`：指定 WorkBuddy 自带访客 SDK `wb.js` 的路径（默认自动在安装目录里找）。

## 仓库内对应文件

```
nettrace/（仓库根 = WorkBuddy 插件包 = ~/.workbuddy/plugins/marketplaces/workbuddy-plugins-local/nettrace）
├── .codebuddy-plugin/plugin.json  # WorkBuddy 插件清单（版本、display、connectors）
├── mcp.json                       # app / universal-netlist 两个 stdio 服务
├── ai.workbuddy/assets/icon.svg   # 插件图标
├── skills/nettrace/SKILL.md       # 技能说明（工具命名适配 WorkBuddy）
├── bin/  ui/app.html              # 后端与单文件 WebUI
├── workbuddy/
│   ├── install.py                 # 一键安装/同步脚本
│   └── extension/                 # 本地 UI 扩展源码
│       ├── extension.json         # ui.entry(iframe) + service(fork 后台服务)
│       ├── distribution.request.json
│       ├── server/index.cjs       # 随 WorkBuddy 启停的守护：拉起/守护 18765 WebUI
│       └── ui/index.html
├── plugin.json / mcp_config.json / assets/logo.svg   # 旧 Antigravity/Gemini 插件清单（保留兼容）
└── docs/WORKBUDDY.md
```

`wb.js`（约 90 KB，WorkBuddy 访客 SDK）**不入库**，安装时从本机客户端目录
`<WorkBuddy>/versions/<ver>/resources/wb-guest-sdk/wb.js` 复制。

---

## 踩坑记录（按踩到的顺序）

### 1. 插件格式不通用：Antigravity 插件不能直接给 WorkBuddy 用

| 项 | Antigravity / Gemini | WorkBuddy |
|---|---|---|
| 清单位置 | 根目录 `plugin.json` | `.codebuddy-plugin/plugin.json`（带 `$schema`） |
| 展示信息 | 顶层 `displayName` / `logo` / `suggestedPrompts` | `extensions["ai.workbuddy"].display` + `connectors[]`，图标放 `ai.workbuddy/assets/icon.svg` |
| MCP 配置 | `mcp_config.json` | `mcp.json`，每个服务必须有 `"type": "stdio"` |
| 路径变量 | `${PLUGIN_ROOT}` / `${PLUGIN_DATA}` | 同名，但只允许出现在 `args` / `env` 值 / `cwd` |

### 2. 桌面端没有「本地插件市场」入口

- 5.13.2 桌面端只展示内置/官方/专家市场，`workbuddy-plugins-local` 不会出现在 UI 里。
- 代码里有 `watchLocalCreatedPlugins` 想自动采纳新注册的本地插件，但首次运行时会把
  **已注册的插件记入 baseline**（`.local-plugins-seen.json`）而不安装，属于"先有鸡还是先有蛋"。
- 解决：直接按客户端自己的安装态写入 `installed_plugins.json`、`known_marketplaces.json`、
  `settings.json.enabledPlugins`，并把插件包复制到 `plugins/cache/<market>/<name>/<version>`。
  重启后日志可见 `PluginLoaderManager: nettrace@workbuddy-plugins-local`（1 skill + 2 MCP）。

### 3. 插件自带的 MCP 在桌面端会话里会被跳过

日志：`skipped plugin mcpServers (plugin:nettrace:app, plugin:nettrace:universal-netlist, ...)
because strictMcpConfig is enabled`。桌面端所有会话都走 strict 模式，插件 MCP 不直接暴露。
解决：把 `nettrace-app`（以及需要的话 `universal-netlist`）写进全局 `~/.workbuddy/mcp.json`，
工具即以 `mcp__<server>__<tool>` 形式出现在新会话。

### 4. 左侧栏「常驻入口」的真相

- UI 扩展（`extensions-dev/<id>` 或已安装扩展）靠 `extension.json` 的 `ui.entry` 声明入口。
- 代码里 `placement: "sidebar"` 只对 `distribution.kind === "builtin"` 的**已签名内置扩展**生效；
  其他来源一律改写为 `more`。打包版里允许未签名 builtin 的开关恒为假，不能伪装。
- 非内置入口落在左侧「发现 / 更多」下的 **自定义菜单**，**可以被用户拖到左侧栏固定** —— 这就是
  "常驻左侧栏"的可行路径：`placement: "more"` + 用户手动拖拽（一次即可）。
- 本地开发扩展放在 `~/.workbuddy/extensions-dev/<id>/`，无需签名，启动时自动扫描（`[ext-scan]` 日志）。

### 5. 扩展入口必须是 HTML 页面，不能是 `remoteEntry.js`

- 宿主 `resolveContainerFromUrl(url)`：`.js` 结尾 → `module-federation`，其他 → `iframe`。
- `resolveContainer()` 又规定：**非 builtin 的扩展如果是 module-federation，直接判
  `unsupported-federation-for-non-builtin`**，界面表现为「插件加载失败 / 请检查网络后重新加载」。
- 因此 `ui.entry.url` 指向 `./ui/index.html`，由宿主用 sandbox iframe 加载；页内再嵌
  `<iframe src="http://127.0.0.1:18765/">` 承载 NetTrace WebUI。
- 页面建议引入 WorkBuddy 访客 SDK `wb.js` 参与握手（本地拷贝，离线可用）。
- 主窗口 CSP 的 `frame-src` 明确包含 `http://127.0.0.1:*`、`wb-extension:`，内嵌本机服务不会被拦。
- 修改扩展后提升 `extension.json` 的 `version`（如 `0.0.2`）并重启客户端以刷新缓存。

### 6. 后台 WebUI 需要独立常驻

- 扩展运行在渲染进程沙箱里，无法自己拉起 Python 服务。
- 由 `install.py` 生成 `start_webui_hidden.vbs`（隐藏窗口跑 `nettrace_server.py --http-port 18765`），
  并复制到 Windows 启动文件夹 `NetTraceWebUI.vbs` 实现开机自启；同时保留 `start_webui.cmd` 供手动启动。
- 数据目录 `~/.workbuddy/plugins/data/nettrace-workbuddy-plugins-local`，与扩展 `ui.entry` 的端口约定一致。

### 7. 嵌入 iframe 后误判为 MCP App 宿主，卡在解析 4%

- 前端原始环境判断是 `window.parent !== window` 即视为 MCP App 宿主；放进扩展的嵌套 iframe 后恒为真，
  初始化时 `ht`（MCP App 客户端）一旦建立，后续所有 `callServerTool` 都往父页面 postMessage，无人应答 →
  上传第一个分片（10 MB 文件共 26 片，1/26 ≈ 4%）永远等不到返回。
- 修复：HTTP 独立服务返回页面时注入 `<script>window.__NETTRACE_STANDALONE__=true;</script>`，
  前端 `Kd = !window.__NETTRACE_STANDALONE__ && window.parent !== window`；MCP App 宿主路径不受影响。

### 8. 解析改为后台任务：离开页面不中断、回来自动恢复

- `app_upload_dsn_chunk` 最后一片 / `app_load_dsn` 落盘后立即返回 `job`（status=running, progress, message），
  解析在 `NetTraceEngine` 的守护线程里跑；`app_get_state` 任务中返回进度快照，完成后返回完整 `board/activeTrace`。
- 进度来源：`analyzer.load_schematic` 在各阶段调用 `progress_cb`（list_pages → run_erc → 导出网表 → 逐页解析 →
  识别 SoC/接口），单步阻塞期间由 `_creep_loop` 平滑爬升到阶段封顶值；前端每 700ms 轮询并渲染进度条。
- 页面刷新/重新打开时 `app_get_state` 直接拿到运行中任务，重新进入进度界面；解析不依赖浏览器连接。

### 9. 后台服务里导出网表的偶发 exit=5

- `universal-netlist.EXE export_schematic` 在服务进程内调用时偶发直接以退出码 5 结束（无 stderr），
  常见于旧服务/旧子进程刚被强杀、缓存锁未释放的窗口期。已在 `mcp_client.export_full_netlist` 加 5 次指数退避重试
  并把 stdout/stderr 尾部拼进异常；`install.py` 启动服务时使用 `DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP |
  CREATE_BREAKAWAY_FROM_JOB`，避免服务进程被父作业对象限制再拉起 universal-netlist 子进程。

### 10. 重启 WorkBuddy 后整个页面白屏：后台服务要随 WorkBuddy 启停

- 现象：Windows 登录后第一次正常（自启 VBS 拉起了 18765），但**只重启 WorkBuddy** 后左侧栏点开是白屏。
  原因：服务是手工/分离方式启动的，WorkBuddy 退出时会连带回收其进程树，而 VBS 只在登录时跑一次，
  18765 无人监听，扩展页里的 `<iframe src="http://127.0.0.1:18765/">` 直接白屏。
- 修复：给 UI 扩展声明 `service`（`extension.json` 增加 `"service": {"entry": "./server/index.cjs", "process": "fork"}`），
  `server/index.cjs` 导出 `activate(wb)`：按 `<WorkBuddy>/binaries/python` 与插件缓存路径拉起
  `nettrace_server.py --http-port 18765`，端口已占用则复用；子进程退出后 1.5 s 自动重启；`dispose()` 时结束子进程。
  日志写在 `plugins/data/nettrace-workbuddy-plugins-local/service.log`。
- 结果：后台服务的生命周期跟随 WorkBuddy；dev 扩展 `allowService` 为 true，无需签名。
  VBS 开机自启保留作为兜底（不冲突：端口已被占用时服务入口直接复用）。

### 11. 定位问题的日志位置

- `~/.workbuddy/logs/<date>/*.log`：`[PluginLoaderManager]`、`[MCPExtensionLoader]` 观察插件加载；
- `~/.workbuddy/logs/daemon.log`：`scope: daemon-server:WBBridge` 的 `[ext-scan]` 行，列出扫描根
  （`extensions-dev` / `extensions` / bundled）与候选扩展清单，能直接判断扩展是否被发现；
- 客户端界面英文文案 key 可检索 `extensionMount.status.*`（loadFailed / disabled / notFound 等）。

## 验证清单

1. `curl http://127.0.0.1:18765/` 返回 200（页面约 307 KB）。
2. 重启后 `daemon.log` 出现 `[ext-scan] - nettrace @ ...\extensions-dev\nettrace`。
3. 左侧「发现 → 自定义菜单」出现「NetTrace 原理图透视」，拖到左侧栏后点击可加载界面。
4. 新会话里工具列表包含 `mcp__app__open_nettrace` 等 9 个工具。
