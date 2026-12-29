#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
NetTrace MCP App Server & Standalone WebUI Preview Backend.
- Integrates universal-netlist over persistent MCP stdio (auto-installs only if missing).
- Serves the NetTrace interactive WebUI as an MCP App (`ui://nettrace/app.html`) with
  `global` (left sidebar full-page), `aux_pane` (side pane), and inline chat entrypoints.
- Supports HTML5 drag-and-drop .DSN binary chunked upload, local path loading,
  cross-page interface discovery, pin-to-SoC topology tracing, GPIO/backlight extraction,
  and automated ERC / hardware rule diagnostics.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

THIS_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = THIS_DIR.parent
sys.path.insert(0, str(THIS_DIR))

from analyzer import SchematicAnalyzer
from mcp_client import UniversalNetlistMCPClient

APP_URI = "ui://nettrace/app.html"
APP_MIME = "text/html;profile=mcp-app"


class NetTraceEngine:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.upload_dir = self.data_dir / "uploads"
        self.upload_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir = self.data_dir / "cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.recent_file = self.data_dir / "recent.json"
        self.session_file = self.data_dir / "session.json"

        self.mcp = UniversalNetlistMCPClient(self.cache_dir)
        self.analyzer = SchematicAnalyzer(self.mcp, self.cache_dir)

        self.current_dsn: str | None = None
        self.current_interface_id: str | None = None
        self.agent_open = False
        self.history_verify = None
        self._update_cache = None
        # 从磁盘恢复上次会话（即使服务随 WorkBuddy 重启，重新打开也能回到原图）
        try:
            if self.session_file.is_file():
                saved = json.loads(self.session_file.read_text(encoding="utf-8"))
                dsn = saved.get("current_dsn")
                if dsn and Path(str(dsn)).is_file():
                    self.current_dsn = str(dsn)
                    iid = saved.get("current_interface_id")
                    self.current_interface_id = str(iid) if iid else None
        except Exception:
            pass

        self._upload_buffers: dict[str, bytearray] = {}
        self._lock = threading.Lock()
        self._build_lock = threading.RLock()
        # 后台解析任务（离开页面不中断；页面重新打开后可恢复进度）
        self._job_lock = threading.RLock()
        self._job: dict[str, Any] | None = None
        self._job_cancel = False

    # ------------------------------------------------------------------
    # Background analysis job
    # ------------------------------------------------------------------
    @staticmethod
    def _now_ms() -> int:
        return int(time.time() * 1000)

    @staticmethod
    def _progress_cap_for(pct: float) -> float:
        if pct < 14:
            return 11.0
        if pct < 22:
            return 17.0
        if pct < 58:
            return 55.0
        if pct < 62:
            return 61.0
        if pct < 84:
            return 82.0
        if pct < 94:
            return 92.0
        if pct < 99:
            return 97.0
        return 99.0

    def _job_snapshot(self) -> dict[str, Any] | None:
        with self._job_lock:
            return dict(self._job) if self._job else None

    def job_active(self) -> bool:
        job = self._job_snapshot()
        return bool(job and job.get("status") in ("running", "queued"))

    def _progress_cb(self, pct: float, message: str) -> None:
        with self._job_lock:
            job = self._job
            if not job or job.get("status") != "running":
                return
            cur = float(job.get("progress") or 0.0)
            job["progress"] = max(cur, min(float(pct), 99.0))
            job["progressCap"] = max(float(job.get("progressCap") or 0.0), self._progress_cap_for(float(pct)))
            job["message"] = message
            job["updatedAt"] = self._now_ms()

    def _creep_loop(self, job_id: str) -> None:
        """解析阻塞在单个 MCP 调用（如导出网表）期间，让进度条平滑爬升到当前阶段的封顶值。"""
        while True:
            time.sleep(0.5)
            with self._job_lock:
                job = self._job
                if not job or job.get("id") != job_id or job.get("status") != "running":
                    return
                p = float(job.get("progress") or 0.0)
                cap = float(job.get("progressCap") or 99.0)
                if p < cap:
                    job["progress"] = min(cap, p + 0.35)
                    job["updatedAt"] = self._now_ms()

    def _run_job(self, job_id: str, dsn_path: str, interface_id: str | None) -> None:
        def cancelled() -> bool:
            with self._job_lock:
                return self._job_cancel or not self._job or self._job.get("id") != job_id

        threading.Thread(target=self._creep_loop, args=(job_id,), daemon=True).start()
        try:
            self.analyzer.progress_cb = self._progress_cb
            state = self.build_ui_state(dsn_path=dsn_path, interface_id=interface_id)
            if cancelled():
                if self.current_dsn == dsn_path:
                    self.current_dsn = None
                    self.current_interface_id = None
                return
            if state.get("error"):
                with self._job_lock:
                    if self._job and self._job.get("id") == job_id:
                        self._job.update(status="error", error=str(state["error"]), message="解析失败",
                                         updatedAt=self._now_ms())
                return
            with self._job_lock:
                if self._job and self._job.get("id") == job_id:
                    self._job.update(status="done", progress=100.0, message="解析完成", updatedAt=self._now_ms())
                    self._job = None
        except Exception as exc:  # noqa: BLE001
            if cancelled():
                return
            with self._job_lock:
                if self._job and self._job.get("id") == job_id:
                    self._job.update(status="error", error=str(exc), message="解析失败",
                                     updatedAt=self._now_ms())
        finally:
            self.analyzer.progress_cb = None

    def running_state(self) -> dict[str, Any]:
        """有后台任务运行时的轻量状态快照（不触发任何分析）。"""
        try:
            mcp_status = self.mcp.status()
        except Exception:  # noqa: BLE001
            mcp_status = {"connected": False, "transport": "stdio", "serverName": "universal-netlist"}
        return {
            "mcpStatus": mcp_status,
            "recentFiles": self.discover_local_dsn_files(),
            "board": None,
            "selectedInterfaceId": None,
            "activeTrace": None,
            "mcpLogs": list(self.mcp.call_logs)[:30],
            "error": None,
            "job": self._job_snapshot(),
        }

    def start_analysis(self, dsn_path: str, interface_id: str | None = None) -> dict[str, Any]:
        """启动（或在已有任务时复用）后台解析任务，立即返回任务状态。"""
        with self._job_lock:
            cur = self._job
            if cur and cur.get("status") in ("running", "queued"):
                return self.running_state()
            try:
                p = Path(str(dsn_path)).expanduser().resolve()
            except Exception:  # noqa: BLE001
                p = Path(str(dsn_path))
            job_id = "job_" + uuid.uuid4().hex[:10]
            now = self._now_ms()
            self._job = {
                "id": job_id,
                "filename": p.name,
                "path": str(p),
                "status": "running",
                "progress": 2.0,
                "progressCap": 5.0,
                "message": "准备解析…",
                "startedAt": now,
                "updatedAt": now,
                "error": None,
            }
            self._job_cancel = False
            self.current_interface_id = interface_id
        threading.Thread(
            target=self._run_job, args=(job_id, str(p), interface_id),
            daemon=True, name="nettrace-analysis",
        ).start()
        return self.running_state()

    def get_ui_state(self) -> dict[str, Any]:
        """供 app_get_state / open_nettrace 使用的统一入口：任务中返回进度，否则返回正常状态。"""
        job = self._job_snapshot()
        if job and job.get("status") in ("running", "queued"):
            return self.running_state()
        state = self.build_ui_state()
        if job and job.get("status") == "error":
            state["job"] = job
        return state

    def select_interface(self, interface_id: str) -> dict[str, Any]:
        if self.job_active():
            return self.running_state()
        self.current_interface_id = interface_id
        return self.build_ui_state(dsn_path=self.current_dsn, interface_id=interface_id)

    def close_schematic(self) -> dict[str, Any]:
        with self._job_lock:
            self._job_cancel = True
            self._job = None
        self.current_dsn = None
        self.current_interface_id = None
        return self.build_ui_state(dsn_path=None, interface_id=None)

    def ensure_connected(self) -> dict[str, Any]:
        try:
            return self.mcp.connect()
        except Exception as exc:
            return {
                "connected": False,
                "transport": "stdio",
                "serverName": "universal-netlist",
                "error": str(exc),
            }

    def discover_local_dsn_files(self) -> list[dict[str, str]]:
        found: list[str] = []
        seen: set[str] = set()

        def add_path(p_str: str) -> None:
            if not p_str:
                return
            try:
                p = Path(p_str)
                if p.is_file() and p.suffix.lower() in {".dsn", ".prjpcb", ".kicad_pro", ".kicad_sch"}:
                    norm = str(p.resolve())
                    if norm.lower() not in seen:
                        seen.add(norm.lower())
                        found.append(norm)
            except Exception:
                pass

        # 1. Recent history saved by NetTrace
        if self.recent_file.is_file():
            try:
                for item in json.loads(self.recent_file.read_text(encoding="utf-8")):
                    add_path(item)
            except Exception:
                pass

        # 2. Uploaded .DSN files
        for up in sorted(self.upload_dir.glob("*"), key=lambda x: x.stat().st_mtime, reverse=True):
            add_path(str(up))

        # 3. Inspect ~/.cache/universal-netlist/*.json parse cache probes
        un_cache = Path.home() / ".cache" / "universal-netlist"
        if un_cache.is_dir():
            for jf in sorted(un_cache.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True)[:12]:
                try:
                    with open(jf, "r", encoding="utf-8", errors="ignore") as f:
                        head = f.read(2048)
                    for m in re.finditer(r'"path"\s*:\s*"([^"]+\.(?:DSN|dsn|PrjPcb|kicad_sch))"', head):
                        raw_p = json.loads(f'"{m.group(1)}"')
                        add_path(raw_p)
                except Exception:
                    pass

        import hashlib
        out = []
        for p in found[:10]:
            fp = Path(p)
            try:
                st = fp.stat()
                sig = hashlib.sha256(f"{fp}|{st.st_size}|{st.st_mtime_ns}".encode("utf-8")).hexdigest()[:20]
                cached = (self.analyzer.cache_dir / f"{fp.stem}.{sig}.netlist.json").is_file()
                item = {
                    "path": str(fp),
                    "name": fp.name,
                    "mtime": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime)),
                    "sizeKB": round(st.st_size / 1024, 1),
                    "cached": cached,
                }
            except Exception:
                item = {"path": str(p), "name": fp.name, "mtime": "", "sizeKB": 0, "cached": False}
            out.append(item)
        return out

    def _save_recent(self, path_str: str) -> None:
        items: list[str] = [path_str]
        if self.recent_file.is_file():
            try:
                for old in json.loads(self.recent_file.read_text(encoding="utf-8")):
                    if isinstance(old, str) and old.lower() != path_str.lower():
                        items.append(old)
            except Exception:
                pass
        self.recent_file.write_text(json.dumps(items[:12], ensure_ascii=False, indent=2), encoding="utf-8")

    def _save_session(self) -> None:
        try:
            tmp = self.session_file.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(
                    {"current_dsn": self.current_dsn, "current_interface_id": self.current_interface_id},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            tmp.replace(self.session_file)
        except Exception:
            pass

    def build_ui_state(self, dsn_path: str | None = None, interface_id: str | None = None) -> dict[str, Any]:
        with self._build_lock:
            return self._build_ui_state_inner(dsn_path=dsn_path, interface_id=interface_id)

    # ------------------------------------------------------------------
    # Update check & confirmed pull (Plan A: never pull without confirmation)
    # ------------------------------------------------------------------
    def _find_git_repo(self) -> Path | None:
        candidates = [
            PLUGIN_ROOT,
            Path.home() / ".workbuddy" / "plugins" / "marketplaces" / "workbuddy-plugins-local" / "nettrace",
        ]
        for c in candidates:
            try:
                if (c / ".git").exists():
                    return c.resolve()
            except Exception:
                pass
        try:
            r = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=str(PLUGIN_ROOT),
                               capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8)
            if r.returncode == 0 and r.stdout.strip():
                return Path(r.stdout.strip()).resolve()
        except Exception:
            pass
        return None

    @staticmethod
    def _git(cwd: Path, *args: str, timeout: int = 20) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=timeout)

    def _cache_sync_status(self, repo: Path | None) -> dict[str, Any]:
        files = [
            "bin/analyzer.py", "bin/nettrace_server.py", "ui/app.html",
            "skills/nettrace/SKILL.md", "plugin.json", "com.deepseek.dsh/manifest.json",
            "deepseek/cordis.patch.yml", "platforms/install.py",
        ]
        mismatched = []
        checked = 0
        if repo:
            import hashlib
            for rel in files:
                a, b = repo / rel, PLUGIN_ROOT / rel
                if a.is_file() and b.is_file():
                    checked += 1
                    ha = hashlib.sha256(a.read_bytes()).hexdigest()
                    hb = hashlib.sha256(b.read_bytes()).hexdigest()
                    if ha != hb:
                        mismatched.append(rel)
        return {
            "synced": bool(checked) and not mismatched,
            "checkedFiles": checked,
            "mismatched": mismatched,
            "runningFrom": "cache" if "cache" in PLUGIN_ROOT.parts else "source",
        }

    def _update_info_snapshot(self) -> dict[str, Any]:
        cached = getattr(self, "_update_cache", None)
        if cached and cached.get("info"):
            return {**cached["info"], "cached": True}
        repo = self._find_git_repo()
        manifest = PLUGIN_ROOT / ".codebuddy-plugin" / "plugin.json"
        version = "unknown"
        if manifest.is_file():
            try:
                version = json.loads(manifest.read_text(encoding="utf-8")).get("version", "unknown")
            except Exception:
                pass
        return {
            "status": "unchecked", "version": version, "checkedAt": None,
            "repo": str(repo) if repo else None, "behind": None, "commits": [],
            "cacheSync": self._cache_sync_status(repo), "cached": False,
        }

    def check_update(self, force: bool = False) -> dict[str, Any]:
        now = time.time()
        cached = getattr(self, "_update_cache", None)
        if not force and cached and now - float(cached.get("at", 0)) < 1800:
            return {**cached["info"], "cached": True}
        repo = self._find_git_repo()
        base = self._update_info_snapshot()
        info = {k: v for k, v in base.items() if k != "cached"}
        info["checkedAt"] = time.strftime("%Y-%m-%d %H:%M:%S")
        info["cached"] = False
        if not repo:
            info.update({"status": "no_git", "hint": "当前运行目录非 Git 仓库，无法自动检查更新；请在源仓库执行 git pull。"})
            self._update_cache = {"at": now, "info": info}
            return info
        info["repo"] = str(repo)
        try:
            head = self._git(repo, "rev-parse", "--short", "HEAD")
            branch = self._git(repo, "rev-parse", "--abbrev-ref", "HEAD")
            dirty = self._git(repo, "status", "--porcelain")
            info["localHead"] = head.stdout.strip() if head.returncode == 0 else None
            info["branch"] = branch.stdout.strip() if branch.returncode == 0 else None
            fetch = self._git(repo, "fetch", "origin", "main", "--prune", timeout=25)
            if fetch.returncode != 0:
                info.update({"status": "error", "error": (fetch.stderr or fetch.stdout).strip()[:400],
                             "hint": "无法访问远端 origin/main；请检查网络或 Git 凭证后重试。"})
                self._update_cache = {"at": now, "info": info}
                return info
            rem = self._git(repo, "rev-parse", "--short", "origin/main")
            cnt = self._git(repo, "rev-list", "--count", "HEAD..origin/main")
            log = self._git(repo, "log", "--oneline", "HEAD..origin/main", "-n", "12")
            info["remoteHead"] = rem.stdout.strip() if rem.returncode == 0 else None
            info["behind"] = int(cnt.stdout.strip()) if cnt.returncode == 0 and cnt.stdout.strip().isdigit() else 0
            info["commits"] = [l.strip() for l in log.stdout.splitlines() if l.strip()] if log.returncode == 0 else []
            if dirty.stdout.strip():
                info.update({"status": "dirty", "dirtyCount": len(dirty.stdout.splitlines()),
                             "hint": "工作区有未提交改动，为保护本地修改已禁止自动拉取；请先 commit/stash 后再确认更新。"})
            elif info["behind"] > 0:
                info.update({"status": "update_available",
                             "hint": "点击「确认拉取并同步」将执行 git pull --ff-only origin main 并同步运行缓存；生效需重启 WorkBuddy / 后台服务。"})
            else:
                info.update({"status": "up_to_date", "hint": "本地与 origin/main 一致，无需更新。"})
        except Exception as exc:
            info.update({"status": "error", "error": str(exc)[:400],
                         "hint": "检查更新异常，请稍后重试或手工执行 git fetch。"})
        info["cacheSync"] = self._cache_sync_status(repo)
        self._update_cache = {"at": now, "info": info}
        return info

    def apply_update(self) -> dict[str, Any]:
        import shutil

        info = self.check_update(force=True)
        repo = Path(info["repo"]) if info.get("repo") else None
        if info.get("status") == "no_git" or repo is None:
            return {"ok": False, "reason": "no_git", "message": "非 Git 仓库，无法自动拉取。", "updateInfo": info}
        if info.get("status") == "dirty":
            return {"ok": False, "reason": "dirty", "message": "工作区不干净，请手工 commit/stash 后再更新。", "updateInfo": info}
        if info.get("status") == "error" and info.get("behind") is None:
            return {"ok": False, "reason": "fetch_failed", "message": info.get("error") or "fetch 失败", "updateInfo": info}
        if not info.get("behind"):
            return {"ok": True, "reason": "already_up_to_date", "message": "已是最新版本，无需拉取。", "updateInfo": info}
        try:
            pull = self._git(repo, "pull", "--ff-only", "origin", "main", timeout=90)
        except Exception as exc:
            return {"ok": False, "reason": "pull_failed", "message": str(exc)[:400], "updateInfo": info}
        if pull.returncode != 0:
            return {"ok": False, "reason": "pull_failed",
                    "message": (pull.stderr or pull.stdout).strip()[:600], "updateInfo": info}
        # 同步 WorkBuddy 运行缓存（如当前从 cache 运行）
        target = PLUGIN_ROOT
        cache_root = Path.home() / ".workbuddy" / "plugins" / "cache" / "workbuddy-plugins-local" / "nettrace"
        if repo.resolve() != PLUGIN_ROOT.resolve() and cache_root.is_dir():
            cands = [d for d in cache_root.iterdir() if d.is_dir()]
            if cands:
                target = max(cands, key=lambda d: d.stat().st_mtime)
        if target.resolve() != repo.resolve():
            shutil.copytree(repo, target, dirs_exist_ok=True,
                            ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc", "*.log", ".DS_Store"))
        sync = self._cache_sync_status(repo)
        head = self._git(repo, "rev-parse", "--short", "HEAD")
        self._update_cache = None
        return {
            "ok": True, "reason": "updated",
            "before": info.get("localHead"), "after": head.stdout.strip() if head.returncode == 0 else None,
            "cacheSynced": sync["synced"], "cacheTarget": str(target),
            "restartRequired": True,
            "message": "已拉取最新代码并同步运行缓存；请重启 WorkBuddy（或重启后台 18765 服务与 MCP 进程）以加载新代码。",
            "platformCommand": "python platforms/install.py --target all",
            "updateInfo": self.check_update(force=True),
        }

    def verify_history_trace(self, dsn_path: str, interface_id: str) -> dict[str, Any]:
        """BSP Agent 二次确认：对缓存网表重新解析并与首次链路结论逐项比对。"""
        import hashlib

        board = self.analyzer.load_schematic(dsn_path)
        cached_trace = self.analyzer.get_interface_trace(board["path"], interface_id)
        iface = next(
            (i for i in board["interfaces"] if str(i.get("id", "")).upper() == str(interface_id).upper()),
            None,
        )
        if iface is None:
            raise ValueError(f"Interface not found: {interface_id}")
        fresh = self.analyzer._trace_interface_internal(board, {**iface, "badgeSub": iface.get("subtitle", "")})

        def sigs(items, keys):
            return {tuple(str((it or {}).get(k) or "") for k in keys) for it in (items or []) if isinstance(it, dict)}

        checks = [
            ("控制脚", cached_trace.get("gpioSummary", []), fresh.get("gpioSummary", []), ("gpio", "ball", "role", "net")),
            ("转换芯片", cached_trace.get("middleChips", []), fresh.get("middleChips", []), ("refdes", "relatedCount", "bspCritical")),
            ("接口侧链路", cached_trace.get("lanes", []), fresh.get("lanes", []), ("connPinLabel", "connSignal", "bridgeRef", "bridgeRightPin")),
            ("上游链路", cached_trace.get("upstreamLanes", []), fresh.get("upstreamLanes", []), ("id", "bridgeLeftPin", "netRight")),
            ("ERC 告警", cached_trace.get("ercIssues", []), fresh.get("ercIssues", []), ("code", "title")),
            ("特别注意项", (cached_trace.get("bspReview") or {}).get("attention", []),
             (fresh.get("bspReview") or {}).get("attention", []), ("kind", "title", "severity")),
        ]
        diffs = []
        confirmed = []
        counts = {}
        for area, old, new, keys in checks:
            a, b = sigs(old, keys), sigs(new, keys)
            counts[area] = len(b)
            for row in sorted(a - b):
                diffs.append({"area": area, "kind": "消失", "text": " · ".join(x for x in row if x)})
            for row in sorted(b - a):
                diffs.append({"area": area, "kind": "新增", "text": " · ".join(x for x in row if x)})
            if a == b:
                confirmed.append(f"{area} {len(b)} 项与首次缓存完全一致")

        st = Path(board["path"]).stat()
        fp = hashlib.sha256(f"{Path(board['path']).resolve()}|{st.st_size}|{st.st_mtime_ns}".encode("utf-8")).hexdigest()[:20]
        cache_file = self.analyzer.cache_dir / f"{Path(board['path']).stem}.{fp}.netlist.json"
        try:
            import datetime
            cache_mtime = datetime.datetime.fromtimestamp(cache_file.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
        except Exception:
            cache_mtime = "未知"

        status = "confirmed" if not diffs else "updated"
        conclusion = (
            "BSP 工程师 Agent 二次确认：历史缓存数据与当前分析引擎逐项一致，首次结论准确无误。"
            if status == "confirmed"
            else f"BSP 工程师 Agent 二次确认：发现 {len(diffs)} 处差异（多为分析规则升级），已按最新结果刷新当前视图。"
        )
        review = fresh.get("bspReview") or {}
        stats = review.get("stats") or {}
        verify = {
            "status": status,
            "headline": "与首次分析逐项一致 · 数据准确无误" if status == "confirmed" else f"发现 {len(diffs)} 处差异 · 已刷新",
            "conclusion": conclusion,
            "dsnPath": board["path"],
            "interfaceId": fresh.get("interfaceId") or interface_id,
            "checkedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
            "cacheMtime": cache_mtime,
            "source": "缓存网表二次解析 + BSP 工程师 Agent 复核",
            "scopeText": " / ".join(f"{k} {v}" for k, v in counts.items()),
            "checked": counts,
            "confirmed": confirmed,
            "differences": diffs[:24],
            "diffCount": len(diffs),
            "stats": stats,
            "review": review,
        }
        self.current_dsn = board["path"]
        self.current_interface_id = fresh.get("interfaceId") or interface_id
        self.history_verify = verify
        if diffs:
            iface["_cachedTrace"] = fresh
        return verify

    def _build_ui_state_inner(self, dsn_path: str | None = None, interface_id: str | None = None) -> dict[str, Any]:
        mcp_status = self.ensure_connected()
        recent = self.discover_local_dsn_files()

        target_dsn = dsn_path or self.current_dsn

        board_summary = None
        active_trace = None
        error_msg = None

        if target_dsn:
            try:
                board = self.analyzer.load_schematic(target_dsn)
                self.current_dsn = board["path"]
                self._save_recent(board["path"])

                ifaces_public = [
                    {k: v for k, v in item.items() if k != "_cachedTrace"}
                    for item in board["interfaces"]
                ]
                chosen_id = interface_id or self.current_interface_id
                valid_ids = {i["id"].upper(): i["id"] for i in ifaces_public}
                if chosen_id and chosen_id.upper() not in valid_ids:
                    # 旧会话保存的是归并前天线座 ID（ANT1/GPS_ANT 等）时，自动落到对应无线功能模块
                    for item in ifaces_public:
                        if chosen_id.upper() in {str(a).upper() for a in item.get("antRefs", [])}:
                            chosen_id = item["id"]
                            break
                if not chosen_id or chosen_id.upper() not in valid_ids:
                    chosen_id = ifaces_public[0]["id"] if ifaces_public else None
                else:
                    chosen_id = valid_ids[chosen_id.upper()]

                self.current_interface_id = chosen_id
                if chosen_id:
                    active_trace = self.analyzer.get_interface_trace(board["path"], chosen_id)

                board_summary = {
                    "path": board["path"],
                    "filename": board["filename"],
                    "pageCount": board["pageCount"],
                    "socRef": board["socRef"],
                    "socName": board["components"].get(board["socRef"] or "", {}).get("value", "SoC"),
                    "componentCount": len(board["components"]),
                    "netCount": len(board["nets"]),
                    "interfaces": ifaces_public,
                }
            except Exception as exc:
                error_msg = str(exc)
                try:
                    import traceback
                    with open(self.data_dir / "job_error.log", "a", encoding="utf-8") as ef:
                        ef.write(f"\n=== {time.strftime('%H:%M:%S')} build_ui_state error (dsn={target_dsn}) ===\n" + traceback.format_exc())
                except Exception:
                    pass

        self._save_session()
        return {
            "mcpStatus": mcp_status,
            "recentFiles": [
                {**r, "isCurrent": bool(target_dsn and r["path"].lower() == str(target_dsn).lower())}
                for r in recent
            ],
            "historyVerify": getattr(self, "history_verify", None),
            "updateInfo": self._update_info_snapshot(),
            "board": board_summary,
            "selectedInterfaceId": self.current_interface_id,
            "activeTrace": active_trace,
            "agentOpen": bool(getattr(self, "agent_open", False)),
            "mcpLogs": list(self.mcp.call_logs)[:30],
            "error": error_msg,
        }

    def handle_upload_chunk(
        self, upload_id: str, filename: str, chunk_index: int, total_chunks: int, data_b64: str
    ) -> dict[str, Any]:
        safe_name = re.sub(r'[<>:"/\\|?*]', "_", Path(filename).name)
        raw = base64.b64decode(data_b64)
        with self._lock:
            if chunk_index == 0 or upload_id not in self._upload_buffers:
                self._upload_buffers[upload_id] = bytearray()
            self._upload_buffers[upload_id].extend(raw)

            if chunk_index + 1 < total_chunks:
                return {
                    "uploading": True,
                    "uploadId": upload_id,
                    "receivedChunks": chunk_index + 1,
                    "totalChunks": total_chunks,
                    "bytesReceived": len(self._upload_buffers[upload_id]),
                }

            full_bytes = bytes(self._upload_buffers.pop(upload_id))

        dest = self.upload_dir / safe_name
        dest.write_bytes(full_bytes)
        self.current_interface_id = None
        # 落盘后交给后台线程解析：HTTP 请求立即返回任务状态，前端改轮询进度；
        # 即便前端页面离开/刷新，解析仍在后台继续，重新打开后 app_get_state 可恢复进度。
        return self.start_analysis(str(dest))


def load_app_html() -> str:
    env_html = os.environ.get("NETTRACE_APP_HTML")
    html_path = Path(env_html) if env_html else (PLUGIN_ROOT / "ui" / "app.html")
    if html_path.is_file():
        return html_path.read_text(encoding="utf-8")
    return "<!doctype html><html><body><h2>NetTrace UI building...</h2></body></html>"


def build_tool_definitions() -> list[dict[str, Any]]:
    pane_meta = {
        "ui": {"resourceUri": APP_URI, "visibility": ["model", "app"], "csp": UI_CSP_META["csp"]},
        "ui/resourceUri": APP_URI,
        "com.google.antigravity/ui": {
            "entrypoints": [
                {"type": "aux_pane", "title": "NetTrace 原理图透视", "hideFloatingComposer": True},
                {"type": "global", "title": "NetTrace 原理图透视"},
            ]
        },
    }
    app_only_meta = {"ui": {"visibility": ["app"]}}

    return [
        {
            "name": "open_nettrace",
            "title": "NetTrace 原理图透视",
            "description": "打开 NetTrace 原理图链路透视插件 WebUI 页面。可拖入或指定 .DSN 原理图文件，可视化呈现 eDP、MiniDP、USB、串口、网口等全部对外接口跨页连接至 SoC 的完整引脚链路、转换芯片、GPIO 控制、背光与 ERC 诊断。传入 agent=\"bsp\" 时以「BSP 工程师 Agent」驱动调试视角打开并展开审图面板。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "dsn_path": {"type": "string", "description": "可选，本地 .DSN 原理图文件路径"},
                    "interface_id": {"type": "string", "description": "可选，默认选中的对外接口 ID（如 EDP、MINIDP1、USB-C2、COM1、USB1、LAN1）"},
                    "agent": {"type": "string", "description": "可选视角：bsp = 以 BSP 工程师 Agent（驱动调试视角）打开审图面板"},
                },
            },
            "_meta": pane_meta,
        },
        {
            "name": "analyze_dsn_interfaces",
            "title": "解析 DSN 原理图全部对外接口",
            "description": "通过 universal-netlist MCP 解析 .DSN 原理图，识别所有对外接口（USB、eDP、MiniDP、串口、网口、Camera、Touch 等）及其跨页页码、GPIO 数量与 ERC 异常统计。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "dsn_path": {"type": "string", "description": "原理图 .DSN 文件绝对路径"},
                },
                "required": ["dsn_path"],
            },
        },
        {
            "name": "trace_interface_chain",
            "title": "追踪指定对外接口至 SoC 的完整跨页链路",
            "description": "追踪选定对外接口（如 EDP）的所有信号引脚跨页直至主控 SoC，提取中间转换芯片、电源/背光控制、电平转换、精确 GPIO 编号及 ERC 连接错误。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "dsn_path": {"type": "string", "description": "原理图 .DSN 文件绝对路径"},
                    "interface_id": {"type": "string", "description": "接口编号，例如 EDP、MINIDP1、USB-C2、USB1、COM1、LAN1、CAMERA"},
                },
                "required": ["dsn_path", "interface_id"],
            },
        },
        {
            "name": "bsp_engineer_review",
            "title": "BSP 工程师 Agent 审图（驱动调试视角）",
            "description": "以插件内置的「BSP 工程师 Agent」角色，从驱动 bring-up / 调试视角输出指定对外接口的关联关系：特别注意的 PIN 脚/功能（关键/注意/提示分级）、SoC 引脚→控制/电平转换电路→器件引脚关联、驱动栈（SoC 控制器/桥片驱动提示）、Bring-up 调试顺序与自检清单。AI 分析原理图时应调用本工具并采用其结论，同时在插件中打开 BSP Agent 面板。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "dsn_path": {"type": "string", "description": "原理图 .DSN 文件绝对路径"},
                    "interface_id": {"type": "string", "description": "接口编号，例如 MINIDP1、EDP、USB1、COM1、LAN1、CAMERA"},
                },
                "required": ["dsn_path", "interface_id"],
            },
        },
        {
            "name": "bsp_verify_history",
            "title": "BSP 工程师 Agent 二次确认历史缓存数据",
            "description": "二次查看历史原理图时调用：从缓存网表重新解析指定接口链路，与首次缓存结论逐项比对（控制脚、转换芯片、链路、ERC、特别注意项），输出 BSP 工程师 Agent 复核报告；若发现差异则自动使用最新结果刷新当前视图，确保首次分析数据准确无误。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "dsn_path": {"type": "string", "description": "历史原理图 .DSN 文件绝对路径"},
                    "interface_id": {"type": "string", "description": "要复核的接口编号，例如 MINIDP1、EDP、COM1、LAN1"},
                },
                "required": ["dsn_path", "interface_id"],
            },
        },
        {
            "name": "app_check_update",
            "title": "检查 NetTrace 插件更新",
            "description": "通过 git fetch 检查源仓库 origin/main 是否有新版本，返回工作区状态、落后提交数、最近提交摘要与运行缓存同步状态（30 分钟内结果缓存，force=true 可强制检查）。只检查不修改本地代码。",
            "inputSchema": {
                "type": "object",
                "properties": {"force": {"type": "boolean", "description": "是否跳过 30 分钟缓存立即检查"}},
            },
            "_meta": app_only_meta,
        },
        {
            "name": "app_apply_update",
            "title": "确认后拉取 NetTrace 插件更新并同步缓存",
            "description": "仅在用户明确确认后调用：执行 git pull --ff-only origin main（工作区不干净时拒绝），随后同步 WorkBuddy 运行缓存并返回需重启提示；跨平台配置由 platforms/install.py 刷新。",
            "inputSchema": {"type": "object", "properties": {}},
            "_meta": app_only_meta,
        },
        {
            "name": "app_get_state",
            "title": "Get NetTrace UI State",
            "description": "Fetch current MCP status, recent schematics, and active trace for the NetTrace WebUI.",
            "inputSchema": {"type": "object", "properties": {}},
            "_meta": app_only_meta,
        },
        {
            "name": "app_load_dsn",
            "title": "Load DSN by Path",
            "description": "Load a schematic file from local disk path.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "dsn_path": {"type": "string"},
                    "interface_id": {"type": "string"},
                },
                "required": ["dsn_path"],
            },
            "_meta": app_only_meta,
        },
        {
            "name": "app_select_interface",
            "title": "Select External Interface",
            "description": "Select an external interface and return its full schematic topology trace.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "interface_id": {"type": "string"},
                },
                "required": ["interface_id"],
            },
            "_meta": app_only_meta,
        },
        {
            "name": "app_upload_dsn_chunk",
            "title": "Upload Dropped DSN File Chunk",
            "description": "Upload a base64 chunk of a drag-and-dropped .DSN file from the WebUI.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "upload_id": {"type": "string"},
                    "filename": {"type": "string"},
                    "chunk_index": {"type": "integer"},
                    "total_chunks": {"type": "integer"},
                    "data_b64": {"type": "string"},
                },
                "required": ["upload_id", "filename", "chunk_index", "total_chunks", "data_b64"],
            },
            "_meta": app_only_meta,
        },
        {
            "name": "app_get_mcp_logs",
            "title": "Get MCP Call Logs",
            "description": "Fetch recent universal-netlist MCP stdio JSON-RPC call logs.",
            "inputSchema": {"type": "object", "properties": {}},
            "_meta": app_only_meta,
        },
        {
            "name": "app_close_dsn",
            "title": "Close Current DSN",
            "description": "Unload the current schematic and return to the clean file drop view.",
            "inputSchema": {"type": "object", "properties": {}},
            "_meta": app_only_meta,
        },
    ]


