"use strict";
const statusLine = document.querySelector("#status");
const conversation = document.querySelector("#conversation");
const composer = document.querySelector("#composer");
const promptBox = document.querySelector("#prompt");
const send = document.querySelector("#send");
const stop = document.querySelector("#stop");
const nodes = new Map();
const stateLabels = { starting: "正在启动 Pi…", running: "Pi 正在工作…", idle: "可以继续对话", error: "本轮未完成" };
const stepLabels = { running: "进行中", inProgress: "进行中", done: "完成", failed: "未完成" };
const token = location.hash.slice(1);
let group;

function updateRow(row) {
  const step = row.type === "tool" || row.kind === "reasoning";
  let entry = nodes.get(row.id);
  if (!entry) {
    const node = document.createElement(step ? "details" : "article");
    const title = document.createElement(step ? "summary" : "strong");
    const content = document.createElement("pre");
    node.dataset.role = row.role || "";
    node.append(title, content);
    entry = { node, title, content };
    nodes.set(row.id, entry);
    if (step) {
      if (!group) {
        group = document.createElement("details");
        group.open = true;
        group.append(document.createElement("summary"));
        conversation.append(group);
      }
      group.append(node);
      group.firstElementChild.textContent = `工作流程 · ${group.children.length - 1} 步`;
    } else {
      group = null;
      conversation.append(node);
    }
  }
  // Text only: neither a model result nor a tool output is trusted HTML.
  entry.title.textContent = step
    ? `${row.title || "模型提供的推理摘要"} · ${stepLabels[row.status] || row.status}`
    : row.role === "user" ? "你" : row.kind === "error" ? "运行失败" : "Pi";
  entry.content.textContent = [row.text, row.args, row.output].filter(Boolean).join("\n\n");
  entry.content.hidden = !entry.content.textContent;
}

function connect() {
  if (!/^[\w-]{43}$/.test(token)) {
    statusLine.textContent = "请用本机 Pi Web 启动器打开对话。";
    return;
  }
  const ws = new WebSocket(`ws://${location.host}/socket`);
  ws.onopen = () => ws.send(token);
  ws.onmessage = (event) => {
    const state = JSON.parse(event.data);
    if (state.type === "error") {
      statusLine.textContent = state.text;
      return;
    }
    const atBottom = innerHeight + scrollY >= document.documentElement.scrollHeight - 160;
    for (const id of state.removed) {
      const node = nodes.get(id)?.node;
      if (!node) continue;
      const parent = node.parentElement;
      node.remove();
      nodes.delete(id);
      if (parent?.tagName === "DETAILS") {
        if (parent.children.length === 1) {
          parent.remove();
          if (parent === group) group = null;
        } else parent.firstElementChild.textContent = `工作流程 · ${parent.children.length - 1} 步`;
      }
    }
    state.rows.forEach(updateRow);
    document.querySelector("#workspace").textContent = state.cwd;
    const model = state.model?.modelId ? ` · ${state.model.modelId} / ${state.model.thinkingLevel}` : "";
    statusLine.textContent = (state.error || stateLabels[state.status] || "已连接") + model;
    send.disabled = ["running", "starting"].includes(state.status);
    stop.disabled = state.status !== "running";
    if (atBottom) window.scrollTo(0, document.documentElement.scrollHeight);
  };
  ws.onclose = () => {
    statusLine.textContent = "未连接。请从本机 Pi Web 启动器重新打开。";
    send.disabled = true;
    stop.disabled = true;
  };
  composer.addEventListener("submit", (event) => {
    event.preventDefault();
    const text = promptBox.value.trim();
    if (!text || send.disabled || ws.readyState !== WebSocket.OPEN) return;
    ws.send(JSON.stringify({ type: "prompt", text }));
    send.disabled = true;
    promptBox.value = "";
  });
  stop.addEventListener("click", () => {
    if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: "stop" }));
  });
}

connect();
