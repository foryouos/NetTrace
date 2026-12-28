#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
NetTrace × WorkBuddy 一键安装脚本（Windows）

完成以下动作（幂等，可重复执行）：
1. 把本仓库装配成 WorkBuddy 本地插件（workbuddy/plugin 清单 + bin + ui/app.html + SKILL.md），
   放入 `plugins/marketplaces/workbuddy-plugins-local/nettrace`；
2. 注册本地市场并写入客户端安装态（cache / installed_plugins.json / known_marketplaces.json /
   settings.json.enabledPlugins），使插件在重启后随 WorkBuddy 加载；
3. 把 `nettrace-app` 挂进全局 `mcp.json`（桌面端 strictMcpConfig 会跳过插件自带 MCP，需全局挂载）；
4. 生成并安装本地 UI 扩展 `extensions-dev/nettrace`（iframe 容器 + 嵌套 WebUI + 访客 SDK）；
5. 写入开机自启脚本并拉起后台 WebUI 服务（http://127.0.0.1:18765/）。

用法：
    python workbuddy/install.py
环境变量：
    WORKBUDDY_CONFIG_DIR   覆盖 ~/.workbuddy
    WORKBUDDY_WB_SDK       指定 wb.js 访客 SDK 路径（默认自动在 WorkBuddy 安装目录里找）
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
WB_DIR = Path(os.environ.get("WORKBUDDY_CONFIG_DIR") or (Path.home() / ".workbuddy"))
PLUGIN_NAME = "nettrace"
MARKETPLACE = "workbuddy-plugins-local"
PORT = 18765
HOST = "127.0.0.1"


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def backup(path: Path, backup_dir: Path) -> None:
    if path.is_file():
        backup_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, backup_dir / path.name)


def step(msg: str) -> None:
    print(f"[install] {msg}")


def find_wb_sdk() -> Path | None:
    env = os.environ.get("WORKBUDDY_WB_SDK")
    if env and Path(env).is_file():
        return Path(env)
    roots = [Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "WorkBuddy" / "versions",
             Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "WorkBuddy" / "versions"]
    for root in roots:
        if not root.is_dir():
            continue
        for ver in sorted(root.iterdir(), reverse=True):
            for rel in ("resources/wb-guest-sdk/wb.js", "resources/app.asar.unpacked/wb-guest-sdk/wb.js"):
                cand = ver / rel
                if cand.is_file():
                    return cand
    return None


def assemble_plugin(plugin_src: Path, version: str) -> None:
    if plugin_src.exists():
        shutil.rmtree(plugin_src)
    (plugin_src / "bin").mkdir(parents=True)
    for py in sorted((REPO / "bin").glob("*.py")):
        shutil.copy2(py, plugin_src / "bin" / py.name)
    (plugin_src / "ui").mkdir(parents=True, exist_ok=True)
    shutil.copy2(REPO / "ui" / "app.html", plugin_src / "ui" / "app.html")
    shutil.copy2(REPO / "README.md", plugin_src / "README.md")

    wb_plugin = REPO / "workbuddy" / "plugin"
    shutil.copytree(wb_plugin / ".codebuddy-plugin", plugin_src / ".codebuddy-plugin")
    shutil.copy2(wb_plugin / "mcp.json", plugin_src / "mcp.json")
    (plugin_src / "skills" / "nettrace").mkdir(parents=True, exist_ok=True)
    shutil.copy2(wb_plugin / "skills" / "nettrace" / "SKILL.md", plugin_src / "skills" / "nettrace" / "SKILL.md")
    (plugin_src / "ai.workbuddy" / "assets").mkdir(parents=True, exist_ok=True)
    shutil.copy2(REPO / "assets" / "logo.svg", plugin_src / "ai.workbuddy" / "assets" / "icon.svg")

    manifest_path = plugin_src / ".codebuddy-plugin" / "plugin.json"
    manifest = load_json(manifest_path, {})
    manifest["version"] = version
    save_json(manifest_path, manifest)