def _state_summary_text(state: dict[str, Any]) -> str:
    board = state.get("board")
    tr = state.get("activeTrace")
    job = state.get("job")
    if board and tr:
        return (
            f"已加载原理图 {board['filename']}（共 {board['pageCount']} 页，主控 {board['socRef']}·{board['socName']}），"
            f"识别出 {len(board['interfaces'])} 个对外接口。当前展示接口：{tr['title']} ({tr['interfaceId']})，"
            f"跨页 {' → '.join(tr['pagesCrossed'])}，关键控制 GPIO {len(tr['gpioSummary'])} 个，ERC 诊断 {len(tr['ercIssues'])} 项。"
        )
    if job and job.get("status") in ("running", "queued"):
        return (
            f"正在解析 {job.get('filename', '')}（{round(float(job.get('progress') or 0))}%）："
            f"{job.get('message', '')}。解析在后台进行，离开页面不会中断。"
        )
    if job and job.get("status") == "error":
        return f"解析失败：{job.get('error')}"
    return "NetTrace 原理图链路透视面板已就绪，请拖入 .DSN 原理图文件。"


def _update_text(info: dict[str, Any]) -> str:
    st = info.get("status")
    label = {
        "up_to_date": "✅ 已是最新版本",
        "update_available": f"🟢 发现新版本（落后 {info.get('behind')} 个提交）",
        "dirty": "⚠ 工作区有未提交改动，已跳过拉取",
        "no_git": "ⓘ 当前运行目录不是 Git 仓库",
        "error": "⚠ 检查更新失败",
        "unchecked": "ⓘ 尚未检查更新",
    }.get(st, st)
    lines = [f"# NetTrace 更新检查 · {label}", "",
             f"- 分支：{info.get('branch') or '-'} · 本地 HEAD：{info.get('localHead') or '-'}",
             f"- 远端 HEAD：{info.get('remoteHead') or '-'} · 检查时间：{info.get('checkedAt') or '-'}",
             f"- 运行缓存同步：{'一致' if (info.get('cacheSync') or {}).get('synced') else '不一致'}（{info.get('cacheSync', {}).get('runningFrom', '-')}）"]
    if info.get("error"):
        lines.append(f"- 错误：{info['error']}")
    commits = info.get("commits") or []
    if commits:
        lines += ["", "## 远端新增提交"]
        lines += [f"- {c}" for c in commits[:12]]
    if info.get("hint"):
        lines += ["", info["hint"]]
    return "\n".join(lines)


