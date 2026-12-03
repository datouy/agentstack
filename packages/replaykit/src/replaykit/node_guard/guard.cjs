/**
 * replaykit 注入到 Node 进程的守卫（自动生成，勿手改）。
 *
 * 与 Python 的 sitecustomize 对应：`NODE_OPTIONS=--require <本文件>` 让**所有** Node
 * 子进程在启动时加载它，于是 net / dns / fetch(undici) 全部经过同一道闸门：
 *   - 非 loopback 目标一律 ECONNREFUSED，并写进 netlog.jsonl；
 *   - 不做 DNS 解析（免得泄漏域名，也免得 DNS 抖动让回放变不确定）。
 *
 * 限制（诚实写在这里，也写进 README）：它拦的是 Node 标准库这一层。子进程用
 * 静态链接的原生 addon 直接 syscall 就能绕过 —— 那需要容器级隔离。
 */
"use strict";

const net = require("node:net");
const dns = require("node:dns");
const fs = require("node:fs");

let cfg = { mode: "observe", netlog: "", allow: ["127.0.0.1", "::1", "localhost"] };
try {
  cfg = JSON.parse(fs.readFileSync(process.env.REPLAYKIT_GUARD_CONFIG, "utf8"));
} catch (error) {
  // 配置缺失就退化成「只记录不拦截」，绝不把被测进程搞崩
}

const ALLOW = new Set((cfg.allow || []).map((h) => String(h).toLowerCase()));

function isLoopback(host) {
  const name = String(host || "").toLowerCase().replace(/^\[|\]$/g, "");
  if (!name) return true;
  if (ALLOW.has(name)) return true;
  if (name.startsWith("127.") || name === "::1" || name === "0.0.0.0") return true;
  return false;
}

function isUnixSocket(target) {
  if (typeof target === "string") {
    return target.startsWith("/") || target.startsWith("\\\\.\\pipe\\");
  }
  return false;
}

function log(kind, host) {
  if (!cfg.netlog) return;
  try {
    fs.appendFileSync(
      cfg.netlog,
      JSON.stringify({ kind, host: String(host || ""), runtime: "node", pid: process.pid }) + "\n"
    );
  } catch (error) {
    /* 日志失败不能影响被测进程 */
  }
}

function blockError(host) {
  const error = new Error(
    `replaykit: 离线模式已切断外网访问 -> ${host}（NODE_OPTIONS guard）`
  );
  error.code = "ECONNREFUSED";
  return error;
}

if (cfg.mode === "enforce") {
  const originalConnect = net.Socket.prototype.connect;

  net.Socket.prototype.connect = function connect(...args) {
    const first = args[0];
    let host = "localhost";
    if (first && typeof first === "object" && !Array.isArray(first)) {
      host = first.host || "localhost";
      if (isUnixSocket(first.path)) return originalConnect.apply(this, args);
    } else if (typeof first === "string") {
      if (isUnixSocket(first)) return originalConnect.apply(this, args);
      host = "localhost";
    } else if (typeof args[1] === "string") {
      host = args[1];
    }
    if (!isLoopback(host)) {
      log("blocked", host);
      process.nextTick(() => this.emit("error", blockError(host)));
      return this;
    }
    log("connect", host);
    return originalConnect.apply(this, args);
  };

  const originalLookup = dns.lookup;
  dns.lookup = function lookup(hostname, ...rest) {
    if (!isLoopback(hostname)) {
      log("blocked-dns", hostname);
      const callback = rest[rest.length - 1];
      const error = Object.assign(
        new Error(`replaykit: 离线模式不做 DNS 解析 (${hostname})`),
        { code: "ENOTFOUND" }
      );
      if (typeof callback === "function") {
        process.nextTick(() => callback(error));
        return undefined;
      }
      throw error;
    }
    return originalLookup.call(dns, hostname, ...rest);
  };

  if (dns.promises && dns.promises.lookup) {
    const originalPromised = dns.promises.lookup;
    dns.promises.lookup = async function lookup(hostname, ...rest) {
      if (!isLoopback(hostname)) {
        log("blocked-dns", hostname);
        throw Object.assign(
          new Error(`replaykit: 离线模式不做 DNS 解析 (${hostname})`),
          { code: "ENOTFOUND" }
        );
      }
      return originalPromised.call(dns.promises, hostname, ...rest);
    };
  }
}
