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
├── antigravity/  assets/logo.svg                     # 旧 Antigravity/Gemini 插件清单（移至子目录避免与根规范冲突）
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

### 6. 后台 WebUI 生命周期：只随 WorkBuddy，不走系统登录自启

- **不使用** Windows 启动文件夹 VBS、计划任务或 `.cmd` 守护循环（后者反复弹 cmd 窗口，且让服务脱离 WorkBuddy 驻留系统）。
- 后台服务只在 WorkBuddy 运行时存在，由两条路径按需拉起并共享同一个 `127.0.0.1:18765`：
  1. 侧栏扩展 `service`（`server/index.cjs`，打开扩展页时被 WorkBuddy 拉起，每 3 秒巡检端口）；
  2. 全局 MCP `nettrace-app` 的 stdio 进程（技能/聊天调用 `open_nettrace` / `app_*` 时 `ensure_http_backend()` 拉起）。
- `install.py` 自动清理旧的 `Startup\NetTraceWebUI.vbs` 与 `data_dir` 下的 `.cmd/.vbs` 守护脚本。
- 数据目录 `~/.workbuddy/plugins/data/nettrace-workbuddy-plugins-local`，与扩展 `ui.entry` 端口一致。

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

### 10. 重启白屏与"随 WorkBuddy 退出"兼得：BREAKAWAY_FROM_JOB + 父进程看门

- WorkBuddy 退出时会回收 Windows Job Object 内进程；若服务留在 Job Object 内，它再拉起 `universal-netlist` 子进程会异常退出
  （`exit=5`，`ERROR_ACCESS_DENIED`）。若改用外部自启/守护常驻，又会脱离 WorkBuddy 或弹 cmd 黑框。
- 当前方案：
  - 拉起一律走 `pythonw.exe` + `CREATE_NO_WINDOW`（含 `--spawn-http` 辅助入口），**零控制台窗口**；
  - 服务端以 `DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB` 启动（脱离 Job Object，`universal-netlist` 正常跑）；
  - 传入 `--parent-pid`（扩展 service 的 `process.pid` 或 MCP stdio 的 `os.getpid()`），`_parent_watch_thread` 每 2 秒
    用 `OpenProcess(SYNCHRONIZE)` 检查父进程：父进程退出 → 2 秒内关闭 `universal-netlist` 并 `os._exit(0)`。实测父进程退出后 exitCode=0、端口释放。
- `mcp_client.py` 启动 `universal-netlist`（stdio MCP 与 `export_schematic` CLI）必须传 `CREATE_NO_WINDOW + STARTUPINFO(SW_HIDE)`，
  否则从无窗口 `pythonw` 拉起控制台程序时 Windows 会新建黑框窗口。`call_tool` 内置最多 3 次"清理旧进程→重启 MCP→退避重试"。

### 11. 上传卡死在 4% 的真正根因：`inject_standalone_flag` 子串匹配陷阱

- 现象：侧栏面板选文件后停在「正在上传 xxx (4%)」（10MB 分 26 片，第 1 片即 4%）。
- 根因：HTTP 服务注入标记写成 `if "__NETTRACE_STANDALONE__" in html: return html`，而 `app.html` 代码里本身就有
  `window.__NETTRACE_STANDALONE__` → **误判已注入、永远不注入** → 嵌套 iframe 里 `window.parent !== window` 为真，误判为 MCP App 宿主，
  分片走 `ht.callServerTool`（postMessage）无人回复而永久挂起。
- 修复：
  - 改判唯一脚本 id `id="nt-standalone-flag"`；
  - 前端 `Ri()` **优先直连共享 HTTP 后端**（同源或 `http://127.0.0.1:18765/api/tool`），`ht.callServerTool` 仅兜底且加 20s 超时，`ht.connect()` 加 4s 超时；
  - HTTP 服务开 CORS（`Access-Control-Allow-Origin: *`、`OPTIONS` 204）；
  - `_meta.ui.csp.connectDomains` 与 `open_nettrace` 的 `ui.csp` 加 `http://127.0.0.1:*`、`http://localhost:*`（WorkBuddy 据此生成 MCP App 的 CSP `connect-src`）。

### 12. 切到其它对话再回来丢状态 / 聊天与侧栏状态不一致

- 根因：`current_dsn`、`_job` 原先只在内存，MCP stdio 与 HTTP 18765 又是两个独立引擎；聊天 MCP App 每次重开都是新页面实例。
- 修复：
  - stdio 模式 `tools/call` 对 `open_nettrace` / `app_*` / `analyze_dsn_interfaces` / `trace_interface_chain` **优先代理到 18765 HTTP 后端**
    （未启动则 `ensure_http_backend` 拉起），失败再退回本地引擎；
  - 引擎原子持久化 `{current_dsn, current_interface_id}` 到 `data_dir/session.json`，启动时恢复；`app_get_state` 在解析中返回任务进度快照、
    完成后返回完整 `board + activeTrace`；`build_ui_state` 加 `_build_lock` 防并发重复加载。
  - 效果：解析中途切走再回来继续显示进度；重开接着上次结果；后端随 WorkBuddy 重启后首次 `app_get_state` 自动恢复原图（冷恢复约 18s，内存缓存后秒开）。