def _update_apply_text(res: dict[str, Any]) -> str:
    if not res.get("ok"):
        return f"# NetTrace 更新未执行\n\n原因：{res.get('reason')}\n\n{res.get('message') or ''}"
    return (
        "# NetTrace 更新完成\n\n"
        f"- 提交：{res.get('before')} → {res.get('after')}\n"
        f"- 运行缓存同步：{'一致' if res.get('cacheSynced') else '需手工同步'}\n"
        f"- 重启提示：{res.get('message')}\n"
        f"- 其它平台：{res.get('platformCommand')}"
    )


def _history_verify_markdown(v: dict[str, Any]) -> str:
    st = v.get("status")
    badge = "✅ 二次确认通过" if st == "confirmed" else "⚠ 发现差异已刷新"
    lines = [
        f"# BSP 工程师 Agent 二次确认 · {v.get('interfaceId', '')}",
        f"> {badge} · 复核时间：{v.get('checkedAt', '')} · 来源：{v.get('source', '')}",
        "",
        f"**结论**：{v.get('conclusion', '')}",
        f"**复核范围**：{v.get('scopeText', '')}",
        "",
        "## 已确认一致",
    ]
    for item in v.get("confirmed", []):
        lines.append(f"- {item}")
    diffs = v.get("differences", [])
    if diffs:
        lines += ["", f"## 发现的差异（{len(diffs)} 处）"]
        for d in diffs[:20]:
            lines.append(f"- [{d.get('kind', '')}] {d.get('area', '')}：{d.get('text', '')}")
    att = (v.get("review") or {}).get("attention", [])
    if att:
        lines += ["", "## 最新特别注意项（前 6 项）"]
        for i, a in enumerate(att[:6], 1):
            lines.append(f"{i}. **[{a.get('severity', '')}] {a.get('title', '')}**")
            lines.append(f"   - 影响：{a.get('impact', '')}")
            lines.append(f"   - BSP 动作：{a.get('action', '')}")
    return "\n".join(lines)