def install_extension(ext_dir: Path, plugin_src: Path, data_dir: Path) -> bool:
    sdk_src = find_wb_sdk()
    old_sdk = ext_dir / "ui" / "wb.js"
    if sdk_src is None and old_sdk.is_file():
        sdk_src = old_sdk
    if ext_dir.exists():
        shutil.rmtree(ext_dir)
    (ext_dir / "ui").mkdir(parents=True)
    (ext_dir / "assets").mkdir(parents=True)
    src = REPO / "workbuddy" / "extension"
    shutil.copy2(src / "extension.json", ext_dir / "extension.json")
    shutil.copy2(src / "distribution.request.json", ext_dir / "distribution.request.json")
    shutil.copy2(src / "ui" / "index.html", ext_dir / "ui" / "index.html")
    shutil.copy2(REPO / "assets" / "logo.svg", ext_dir / "assets" / "icon.svg")
    (ext_dir / "server").mkdir(parents=True, exist_ok=True)
    shutil.copy2(src / "server" / "index.cjs", ext_dir / "server" / "index.cjs")
    if sdk_src:
        shutil.copy2(sdk_src, ext_dir / "ui" / "wb.js")
        return True
    return False


def write_launchers(data_dir: Path, plugin_src: Path, python_exe: str) -> None:
    server = plugin_src / "bin" / "nettrace_server.py"
    cmd = data_dir / "start_webui.cmd"
    cmd.write_text(
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        "title NetTrace WebUI\r\n"
        f'start "" "http://{HOST}:{PORT}/"\r\n'
        f'"{python_exe}" "{server}" --http-port {PORT} --data-dir "{data_dir}"\r\n',
        encoding="utf-8",
    )
    vbs = data_dir / "start_webui_hidden.vbs"
    vbs.write_text(
        'Set sh = CreateObject("WScript.Shell")\r\n'
        f'cmd = """{python_exe}"" ""{server}"" --http-port {PORT} --data-dir ""{data_dir}"""\r\n'
        "sh.Run cmd, 0, False\r\n",
        encoding="utf-8",
    )
    appdata = os.environ.get("APPDATA")
    if appdata:
        startup = Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
        if startup.is_dir():
            shutil.copy2(vbs, startup / "NetTraceWebUI.vbs")


def port_open() -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1.0)
        return s.connect_ex((HOST, PORT)) == 0


def ensure_server(plugin_src: Path, data_dir: Path, python_exe: str) -> bool:
    if port_open():
        return True
    # 分离启动：脱离父进程作业对象（CREATE_BREAKAWAY_FROM_JOB），否则某些宿主/沙箱环境里
    # 服务进程后续再拉起 universal-netlist 子进程会异常退出（曾遇到 exit=5）。
    cmd = [python_exe, str(plugin_src / "bin" / "nettrace_server.py"), "--http-port", str(PORT), "--data-dir", str(data_dir)]
    if os.name == "nt":
        flag_sets = [0x00000008 | 0x00000200 | 0x01000000, 0x00000008 | 0x00000200]  # DETACHED|NEW_GROUP|BREAKAWAY, fallback
        for flags in flag_sets:
            try:
                subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 creationflags=flags, close_fds=True)
                break
            except OSError:
                continue
    else:
        subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True, close_fds=True)
    for _ in range(20):
        time.sleep(0.5)
        if port_open():
            try:
                with urllib.request.urlopen(f"http://{HOST}:{PORT}/", timeout=3) as r:
                    if r.status == 200:
                        return True
            except Exception:
                pass
    return False


