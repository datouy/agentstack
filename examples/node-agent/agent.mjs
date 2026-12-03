#!/usr/bin/env node
/**
 * 跨语言证明：同一个 cassette，Node 侧也能回放。
 *
 * 它做两件事：
 *   1. 用与 `examples/demo/workspace/agent.py` **完全相同的 messages 与 tools**
 *      发第一次请求 —— 于是命中同一条录制响应（指纹是按 provider+model+messages+tools
 *      算的，与语言无关）；
 *   2. 读到 `read_file` 的工具调用后真的去读文件，用与 Python 侧逐字节相同的
 *      JSON 拼出 tool 消息，再发第二次请求，打印模型的下一步决定。
 *
 * 这同时证明了两点：cassette 不是 Python 专属；工具结果是「agent 代码给的」，
 * 所以换语言实现时，行为差异会被同一套 diff/gate 抓出来。
 *
 * 用法（由 replaykit 注入 OPENAI_BASE_URL）：
 *   replaykit run --cassette examples/demo/demo.cassette.json \
 *     --cwd examples/demo/workspace -- node examples/node-agent/agent.mjs
 */
import { readFile } from "node:fs/promises";
import { emit, fileWrite, toolCall } from "./replaykit.local.mjs";

const BASE = (process.env.OPENAI_BASE_URL || "http://127.0.0.1:1/v1").replace(/\/$/, "");
const MODEL = process.env.REPLAYKIT_DEMO_MODEL || "gpt-4o-mini";

// 与 Python 侧逐字相同的两段提示
const SYSTEM = "你是修测试的 agent。每轮只调一个工具，改完就跑测试，通过了就用一句话总结。";
const TASK =
  "tests/test_upload.py 失败：upload() 对空文件返回 None，断言期望 b''。" +
  "请先用 read_file 看测试，再改 src/upload.py，最后跑测试确认。";

// tools 里参与指纹的只有 name 与参数名（sorted），描述/类型不影响命中
const TOOLS = [
  {
    type: "function",
    function: {
      name: "read_file",
      description: "读取仓库内一个文件",
      parameters: {
        type: "object",
        properties: { path: { type: "string" } },
        required: ["path"],
      },
    },
  },
  {
    type: "function",
    function: {
      name: "write_file",
      description: "写入仓库内一个文件",
      parameters: {
        type: "object",
        properties: { path: { type: "string" }, content: { type: "string" } },
        required: ["path", "content"],
      },
    },
  },
  {
    type: "function",
    function: {
      name: "run_tests",
      description: "运行测试并返回结果",
      parameters: {
        type: "object",
        properties: { cmd: { type: "string" } },
        required: ["cmd"],
      },
    },
  },
];

/** 与 Python 的 json.dumps(obj, ensure_ascii=False, sort_keys=True) 等价。 */
function pyJson(value) {
  if (value === null) return "null";
  if (typeof value === "boolean") return value ? "true" : "false";
  if (typeof value === "number") return String(value);
  if (typeof value === "string") return JSON.stringify(value);
  if (Array.isArray(value)) return "[" + value.map(pyJson).join(", ") + "]";
  const keys = Object.keys(value).sort();
  return (
    "{" + keys.map((k) => JSON.stringify(k) + ": " + pyJson(value[k])).join(", ") + "}"
  );
}

async function callModel(messages) {
  const response = await fetch(`${BASE}/chat/completions`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Authorization: "Bearer sk-node-demo" },
    body: JSON.stringify({ model: MODEL, messages, tools: TOOLS, stream: false }),
  });
  if (!response.ok) {
    const detail = await response.text();
    throw new Error(`模型调用失败 ${response.status}: ${detail.slice(0, 300)}`);
  }
  const payload = await response.json();
  const choice = payload.choices[0];
  return { message: choice.message, finish: choice.finish_reason };
}

async function main() {
  console.log(`[node-agent] base=${BASE} model=${MODEL}`);
  await emit("session.start", { goal: "Node 侧回放同一份 cassette" });
  const messages = [
    { role: "system", content: SYSTEM },
    { role: "user", content: TASK },
  ];

  const step1 = await callModel(messages);
  const call = (step1.message.tool_calls || [])[0];
  if (!call) {
    console.log(`[node-agent] 第 1 步没有工具调用，模型说：${step1.message.content}`);
    return 0;
  }
  const args = JSON.parse(call.function.arguments || "{}");
  console.log(`[node-agent] 第 1 步 ${call.function.name}(${JSON.stringify(args)})`);

  // 真的执行工具，并上报 tool.call / file.write（与 Python 侧同一条事件流）
  let result;
  try {
    const text = await toolCall(args.path ? "read_file" : "noop", { path: args.path }, () =>
      readFile(args.path, "utf8")
    );
    result = { content: text, ok: true };
    await fileWrite(args.path, "read");
  } catch (error) {
    result = { error: `not found: ${args.path}`, ok: false };
  }
  console.log(`[node-agent] read_file -> ${String(result.content ?? "").length} chars`);

  messages.push({
    role: "assistant",
    content: step1.message.content || "",
    tool_calls: step1.message.tool_calls,
  });
  messages.push({
    role: "tool",
    tool_call_id: call.id,
    content: pyJson(result), // 必须与 Python 的 json.dumps(sort_keys=True) 逐字节相同
  });

  const step2 = await callModel(messages);
  const next = (step2.message.tool_calls || [])[0];
  if (next) {
    console.log(`[node-agent] 第 2 步 ${next.function.name}(${next.function.arguments})`);
  } else {
    console.log(`[node-agent] 第 2 步：${step2.message.content}`);
  }
  console.log("[node-agent] 同一份 cassette，Node 侧回放命中");
  return 0;
}

main().then((code) => process.exit(code)).catch((error) => {
  console.error(`[node-agent] ${error.message}`);
  process.exit(1);
});