def _bsp_review_markdown(trace: dict[str, Any], review: dict[str, Any]) -> str:
    if not review:
        return f"未生成 BSP 审图结果：{trace.get('title', '')}"
    lines: list[str] = []
    lines.append(f"# BSP 工程师 Agent 审图 · {trace.get('title', '')} ({trace.get('interfaceId', '')})")
    lines.append("> 视角：驱动调试 / bring-up（先供电/时钟/复位 → pinmux → 控制器 → 桥片/PHY → 中断/功能验证）")
    lines.append("")
    lines.append(f"**摘要**：{review.get('summary', '')}")
    st = review.get("stats") or {}
    lines.append(
        f"**统计**：关键 {st.get('critical', 0)} · 注意 {st.get('warning', 0)} · 提示 {st.get('info', 0)}"
        f" · 控制脚 {st.get('gpio', 0)} · 功能脚复用 {st.get('reused', 0)} · 桥片 {st.get('chips', 0)}"
    )
    lines.append("")
    lines.append("## 一、特别注意的 PIN 脚 / 功能")
    sev_cn = {"critical": "关键", "warning": "注意", "info": "提示"}
    for i, a in enumerate(review.get("attention", []) or [], 1):
        tags = "、".join(a.get("tags") or [])
        lines.append(f"{i}. **[{sev_cn.get(a.get('severity'), a.get('severity'))}] {a.get('title', '')}**" + (f"（{tags}）" if tags else ""))
        lines.append(f"   - 影响：{a.get('impact', '')}")
        lines.append(f"   - BSP 动作：{a.get('action', '')}")
    lines.append("")
    lines.append("## 二、驱动视角关联关系（SoC 引脚 → 控制/电平转换电路 → 器件引脚）")
    for r in review.get("relations", []) or []:
        flags = []
        if r.get("reuse"):
            flags.append("功能脚复用")
        if r.get("activeLow"):
            flags.append("低有效")
        flag_txt = f"［{'/'.join(flags)}］" if flags else ""
        lines.append(f"- `{r.get('from', '')}` --{r.get('via', '')}--> `{r.get('to', '')}` · {r.get('roleLabel', '')}{flag_txt}｜{r.get('meaning', '')}")
    lines.append("")
    lines.append("## 三、Bring-up 调试顺序")
    for s in review.get("bringup", []) or []:
        lines.append(f"{s.get('order', '')}. **[{s.get('phaseLabel', '')}] {s.get('title', '')}**")
        lines.append(f"   - 做法：{s.get('detail', '')}")
        lines.append(f"   - 验证：{s.get('verify', '')}")
    lines.append("")
    lines.append("## 四、驱动栈（SoC 控制器 → 桥片/PHY → 接口）")
    for d in review.get("driverStack", []) or []:
        badge = f"（{d.get('badge')}）" if d.get("badge") else ""
        lines.append(f"- **{d.get('layer', '')} · {d.get('name', '')}**{badge}：{d.get('driver', '')}")
        if d.get("pins"):
            lines.append(f"  - 关联引脚：{', '.join(str(p) for p in d['pins'][:10])}")
    lines.append("")
    lines.append("## 五、驱动自检清单")
    for c in review.get("checklist", []) or []:
        lines.append(f"- [ ] [{c.get('phase', '')}] {c.get('text', '')}")
    return "\n".join(lines)


