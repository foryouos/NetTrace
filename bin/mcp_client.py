#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Persistent MCP Stdio JSON-RPC Client for universal-netlist.
Connects to local universal-netlist binary over stdio (MCP protocol 2024-11-05),
executes real MCP tool calls, logs call telemetry for the UI inspector, and
provides cached export_schematic netlist access.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from universal_netlist_launcher import ensure_binary


def _hidden_subprocess_kwargs() -> dict[str, Any]:
    """Windows 下隐藏子进程控制台窗口（配合 pythonw 宿主不闪 cmd 黑框）。"""
    if os.name != "nt":
        return {}
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0  # SW_HIDE
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000), "startupinfo": si}

class UniversalNetlistMCPClient:
    """Thread-safe MCP stdio client speaking JSON-RPC 2.0 to universal-netlist."""

    def __init__(self, cache_dir: str | Path) -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.binary_path: str | None = None
        self.server_version: str = "unknown"
        self.connected: bool = False
        self.available_tools: list[str] = []
        self._proc: subprocess.Popen[str] | None = None
        self._lock = threading.Lock()
        self._next_id = 1
        self.call_logs: deque[dict[str, Any]] = deque(maxlen=120)

    def connect(self) -> dict[str, Any]:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None and self.connected:
                return self.status()
            return self._start_locked()

    def _terminate_proc_locked(self) -> None:
        proc = self._proc
        self._proc = None
        self.connected = False
        if proc is None:
            return
        try:
            if proc.stdin:
                try:
                    proc.stdin.close()
                except Exception:
                    pass
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except Exception:
                    proc.kill()
        except Exception:
            pass

    def _start_locked(self) -> dict[str, Any]:
        self._terminate_proc_locked()
        t0 = time.perf_counter()
        self.binary_path = ensure_binary(auto_install=True)
        env = os.environ.copy()
        env["UNIVERSAL_NETLIST_CACHE"] = "1"

        self._proc = subprocess.Popen(
            [self.binary_path],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
            **_hidden_subprocess_kwargs(),
        )

        init_resp = self._rpc_locked(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "nettrace-plugin", "version": "1.0.0"},
            },
        )
        server_info = init_resp.get("serverInfo", {})
        self.server_version = server_info.get("version", "2.0.x")
        self._notify_locked("notifications/initialized", {})

        tools_resp = self._rpc_locked("tools/list", {})
        self.available_tools = [t.get("name", "") for t in tools_resp.get("tools", [])]
        self.connected = True
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        self._record_log("mcp.initialize", {"binary": self.binary_path}, f"Connected v{self.server_version}, {len(self.available_tools)} tools", elapsed_ms)
        return self.status()

    def status(self) -> dict[str, Any]:
        alive = self._proc is not None and self._proc.poll() is None and self.connected
        return {
            "connected": alive,
            "transport": "stdio",
            "serverName": "universal-netlist",
            "version": self.server_version,
            "binaryPath": self.binary_path,
            "toolCount": len(self.available_tools),
            "tools": self.available_tools,
        }

    def _notify_locked(self, method: str, params: dict[str, Any]) -> None:
        assert self._proc and self._proc.stdin
        payload = json.dumps({"jsonrpc": "2.0", "method": method, "params": params}, ensure_ascii=False)
        self._proc.stdin.write(payload + "\n")
        self._proc.stdin.flush()

    def _rpc_locked(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if not self._proc or self._proc.poll() is not None:
            raise RuntimeError("universal-netlist MCP process is not running")
        assert self._proc.stdin and self._proc.stdout
        req_id = self._next_id
        self._next_id += 1
        req = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        self._proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
        self._proc.stdin.flush()

        while True:
            line = self._proc.stdout.readline()
            if not line:
                detail = ""
                try:
                    code = self._proc.poll()
                    if code is None:
                        code = self._proc.wait(timeout=2)
                    detail = f" (exit={code}"
                    if self._proc.stderr:
                        tail = (self._proc.stderr.read() or "").strip()
                        if tail:
                            detail += f", stderr={tail[-500:]}"
                    detail += ")"
                except Exception:  # noqa: BLE001
                    detail = ""
                raise RuntimeError("universal-netlist MCP stdout closed unexpectedly" + detail)
            line = line.strip()
            if not line:
                continue
            msg = json.loads(line)
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise RuntimeError(f"MCP error on {method}: {msg['error']}")
                return msg.get("result", {})

    def _record_log(self, tool_name: str, args: dict[str, Any], summary: str, elapsed_ms: float, is_error: bool = False) -> None:
        self.call_logs.appendleft({
            "timestamp": time.strftime("%H:%M:%S"),
            "tool": tool_name,
            "arguments": args,
            "summary": summary,
            "elapsedMs": elapsed_ms,
            "isError": is_error,
        })

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Invoke any MCP tool on universal-netlist over stdio JSON-RPC."""
        t0 = time.perf_counter()
        with self._lock:
            last_err: Exception | None = None
            res = None
            for attempt in range(1, 4):
                if not self._proc or self._proc.poll() is not None or not self.connected:
                    self._start_locked()
                try:
                    res = self._rpc_locked("tools/call", {"name": name, "arguments": arguments})
                    last_err = None
                    break
                except Exception as exc:
                    last_err = exc
                    self._terminate_proc_locked()
                    if attempt < 3:
                        time.sleep(1.2 * attempt)
            if last_err is not None or res is None:
                raise last_err if last_err else RuntimeError(f"MCP call {name} failed")

        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        is_err = bool(res.get("isError"))
        text_blocks = [c.get("text", "") for c in res.get("content", []) if c.get("type") == "text"]
        raw_text = "\n".join(text_blocks).strip()
        parsed: dict[str, Any] = {}
        if raw_text:
            try:
                parsed = json.loads(raw_text)
            except Exception:
                parsed = {"raw": raw_text}

        compact_args = {k: (Path(v).name if k == "schematic" and isinstance(v, str) else v) for k, v in arguments.items()}
        summary = f"keys={list(parsed.keys())[:5]}" if isinstance(parsed, dict) else "ok"
        if is_err or "error" in parsed:
            summary = f"ERROR: {str(parsed.get('error') or raw_text)[:120]}"
            is_err = True
        self._record_log(name, compact_args, summary, elapsed_ms, is_err)
        return parsed

    def export_full_netlist(self, schematic_path: str) -> dict[str, Any]:
        """Export full Universal Netlist JSON (cached by file mtime + size)."""
        p = Path(schematic_path)
        if p.name.endswith(".netlist.json"):
            with open(p, "r", encoding="utf-8") as f:
                return json.load(f)

        stat = p.stat()
        fingerprint = hashlib.sha256(f"{p.resolve()}|{stat.st_size}|{stat.st_mtime_ns}".encode("utf-8")).hexdigest()[:20]
        out_file = self.cache_dir / f"{p.stem}.{fingerprint}.netlist.json"

        if not out_file.is_file():
            t0 = time.perf_counter()
            binary = self.binary_path or ensure_binary(auto_install=True)
            env = os.environ.copy()
            env["UNIVERSAL_NETLIST_CACHE"] = "1"
            cmd = [binary, "export_schematic", str(p), "--output", str(out_file), "--cache"]
            last_detail = ""
            last_code = -1
            for attempt in range(1, 6):
                if out_file.is_file():
                    break
                proc = subprocess.run(cmd, capture_output=True, text=True, env=env, **_hidden_subprocess_kwargs())
                if proc.returncode == 0:
                    break
                last_code = proc.returncode
                last_detail = (proc.stderr or proc.stdout or "").strip()
                if attempt < 5:
                    time.sleep(0.8 * attempt)
            if last_code != 0 and not out_file.is_file():
                raise RuntimeError(
                    f"universal-netlist export_schematic failed (exit={last_code})"
                    + (f": {last_detail[-600:]}" if last_detail else "")
                )
            elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
            self._record_log("export_schematic", {"schematic": p.name}, f"Exported full netlist -> {out_file.name}", elapsed_ms)

        with open(out_file, "r", encoding="utf-8") as f:
            return json.load(f)

    def close(self) -> None:
        with self._lock:
            if self._proc and self._proc.poll() is None:
                self._proc.terminate()
            self._proc = None
            self.connected = False