def main() -> int:
    python_exe = sys.executable or "python"
    backup_dir = WB_DIR / "plugins" / ".nettrace-install-backup"
    step(f"WorkBuddy 配置目录: {WB_DIR}")

    # ---- 1. 装配插件到本地市场 ----
    market_dir = WB_DIR / "plugins" / "marketplaces" / MARKETPLACE
    plugin_src = market_dir / PLUGIN_NAME
    src_manifest = load_json(REPO / "workbuddy" / "plugin" / ".codebuddy-plugin" / "plugin.json", {})
    version = str(src_manifest.get("version", "1.0.0"))
    assemble_plugin(plugin_src, version)
    step(f"插件包已装配: {plugin_src} (v{version})")

    # ---- 2. 注册本地市场 ----
    market_manifest_path = market_dir / ".codebuddy-plugin" / "marketplace.json"
    market_manifest = load_json(market_manifest_path, {
        "name": MARKETPLACE,
        "description": f"{MARKETPLACE} marketplace (auto-generated)",
        "plugins": [],
    })
    plugins = market_manifest.setdefault("plugins", [])
    entry = {
        "name": PLUGIN_NAME,
        "source": f"./{PLUGIN_NAME}",
        "description": src_manifest.get("description", ""),
        "version": version,
    }
    for i, item in enumerate(plugins):
        if isinstance(item, dict) and item.get("name") == PLUGIN_NAME:
            plugins[i] = entry
            break
    else:
        plugins.append(entry)
    save_json(market_manifest_path, market_manifest)

    # ---- 3. 写入客户端安装态 ----
    cache_dir = WB_DIR / "plugins" / "cache" / MARKETPLACE / PLUGIN_NAME / version
    if cache_dir.exists():
        shutil.rmtree(cache_dir)
    shutil.copytree(plugin_src, cache_dir)

    now = now_iso()
    ip_path = WB_DIR / "plugins" / "installed_plugins.json"
    backup(ip_path, backup_dir)
    ip = load_json(ip_path, {"version": 2, "plugins": {}})
    ip.setdefault("plugins", {})[f"{PLUGIN_NAME}@{MARKETPLACE}"] = [{
        "scope": "user",
        "installPath": str(cache_dir),
        "version": version,
        "installedAt": now,
        "lastUpdated": now,
    }]
    save_json(ip_path, ip)

    km_path = WB_DIR / "plugins" / "known_marketplaces.json"
    backup(km_path, backup_dir)
    km = load_json(km_path, {})
    km[MARKETPLACE] = {
        "manifestName": MARKETPLACE,
        "type": "directory",
        "source": {"source": "directory", "path": str(market_dir)},
        "installLocation": str(market_dir),
        "description": market_manifest.get("description", ""),
        "lastUpdated": now,
        "autoUpdate": True,
        "isBuiltIn": False,
        "manifest": market_manifest,
    }
    save_json(km_path, km)

    st_path = WB_DIR / "settings.json"
    backup(st_path, backup_dir)
    st = load_json(st_path, {})
    st.setdefault("enabledPlugins", {})[f"{PLUGIN_NAME}@{MARKETPLACE}"] = True
    save_json(st_path, st)
    step("已写入插件安装态: cache / installed_plugins.json / known_marketplaces.json / settings.json")

    # ---- 4. 全局 MCP 挂载 ----
    data_dir = WB_DIR / "plugins" / "data" / f"{PLUGIN_NAME}-{MARKETPLACE}"
    data_dir.mkdir(parents=True, exist_ok=True)
    mcp_path = WB_DIR / "mcp.json"
    backup(mcp_path, backup_dir)
    mcp = load_json(mcp_path, {"mcpServers": {}})
    mcp.setdefault("mcpServers", {})["nettrace-app"] = {
        "type": "stdio",
        "command": "python",
        "args": [str(cache_dir / "bin" / "nettrace_server.py"), "--data-dir", str(data_dir)],
        "env": {"UNIVERSAL_NETLIST_CACHE": "1", "PYTHONUTF8": "1"},
        "disabled": False,
    }
    save_json(mcp_path, mcp)
    step("已向全局 mcp.json 挂载 nettrace-app")

    # ---- 5. 本地 UI 扩展 ----
    ext_dir = WB_DIR / "extensions-dev" / PLUGIN_NAME
    has_sdk = install_extension(ext_dir, plugin_src, data_dir)
    step(f"UI 扩展已写入: {ext_dir}" + ("" if has_sdk else "（⚠ 未找到 wb.js 访客 SDK，页面可能无法握手；可用 WORKBUDDY_WB_SDK 指定）"))

    # ---- 6. 自启脚本 + 拉起后台服务 ----
    write_launchers(data_dir, plugin_src, python_exe)
    ok = ensure_server(plugin_src, data_dir, python_exe)
    step(f"后台 WebUI: http://{HOST}:{PORT}/ " + ("已在线" if ok else "⚠ 启动失败，请检查端口 18765"))

    print(
        "\n完成 ✅  请彻底退出并重新打开 WorkBuddy，重启后：\n"
        "  · 左侧「发现 / 更多 → 自定义菜单」里把「NetTrace 原理图透视」拖到左侧栏常驻；\n"
        f"  · 或直接用浏览器打开 http://{HOST}:{PORT}/ ；\n"
        f"  · 备份文件位于 {backup_dir}。"
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
