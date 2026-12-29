#!/usr/bin/env node
/**
 * local_dots: mimo2codex-custom-tools-patch v1
 *
 * 幂等补丁脚本：给本机全局安装的 mimo2codex 网关（锁定 0.5.29）打
 * "custom 工具回传" 补丁，修复 Codex CLI 0.178 下 dev 任务
 * `Fatal error: tool apply_patch invoked with incompatible payload`
 * （local_dots Issue #23）。
 *
 * 根因：CLI 侧 rust-v0.178 registry 对 `custom` 类型工具只接受
 * `ToolPayload::Custom`（payload 为裸文本）；而网关 0.5.29 从不发
 * `custom_tool_call` item——非流式 respToResponses / 流式 streamToSse
 * 只发 `function_call`（JSON arguments），reqToChat 也不会回放
 * `custom_tool_call` / `custom_tool_call_output` 输入 item。
 *
 * 补丁面（3 文件 9 处锚点替换，每文件至少一处含 marker 注释）：
 *   dist/translate/reqToChat.js      1 处：switch 增加 custom_tool_call /
 *                                     custom_tool_call_output 两个 case。
 *   dist/translate/respToResponses.js 2 处：helper（collectCustomToolNames /
 *                                     extractCustomInput）+ tool_calls 循环
 *                                     custom 分支（发 custom_tool_call item）。
 *   dist/translate/streamToSse.js    6 处：helper + 类字段/构造器 +
 *                                     openToolCall addedItem 三元 +
 *                                     args delta 抑制 + finalize custom 分支
 *                                     （custom_tool_call_input.delta/.done +
 *                                     output_item.done(custom)）。
 *
 * 用法：
 *   node "D:\Python Project\local_dots\scripts\patch_mimo2codex_custom_tools.mjs"
 *
 * 包定位顺序：$MIMO2CODEX_HOME（指向 package 根目录，干跑用）→
 * `npm root -g`/node_modules/mimo2codex → %APPDATA%\npm\node_modules\mimo2codex。
 *
 * 幂等：任一 dist 文件已含 marker 即整文件跳过；三文件全已打则直接退出 0。
 * 原子：三文件全部 `node --check`（type:module 下按 ESM 解析）通过后才
 * 覆盖原文件；任一锚点失配或语法失败 → 清理 temp，原文件不动，退出 1。
 *
 * 重放（npm i -g mimo2codex@0.5.29 重装后）：直接再跑本脚本一次即可。
 * 上游修复落地后：`npm i -g mimo2codex@<new>` 并删除本脚本产出的行为。
 */

import fs from "node:fs";
import path from "node:path";
import { execFileSync } from "node:child_process";

const MARKER = "local_dots: mimo2codex-custom-tools-patch v1";
const EXPECTED_VERSION = "0.5.29";

// 与 dist tsc 产物一致：4 空格缩进，if 不强制花括号（本脚本插入代码遵循
// 相邻代码风格；node --check 只校验语法）。
const HELPERS = [
  `// ${MARKER} — carry Codex CLI "custom" tools (apply_patch etc.)`,
  `// as custom_tool_call items: the CLI only accepts a raw-text payload`,
  `// for custom tools and fatals on function_call payloads (issue #23).`,
  "function collectCustomToolNames(tools) {",
  "    const set = new Set();",
  "    if (!Array.isArray(tools))",
  "        return set;",
  "    for (const t of tools) {",
  '        if (t && t.type === "custom" && t.name)',
  "            set.add(t.name);",
  '        else if (t && t.type === "namespace" && Array.isArray(t.tools))',
  "            for (const inner of t.tools)",
  '                if (inner?.type === "custom" && inner.name)',
  "                    set.add(inner.name);",
  "    }",
  "    return set;",
  "}",
  "function extractCustomInput(raw) {",
  '    if (typeof raw !== "string" || raw.length === 0)',
  '        return "";',
  "    try {",
  "        const parsed = JSON.parse(raw);",
  '        if (parsed && typeof parsed === "object" && typeof parsed.input === "string")',
  "            return parsed.input;",
  "    }",
  "    catch {",
  "    }",
  "    return raw;",
  "}",
];