def dispatch_tool_call(engine: NetTraceEngine, name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name == "open_nettrace":
        if args.get("agent"):
            engine.agent_open = str(args.get("agent") or "").strip().lower() in ("bsp", "bsp-engineer", "bsp_engineer", "1", "true")
        if args.get("dsn_path"):
            state = engine.start_analysis(args["dsn_path"], args.get("interface_id"))
        else:
            state = engine.get_ui_state()
        return {
            "content": [{"type": "text", "text": _state_summary_text(state)}],
            "structuredContent": state,
        }

    if name == "app_check_update":
        info = engine.check_update(force=bool(args.get("force")))
        return {
            "content": [{"type": "text", "text": _update_text(info)}],
            "structuredContent": {"updateInfo": info},
        }

    if name == "app_apply_update":
        result = engine.apply_update()
        return {
            "content": [{"type": "text", "text": _update_apply_text(result)}],
            "structuredContent": {"updateResult": result},
        }

    if name == "app_get_state":
        state = engine.get_ui_state()
        return {
            "content": [{"type": "text", "text": _state_summary_text(state)}],
            "structuredContent": state,
        }

    if name == "app_load_dsn":
        state = engine.start_analysis(args["dsn_path"], args.get("interface_id"))
        return {
            "content": [{"type": "text", "text": _state_summary_text(state)}],
            "structuredContent": state,
        }

    if name == "app_select_interface":
        iid = args["interface_id"]
        state = engine.select_interface(iid)
        return {
            "content": [{"type": "text", "text": _state_summary_text(state)}],
            "structuredContent": state,
        }

    if name == "app_upload_dsn_chunk":
        res = engine.handle_upload_chunk(
            upload_id=args["upload_id"],
            filename=args["filename"],
            chunk_index=int(args["chunk_index"]),
            total_chunks=int(args["total_chunks"]),
            data_b64=args["data_b64"],
        )
        return {
            "content": [{"type": "text", "text": _state_summary_text(res) if res.get("job") else "Chunk processed"}],
            "structuredContent": res,
        }

    if name == "app_get_mcp_logs":
        payload = {"mcpStatus": engine.mcp.status(), "mcpLogs": list(engine.mcp.call_logs)[:60]}
        job = engine._job_snapshot()
        if job:
            payload["job"] = job
        return {
            "content": [{"type": "text", "text": f"{len(payload['mcpLogs'])} MCP calls recorded"}],
            "structuredContent": payload,
        }

    if name == "app_close_dsn":
        state = engine.close_schematic()
        return {
            "content": [{"type": "text", "text": "Closed schematic"}],
            "structuredContent": state,
        }

    if name == "analyze_dsn_interfaces":
        board = engine.analyzer.load_schematic(args["dsn_path"])
        engine.current_dsn = board["path"]
        ifaces = [{k: v for k, v in i.items() if k != "_cachedTrace"} for i in board["interfaces"]]
        out = {
            "filename": board["filename"],
            "pageCount": board["pageCount"],
            "soc": f"{board['socRef']} ({board['components'].get(board['socRef'] or '', {}).get('value', '')})",
            "interfaces": ifaces,
        }
        return {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False, indent=2)}]}

    if name == "trace_interface_chain":
        tr = engine.analyzer.get_interface_trace(args["dsn_path"], args["interface_id"])
        return {"content": [{"type": "text", "text": json.dumps(tr, ensure_ascii=False, indent=2)}]}

    if name == "bsp_engineer_review":
        board = engine.analyzer.load_schematic(args["dsn_path"])
        tr = engine.analyzer.get_interface_trace(args["dsn_path"], args["interface_id"])
        engine.current_dsn = board["path"]
        engine.current_interface_id = tr.get("interfaceId") or args.get("interface_id")
        engine.agent_open = True
        review = tr.get("bspReview") or {}
        text = _bsp_review_markdown(tr, review)
        return {"content": [{"type": "text", "text": text}]}

    if name == "bsp_verify_history":
        verify = engine.verify_history_trace(args["dsn_path"], args["interface_id"])
        engine.agent_open = True
        return {
            "content": [{"type": "text", "text": _history_verify_markdown(verify)}],
            "structuredContent": {"historyVerify": verify},
        }

    return {
        "isError": True,
        "content": [{"type": "text", "text": f"Unknown tool: {name}"}],
    }