### 13. 声明了 `service` 却不会自启：dev 扩展必须由页面 `wb.extensions.invoke` 唤醒

- 现象：重启 WorkBuddy 后页面一直停在「正在连接 NetTrace 后台服务…」，扩展 `service.log` 没有任何新记录。
- 客户端代码事实：
  - `startupFinished()` 只自动激活 `isStartupActivation`（`activation === "onStartup"` 或 `resident === true`）的 service；
    而 `distribution.request.json` 的 `assertOnlyKeys` **不允许写 `resident`/`activation`**，`createPlatformDistributionFromRequest`
    把 platform(dev) 的 `resident` 写死为 `false` → **dev 扩展的 service 永远不会随 WorkBuddy 启动自动拉起**。
  - 官方触发入口是前端调用 `wb.extensions.invoke("<extId>", "<method>", params)`（`agent-mail` 即此模式）：内部走
    `wb:extensions:$resolveLocalRpc`，宿主 `resolveLocalRpc` 在 `method !== undefined` 时执行 `activateOne(extId)` 拉起 service。
- 配套要求：`activate(wb)` 返回值**必须含 `methods: { ... }`**（例如 `methods: { ensureBackend, getStatus }`），
  只返回 `{ dispose() {} }` 不满足 Local RPC 握手。侧栏 `ui/index.html` 启动时轮询调用 `wb.extensions.invoke("nettrace", "ensureBackend")`
  并同时轮询 `/healthz`，就绪后加载 iframe。

### 14. `[PluginConnector] nettrace@...: invalid installed plugin`

- 根因：仓库根保留了旧 Antigravity 的 `plugin.json` 和 `mcp_config.json`。客户端 `readWorkbuddyPluginManifest` **先读根 `./plugin.json`**，
  发现存在就交给 `parseAgentPluginManifest` 校验 `$schema === "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"`；
  Antigravity 的 `$schema` 不匹配直接抛异常，导致整个包被判为 invalid（连 `.codebuddy-plugin/plugin.json` 都不会读）。
- 修复：把 Antigravity 旧清单移到 `antigravity/plugin.json` 与 `antigravity/mcp_config.json`，`install.py` 同步缓存时忽略 `antigravity`。
- 另注意 `mcp.json` 规范：`$schema` 必须为 `https://agent-plugins.org/schemas/1.0.0/mcp.schema.json`；stdio `command`
  不允许含空格或 `/\`（所以写 `"python"` 而不是路径，`"pythonw"` 同理）。

### 15. 手动写入 `mcp.json` 的自定义 MCP 重启后不连接：缺 `mcp-approvals.json` 信任登记

- 现象：`~/.workbuddy/mcp.json` 里 `nettrace-app` 配置正常、`disabled:false`，但重启后日志其它自定义 MCP 都有 `connection-begin`，唯独它没有。
- 根因：客户端 `McpTrustStore`（`mcp-approvals.json`）按配置哈希登记信任；未登记的手写服务会被安全审批拦截、不进入连接队列。
- 哈希公式：`sha256( command + "|" + args.map(String).sort().join(",") + "|" + envKeys.sort().join(",") [+ "|" + cwd] ) + "::" + 服务名`，值为毫秒时间戳。
  （已用 `universal-netlist` 现有条目比对哈希完全一致。）`install.py` 现已自动写入 `mcp-approvals.json` 并备份原文件。
- 同时 stdio 服务进程启动时会后台预热 `ensure_http_backend()`（`pythonw` 无窗口、`--parent-pid` 绑定自身 PID），
  使 WorkBuddy 一连上 MCP 就把共享 18765 拉起来，MCP 退出时 18765 随之退出。

### 16. 定位问题的日志位置

- `~/.workbuddy/logs/<date>/*.log`：`[PluginLoaderManager]`、`[MCPExtensionLoader]` 观察插件加载；
- `~/.workbuddy/logs/daemon.log`：`scope: daemon-server:WBBridge` 的 `[ext-scan]` 行，列出扫描根
  （`extensions-dev` / `extensions` / bundled）与候选扩展清单，能直接判断扩展是否被发现；
- 客户端界面英文文案 key 可检索 `extensionMount.status.*`（loadFailed / disabled / notFound 等）。

## 验证清单

1. `curl http://127.0.0.1:18765/` 返回 200（页面约 343 KB）。
2. 重启后 `daemon.log` 出现 `[ext-scan] - nettrace @ ...\extensions-dev\nettrace`。
3. 左侧「发现 → 自定义菜单」出现「NetTrace 原理图透视」，拖到左侧栏后点击可加载界面。
4. 新会话里工具列表包含 `mcp__app__open_nettrace` 等 11 个工具（含 `bsp_engineer_review`、`bsp_verify_history`）。
5. 打开接口后，顶栏出现「BSP 工程师 Agent」按钮，点击展开右侧审图面板（`app_get_state` 返回 `agentOpen: true`）。
6. 首次进入页面右侧显示「历史上传记录」面板；打开文件后顶栏「更换文件」旁出现「历史记录 ▾」下拉按钮，点击展开历史项；选中后 `bsp_verify_history` 复核并输出二次确认卡片。
