"use strict";
const $ = selector => document.querySelector(selector);

function showMessage(body, action, title = action || "操作提示") {
  const dialog = $("#message-dialog");
  $("#message-title").textContent = title;
  $("#message-body").textContent = body;
  dialog.querySelector(".dialog-actions .secondary").hidden = !action;
  dialog.querySelector('[value="confirm"]').textContent = action || "确定";
  dialog.returnValue = "cancel";
  dialog.showModal();
  return new Promise(resolve => {
    dialog.addEventListener("close", () => resolve(dialog.returnValue === "confirm"), {once: true});
  });
}
const form = $("#defaults");
const fields = form.elements;
const login = $("#login");
const statusLine = $("#status");
const catalog = $("#models");
const defaultModel = $("#model select");
const saveDefault = $("#save-default");
const runtimeFields = ["memory_mb", "cpus", "pids", "timeout"];
const storageFields = ["images_mb", "files_mb", "audio_mb", "video_mb", "agent_mb", "user_mb", "draft_hours", "keep_days"];
let published;
let capabilities;
let catalogRequest = 0;

function signOut() {
  resetNodes();
  form.reset();
  published = null;
  catalog.replaceChildren();
  defaultModel.replaceChildren();
  $("#tools").replaceChildren();
  $("#skills").replaceChildren();
  capabilities = null;
  ++catalogRequest;
  login.reset();
  $("#records").replaceChildren();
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

function resetDeployment() {
  $("#deploy").checked = false;
  $("#save-settings").textContent = "保存运行、存储和全局配置";
}
$("#deploy").onchange = () => {
  if ($("#deploy").checked) $("#save-settings").textContent = "保存配置并部署资源上限";
  else resetDeployment();
};

function showPanel(name) {
  if (name !== "runtime") resetDeployment();
  form.hidden = !["runtime", "storage", "global"].includes(name);
  $("#node-tree").hidden = name !== "inventory";
  statusLine.hidden = name === "sync";
  for (const button of document.querySelectorAll("nav > button")) {
    const id = button.getAttribute("aria-controls");
    $(`#${id}`).hidden = name !== id;
    if (name === id) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  if (name === "sync") refreshSync();
  if (name === "global" && !capabilities) loadCatalog();
  if (name === "nodes" || name === "inventory") loadNodes(name);
}

for (const button of document.querySelectorAll("nav > button")) {
  button.onclick = () => showPanel(button.getAttribute("aria-controls"));
}

function refreshModels(selected = published.default_model_id) {
  const options = published.models.filter(model => model.enabled)
    .map(model => new Option(`${model.name} · ${model.version}`, model.id));
  defaultModel.disabled = !options.length;
  defaultModel.replaceChildren(...(options.length ? options : [new Option("暂无启用的模型", "")]));
  defaultModel.value = options.some(item => item.value === selected) ? selected : published.default_model_id || "";
  saveDefault.hidden = defaultModel.value === (published.default_model_id || "");
  for (const card of catalog.children) updateSummary(card);
}

function updateSummary(card) {
  const inputs = modelInputs(card);
  const label = `${inputs.name.value.trim() || "未命名模型"} · ${inputs.version.value.trim() || "未填版本"}`;
  const state = !inputs.enabled.checked ? " · 已停用" : card.dataset.id === published.default_model_id ? " · 默认" : "";
  card.querySelector("summary").textContent = label + state + (card.dataset.draft ? " · 未保存" : "");
}

function modelInputs(card) {
  return Object.fromEntries([...card.querySelectorAll("[data-field]")].map(input => [input.dataset.field, input]));
}

function modelCard(model, isNew = false) {
  const card = $("#model-template").content.firstElementChild.cloneNode(true);
  card.dataset.id = model.id;
  if (isNew) card.dataset.draft = "true";
  const inputs = modelInputs(card);
  for (const [key, input] of Object.entries(inputs)) {
    if (input.type === "checkbox") input.checked = Boolean(model[key]);
    else input.value = model[key] ?? "";
  }
  const updateKey = () => {
    const required = !model.key_set || inputs.base_url.value.trim() !== model.base_url;
    inputs.api_token.required = required;
    inputs.api_token.placeholder = required ? "请填写密钥" : "已设置，留空保留";
    inputs.api_token.setCustomValidity(required && !inputs.api_token.value.trim() ? "请填写密钥。" : "");
  };
  inputs.base_url.oninput = inputs.api_token.oninput = updateKey;
  updateKey();
  card.oninput = () => {
    card.dataset.draft = "true";
    updateSummary(card);
  };
  inputs.enabled.onchange = () => {
    if (!inputs.enabled.checked && published.default_model_id === model.id) {
      inputs.enabled.checked = true;
      updateSummary(card);
      showMessage("请先更改并保存平台默认模型。");
    }
  };
  card.querySelector("form").onsubmit = event => {
    event.preventDefault();
    const entry = readModel(card);
    const models = isNew ? [...published.models, entry] :
      published.models.map(item => item.id === model.id ? entry : item);
    const default_model_id = published.default_model_id || (entry.enabled ? entry.id : null);
    publish({models, default_model_id}, "模型已保存。", card);
  };
  card.querySelector(".secondary").onclick = () => {
    if (isNew) {
      card.remove();
      $("#add-model").focus();
    } else {
      const restored = modelCard(model);
      card.replaceWith(restored);
      restored.querySelector("summary").focus();
    }
    statusLine.textContent = "";
  };
  const remove = card.querySelector(".remove");
  remove.hidden = isNew;
  remove.onclick = async () => {
    if (published.default_model_id === model.id) return showMessage("请先更改并保存平台默认模型。");
    if (!await showMessage(`确认删除「${model.name} · ${model.version}」？仍被引用的模型不能删除。`, "删除模型")) return;
    await publish({models: published.models.filter(item => item.id !== model.id)}, "模型已删除。", card);
  };
  updateSummary(card);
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

defaultModel.onchange = () => { saveDefault.hidden = defaultModel.value === published.default_model_id; };
saveDefault.onclick = () => publish({default_model_id: defaultModel.value}, "默认模型已保存。");
$("#add-model").onclick = () => {
  const card = modelCard({id: crypto.randomUUID(), enabled: true, supports_tools: true,
    name: "通义千问", version: "Qwen4-Max", model: "qwen4-max"}, true);
  catalog.append(card);
  card.open = true;
  modelInputs(card).name.focus();
};
form.addEventListener("invalid", event => {
  showPanel(event.target.closest("section").id);
}, true);

function checked(selector) {
  return [...document.querySelectorAll(`${selector} input:checked`)].map(input => input.value);
}

function renderCatalog(disabledTools, disabledSkills) {
  const {toolsets, skills, essential} = capabilities;
  function checkbox(key, text, disabled, required = false) {
    const label = document.createElement("label");
    label.className = "check";
    const input = document.createElement("input");
    input.type = "checkbox";
    input.value = key;
    input.checked = disabled.includes(key);
    input.disabled = required;
    label.append(input, text);
    return label;
  }
  const keys = new Set([...Object.keys(toolsets), ...disabledTools]);
  $("#tools").replaceChildren(...[...keys].sort().map(key => {
    // Hermes registers browser_exec under browser-use but configures it as browser.
    const name = key === "browser" ? "browser-use" : key;
    const names = toolsets[key];
    const detail = Array.isArray(names) ? `: ${names.join(", ")}` : "（未检出）";
    const readOnly = key === "other" && !disabledTools.includes(key);
    return checkbox(key, name + detail + (readOnly ? "（仅展示）" : ""), disabledTools, readOnly);
  }));
  const groups = new Map();
  for (const key of new Set([...Object.keys(skills), ...disabledSkills])) {
    const category = Object.hasOwn(skills, key) ? skills[key] : "未检出";
    if (!groups.has(category)) groups.set(category, []);
    groups.get(category).push(key);
  }
  $("#skills").replaceChildren(...[...groups].sort(([a], [b]) => a.localeCompare(b)).map(([category, names]) => {
    const group = document.createElement("div");
    const title = document.createElement("p");
    title.textContent = `${category} · ${names.length}`;
    const list = document.createElement("div");
    list.className = "checks";
    for (const key of names.sort()) {
      const required = essential.includes(key);
      list.append(checkbox(key, required ? `${key}（必需）` : key, disabledSkills, required));
    }
    group.append(title, list);
    return group;
  }));
}

async function loadCatalog() {
  const request = ++catalogRequest;
  const note = $("#catalog-note");
  note.textContent = "正在查询各运行节点的 Hermes 清单…";
  $("#reload-catalog").disabled = true;
  try {
    const result = await api("catalog");
    if (request !== catalogRequest || !published) return;
    const tools = capabilities ? checked("#tools") : published.disabled_toolsets;
    const skills = capabilities ? checked("#skills") : published.disabled_skills || [];
    capabilities = result;
    renderCatalog(tools, skills);
    const nativeSkills = Object.keys(result.skills).filter(key => key !== "tanggou-connectors");
    note.textContent = `${Object.keys(result.toolsets).length} 个工具集 · ${nativeSkills.length} 个 Hermes Skills` +
      (result.skills["tanggou-connectors"] ? " · 平台按需安装：tanggou-connectors" : "");
  } catch (error) {
    if (request === catalogRequest) note.textContent = `${error.message}。已保留原禁用项。`;
  } finally {
    if (request === catalogRequest) $("#reload-catalog").disabled = false;
  }
}
$("#reload-catalog").onclick = loadCatalog;

function renderTimezones(timezones) {
  const common = new Map([
    ["Asia/Shanghai", "北京时间"], ["Asia/Hong_Kong", "香港"], ["Asia/Taipei", "台北"],
    ["Asia/Singapore", "新加坡"], ["Asia/Tokyo", "东京"], ["UTC", "协调世界时"]
  ]);
  const remaining = new Set(timezones);
  const groups = new Map();
  function add(group, zone, label) {
    if (!groups.has(group)) {
      const section = document.createElement("optgroup");
      section.label = group;
      groups.set(group, section);
    }
    groups.get(group).append(new Option(label, zone));
  }
  for (const [zone, name] of common) {
    if (remaining.delete(zone)) add("常用时区", zone, `${name} · ${zone}`);
  }
  for (const zone of remaining) {
    add(zone.includes("/") ? zone.split("/")[0] : "其他", zone, zone);
  }
  fields.timezone.replaceChildren(...groups.values());
}

async function load() {
  const {username, defaults: data, timezones} = await api("defaults");
  $("#user").textContent = username;
  form.reset();
  published = data;
  catalog.replaceChildren(...data.models.map(model => modelCard(model)));
  refreshModels();
  renderTimezones(timezones);
  renderSettings(data);
  $("#welcome").hidden = true;
  $("#console").hidden = false;
}

function renderSettings(data) {
  for (const key of [...runtimeFields, "timezone", "approvals", "max_turns"]) fields[key].value = data[key];
  if (capabilities) renderCatalog(data.disabled_toolsets, data.disabled_skills || []);
  fields.uploads.checked = data.storage.enabled;
  fields.file_count.value = data.storage.count;
  for (const key of storageFields) fields[key].value = data.storage[key];
  updateVersion();
}

function updateVersion() {
  $("#updated").textContent = published.updated_at ? `V${published.config_version} · ${new Date(published.updated_at).toLocaleString()}` : "尚未发布";
}

const syncLabels = {applied: "已同步", pending: "等待同步", failed: "同步失败"};
const states = {running: "运行中", paused: "已暂停", creating: "创建中"};
function syncSummary(result) {
  const hosts = result.failed_hosts.length ? `全局配置发布失败的主机：${result.failed_hosts.join("、")}。` : "全局配置已发布到所有主机。";
  return `${hosts}智能体同步成功 ${result.applied}，未完成 ${result.failed}。`;
}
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
    $("#retry").disabled = !version;
    if (result && (result.failed_hosts.length || result.failed)) note.className = "error";
    note.textContent = result ? syncSummary(result) :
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
  form.inert = $("#model").inert = $("#nodes").inert = $("#inventory").inert = true;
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
    form.inert = $("#model").inert = $("#nodes").inert = $("#inventory").inert = false;
    $("#logout").disabled = false;
    $("nav").inert = false;
    statusLine.scrollIntoView({block: "nearest"});
  }
}
form.onsubmit = async event => {
  event.preventDefault();
  const data = {
    timezone: fields.timezone.value.trim(), approvals: fields.approvals.value,
    max_turns: fields.max_turns.valueAsNumber,
    disabled_toolsets: capabilities ? checked("#tools") : published.disabled_toolsets,
    disabled_skills: capabilities ? checked("#skills") : published.disabled_skills || [],
  };
  for (const key of runtimeFields) data[key] = fields[key].valueAsNumber;
  data.storage = {enabled: fields.uploads.checked, count: fields.file_count.valueAsNumber};
  for (const key of storageFields) data.storage[key] = fields[key].valueAsNumber;
  const deploy = !$("#runtime").hidden && $("#deploy").checked;
  if (deploy && !await showMessage(
    `将保存运行、存储和全局配置，并把 CPU ${data.cpus} 核、内存 ${data.memory_mb} MB、进程数 ${data.pids} 的上限部署到已有安全运行环境。可能中断任务和对话。`,
    "确认保存并部署")) return;
  await publish(data, "配置已保存。", null, deploy);
};

function publish(changes, message, card, deploy = false) {
  // The API publishes one versioned policy. Never include drafts from another editor.
  const data = {...published, ...changes};
  delete data.updated_at;
  return runChange("正在保存并同步到智能体…", async () => {
    const result = await api("defaults", "PUT", data);
    if (deploy) resetDeployment();
    if (card) modelInputs(card).api_token.value = "";
    let saved;
    try {
      saved = (await api("defaults")).defaults;
    } catch (error) {
      throw new Error(`配置已保存，但重新加载失败，请刷新页面。${error.message}`);
    }
    if (saved.config_version !== data.config_version + 1) {
      throw new Error("配置已保存，随后又被其他管理员更新。请刷新页面后再编辑。");
    }
    published = saved;
    if (card) {
      const entry = saved.models.find(item => item.id === card.dataset.id);
      if (entry) card.replaceWith(modelCard(entry));
      else card.remove();
    }
    refreshModels(defaultModel.value);
    if (changes.storage) renderSettings(saved);
    else updateVersion();
    const incomplete = result.failed_hosts.length || result.failed;
    statusLine.className = incomplete ? "error" : "";
    statusLine.textContent = message + syncSummary(result) +
      (incomplete ? "请前往“智能体配置同步及状态”重试。" : "");
    if (!deploy) return;
    if (incomplete) {
      statusLine.textContent += "本次未部署资源上限，同步成功后请重新勾选并部署。";
      return;
    }
    statusLine.textContent = "配置已保存，正在部署资源上限…";
    let deployment;
    try {
      deployment = await api(`runtime/apply?config_version=${saved.config_version}`, "POST");
    } catch (error) {
      throw new Error(`配置已保存，但未能确认资源部署结果。${error.message}`);
    }
    statusLine.className = deployment.failed ? "error" : "";
    statusLine.textContent = message + syncSummary(result) +
      `已有安全运行环境部署完成：成功 ${deployment.applied}，失败 ${deployment.failed}。`;
  });
}
load().catch(error => {
  if (error.message !== "请先登录管理后台") $("#error").textContent = error.message;
});
if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("./sw.js").catch(error => console.error("管理台离线页面不可用", error));
}