def run_mcp_stdio_loop(engine: NetTraceEngine) -> None:
    tools = build_tool_definitions()
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue

        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}

        # Notifications have no id
        if req_id is None:
            continue

        try:
            if method == "initialize":
                client_proto = params.get("protocolVersion") or "2024-11-05"
                result = {
                    "protocolVersion": client_proto,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"listChanged": False},
                    },
                    "serverInfo": {"name": "nettrace-app", "version": "1.0.0"},
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": tools}
            elif method == "resources/list":
                result = {
                    "resources": [
                        {
                            "uri": APP_URI,
                            "name": "NetTrace · 原理图链路透视插件",
                            "description": "交互式原理图对外接口跨页信号链路透视 WebUI",
                            "mimeType": APP_MIME,
                            "_meta": {"ui": UI_CSP_META},
                        }
                    ]
                }
            elif method == "resources/read":
                uri = params.get("uri", APP_URI)
                result = {
                    "contents": [
                        {
                            "uri": uri,
                            "mimeType": APP_MIME,
                            "text": load_app_html(),
                            "_meta": {"ui": UI_CSP_META},
                        }
                    ]
                }
            elif method == "tools/call":
                t_name = params.get("name", "")
                t_args = params.get("arguments") or {}
                result = None
                if t_name == "open_nettrace" or t_name.startswith("app_") or t_name in ("analyze_dsn_interfaces", "trace_interface_chain", "bsp_engineer_review", "bsp_verify_history", "app_check_update", "app_apply_update"):
                    result = proxy_to_http_backend(t_name, t_args, engine.data_dir)
                if result is None:
                    result = dispatch_tool_call(engine, t_name, t_args)
            else:
                resp = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                }
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()
                continue

            resp = {"jsonrpc": "2.0", "id": req_id, "result": result}
        except Exception as exc:
            resp = {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32000, "message": str(exc)},
            }

        sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
        sys.stdout.flush()


