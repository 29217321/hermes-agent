"use strict";
const $ = selector => document.querySelector(selector);
const form = $("#defaults");
const fields = form.elements;
const login = $("#login");
const statusLine = $("#status");
const catalog = $("#models");
const defaultModel = fields.default_model_id;
const runtimeFields = ["memory_mb", "cpus", "pids", "timeout"];
const storageFields = ["images_mb", "files_mb", "agent_mb", "user_mb", "draft_hours", "keep_days"];
const toolsets = {
  web: "联网", search: "搜索", vision: "图像理解", image_gen: "图像生成", browser: "浏览器",
  terminal: "终端", file: "文件", code_execution: "代码执行", skills: "技能", memory: "记忆",
  session_search: "会话搜索", cronjob: "定时任务", delegation: "任务委派", todo: "待办事项", tts: "语音合成"
};
let published;

function signOut() {
  form.reset();
  published = null;
  catalog.replaceChildren();
  defaultModel.replaceChildren();
  $("#tools").replaceChildren();
  login.reset();
  $("#records").replaceChildren();
  $("#native-users").replaceChildren();
  $("#native-search").reset();
  showPanel("model");
  $("#user").textContent = statusLine.textContent = "";
  $("#console").hidden = true;
  $("#welcome").hidden = false;
}

async function api(path, method = "GET", data) {
  const response = await fetch(`./api/${path}`, {
    method, headers: {"Content-Type": "application/json", "X-Management": "1"},
    body: JSON.stringify(data), cache: "no-store"
  });
  if (response.status === 401) signOut();
  if (!response.headers.get("content-type")?.includes("application/json")) {
    throw new Error(`管理服务不可用 (${response.status})`);
  }
  const result = await response.json();
  if (!response.ok) {
    const message = Array.isArray(result.detail) ? result.detail.map(item => item.msg).join("；") : result.detail;
    throw new Error(message || `请求失败 (${response.status})`);
  }
  return result;
}