const EDITS = {
  "dist/translate/reqToChat.js": [
    {
      // L691 前插两个 case（锚点唯一：`case "function_call": {` 12 空格缩进）
      anchor: ['            case "function_call": {'],
      replace: [
        `            // ${MARKER}`,
        '            case "custom_tool_call": {',
        "                // The model saw this tool as the demoted { input } function",
        "                // schema, so replay it through that shape (arguments = JSON).",
        "                state.pendingToolCalls.push({",
        "                    id: item.call_id,",
        '                    type: "function",',
        "                    function: {",
        "                        name: item.name,",
        '                        arguments: JSON.stringify({ input: item.input ?? "" }),',
        "                    },",
        "                });",
        "                break;",
        "            }",
        '            case "custom_tool_call_output": {',
        "                // Responses-native shape for custom tool results: same",
        "                // tool-role routing as function_call_output.",
        "                flushAssistant(out, state);",
        "                out.push({",
        '                    role: "tool",',
        "                    tool_call_id: item.call_id,",
        "                    content: toolOutputToString(item.output),",
        "                });",
        "                break;",
        "            }",
        '            case "function_call": {',
      ],
    },
  ],
  "dist/translate/respToResponses.js": [
    {
      // L3 后插 helper（两文件各一份，不建 util 模块）
      anchor: ['import { log } from "../util/log.js";'],
      replace: ['import { log } from "../util/log.js";', ...HELPERS],
    },
    {
      // L97-98 循环开头插 custom 分支（cns 避开同块 L111 的 `const ns`）
      anchor: [
        "    if (message?.tool_calls && message.tool_calls.length > 0) {",
        "        for (const tc of message.tool_calls) {",
      ],
      replace: [
        "    if (message?.tool_calls && message.tool_calls.length > 0) {",
        `        // ${MARKER}`,
        "        const customNames = collectCustomToolNames(req.tools);",
        "        for (const tc of message.tool_calls) {",
        "            if (customNames.has(tc.function.name)) {",
        "                const ci = {",
        "                    id: newFunctionCallId(),",
        '                    type: "custom_tool_call",',
        "                    call_id: tc.id,",
        "                    name: tc.function.name,",
        "                    input: extractCustomInput(tc.function.arguments),",
        '                    status: "completed",',
        "                };",
        "                const cns = opts.namespaceMap?.get(tc.function.name);",
        "                if (cns)",
        "                    ci.namespace = cns;",
        "                output.push(ci);",
        "                continue;",
        "            }",
      ],
    },
  ],
  "dist/translate/streamToSse.js": [
    {
      // L3 后插同一份 helper
      anchor: [
        'import { createInlineThinkSplitter } from "./minimaxCompat.js"; // minimax-compat',
      ],
      replace: [
        'import { createInlineThinkSplitter } from "./minimaxCompat.js"; // minimax-compat',
        ...HELPERS,
      ],
    },
    {
      // L23 类字段
      anchor: ["    namespaceMap;"],
      replace: [
        "    namespaceMap;",
        `    // ${MARKER} — custom tool names of this request; their calls`,
        "    // are emitted as custom_tool_call items (input channel).",
        "    customToolNames = new Set();",
      ],
    },
    {
      // L28 构造器
      anchor: ["        this.namespaceMap = opts.namespaceMap;"],
      replace: [
        "        this.namespaceMap = opts.namespaceMap;",
        `        this.customToolNames = collectCustomToolNames(req.tools); // ${MARKER}`,
      ],
    },
    {
      // L149-156 openToolCall addedItem：custom → custom_tool_call + input 通道
      anchor: [
        "    const addedItem = {",
        "        id: itemId,",
        '        type: "function_call",',
        "        call_id: callId,",
        "        name: tc.name,",
        '        arguments: "",',
        '        status: "in_progress",',
        "    };",
      ],
      replace: [
        `    // ${MARKER} — custom tools open as custom_tool_call items;`,
        "    // function tools keep the arguments channel.",
        "    const addedItem = state.customToolNames.has(tc.name)",
        "        ? {",
        "            id: itemId,",
        '            type: "custom_tool_call",',
        "            call_id: callId,",
        "            name: tc.name,",
        '            input: "",',
        '            status: "in_progress",',
        "        }",
        "        : {",
        "            id: itemId,",
        '            type: "function_call",',
        "            call_id: callId,",
        "            name: tc.name,",
        '            arguments: "",',
        '            status: "in_progress",',
        "        };",
      ],
    },
    {
      // L393-401 args delta：custom 工具抑制 function 通道 delta
      // （argsBuffer 继续累加，finalize 时一次性走 custom 事件；
      //   argsEmitted 全文仅 2 处写、无读，抑制安全）
      anchor: [
        "            if (tcDelta.function?.arguments) {",
        "                tc.argsBuffer += tcDelta.function.arguments;",
        "                tc.argsEmitted = true;",
        '                emit(sink, state, "response.function_call_arguments.delta", {',
        "                    item_id: tc.itemId,",
        "                    output_index: tc.outputIndex,",
        "                    delta: tcDelta.function.arguments,",
        "                });",
        "            }",
      ],
      replace: [
        "            if (tcDelta.function?.arguments) {",
        "                tc.argsBuffer += tcDelta.function.arguments;",
        "                tc.argsEmitted = true;",
        `                // ${MARKER} — hold back function args deltas for custom`,
        "                // tools; buffered args are emitted once at finalize.",
        "                if (!state.customToolNames.has(tc.name)) {",
        '                    emit(sink, state, "response.function_call_arguments.delta", {',
        "                        item_id: tc.itemId,",
        "                        output_index: tc.outputIndex,",
        "                        delta: tcDelta.function.arguments,",
        "                    });",
        "                }",
        "            }",
      ],
    },
    {
      // L271 finalizeToolCalls 循环体顶部插 custom 分支
      // （不复用 salvageToolCallArguments：提取失败保留原文交给 CLI 软报错）
      anchor: ["        const safeArgs = salvageToolCallArguments(tc.argsBuffer, {"],
      replace: [
        "        if (tc.name && state.customToolNames.has(tc.name)) {",
        `            // ${MARKER} — finalize a custom tool call: input events +`,
        "            // custom_tool_call done item (the CLI keys off output_item.done).",
        "            const ci = {",
        "                id: tc.itemId,",
        '                type: "custom_tool_call",',
        "                call_id: tc.callId,",
        "                name: tc.name,",
        "                input: extractCustomInput(tc.argsBuffer),",
        '                status: "completed",',
        "            };",
        "            const cns = state.namespaceMap?.get(tc.name);",
        "            if (cns)",
        "                ci.namespace = cns;",
        "            if (tc.argsBuffer.length > 0) {",
        '                emit(sink, state, "response.custom_tool_call_input.delta", {',
        "                    item_id: tc.itemId,",
        "                    output_index: tc.outputIndex,",
        "                    delta: tc.argsBuffer,",
        "                });",
        "            }",
        '            emit(sink, state, "response.custom_tool_call_input.done", {',
        "                item_id: tc.itemId,",
        "                output_index: tc.outputIndex,",
        "                input: ci.input,",
        "            });",
        "            state.finalOutput.push(ci);",
        '            emit(sink, state, "response.output_item.done", {',
        "                output_index: tc.outputIndex,",
        "                item: ci,",
        "            });",
        "            continue;",
        "        }",
        "        const safeArgs = salvageToolCallArguments(tc.argsBuffer, {",
      ],
    },
  ],
};