HTTP_BACKEND_PORT = 18765


def http_backend_healthy(timeout: float = 1.0) -> bool:
    import urllib.request

    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{HTTP_BACKEND_PORT}/healthz", timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def find_pythonw() -> str:
    """优先使用同目录下的 pythonw.exe（Windows 下绝不弹控制台窗口）。"""
    exe = Path(sys.executable)
    sibling = exe.with_name("pythonw.exe")
    if sibling.is_file():
        return str(sibling)
    return sys.executable


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return True
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        h = kernel32.OpenProcess(0x00100000, False, int(pid))  # SYNCHRONIZE
        if not h:
            return False
        try:
            # WAIT_OBJECT_0 (0) = 已退出；0x102 = WAIT_TIMEOUT = 仍在运行
            return kernel32.WaitForSingleObject(h, 0) != 0
        finally:
            kernel32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _parent_watch_thread(parent_pid: int, engine: "NetTraceEngine") -> None:
    """父进程（WorkBuddy 扩展 service 或 MCP 进程）退出后，本服务在 2 秒内自行退出并关闭子进程。"""
    while True:
        time.sleep(2.0)
        if not _is_pid_alive(parent_pid):
            try:
                engine.mcp.close()
            except Exception:
                pass
            os._exit(0)


def spawn_http_backend_process(data_dir: Path, parent_pid: int) -> int | None:
    """以 pythonw.exe + DETACHED/BREAKAWAY_FROM_JOB 拉起无窗口服务，避开 Job Object 导致的子进程 exit=5。
    同时传入 --parent-pid，使其生命周期严格跟随调用它的 WorkBuddy 宿主进程。"""
    script = Path(__file__).resolve()
    log_path = data_dir / "server_http.log"
    data_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        find_pythonw(), str(script),
        "--http-port", str(HTTP_BACKEND_PORT),
        "--data-dir", str(data_dir),
    ]
    if parent_pid > 0:
        cmd += ["--parent-pid", str(parent_pid)]
    creationflags = 0
    if os.name == "nt":
        creationflags = 0x00000008 | 0x00000200 | 0x01000000  # DETACHED_PROCESS | NEW_PROCESS_GROUP | BREAKAWAY_FROM_JOB
    log_f = open(log_path, "ab")
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(data_dir),
            stdin=subprocess.DEVNULL,
            stdout=log_f,
            stderr=log_f,
            creationflags=creationflags,
            start_new_session=(os.name != "nt"),
            close_fds=True,
        )
        return proc.pid
    finally:
        log_f.close()