function showPanel(name) {
  form.hidden = name === "sync" || name === "native";
  statusLine.hidden = form.hidden;
  for (const button of document.querySelectorAll("nav button")) {
    const id = button.getAttribute("aria-controls");
    $(`#${id}`).hidden = name !== id;
    if (name === id) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  if (name === "sync") refreshSync();
  if (name === "native") refreshUsers();
}

async function refreshUsers() {
  const list = $("#native-users");
  const note = $("#native-note");
  list.replaceChildren();
  note.textContent = "查询中…";
  try {
    const result = await api(`native-console?search=${encodeURIComponent($("#native-query").value)}`);
    if ($("#native").hidden) return;
    note.textContent = `显示 ${result.items.length} 个账号（最多 100 个），授权后请用户刷新页面。`;
    list.replaceChildren();
    for (const user of result.items) {
      const row = document.createElement("article");
      const label = document.createElement("p");
      label.textContent = `${user.display_name} · ${user.email || "未绑定邮箱"} · ${user.id}`;
      const detail = document.createElement("p");
      detail.textContent = user.container ? `容器：${user.container_name} · ${user.container}` : "尚未创建容器";
      const button = document.createElement("button");
      button.textContent = user.enabled ? "已授权 · 撤销" : "授权原生 Console";
      button.onclick = async () => {
        const warning = user.enabled ? "撤销权限并中断使用过原生模式的终端" : "允许此用户直接操作容器内 Shell";
        if (!confirm(`${warning}？\n${label.textContent}`)) return;
        button.disabled = true;
        try {
          await api(`native-console/${user.id}`, "PUT", {enabled: !user.enabled});
          await refreshUsers();
        } catch (error) {
          note.textContent = error.message;
          button.disabled = false;
        }
      };
      row.append(label, detail, button);
      list.append(row);
    }
  } catch (error) { note.textContent = error.message; }
}
$("#native-search").onsubmit = event => { event.preventDefault(); refreshUsers(); };
for (const button of document.querySelectorAll("nav button")) {
  button.onclick = () => showPanel(button.getAttribute("aria-controls"));
}

function refreshModels(selected = defaultModel.value) {
  const options = [new Option("不设置默认模型", "")];
  for (const card of catalog.children) {
    const inputs = modelInputs(card);
    const label = `${inputs.name.value.trim() || "未命名模型"} · ${inputs.version.value.trim() || "未填版本"}`;
    if (inputs.enabled.checked) options.push(new Option(label, card.dataset.id));
    card.querySelector("summary").textContent = label + (!inputs.enabled.checked ? " · 已停用" :
      card.dataset.id === selected ? " · 默认" : "");
  }
  defaultModel.replaceChildren(...options);
  defaultModel.required = options.length > 1;
  defaultModel.value = options.some(item => item.value === selected) ? selected : "";
}

function modelInputs(card) {
  return Object.fromEntries([...card.querySelectorAll("[data-field]")].map(input => [input.dataset.field, input]));
}

function addModel(model) {
  const card = $("#model-template").content.firstElementChild.cloneNode(true);
  card.dataset.id = model.id;
  const inputs = modelInputs(card);
  for (const [key, input] of Object.entries(inputs)) {
    if (input.type === "checkbox") input.checked = Boolean(model[key]);
    else input.value = model[key] ?? "";
  }
  if (!model.key_set) {
    let preset = inputs.context_length.value === "1000000";
    inputs.context_length.oninput = () => { preset = false; };
    inputs.model.addEventListener("input", () => {
      if (preset) inputs.context_length.value = inputs.model.value.trim() === "qwen4-max" ? "1000000" : "";
    });
  }
  const updateKey = () => {
    const required = !model.key_set || inputs.base_url.value.trim() !== model.base_url;
    inputs.api_token.required = required;
    inputs.api_token.placeholder = required ? "请填写密钥" : "已设置，留空保留";
    inputs.api_token.setCustomValidity(required && !inputs.api_token.value.trim() ? "请填写密钥。" : "");
  };
  inputs.base_url.oninput = inputs.api_token.oninput = updateKey;
  updateKey();
  inputs.name.oninput = inputs.version.oninput = () => refreshModels();
  inputs.enabled.onchange = () => {
    if (!inputs.enabled.checked && defaultModel.value === model.id) {
      inputs.enabled.checked = true;
      alert("请先更改平台默认模型。");
    }
    refreshModels();
  };
  card.querySelector(".remove").onclick = () => {
    if (defaultModel.value === model.id) return alert("请先更改平台默认模型。");
    if (!confirm("确认删除此模型？如已被引用，保存会失败，请改为停用。")) return;
    card.remove();
    refreshModels();
  };
  catalog.append(card);
  return card;
}

function readModel(card) {
  const model = {id: card.dataset.id};
  for (const [key, input] of Object.entries(modelInputs(card))) {
    if (key === "api_token" && !input.value.trim()) continue;
    model[key] = input.type === "checkbox" ? input.checked : input.type === "number" ?
      input.valueAsNumber : input.value.trim();
  }
  return model;
}

defaultModel.onchange = () => refreshModels();
$("#add-model").onclick = () => {
  const card = addModel({id: crypto.randomUUID(), enabled: true, supports_tools: true,
    name: "通义千问", version: "Qwen4-Max", model: "qwen4-max", context_length: 1000000});
  card.open = true;
  refreshModels();
  modelInputs(card).name.focus();
};
form.addEventListener("invalid", event => {
  showPanel(event.target.closest("section").id);
  const card = event.target.closest("details");
  if (card) card.open = true;
}, true);

function renderTools(disabled) {
  $("#tools").replaceChildren(...[...new Set([...Object.keys(toolsets), ...disabled])].map(key => {
    const label = document.createElement("label");
    label.className = "check";
    const input = document.createElement("input");
    input.type = "checkbox";
    input.value = key;
    input.checked = disabled.includes(key);
    label.append(input, toolsets[key] || key);
    return label;
  }));
}

async function load() {
  const {username, defaults: data} = await api("defaults");
  $("#user").textContent = username;
  form.reset();
  published = data;
  catalog.replaceChildren();
  data.models.forEach(addModel);
  refreshModels(data.default_model_id);
  for (const key of [...runtimeFields, "timezone", "approvals", "max_turns"]) fields[key].value = data[key];
  renderTools(data.disabled_toolsets);
  fields.uploads.checked = data.storage.enabled;
  fields.file_count.value = data.storage.count;
  for (const key of storageFields) fields[key].value = data.storage[key];
  $("#updated").textContent = data.updated_at ? `V${data.config_version} · ${new Date(data.updated_at).toLocaleString()}` : "尚未发布";
  $("#welcome").hidden = true;
  $("#console").hidden = false;
}

const syncLabels = {applied: "已同步", pending: "等待同步", failed: "同步失败"};
const states = {running: "运行中", paused: "已暂停", creating: "创建中"};
async function refreshSync(retry = false) {
  const note = $("#sync-note");
  $("#refresh").disabled = $("#retry").disabled = true;
  note.textContent = retry ? "正在重试…" : "正在读取…";
  note.className = "";
  try {
    const result = retry ? await api("sync/retry", "POST") : null;
    const {version, counts, items} = await api("sync");
    $("#version").textContent = version ? `V${version}` : "尚未发布";
    for (const [key, count] of Object.entries(counts)) $(`#${key}`).textContent = count;
    $("#records").replaceChildren(...items.map(item => {
      const card = document.createElement("article");
      const title = document.createElement("strong");
      title.textContent = `${item.name} · ${states[item.status]}`;
      const label = document.createElement("span");
      label.textContent = syncLabels[item.config_sync_status];
      label.className = item.config_sync_status;
      const detail = document.createElement("p");
      const last = item.applied_config_version === null ? "未写入" : `V${item.applied_config_version}`;
      const time = item.config_sync_at ? new Date(item.config_sync_at).toLocaleString() : "暂无";
      detail.textContent = `${item.profile} · 上次成功版本：${last} · 最近尝试：${time}`;
      card.append(title, label, detail);
      if (item.config_sync_error) {
        const error = document.createElement("p");
        error.className = "error";
        error.textContent = item.config_sync_error;
        card.append(error);
      }
      return card;
    }));
    $("#retry").disabled = !items.some(item => item.status === "running" && item.config_sync_status !== "applied");
    note.textContent = result ? `重试完成：成功 ${result.applied}，失败 ${result.failed}。` :
      items.length ? "" : "暂无可同步的智能体。";
  } catch (error) {
    note.className = "error";
    note.textContent = error.message;
  } finally {
    $("#refresh").disabled = false;
  }
}
$("#refresh").onclick = () => refreshSync();
$("#retry").onclick = () => refreshSync(true);

login.onsubmit = async event => {
  event.preventDefault();
  $("#error").textContent = "";
  $("#login button").disabled = true;
  try {
    await api("login", "POST", Object.fromEntries(new FormData(login)));
    login.reset();
    await load();
  } catch (error) {
    $("#error").textContent = error.message;
  } finally {
    $("#login button").disabled = false;
  }
};
$("#logout").onclick = async () => {
  try {
    await api("logout", "POST");
    signOut();
  } catch (error) {
    statusLine.textContent = `退出失败：${error.message}`;
  }
};
async function runChange(message, action) {
  form.inert = true;
  $("#logout").disabled = true;
  $("nav").inert = true;
  statusLine.className = "";
  statusLine.textContent = message;
  statusLine.scrollIntoView({block: "nearest"});
  try {
    await action();
  } catch (error) {
    statusLine.className = "error";
    statusLine.textContent = error.message;
  } finally {
    form.inert = false;
    $("#logout").disabled = false;
    $("nav").inert = false;
    statusLine.scrollIntoView({block: "nearest"});
  }
}
form.onsubmit = async event => {
  event.preventDefault();
  const data = {
    config_version: published.config_version,
    models: [...catalog.children].map(readModel),
    default_model_id: defaultModel.value || null,
    timezone: fields.timezone.value.trim(), approvals: fields.approvals.value,
    max_turns: fields.max_turns.valueAsNumber,
    disabled_toolsets: [...document.querySelectorAll("#tools input:checked")].map(input => input.value),
  };
  for (const key of runtimeFields) data[key] = fields[key].valueAsNumber;
  data.storage = {enabled: fields.uploads.checked, count: fields.file_count.valueAsNumber};
  for (const key of storageFields) data.storage[key] = fields[key].valueAsNumber;
  await runChange("正在保存并同步到智能体…", async () => {
    const result = await api("defaults", "PUT", data);
    for (const input of catalog.querySelectorAll("[data-field=api_token]")) input.value = "";
    try {
      await load();
    } catch (error) {
      throw new Error(`配置已保存，但重新加载失败，请刷新页面。${error.message}`);
    }
    statusLine.className = result.failed ? "error" : "";
    statusLine.textContent = `配置已保存，已同步 ${result.applied} 个智能体。` +
      (result.failed ? `${result.failed} 个同步失败，请前往“配置同步”查看并重试。` : "");
  });
};
$("#deploy").onclick = async () => {
  if (runtimeFields.some(key => fields[key].valueAsNumber !== published[key])) {
    return alert("运行环境配置尚未保存，请先保存全部配置。");
  }
  if (!confirm("将已保存的资源限制部署到已有容器，可能中断任务和对话。确定继续吗？")) return;
  await runChange("正在部署资源限制…", async () => {
    const result = await api("runtime/apply", "POST");
    statusLine.className = result.failed ? "error" : "";
    statusLine.textContent = `已有容器部署完成：成功 ${result.applied}，失败 ${result.failed}。`;
  });
};
load().catch(error => {
  if (error.message !== "请先登录管理后台") $("#error").textContent = error.message;
});
if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("./sw.js").catch(error => console.error("管理台离线页面不可用", error));
}
