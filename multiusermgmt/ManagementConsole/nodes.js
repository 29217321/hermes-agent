"use strict";

let nodeRequest = 0;

function resetNodes() {
  ++nodeRequest;
  $("#refresh-tree").onclick = null;
  for (const id of ["node-tree", "node-detail", "node-list", "node-state"]) $(`#${id}`).replaceChildren();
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
  } else {
    $("#refresh-tree").onclick = () => loadNodes("inventory");
    $("#node-tree").replaceChildren();
    inventoryHeading("overview");
  }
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
    card.querySelector("h2").textContent = master ? "主节点（Master）" : "从节点（Slave）";
    card.querySelector("p").textContent = master ? "主机名和 IP 地址由系统自动读取。" : "主机名和 IP 地址由从机登记。";
    for (const field of ["display_name", "address"]) {
      inputs[field].value = node[field] || "未获取到";
    }
    inputs.max_agents.value = node.max_agents ?? "";
    inputs.max_agents.required = data.saved.length > 1;
    inputs.draining.checked = node.draining;
    card.onsubmit = event => {
      event.preventDefault();
      const body = {draining: inputs.draining.checked, max_agents: inputs.max_agents.valueAsNumber || null};
      saveNode(node.name, "PUT", body);
    };
    if (!master) {
      const remove = card.querySelector(".remove");
      remove.hidden = false;
      remove.onclick = async () => {
        if (!node.draining) {
          if (await showMessage(`删除 ${node.display_name} 前，需要先暂停新用户分配。是否勾选暂停并保存此节点的当前设置？应用配置后再点击删除。`, "暂停并保存")) {
            inputs.draining.checked = true;
            card.requestSubmit();
          }
          return;
        }
        if (data.pending) {
          await showMessage("节点配置尚未生效。请先点击“应用配置并重启服务”，等待服务重新加载后再删除。");
          $("#activate").focus();
          return;
        }
        if (await showMessage(`从清单删除 ${node.display_name}（${node.address}）？不会删除从机文件。删除后需应用配置。`, "确认删除"))
          saveNode(node.name, "DELETE");
      };
    }
    return card;
  }));
}

function saveNode(name, method, body) {
  return runChange("正在核对并保存节点…", async () => {
    const data = await api(`nodes/${name}`, method, body);
    ++nodeRequest;
    renderNodes(data);
    statusLine.textContent = data.pending ? "清单已保存，尚未应用。请确认后重启两个用户级服务。" : "清单已保存。";
  });
}

