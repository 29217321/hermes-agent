"use strict";

let nodeRequest = 0;

function resetNodes() {
  ++nodeRequest;
  for (const id of ["node-tree", "node-detail", "node-list", "node-state"]) $(`#${id}`).replaceChildren();
  $("#slave").reset();
  $("#new-slave").open = false;
  $("#activate").disabled = true;
}

async function loadNodes(panel) {
  const request = ++nodeRequest;
  const target = panel === "nodes" ? $("#node-state") : $("#node-detail");
  statusLine.textContent = "";
  target.textContent = "正在读取节点…";
  if (panel === "nodes") {
    $("#node-list").replaceChildren();
    $("#activate").disabled = true;
  } else $("#node-tree").replaceChildren();
  try {
    const data = await api("nodes");
    if (request !== nodeRequest) return;
    if (panel === "nodes") renderNodes(data);
    else renderTree(data);
  } catch (error) {
    if (request === nodeRequest) target.textContent = error.message;
  }
}

function renderNodes(data) {
  $("#node-state").textContent = data.pending ?
    "待应用：已保存的清单与服务加载状态尚未一致。请在低峰期应用，再确认服务状态。" :
    "已生效 · 用户服务和管理服务均已加载当前清单。";
  $("#activate").disabled = !data.pending;
  $("#node-list").replaceChildren(...data.saved.map(node => {
    const master = node.name === "local";
    const card = $("#node-card").content.firstElementChild.cloneNode(true);
    const inputs = card.elements;
    card.querySelector("h2").textContent = `${master ? "Master" : "Slave"} · ${node.display_name || node.name}`;
    card.querySelector("p").textContent = master ? "内部标识 local 和数据路径保持不变。对外 IP 不修改网络、监听或证书。" :
      `${node.address} · ${data.active.some(h => h.name === node.name) ? "管理服务已加载" : "等待加载"}`;
    for (const field of ["display_name", "public_ip"]) {
      inputs[field].parentElement.hidden = !master;
      inputs[field].value = node[field] || "";
    }
    inputs.max_agents.value = node.max_agents ?? "";
    inputs.max_agents.required = data.saved.length > 1;
    inputs.draining.checked = node.draining;
    card.onsubmit = event => {
      event.preventDefault();
      const body = {display_name: inputs.display_name.value.trim() || null, public_ip: inputs.public_ip.value.trim() || null,
        draining: inputs.draining.checked, max_agents: inputs.max_agents.valueAsNumber || null};
      saveNode(`nodes/${node.name}`, "PUT", body);
    };
    const remove = card.querySelector(".remove");
    remove.hidden = master;
    remove.disabled = data.pending || !node.draining;
    remove.onclick = async () => {
      if (await showMessage(`从清单移除 ${node.name}？不会删除从机磁盘文件。`, "确认移除"))
        saveNode(`nodes/${node.name}`, "DELETE");
    };
    return card;
  }));
}

function saveNode(path, method, body) {
  return runChange("正在核对并保存节点…", async () => {
    const data = await api(path, method, body);
    ++nodeRequest;
    renderNodes(data);
    if (method === "POST") $("#slave").reset();
    statusLine.textContent = data.pending ? "清单已保存，尚未应用。请确认后重启两个用户级服务。" : "清单已保存。";
  });
}

document.addEventListener("DOMContentLoaded", () => {
  $("#reload-nodes").onclick = () => loadNodes("nodes");
  $("#refresh-tree").onclick = () => loadNodes("inventory");
  $("#slave").onreset = () => { $("#new-slave").open = false; };
  $("#slave").onsubmit = event => {
    event.preventDefault();
    const body = Object.fromEntries(new FormData(event.target));
    for (const field of ["port", "uid", "max_agents"]) body[field] = Number(body[field]);
    body.data_root = body.data_root.trim() || null;
    saveNode("nodes", "POST", body);
  };
  $("#activate").onclick = async () => {
    if (!await showMessage("将应用所有已保存的节点配置并重启用户服务和管理服务。当前 Console 连接会断开，任务可能中断。", "确认应用并重启")) return;
    runChange("正在安排重启…", async () => {
      const {instance} = await api("nodes/apply", "POST");
      statusLine.textContent = "已安排重启，正在等待两个服务重新加载…";
      let lastError = "";
      for (let i = 0; i < 20; i++) {
        await new Promise(resolve => setTimeout(resolve, 2000));
        if (!published) return;
        try {
          const data = await api("nodes");
          if (data.instance !== instance && !data.pending) {
            renderNodes(data);
            statusLine.textContent = "两个服务已加载节点配置。";
            return;
          }
        } catch (error) {
          lastError = error.message;
        }
      }
      throw new Error(`尚未确认生效，请刷新清单并检查两个用户级服务。${lastError}`);
    });
  };
});

