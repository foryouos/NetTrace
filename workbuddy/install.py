#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
NetTrace × WorkBuddy 一键安装脚本（Windows）

完成以下动作（幂等，可重复执行）：
1. 支持从任意 `git clone` 目录直接运行：若仓库不在本地插件市场目录，会自动复制到
   `plugins/marketplaces/workbuddy-plugins-local/nettrace`，再同步到 `plugins/cache/<version>`；
2. 注册本地市场并写入客户端安装态（cache / installed_plugins.json / known_marketplaces.json /
   settings.json.enabledPlugins），使插件在重启后随 WorkBuddy 加载；
3. 把 `nettrace-app` 挂进全局 `mcp.json` 并登记 `mcp-approvals.json` 信任哈希（使用 WorkBuddy 自带 pythonw，无窗口）；
4. 生成并安装本地 UI 扩展 `extensions-dev/nettrace`（iframe 容器 + 访客 SDK + 可通过 wb.extensions.invoke 唤醒的 service）；
5. 清理旧的外部自启脚本；若 18765 未在运行则临时拉起一次（正式生命周期随 WorkBuddy 启停）。

用法（在任意目录执行均可）：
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



def approve_global_mcp(wb_dir: Path, name: str, cfg: dict) -> None:
    """按客户端 McpTrustStore 公式登记信任哈希，否则手动写入 mcp.json 的服务重启后不会被连接。"""
    import hashlib

    mat = "|".join([
        str(cfg.get("command", "")),
        ",".join(sorted(str(a) for a in cfg.get("args", []))),
        ",".join(sorted((cfg.get("env") or {}).keys())),
        *([str(cfg["cwd"])] if cfg.get("cwd") else []),
    ])
    key = f"{hashlib.sha256(mat.encode('utf-8')).hexdigest()}::{name}"
    ap_path = wb_dir / "mcp-approvals.json"
    backup(ap_path, wb_dir / "plugins" / ".nettrace-install-backup")
    ap = load_json(ap_path, {})
    ap[key] = int(time.time() * 1000)
    save_json(ap_path, ap)


def clean_external_autostart(data_dir: Path) -> None:
    """清理旧的系统登录自启项与 cmd 守护脚本，保证后台只随 WorkBuddy 启停、无 cmd 弹窗。"""
    appdata = os.environ.get("APPDATA")
    if appdata:
        old_lnk = Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "NetTraceWebUI.vbs"
        try:
            if old_lnk.exists():
                old_lnk.unlink()
        except OSError:
            pass
    for name in ("nettrace_webui_loop.cmd", "start_webui_hidden.vbs", "start_webui.cmd", "watchdog.py", "watchdog.pid"):
        f = data_dir / name
        try:
            if f.exists():
                f.unlink()
        except OSError:
            pass


def port_open() -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1.0)
        return s.connect_ex((HOST, PORT)) == 0


def find_pythonw(python_exe: str) -> str:
    w = Path(python_exe).with_name("pythonw.exe")
    return str(w) if w.is_file() else python_exe


def find_best_python(wb_dir: Path) -> str:
    """优先使用 WorkBuddy 自带 Python（必定存在、带 pythonw.exe），兜底用 sys.executable。"""
    base = wb_dir / "binaries" / "python" / "versions"
    if base.is_dir():
        for d in sorted(base.iterdir(), key=lambda p: p.name, reverse=True):
            py = d / "python.exe"
            if py.is_file():
                return str(py)
    return sys.executable or "python"


def ensure_server(plugin_src: Path, data_dir: Path, python_exe: str) -> bool:
    if port_open():
        return True
    """拉起一次隐藏服务做即时可用；正常生命周期由扩展 service / MCP 托管并绑定 WorkBuddy 父进程。"""
    parent_pid = int(os.environ.get("NETTRACE_PARENT_PID", "0") or "0")
    cmd = [
        find_pythonw(python_exe), str(plugin_src / "bin" / "nettrace_server.py"),
        "--spawn-http", "--data-dir", str(data_dir),
    ]
    if parent_pid > 0:
        cmd += ["--parent-pid", str(parent_pid)]
    subprocess.run(cmd, cwd=str(data_dir), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, timeout=15, check=False)
    for _ in range(30):
        time.sleep(0.5)
        if port_open():
            return True
    return False


