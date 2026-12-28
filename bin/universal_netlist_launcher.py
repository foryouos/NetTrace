#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Auto-detect and launch universal-netlist MCP Server (https://github.com/IntelligentElectron/universal-netlist).
- If universal-netlist is already installed locally, launches it directly with zero extra operations.
- If missing on a new machine, automatically installs it via the official install script and then starts MCP stdio.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO_URL = "https://github.com/IntelligentElectron/universal-netlist"
WIN_INSTALL_URL = "https://raw.githubusercontent.com/IntelligentElectron/universal-netlist/main/install.ps1"
UNIX_INSTALL_URL = "https://raw.githubusercontent.com/IntelligentElectron/universal-netlist/main/install.sh"


def find_universal_netlist_binary() -> str | None:
    """Locate existing universal-netlist binary without modifying the system."""
    env_override = os.environ.get("UNIVERSAL_NETLIST_BIN")
    if env_override and os.path.isfile(env_override):
        return env_override

    which_hit = shutil.which("universal-netlist")
    if which_hit and os.path.isfile(which_hit):
        return which_hit

    home = Path.home()
    candidates = []
    if os.name == "nt":
        local_app = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local")))
        candidates.extend([
            local_app / "universal-netlist" / "bin" / "universal-netlist.exe",
            home / "AppData" / "Local" / "universal-netlist" / "bin" / "universal-netlist.exe",
            home / ".local" / "bin" / "universal-netlist.exe",
            home / "bin" / "universal-netlist.exe",
        ])
    else:
        candidates.extend([
            home / ".local" / "bin" / "universal-netlist",
            Path("/usr/local/bin/universal-netlist"),
            Path("/opt/homebrew/bin/universal-netlist"),
            home / "bin" / "universal-netlist",
        ])

    for c in candidates:
        if c.is_file():
            return str(c)
    return None


def auto_install_universal_netlist() -> str | None:
    """Install universal-netlist from official GitHub installer ONLY when not installed locally."""
    sys.stderr.write(f"[NetTrace] universal-netlist not found locally. Auto-installing from {REPO_URL} ...\n")
    sys.stderr.flush()
    try:
        if os.name == "nt":
            cmd = [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                f"irm {WIN_INSTALL_URL} | iex",
            ]
            subprocess.run(cmd, stdout=sys.stderr, stderr=sys.stderr, check=True, timeout=300)
        else:
            cmd = ["bash", "-c", f"curl -fsSL {UNIX_INSTALL_URL} | bash"]
            subprocess.run(cmd, stdout=sys.stderr, stderr=sys.stderr, check=True, timeout=300)
    except Exception as exc:
        sys.stderr.write(f"[NetTrace] Auto-install universal-netlist failed: {exc}\n")
        sys.stderr.flush()
        return None

    return find_universal_netlist_binary()


def ensure_binary(auto_install: bool = True) -> str:
    binary = find_universal_netlist_binary()
    if binary:
        return binary
    if auto_install:
        binary = auto_install_universal_netlist()
        if binary:
            return binary
    raise FileNotFoundError(
        f"universal-netlist binary not found. Please install from {REPO_URL}"
    )


def main() -> int:
    try:
        binary = ensure_binary(auto_install=True)
    except FileNotFoundError as exc:
        sys.stderr.write(f"[NetTrace] ERROR: {exc}\n")
        return 1

    # Forward CLI args (or empty args for MCP stdio server mode) directly to universal-netlist
    args = [binary] + sys.argv[1:]
    env = os.environ.copy()
    env.setdefault("UNIVERSAL_NETLIST_CACHE", "1")

    proc = subprocess.Popen(
        args,
        stdin=sys.stdin,
        stdout=sys.stdout,
        stderr=sys.stderr,
        env=env,
    )
    return proc.wait()


if __name__ == "__main__":
    raise SystemExit(main())
