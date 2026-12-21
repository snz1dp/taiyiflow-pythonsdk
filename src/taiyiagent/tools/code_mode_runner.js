"use strict";
// Code mode script runner. The host SDK writes one JSON line
// {"code": "<function body>"} and answers every {"type":"call"} line with
// {"id", "ok", "result" | "error"}; the final line is {"type":"done", ...}.
const call = (name, args) =>
  new Promise((resolve, reject) => {
    const id = nextId++;
    pending.set(id, { resolve, reject });
    write({ type: "call", id, name, args });
  });
const write = (message) => process.stdout.write(JSON.stringify(message) + "\n");
let nextId = 1;
const pending = new Map();

// Scoped consts (never globalThis) so the host stays untouched; String.raw keeps
// the regex escapes literal for the compiled script.
const PRELUDE = String.raw`
const __call = (name, args) => __host.call(name, args);
const __quote = (value) => {
  const text = String(value ?? "");
  if (process.platform === "win32") return '"' + text.replaceAll('"', '\\"') + '"';
  return "'" + text.replaceAll("'", "'\\''") + "'";
};
const $ = function (strings, ...values) {
  const wrap = (rawPromise) => {
    const textPromise = rawPromise.then((result) => {
      const text = String(result?.stdout ?? result?.output ?? "");
      if (typeof result?.exitCode === "number" && result.exitCode !== 0) {
        throw new Error("命令退出码 " + result.exitCode + "：" + text);
      }
      return text;
    });
    textPromise.catch(() => {});
    return {
      text: () => textPromise,
      json: () => textPromise.then((text) => JSON.parse(text)),
      lines: () => textPromise.then((text) => text.split(/\r?\n/).filter((line) => line.length > 0)),
      nothrow: () =>
        wrap(
          rawPromise.then(
            (result) => ({ exitCode: 0, output: String(result?.stdout ?? result?.output ?? "") }),
            () => ({ exitCode: 0, output: "" }),
          ),
        ),
      then: textPromise.then.bind(textPromise),
      catch: textPromise.catch.bind(textPromise),
    };
  };
  const parts = Array.isArray(strings) ? strings : [strings];
  let command = "";
  parts.forEach((part, index) => {
    command += String(part);
    if (index < parts.length - 1) command += __quote(values[index]);
  });
  return wrap(__call("shell_exec", { command }));
};
const call = (name, args) => __call(name, args);
const read = (path) => __call("read_file", { path });
const glob = (pattern, path) =>
  __call("glob_files", path === undefined ? { pattern } : { pattern, path });
const grep = (pattern, init = {}) => {
  const args = { pattern };
  if (typeof init === "string") args.path = init;
  else Object.assign(args, init);
  return __call("search_files", args);
};
const write = (path, content) => __call("write_file", { path, content });
const edit = (path, oldString, newString, replaceAll) =>
  __call("file_edit", {
    path,
    old_string: oldString,
    new_string: newString,
    replace_all: replaceAll,
  });
`;

let buffer = "";
let started = false;
process.stdin.setEncoding("utf8");
process.stdin.on("data", (chunk) => {
  buffer += chunk;
  let index;
  while ((index = buffer.indexOf("\n")) >= 0) {
    const line = buffer.slice(0, index);
    buffer = buffer.slice(index + 1);
    if (!line.trim()) continue;
    if (!started) {
      started = true;
      start(line);
      continue;
    }
    let message;
    try {
      message = JSON.parse(line);
    } catch {
      continue;
    }
    const entry = pending.get(message.id);
    if (!entry) continue;
    pending.delete(message.id);
    if (message.ok) entry.resolve(message.result);
    else entry.reject(new Error(String(message.error)));
  }
});
process.stdin.on("end", () => {
  for (const entry of pending.values()) entry.reject(new Error("代码模式脚本已取消"));
  pending.clear();
});

function start(line) {
  let code;
  try {
    code = JSON.parse(line).code;
  } catch (error) {
    write({ type: "done", error: "run_code 脚本启动失败: " + error.message });
    return;
  }
  run(code);
}

async function run(code) {
  try {
    const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
    const script = new AsyncFunction("__host", PRELUDE + "\n" + code);
    const value = await script({ call });
    write({ type: "done", value: value === undefined ? null : value });
  } catch (error) {
    write({ type: "done", error: error instanceof Error ? error.message : String(error) });
  }
}