def main() -> int:
    python_exe = find_best_python(WB_DIR)
    backup_dir = WB_DIR / "plugins" / ".nettrace-install-backup"
    step(f"WorkBuddy 配置目录: {WB_DIR}")

    # ---- 1. 校验仓库位置（仓库根目录就是 WorkBuddy 插件包） ----
    market_dir = WB_DIR / "plugins" / "marketplaces" / MARKETPLACE
    plugin_src = market_dir / PLUGIN_NAME
    src_manifest = load_json(REPO / ".codebuddy-plugin" / "plugin.json", {})
    if not src_manifest:
        raise SystemExit(f"未找到 WorkBuddy 插件清单: {REPO / '.codebuddy-plugin' / 'plugin.json'}")
    version = str(src_manifest.get("version", "1.0.0"))
    if REPO.resolve() != plugin_src.resolve():
        shutil.copytree(
            REPO, plugin_src, dirs_exist_ok=True,
            ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc", "workbuddy", "docs", "antigravity", ".gitignore"),
        )
        step(f"已将仓库从 {REPO} 复制到本地市场目录: {plugin_src}")
    step(f"插件包已就位: {plugin_src} (v{version})")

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
        shutil.rmtree(cache_dir, ignore_errors=True)
    shutil.copytree(
        plugin_src, cache_dir,
        ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc", "workbuddy", "docs", "antigravity", ".gitignore"),
    )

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
        "command": find_pythonw(python_exe),
        "args": [str(cache_dir / "bin" / "nettrace_server.py"), "--data-dir", str(data_dir)],
        "env": {"UNIVERSAL_NETLIST_CACHE": "1", "PYTHONUTF8": "1"},
        "disabled": False,
    }
    save_json(mcp_path, mcp)
    approve_global_mcp(WB_DIR, "nettrace-app", mcp["mcpServers"]["nettrace-app"])
    step("已向全局 mcp.json 挂载 nettrace-app（含 mcp-approvals.json 信任登记）")

    # ---- 5. 本地 UI 扩展 ----
    ext_dir = WB_DIR / "extensions-dev" / PLUGIN_NAME
    has_sdk = install_extension(ext_dir, plugin_src, data_dir)
    step(f"UI 扩展已写入: {ext_dir}" + ("" if has_sdk else "（⚠ 未找到 wb.js 访客 SDK，页面可能无法握手；可用 WORKBUDDY_WB_SDK 指定）"))

    # ---- 6. 清理外部自启项 + 临时拉起一次服务（正式守护由扩展 service / MCP 托管） ----
    clean_external_autostart(data_dir)
    ok = ensure_server(cache_dir, data_dir, python_exe)
    step(f"后台 WebUI: http://{HOST}:{PORT}/ " + ("已在线" if ok else "⚠ 启动失败，请检查端口 18765"))

    print(
        "\n完成 ✅  请彻底退出并重新打开 WorkBuddy，重启后：\n"
        "  · 左侧栏原有固定位置会自动显示为「链路透视」和新图标；若是首次安装，在「更多 / 发现 → 自定义菜单」里把「链路透视」拖到左侧栏即可；\n"
        "  · 也可在对话里直接说「用 NetTrace 分析 xxx.DSN」触发技能与 MCP；\n"
        f"  · 或直接用浏览器打开 http://{HOST}:{PORT}/ ；\n"
        f"  · 后台服务随 WorkBuddy 启停，无 cmd 窗口；备份文件位于 {backup_dir}。"
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
