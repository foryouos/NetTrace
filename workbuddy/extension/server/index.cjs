"use strict";
/**
 * NetTrace 本地 UI 扩展的后台服务入口（WorkBuddy 扩展 service，随 WorkBuddy 启停）。
 *
 * 职责：托管 NetTrace 独立 WebUI 的 Python 进程（127.0.0.1:18765），保证每次
 * WorkBuddy 启动后界面都有后端可用；进程异常退出时自动重启。
 * WorkBuddy 以 fork 方式加载本文件并调用导出的 activate()。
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

let child = null;
let disposed = false;
let restartTimer = null;
let activating = false;

function log(msg) {
  try {
    fs.mkdirSync(DATA_DIR, { recursive: true });
    fs.appendFileSync(LOG_FILE, `[${new Date().toISOString()}] ${msg}\n`, "utf8");
  } catch (_e) {
    /* 忽略日志失败 */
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

function findPython() {
  const envPy = process.env.NETTRACE_PYTHON;
  if (envPy && fs.existsSync(envPy)) return envPy;
  const base = path.join(ROOT, "binaries", "python", "versions");
  try {
    const dirs = fs
      .readdirSync(base)
      .filter((name) => fs.existsSync(path.join(base, name, "python.exe")))
      .sort()
      .reverse();
    if (dirs.length) return path.join(base, dirs[0], "python.exe");
  } catch (_e) {
    /* ignore */
  }
  return "python";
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
  if (disposed) return;
  if (await portOpen()) return; // 已有实例（例如手工启动），直接复用
  if (child && child.exitCode === null) return;
  const script = findServerScript();
  if (!script) {
    log("nettrace_server.py not found, skip start");
    return;
  }
  const python = findPython();
  log(`starting: ${python} ${script}`);
  try {
    child = spawn(
      python,
      [script, "--http-port", String(PORT), "--data-dir", DATA_DIR],
      { stdio: "ignore", windowsHide: true, detached: false, cwd: DATA_DIR }
    );
  } catch (err) {
    log(`spawn failed: ${err && err.message ? err.message : err}`);
    scheduleRestart();
    return;
  }
  child.once("exit", (code, signal) => {
    log(`server exited code=${code} signal=${signal}`);
    child = null;
    scheduleRestart();
  });
  child.once("error", (err) => {
    log(`server error: ${err && err.message ? err.message : err}`);
  });
}

function scheduleRestart() {
  if (disposed || restartTimer) return;
  restartTimer = setTimeout(() => {
    restartTimer = null;
    ensureServer().catch((err) => log(`restart failed: ${err && err.message ? err.message : err}`));
  }, 1500);
}

async function activate(_wb) {
  if (activating) return { dispose() {} };
  activating = true;
  log("activate called");
  try {
    await ensureServer();
    // 兜底：个别情况下启动较慢，再检查一次
    if (!disposed && !(await portOpen())) scheduleRestart();
  } catch (err) {
    log(`activate error: ${err && err.message ? err.message : err}`);
  }
  return {
    dispose() {
      disposed = true;
      log("dispose called");
      if (restartTimer) {
        clearTimeout(restartTimer);
        restartTimer = null;
      }
      if (child && child.exitCode === null) {
        try {
          child.kill();
        } catch (_e) {
          /* ignore */
        }
      }
      child = null;
    },
  };
}

module.exports = { activate };
