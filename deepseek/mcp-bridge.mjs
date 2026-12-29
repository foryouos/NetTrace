// DeepSeek Harness (DSH) pure Cordis bridge for NetTrace.
// Resolves bin/*.py from its own location (no absolute paths baked into the bundle),
// speaks MCP JSON-RPC over stdio, and registers every tool as mcp__<server>__<tool>.
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

export const name = 'dsh-nettrace';
export const inject = ['tools'];

const ROOT = fileURLToPath(new URL('..', import.meta.url));
const DATA_DIR = process.env.NETTRACE_DATA_DIR
  || path.join(process.env.DSH_HOME || path.join(os.homedir(), '.dsh'), 'nettrace-data');

function pythonCmd() {
  return process.env.NETTRACE_PYTHON || (process.platform === 'win32' ? 'python' : 'python3');
}

class McpStdio {
  constructor(serverName, script, extraArgs = []) {
    this.serverName = serverName;
    this.script = script;
    this.extraArgs = extraArgs;
    this.proc = null;
    this.buf = '';
    this.nextId = 1;
    this.pending = new Map();
    this.stderrTail = '';
    this.dead = false;
  }

  start() {
    fs.mkdirSync(DATA_DIR, { recursive: true });
    const env = {
      ...process.env,
      PYTHONUTF8: '1',
      UNIVERSAL_NETLIST_CACHE: '1',
      NETTRACE_DATA_DIR: DATA_DIR,
    };
    this.proc = spawn(pythonCmd(), [this.script, ...this.extraArgs], {
      cwd: ROOT,
      env,
      stdio: ['pipe', 'pipe', 'pipe'],
    });
    this.proc.stdout.setEncoding('utf8');
    this.proc.stdout.on('data', (chunk) => {
      this.buf += chunk;
      let idx;
      while ((idx = this.buf.indexOf('\n')) >= 0) {
        const line = this.buf.slice(0, idx).trim();
        this.buf = this.buf.slice(idx + 1);
        if (!line) continue;
        try { this._onLine(JSON.parse(line)); } catch { /* ignore non-JSON stdout */ }
      }
    });
    this.proc.stderr.setEncoding('utf8');
    this.proc.stderr.on('data', (d) => { this.stderrTail = (this.stderrTail + d).slice(-2000); });
    this.proc.on('error', (err) => this._fail(err));
    this.proc.on('exit', (code, sig) => {
      this._fail(new Error(`MCP ${this.serverName} exited (${code ?? sig}): ${this.stderrTail.slice(-400)}`));
    });
  }

  _fail(err) {
    this.dead = true;
    for (const p of this.pending.values()) { clearTimeout(p.timer); p.reject(err); }
    this.pending.clear();
  }

  _onLine(msg) {
    if (msg.id == null || !this.pending.has(msg.id)) return;
    const p = this.pending.get(msg.id);
    this.pending.delete(msg.id);
    clearTimeout(p.timer);
    if (msg.error) p.reject(new Error(`MCP ${this.serverName}: ${msg.error.message || JSON.stringify(msg.error)}`));
    else p.resolve(msg.result || {});
  }

  call(method, params = {}, timeoutMs = 120000, signal = null) {
    if (this.dead) return Promise.reject(new Error(`MCP ${this.serverName} is not running`));
    const id = this.nextId++;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`MCP ${this.serverName} ${method} timeout`));
      }, timeoutMs);
      this.pending.set(id, { resolve, reject, timer });
      const onAbort = () => {
        if (this.pending.has(id)) {
          this.pending.delete(id);
          clearTimeout(timer);
          reject(new Error(`MCP ${this.serverName} ${method} aborted`));
        }
      };
      if (signal) {
        if (signal.aborted) { onAbort(); return; }
        signal.addEventListener('abort', onAbort, { once: true });
      }
      try {
        this.proc.stdin.write(JSON.stringify({ jsonrpc: '2.0', id, method, params }) + '\n');
      } catch (err) {
        this.pending.delete(id);
        clearTimeout(timer);
        reject(err);
      }
    });
  }

  notify(method, params = {}) {
    if (!this.dead) {
      try { this.proc.stdin.write(JSON.stringify({ jsonrpc: '2.0', method, params }) + '\n'); } catch { /* ignore */ }
    }
  }

  async init() {
    this.start();
    await this.call('initialize', {
      protocolVersion: '2024-11-05',
      capabilities: {},
      clientInfo: { name: 'dsh-nettrace-bridge', version: '1.1.2' },
    }, 30000);
    this.notify('notifications/initialized');
    const res = await this.call('tools/list', {}, 30000);
    return Array.isArray(res.tools) ? res.tools : [];
  }

  dispose() {
    this.dead = true;
    this._fail(new Error(`MCP ${this.serverName} disposed`));
    if (this.proc && !this.proc.killed) {
      try { this.proc.kill('SIGTERM'); } catch { /* ignore */ }
    }
  }
}

function toDshParameters(schema) {
  const props = schema?.properties || {};
  const required = new Set(schema?.required || []);
  const out = {};
  for (const [key, val] of Object.entries(props)) {
    if (!val || typeof val !== 'object') continue;
    out[key] = { ...val, required: required.has(key) };
  }
  return out;
}

export function apply(ctx) {
  const clients = [];
  ctx.effect(() => {
    const specs = [
      new McpStdio('nettrace', path.join(ROOT, 'bin', 'nettrace_server.py'), ['--data-dir', DATA_DIR]),
      new McpStdio('universal_netlist', path.join(ROOT, 'bin', 'universal_netlist_launcher.py')),
    ];
    (async () => {
      for (const client of specs) {
        clients.push(client);
        let tools;
        try {
          tools = await client.init();
        } catch (err) {
          console.error(`[dsh-nettrace] ${client.serverName} init failed:`, err?.message || err);
          continue;
        }
        for (const tool of tools) {
          const publicName = `mcp__${client.serverName}__${tool.name}`;
          ctx.tools.register({
            name: publicName,
            description: tool.description || tool.name,
            parameters: toDshParameters(tool.inputSchema),
            output: {
              schema: { type: 'string' },
              render: (_args, value) => [{ type: 'text', text: String(value) }],
            },
            async execute(args, exec) {
              const res = await client.call('tools/call', { name: tool.name, arguments: args || {} }, 180000, exec?.signal);
              const text = (res.content || [])
                .map((c) => (c.type === 'text' ? c.text : `[${c.type}]`))
                .join('\n');
              if (res.isError) throw new Error(text || `${publicName} failed`);
              return text;
            },
          });
        }
        console.error(`[dsh-nettrace] registered ${tools.length} tools from ${client.serverName}`);
      }
    })().catch((err) => console.error('[dsh-nettrace] bridge error:', err?.message || err));
    return () => { for (const c of clients) c.dispose(); };
  });
}
