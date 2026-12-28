"use strict";
/**
 * NetTrace 本地 UI 扩展的后台 service（WorkBuddy 扩展 service，随 WorkBuddy 启停）。
 *
 * 职责：在 WorkBuddy 内托管 127.0.0.1:18765 的 Python WebUI 服务。
 * - 通过 pythonw.exe 运行 --spawn-http（无任何 cmd/控制台窗口），并由服务端以
 *   BREAKAWAY_FROM_JOB 拉起，避免 Job Object 下 universal-netlist 子进程 exit=5；
 * - 传入 --parent-pid = 本 service 进程 PID：当 WorkBuddy 退出或回收本 service 时，
 *   Python 服务在 2 秒内自行退出并清理 universal-netlist，绝不驻留系统后台；
 * - 每 3 秒巡检端口，未启动则拉起、异常退出则重启。
 */
const { spawn } = require("child_process");
const fs = require("fs");
const net = require("net");
const path = require("path");

const PORT = 18765;
const HOST = "127.0.0.1";

// <root>/extensions-dev/nettrace/server/index.cjs -> <root> = ~/.workbuddy
const ROOT = path.resolve(__dirname, "..", "..", "..");
const DATA_DIR = path.join(ROOT, "plugins", "data", "nettrace-workbuddy-plugins-local");
const LOG_FILE = path.join(DATA_DIR, "service.log");

let disposed = false;
let launching = false;
let timer = null;

function log(msg) {
  try {
    fs.mkdirSync(DATA_DIR, { recursive: true });
    fs.appendFileSync(LOG_FILE, `[${new Date().toISOString()}] ${msg}\n`, "utf8");
  } catch (_e) {
    /* ignore */
  }
}

function portOpen() {
  return new Promise((resolve) => {
    const sock = net.connect({ host: HOST, port: PORT });
    const done = (ok) => {
      sock.removeAllListeners();
      sock.destroy();
      resolve(ok);
    };
    sock.setTimeout(600, () => done(false));
    sock.once("connect", () => done(true));
    sock.once("error", () => done(false));
  });
}

function findPythonw() {
  const toWinless = (p) => {
    const w = p.replace(/python\.exe$/i, "pythonw.exe");
    return fs.existsSync(w) ? w : p;
  };
  const envPy = process.env.NETTRACE_PYTHON;
  if (envPy && fs.existsSync(envPy)) return toWinless(envPy);
  const base = path.join(ROOT, "binaries", "python", "versions");
  try {
    const dirs = fs
      .readdirSync(base)
      .filter((name) => fs.existsSync(path.join(base, name, "python.exe")))
      .sort()
      .reverse();
    if (dirs.length) return toWinless(path.join(base, dirs[0], "python.exe"));
  } catch (_e) {
    /* ignore */
  }
  return "pythonw";
}

function findServerScript() {
  const cacheBase = path.join(ROOT, "plugins", "cache", "workbuddy-plugins-local", "nettrace");
  try {
    const versions = fs
      .readdirSync(cacheBase)
      .filter((name) => fs.existsSync(path.join(cacheBase, name, "bin", "nettrace_server.py")))
      .sort()
      .reverse();
    if (versions.length) return path.join(cacheBase, versions[0], "bin", "nettrace_server.py");
  } catch (_e) {
    /* ignore */
  }
  const marketplace = path.join(
    ROOT, "plugins", "marketplaces", "workbuddy-plugins-local", "nettrace", "bin", "nettrace_server.py"
  );
  return fs.existsSync(marketplace) ? marketplace : null;
}

async function ensureServer() {
  if (disposed || launching) return;
  if (await portOpen()) return; // 已有实例（如同一个 WorkBuddy 下的另一个实例），直接复用
  const script = findServerScript();
  if (!script) {
    log("nettrace_server.py not found");
    return;
  }
  launching = true;
  const py = findPythonw();
  log(`spawn via pythonw --spawn-http (parentPid=${process.pid}): ${script}`);
  try {
    const launcher = spawn(
      py,
      [script, "--spawn-http", "--data-dir", DATA_DIR, "--parent-pid", String(process.pid)],
      { stdio: "ignore", windowsHide: true, cwd: DATA_DIR }
    );
    launcher.once("exit", (code) => {
      launching = false;
      log(`spawn launcher exited code=${code}`);
    });
    launcher.once("error", (err) => {
      launching = false;
      log(`spawn launcher error: ${err && err.message ? err.message : err}`);
    });
  } catch (err) {
    launching = false;
    log(`spawn failed: ${err && err.message ? err.message : err}`);
  }
}

function waitForPort(timeoutMs) {
  const deadline = Date.now() + timeoutMs;
  return new Promise((resolve) => {
    const tick = async () => {
      if (await portOpen()) return resolve(true);
      if (Date.now() >= deadline) return resolve(false);
      setTimeout(tick, 400);
    };
    tick();
  });
}

async function ensureBackendReady() {
  try {
    await ensureServer();
  } catch (err) {
    log(`ensureBackendReady ensureServer error: ${err && err.message ? err.message : err}`);
  }
  const ok = await waitForPort(18000);
  if (!ok) {
    // 再补拉一次（例如端口残留 TIME_WAIT 或首次 pythonw 启动慢）
    await ensureServer();
    await waitForPort(8000);
  }
  const listening = await portOpen();
  log(`methods.ensureBackend -> listening=${listening}`);
  return { ok: listening, port: PORT, pid: process.pid };
}

async function activate(_wb) {
  log("activate called (v0.0.5, with methods)");
  try {
    await ensureServer();
  } catch (_e) {
    /* ignore */
  }
  timer = setInterval(() => {
    ensureServer().catch((err) => log(`ensure failed: ${err && err.message ? err.message : err}`));
  }, 3000);
  return {
    methods: {
      ensureBackend: ensureBackendReady,
      getStatus: async () => ({ ok: await portOpen(), port: PORT, pid: process.pid }),
    },
    dispose() {
      disposed = true;
      log("dispose called");
      if (timer) {
        clearInterval(timer);
        timer = null;
      }
      // Python 服务带有 --parent-pid=本进程 PID 看门；当本 Node 进程终止时，
      // 服务端会在 2 秒内自动退出并清理其子进程。
    },
  };
}

module.exports = { activate };