document.addEventListener("DOMContentLoaded", () => {
  $("#reload-nodes").onclick = () => loadNodes("nodes");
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

function detailTable(title, rows, columns) {
  const table = document.createElement("table");
  table.createCaption().textContent = title;
  if (columns) {
    const header = table.createTHead().insertRow();
    for (const column of columns) {
      const th = nodeElement("th", column);
      th.scope = "col";
      header.append(th);
    }
  }
  const body = table.createTBody();
  for (const values of rows) {
    const row = body.insertRow();
    values.forEach((value, index) => {
      const label = !columns && index === 0;
      const cell = nodeElement(label ? "th" : "td", value ?? "—");
      if (label) cell.scope = "row";
      row.append(cell);
    });
  }
  return table;
}

function inventoryHeading(view) {
  const [title, note] = {
    overview: ["服务器主机 - 主节点（Master）主机信息", "查看主节点的调度状态、计算和存储资源。"],
    master: ["服务器主机 - 主机（Master）信息", "查看主机的调度状态、计算和存储资源。展开主机，按名称选择安全运行环境。"],
    slave: ["服务器主机 - 从机（Slave）信息", "查看从机的调度状态、计算和存储资源。展开从机，按名称选择安全运行环境。"],
    environment: ["部署的安全运行环境及智能体", "查看所选安全运行环境的状态、目录挂载和关联智能体。同一用户的多个智能体共享此环境。"],
  }[view];
  $("#inventory h1").textContent = title;
  $("#inventory-note").textContent = note;
}

const environmentStates = {running: "运行中", paused: "已暂停", exited: "已退出", stopped: "已停止",
  creating: "创建中", failed: "失败", residual: "残留数据"};

function environmentDate(value) {
  return value && !value.startsWith("0001") ? new Date(value).toLocaleString() : "—";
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
    const showHost = view => inspectNode(select, host.name, view, info => {
      const table = detailTable("关联的智能体安全运行环境/容器", info.items.map(item => [
        "", environmentStates[item.state] || item.state, item.state === "residual" ? "已无容器" : item.id,
        item.owner, environmentDate(item.created),
      ]), ["环境名称", "状态", "Podman 容器 ID", "所属用户 ID", "创建时间"]);
      const scroll = document.createElement("div");
      scroll.className = "environment-list";
      scroll.append(table);
      list.replaceChildren(...info.items.map((item, index) => {
        const leaf = nodeElement("button", item.state === "residual" ? `残留数据 · ${item.name}` : item.name);
        leaf.title = item.state === "residual" ? item.record : item.id;
        leaf.onclick = () => inspectNode(leaf, `${host.name}/${item.id}`, "environment",
          info => environmentTables(info, host, select.onclick));
        const link = nodeElement("button", item.name);
        link.type = "button";
        link.onclick = () => {
          list.hidden = false;
          toggle.textContent = "−";
          toggle.setAttribute("aria-expanded", "true");
          leaf.click();
        };
        table.tBodies[0].rows[index].cells[0].append(link);
        return leaf;
      }));
      if (info.scan_warning) scroll.append(nodeElement("p", info.scan_warning));
      if (!info.items.length) {
        list.textContent = info.scan_warning ? "磁盘清单不可用" : "暂无安全运行环境";
        if (!info.scan_warning) scroll.append(nodeElement("p", list.textContent));
      }
      return [
        detailTable("主机概览", [
          ["显示名称", select.textContent], ["主机角色", host.name === "local" ? "主节点 · Master" : "从节点 · Slave"],
          ["连接状态", "在线"], ["IP / 地址", info.address || "未获取到"],
          ["主机名", info.hostname], ["Podman 版本", info.podman],
          ["调度策略", info.draining ? "暂停新用户分配" : "接受新用户"],
          ["活跃环境 / 上限", `${info.count} / ${info.max_agents ?? "不限"}`],
        ]),
        detailTable("计算与存储资源", [
          ["CPU", `${info.cpus ?? "—"} 核 · ${info.arch || "—"}`],
          ["内存", `总计 ${size(info.memory)} · 空闲 ${size(info.free)}`],
          ["Podman 存储分区", `总计 ${size(info.disk)} · 已用 ${size(info.used)}`],
          ["数据目录", info.root], ["每用户数据配额", data.quota ? `${data.quota} GiB` : "未配置"],
        ]),
        scroll,
      ];
    });
    select.onclick = () => showHost(host.name === "local" ? "master" : "slave");
    row.append(toggle, select, list);
    tree.append(row);
    if (host.name === "local") showHost("overview");
  }
  if (!data.active.some(host => host.name === "local")) $("#node-detail").textContent = "管理服务尚未加载主节点。";
}

function size(bytes) {
  return bytes == null ? "未报告" : `${(bytes / 1024 ** 3).toFixed(1)} GiB`;
}

function environmentTables(info, host, showHost) {
  const residual = info.state === "residual";
  const remove = nodeElement("button", residual ? "删除此残留数据" : "删除此安全运行环境");
  remove.type = "button";
  remove.className = "remove";
  remove.disabled = !info.can_delete;
  remove.onclick = async () => {
    const scope = residual ? `将删除目录 ${info.directory} 及其中所有文件。` : "将停止并删除容器、环境数据库记录及磁盘数据，包括残留的会话和文件。";
    if (!await showMessage(`永久删除 ${host.display_name} 上的 ${info.name}？${scope}此操作不可撤销。`, "确认永久删除")) return;
    await runChange("正在核对并删除安全运行环境…", async () => {
      await api(`nodes/${host.name}/${info.id}`, "DELETE");
      statusLine.textContent = "";
      await showMessage(`已删除${residual ? "残留数据" : "安全运行环境"} ${info.name}。`, null, "删除成功");
      await showHost();
    });
  };
  const date = environmentDate;
  const states = environmentStates;
  if (residual) return [
    detailTable("残留数据 · 无对应 Podman 容器", [
      ["原环境名称", info.name], ["环境 ID", info.record], ["所属用户 ID", info.owner],
      ["清单创建时间", date(info.created)], ["磁盘目录", info.directory],
    ]),
    nodeElement("p", info.delete_blocked || "未找到关联部署记录和智能体。请先备份需要保留的文件。"),
    remove,
  ];
  return [
    detailTable("安全运行环境", [
      ["名称", info.name], ["状态", states[info.state] || info.state], ["Podman ID", info.id],
      ["所属用户 ID", info.owner], ["镜像", info.image], ["创建时间", date(info.created)],
      ["启动时间", date(info.started)], ["结束时间", date(info.finished)], ["最近活动", date(info.activity)],
    ]),
    nodeElement("p", "最近活动包括环境或智能体更新、终端输入（每 15 秒采样）。"),
    info.mounts.length ? detailTable("目录挂载",
      info.mounts.map(m => [m.Source, m.Destination, `${m.Type} · ${m.RW ? "读写" : "只读"}`]),
      ["主机目录", "环境内目录", "类型与权限"]) : nodeElement("p", "暂无目录挂载。"),
    info.agents.length ? detailTable("关联智能体",
      info.agents.map(a => [a.name, states[a.status] || a.status, a.owner_name, date(a.created_at)]),
      ["智能体名称", "运行状态", "归属用户", "创建时间"]) :
      nodeElement("p", info.delete_blocked || (info.registered ? "该环境没有关联智能体。" : "未找到数据库环境记录或关联智能体，Podman 容器和磁盘数据仍可能存在。")),
    remove,
  ];
}

async function inspectNode(button, path, view, tables) {
  const request = ++nodeRequest;
  statusLine.textContent = "";
  $("#refresh-tree").onclick = () => inspectNode(button, path, view, tables);
  inventoryHeading(view);
  const detail = $("#node-detail");
  $("#node-tree [aria-current]")?.removeAttribute("aria-current");
  button.setAttribute("aria-current", "true");
  detail.textContent = "正在读取运行信息…";
  try {
    const info = await api(`nodes/${path}`);
    if (request !== nodeRequest) return;
    detail.replaceChildren(...tables(info));
  } catch (error) {
    if (request === nodeRequest) detail.textContent = error.message;
  }
}