function locatePackageRoot() {
  const candidates = [];
  if (process.env.MIMO2CODEX_HOME) candidates.push(process.env.MIMO2CODEX_HOME);
  try {
    const isWin = process.platform === "win32";
    const argv = isWin ? ["/d", "/s", "/c", "npm", "root", "-g"] : ["-c", "npm", "root", "-g"];
    const out = execFileSync(isWin ? "cmd" : "sh", argv, {
      stdio: ["ignore", "pipe", "ignore"],
      timeout: 30_000,
    })
      .toString()
      .trim();
    if (out) candidates.push(path.join(out, "node_modules", "mimo2codex"));
  } catch {
    // npm 不可用时落到 %APPDATA%\npm 兜底
  }
  if (process.env.APPDATA)
    candidates.push(path.join(process.env.APPDATA, "npm", "node_modules", "mimo2codex"));
  for (const c of candidates)
    if (c && fs.existsSync(path.join(c, "package.json"))) return c;
  console.error(
    "[FAIL] mimo2codex 包未找到。设置 MIMO2CODEX_HOME 指向 package 根目录" +
      "（含 package.json 与 dist/），或确认 npm 全局安装存在。",
  );
  return null;
}

function main() {
  const root = locatePackageRoot();
  if (!root) return 1;
  const pkg = JSON.parse(fs.readFileSync(path.join(root, "package.json"), "utf8"));
  if (pkg.version !== EXPECTED_VERSION) {
    console.error(
      `[FAIL] mimo2codex 版本为 ${pkg.version}，本补丁只适用于 ${EXPECTED_VERSION}。` +
        `先执行 npm i -g mimo2codex@${EXPECTED_VERSION} 再跑本脚本。`,
    );
    return 1;
  }

  // 1) 内存准备：全部锚点必须唯一命中，否则整体失败（原文件不动）
  const jobs = [];
  for (const rel of Object.keys(EDITS)) {
    const file = path.join(root, rel);
    const text = fs.readFileSync(file, "utf8");
    if (text.includes(MARKER)) {
      console.log(`[skip] ${rel} 已含 marker，跳过（幂等）`);
      continue;
    }
    let out = text;
    let ok = true;
    EDITS[rel].forEach((ed, i) => {
      const anchor = ed.anchor.join("\n");
      const n = out.split(anchor).length - 1;
      if (n !== 1) {
        console.error(`[FAIL] ${rel} 锚点 #${i} 命中 ${n} 次（应为 1），请人工复核`);
        ok = false;
        return;
      }
      out = out.split(anchor).join(ed.replace.join("\n"));
    });
    if (!ok) return 1;
    jobs.push({ rel, file, text: out });
    console.log(`[prep] ${rel} ${EDITS[rel].length} 处锚点替换完成`);
  }

  if (jobs.length === 0) {
    console.log("三文件均已打过补丁，无需操作（幂等退出 0）");
    return 0;
  }

  // 2) 每个新文本写同目录 .mjs temp 并 node --check（.mjs →
  //    强制 ESM 解析；--check 只解析不执行、不解析 import）
  const temps = [];
  try {
    for (const j of jobs) {
      const tmp = j.file + ".local_dots_check.mjs";
      fs.writeFileSync(tmp, j.text, "utf8");
      temps.push(tmp);
    }
    for (const tmp of temps)
      execFileSync(process.execPath, ["--check", tmp], { stdio: "pipe" });
  } catch (e) {
    console.error(`[FAIL] node --check 未通过：${String(e.message).slice(0, 400)}`);
    for (const tmp of temps) if (fs.existsSync(tmp)) fs.rmSync(tmp);
    return 1;
  }

  // 3) 全过后才落盘（copy 失败原文件不动），随后清理 temp
  try {
    jobs.forEach((j, i) => {
      fs.copyFileSync(temps[i], j.file);
      console.log(`[ok] ${j.rel} 已打补丁`);
    });
  } finally {
    for (const tmp of temps) if (fs.existsSync(tmp)) fs.rmSync(tmp);
  }
  console.log(
    `[done] ${MARKER} 已应用到 ${root}（版本 ${pkg.version}，${jobs.length} 个文件）`,
  );
  return 0;
}

process.exit(main());