function nodeElement(tag, text) {
  const el = document.createElement(tag);
  el.textContent = text;
  return el;
}

function renderTree(data) {
  const tree = $("#node-tree");
  for (const host of data.active) {
    const row = document.createElement("div");
    const toggle = nodeElement("button", "+");
    const select = nodeElement("button", host.display_name || host.name);
    const list = document.createElement("div");
    list.hidden = true;
    toggle.setAttribute("aria-label", `展开或折叠 ${select.textContent}`);
    toggle.setAttribute("aria-expanded", "false");
    toggle.onclick = () => {
      list.hidden = !list.hidden;
      toggle.textContent = list.hidden ? "+" : "−";
      toggle.setAttribute("aria-expanded", String(!list.hidden));
      if (!list.hidden) select.click();
    };
    select.onclick = () => inspectNode(select, host.name, info => {
      list.replaceChildren(...info.items.map(item => {
        const leaf = nodeElement("button", item.id.slice(0, 12));
        leaf.title = item.id;
        leaf.onclick = () => inspectNode(leaf, `${host.name}/${item.id}`, environmentRows);
        return leaf;
      }));
      if (!info.items.length) list.textContent = "暂无安全运行环境";
      return [["节点", `${select.textContent} · ${host.name === "local" ? "Master" : "Slave"} · 在线`],
        ["IP / 地址", host.public_ip || host.address || "未配置"], ["主机名", info.hostname],
        ["调度", host.draining ? "暂停新用户分配" : "接受新用户"], ["活跃 / 上限", `${info.count} / ${host.max_agents ?? "不限"}`],
        ["CPU", `${info.cpus ?? "—"} 核 · ${info.arch || "—"}`], ["内存 / 空闲", `${size(info.memory)} / ${size(info.free)}`],
        ["Podman 存储分区 / 已用", `${size(info.disk)} / ${size(info.used)}`], ["Podman 版本", info.podman],
        ["数据目录", info.root], ["每用户数据配额", data.quota ? `${data.quota} GiB` : "未配置"]];
    });
    row.append(toggle, select, list);
    tree.append(row);
  }
  tree.firstElementChild?.children[1].click();
}

function size(bytes) {
  return bytes == null ? "未报告" : `${(bytes / 1024 ** 3).toFixed(1)} GiB`;
}

function environmentRows(info) {
  const date = value => value && !value.startsWith("0001") ? new Date(value).toLocaleString() : "—";
  const states = {running: "运行中", paused: "已暂停", exited: "已退出", stopped: "已停止", creating: "创建中", failed: "失败"};
  return [["Podman ID", info.id], ["名称", info.name], ["状态", states[info.state] || info.state],
    ["所属用户 ID", info.owner], ["镜像", info.image], ["创建时间", date(info.created)],
    ["启动时间", date(info.started)], ["结束时间", date(info.finished)],
    ["最近活动（环境或智能体更新、终端输入每 15 秒采样）", date(info.activity)],
    ["关联智能体", info.agents.map(a => `${a.name} · ${states[a.status] || a.status}`).join("、") || "未找到关联记录"],
    ...info.mounts.map(m => [`${m.Type} · ${m.RW ? "读写" : "只读"}`, `${m.Source} → ${m.Destination}`])];
}

async function inspectNode(button, path, rows) {
  const request = ++nodeRequest;
  const detail = $("#node-detail");
  $("#node-tree [aria-current]")?.removeAttribute("aria-current");
  button.setAttribute("aria-current", "true");
  detail.textContent = "正在读取运行信息…";
  try {
    const info = await api(`nodes/${path}`);
    if (request !== nodeRequest) return;
    const dl = document.createElement("dl");
    for (const [label, value] of rows(info)) dl.append(nodeElement("dt", label), nodeElement("dd", value ?? "—"));
    detail.replaceChildren(dl);
  } catch (error) {
    if (request === nodeRequest) detail.textContent = error.message;
  }
}
