#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""NetTrace 跨平台安装器（DeepSeek Harness 优先，兼顾 Cursor / Codex / Antigravity）。

只做三件事，不改动 WorkBuddy 现有文件、不联网、不写凭据：
  1. 将技能 skills/nettrace/SKILL.md 部署到目标平台的技能发现目录；
  2. 将仓库内 mcp.json 的两个 stdio MCP 服务解析为绝对路径，写入平台 MCP 配置；
  3. 对 DeepSeek Harness 生成/合并 cordis.patch.yml（官方 @deepseek-ai/dsh-mcp-client 桥接）。

用法：
    python platforms/install.py                     # 所有平台
    python platforms/install.py --target dsh        # 仅 DeepSeek Harness
    python platforms/install.py --target cursor --project <项目目录>
    python platforms/install.py --dry-run           # 只打印将要写入的路径
"""
from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKILL_SRC = ROOT / "skills" / "nettrace" / "SKILL.md"
PATCH_SRC = ROOT / "deepseek" / "cordis.patch.yml"
MCP_SRC = ROOT / "mcp.json"

TARGETS = ("dsh", "cursor", "codex", "antigravity")


def pstr(p: Path) -> str:
    """Windows 上统一用正斜杠，避免 JSON/TOML/YAML 转义歧义。"""
    return Path(p).resolve().as_posix()


def toml_str(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def servers_for(data_dir: Path) -> dict[str, dict]:
    return {
        "nettrace": {
            "command": "python",
            "args": [pstr(ROOT / "bin" / "nettrace_server.py"), "--data-dir", pstr(data_dir)],
            "env": {"UNIVERSAL_NETLIST_CACHE": "1", "PYTHONUTF8": "1"},
        },
        "universal-netlist": {
            "command": "python",
            "args": [pstr(ROOT / "bin" / "universal_netlist_launcher.py")],
            "env": {"UNIVERSAL_NETLIST_CACHE": "1", "PYTHONUTF8": "1"},
        },
    }


def copy_skill(dst: Path, dry: bool) -> None:
    if dry:
        print(f"  [dry] skill -> {dst}")
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(SKILL_SRC, dst)
    print(f"  skill -> {dst}")


def merge_json_mcp(cfg: Path, servers: dict, dry: bool) -> None:
    if dry:
        print(f"  [dry] mcpServers -> {cfg}")
        return
    cfg.parent.mkdir(parents=True, exist_ok=True)
    data = {}
    if cfg.is_file():
        try:
            data = json.loads(cfg.read_text(encoding="utf-8")) or {}
        except Exception:
            data = {}
    data.setdefault("mcpServers", {}).update(servers)
    cfg.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"  mcpServers -> {cfg}")


def merge_marked(path: Path, text: str, tag: str, dry: bool) -> None:
    start, end = f"# >>> nettrace:{tag}", f"# <<< nettrace:{tag}"
    block = f"{start}\n{text.rstrip()}\n{end}\n"
    if dry:
        print(f"  [dry] {tag} config -> {path}")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    old = path.read_text(encoding="utf-8") if path.is_file() else ""
    if start in old and end in old:
        pre = old[: old.index(start)]
        post = old[old.index(end) + len(end) + 1 :]
        new = pre + block + post.lstrip("\n")
    else:
        new = (old.rstrip() + "\n\n" + block) if old.strip() else block
    path.write_text(new, encoding="utf-8")
    print(f"  {tag} config -> {path}")


def install_dsh(home: Path, project: Path | None, dry: bool) -> None:
    print("[DeepSeek Harness (优先)]")
    # 原生 Skill 发现：项目级 Rank100 / 用户级 Rank400 / 跨工具 Rank200
    copy_skill(home / ".dsh" / "skills" / "nettrace" / "SKILL.md", dry)
    copy_skill(home / ".agents" / "skills" / "nettrace" / "SKILL.md", dry)
    if project:
        copy_skill(project / ".dsh" / "skills" / "nettrace" / "SKILL.md", dry)

    # 官方 @deepseek-ai/dsh-mcp-client 桥接 patch
    patch = PATCH_SRC.read_text(encoding="utf-8")
    patch = patch.replace("__PLUGIN_ROOT__", pstr(ROOT)).replace(
        "__PLUGIN_DATA__", pstr(home / ".dsh" / "nettrace-data")
    )
    patch = "\n".join(line for line in patch.splitlines() if not line.lstrip().startswith("#"))
    # 写入独立可合并 patch 文件与 web profile patch（存在则幂等合并）
    merge_marked(home / ".dsh" / "nettrace" / "cordis.patch.yml", patch, "dsh", dry)
    web_patch = home / ".dsh" / "profiles" / "web" / "cordis.patch.yml"
    if web_patch.is_file() or not dry:
        merge_marked(web_patch, patch, "dsh", dry)
    print("  提示：先执行 dsh plugin --profile web add @deepseek-ai/dsh-mcp-client (>=0.1.5-rc.1)")
    print("  工具名：mcp__nettrace__* 与 mcp__universal_netlist__*；重启 dsh 生效")


def install_cursor(home: Path, project: Path | None, dry: bool) -> None:
    print("[Cursor]")
    copy_skill(home / ".cursor" / "skills" / "nettrace" / "SKILL.md", dry)
    if project:
        copy_skill(project / ".cursor" / "skills" / "nettrace" / "SKILL.md", dry)
    cfg = (project / ".cursor" / "mcp.json") if project else (home / ".cursor" / "mcp.json")
    merge_json_mcp(cfg, servers_for(home / ".cursor" / "nettrace-data"), dry)


def install_codex(home: Path, dry: bool) -> None:
    print("[OpenAI Codex]")
    copy_skill(home / ".agents" / "skills" / "nettrace" / "SKILL.md", dry)
    data_dir = home / ".codex" / "nettrace-data"
    lines = []
    for name, srv in servers_for(data_dir).items():
        lines.append(f"[mcp_servers.{name}]")
        lines.append(f"command = {toml_str(srv['command'])}")
        args = ", ".join(toml_str(a) for a in srv["args"])
        lines.append(f"args = [{args}]")
        lines.append(f"[mcp_servers.{name}.env]")
        for k, v in srv["env"].items():
            lines.append(f"{k} = {toml_str(v)}")
        lines.append("")
    merge_marked(home / ".codex" / "config.toml", "\n".join(lines), "codex", dry)


def install_antigravity(home: Path, dry: bool) -> None:
    print("[Google Antigravity]")
    copy_skill(home / ".gemini" / "config" / "skills" / "nettrace" / "SKILL.md", dry)
    cfg = home / ".gemini" / "nettrace-mcp-config.json"
    merge_json_mcp(cfg, servers_for(home / ".gemini" / "nettrace-data"), dry)
    print(f"  插件原生清单：{pstr(ROOT / 'antigravity' / 'plugin.json')} + mcp_config.json")


def main() -> None:
    ap = argparse.ArgumentParser(description="NetTrace 跨平台安装器")
    ap.add_argument("--target", choices=(*TARGETS, "all"), default="all")
    ap.add_argument("--home", type=Path, default=Path.home(), help="用户主目录（默认 ~）")
    ap.add_argument("--project", type=Path, default=None, help="项目目录（写入项目级 skill/MCP）")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    assert SKILL_SRC.is_file(), f"missing {SKILL_SRC}"
    assert PATCH_SRC.is_file(), f"missing {PATCH_SRC}"
    chosen = TARGETS if args.target == "all" else (args.target,)
    dispatch = {
        "dsh": lambda: install_dsh(args.home, args.project, args.dry_run),
        "cursor": lambda: install_cursor(args.home, args.project, args.dry_run),
        "codex": lambda: install_codex(args.home, args.dry_run),
        "antigravity": lambda: install_antigravity(args.home, args.dry_run),
    }
    for t in chosen:
        dispatch[t]()
    print("完成。WorkBuddy 侧文件未改动，功能保持原样。")


if __name__ == "__main__":
    main()