def ensure_http_backend(data_dir: Path, wait_seconds: float = 12.0) -> bool:
    """由 WorkBuddy 托管的 MCP stdio 进程按需拉起共享 HTTP 后端（无窗口、随本进程退出而退出）。"""
    if http_backend_healthy(timeout=0.8):
        return True
    try:
        spawn_http_backend_process(data_dir, os.getpid())
    except Exception:
        pass
    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        if http_backend_healthy(timeout=1.0):
            return True
        time.sleep(0.4)
    return False


def proxy_to_http_backend(name: str, args: dict[str, Any], data_dir: Path) -> dict[str, Any] | None:
    import urllib.request

    if not ensure_http_backend(data_dir):
        return None
    body = json.dumps({"name": name, "arguments": args or {}}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{HTTP_BACKEND_PORT}/api/tool",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


UI_CSP_META = {
    "prefersBorder": False,
    "csp": {
        "connectDomains": ["http://127.0.0.1:*", "http://localhost:*"],
        "resourceDomains": ["http://127.0.0.1:*", "http://localhost:*"],
        "frameDomains": ["http://127.0.0.1:*", "http://localhost:*"],
    },
}


def inject_standalone_flag(html: str) -> str:
    """独立 HTTP 模式页内注入标记：即使页面被嵌套在 iframe 中，前端也走 HTTP 而不是误判为 MCP App 宿主。
    注意：必须用脚本 id 判断，不能搜 '__NETTRACE_STANDALONE__'（app.html 代码里本身就有该字符串）。"""
    marker = 'id="nt-standalone-flag"'
    flag = f'<script {marker}>window.__NETTRACE_STANDALONE__=true;</script>'
    if marker in html:
        return html
    if "<head>" in html:
        return html.replace("<head>", "<head>\n  " + flag, 1)
    return flag + html


def run_http_preview_server(engine: NetTraceEngine, port: int, preload_dsn: str | None = None) -> None:
    if preload_dsn:
        engine.build_ui_state(dsn_path=preload_dsn)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def _cors_headers(self) -> None:
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")

        def do_OPTIONS(self) -> None:
            self.send_response(204)
            self._cors_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:
            if self.path == "/" or self.path.startswith("/?"):
                html = inject_standalone_flag(load_app_html()).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self._cors_headers()
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return
            if self.path.startswith("/healthz"):
                body = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self._cors_headers()
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_error(404)

        def do_POST(self) -> None:
            if self.path == "/api/tool":
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    payload = json.loads(self.rfile.read(length).decode("utf-8"))
                    t_name = payload.get("name", "")
                    t_args = payload.get("arguments") or {}
                    res = dispatch_tool_call(engine, t_name, t_args)
                    body = json.dumps(res, ensure_ascii=False).encode("utf-8")
                    self.send_response(200)
                except Exception as exc:  # noqa: BLE001
                    body = json.dumps({"error": str(exc), "structuredContent": None}, ensure_ascii=False).encode("utf-8")
                    self.send_response(500)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self._cors_headers()
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_error(404)

    class Server(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    srv = Server(("127.0.0.1", port), Handler)
    sys.stderr.write(f"[NetTrace] Standalone WebUI running at http://127.0.0.1:{port}/\n")
    sys.stderr.flush()
    try:
        srv.serve_forever()
    finally:
        engine.mcp.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="NetTrace MCP App & WebUI Server")
    parser.add_argument("--data-dir", default=str(Path.home() / ".gemini" / "antigravity" / "plugin_data" / "nettrace"))
    parser.add_argument("--http-port", type=int, default=0, help="Run standalone HTTP WebUI server on given port")
    parser.add_argument("--preload", default=None, help="Optional .DSN path to preload")
    parser.add_argument("--parent-pid", type=int, default=0, help="Exit automatically when this parent PID dies")
    parser.add_argument("--spawn-http", action="store_true", help="Spawn detached HTTP backend (pythonw, no console) and exit")
    args = parser.parse_args()

    if args.spawn_http:
        pid = spawn_http_backend_process(Path(args.data_dir), args.parent_pid)
        sys.stdout.write(json.dumps({"pid": pid}) + "\n")
        return

    engine = NetTraceEngine(Path(args.data_dir))
    if args.http_port > 0:
        if args.parent_pid > 0:
            threading.Thread(target=_parent_watch_thread, args=(args.parent_pid, engine), daemon=True).start()
        run_http_preview_server(engine, args.http_port, args.preload)
    else:
        # stdio MCP 随 WorkBuddy 连接启动时，后台预热共享 18765 WebUI（pythonw 无窗口，--parent-pid 绑定本进程）
        threading.Thread(target=lambda: ensure_http_backend(Path(args.data_dir)), daemon=True).start()
        try:
            run_mcp_stdio_loop(engine)
        finally:
            engine.mcp.close()


if __name__ == "__main__":
    main()
