/**
 * replaykit.local 的 Node 版：把工具调用写进同一条 egress。
 *
 * 服务器只看得到 HTTP，工具发生在你的进程里。三行接入，未设置
 * REPLAYKIT_BASE_URL 时全部是 no-op，可以永远留在业务代码里：
 *
 *   import { emit, toolCall } from "./replaykit.local.mjs";
 *   await emit("session.start", { goal: "修 upload 测试" });
 *   const content = await toolCall("read_file", { path }, () => readFile(path, "utf8"));
 */
const BASE = (process.env.REPLAYKIT_BASE_URL || "").replace(/\/$/, "");

export function enabled() {
  return Boolean(BASE);
}

async function post(events) {
  if (!BASE) return false;
  try {
    const response = await fetch(`${BASE}/__replaykit/events`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ events }),
    });
    return response.ok;
  } catch {
    return false; // 上报失败绝不能影响被测程序
  }
}

export async function emit(name, fields = {}) {
  return post([{ event: name, ts: Date.now() / 1000, ...fields }]);
}

/** 执行一个工具并上报 tool.call（成功/失败都记，失败带 error 字段）。 */
export async function toolCall(name, args, fn) {
  const started = Date.now();
  try {
    const result = await fn();
    await post([{
      event: "tool.call",
      name,
      arguments: args,
      result,
      ok: true,
      duration_ms: Date.now() - started,
    }]);
    return result;
  } catch (error) {
    await post([{
      event: "tool.call",
      name,
      arguments: args,
      result: null,
      ok: false,
      error: `${error.name}: ${error.message}`,
      duration_ms: Date.now() - started,
    }]);
    throw error;
  }
}

export async function fileWrite(path, sha = "") {
  return emit("file.write", { path, op: "write", sha });
}
