// "我的智能体列表" and the per-agent console page.

import { api } from '../api.js';
import {
  confirmDialog, formatTime, h, setStatus, sleep, statusBadge, statusLine, typedConfirmDialog, withBusy,
} from '../dom.js';
import { navigate } from '../router.js';
import { createTerminal } from '../terminal.js';
import { modelSummaryText, openModelConfigDialog } from './model-config.js';

const REFRESH_MS = 5000;

function agentCard(agent) {
  return h('li', {},
    h('a', { class: 'agent-card', href: `#/app/agents/${agent.id}` },
      h('div', { class: 'agent-card-head' }, h('strong', { class: 'agent-name' }, agent.name), statusBadge(agent)),
      h('code', { class: 'agent-container' }, `${agent.container_name} · ${agent.profile}`),
      h('span', { class: 'agent-meta' }, modelSummaryText(agent.model)),
      h('span', { class: 'agent-meta' }, `创建于 ${formatTime(agent.created_at)}`),
      agent.error ? h('span', { class: 'agent-error' }, agent.error) : null));
}

export function renderAgentList(pane) {
  let disposed = false;
  const status = statusLine();
  const list = h('ul', { class: 'agent-list', 'aria-live': 'polite' });
  const refresh = h('button', { class: 'btn btn-ghost btn-small', type: 'button' }, '刷新');

  const load = async () => {
    try {
      const result = await api('api/agents');
      if (disposed) return;
      setStatus(status, result.runtime_available ? '' : '暂时无法连接 Podman，容器状态可能不是最新。',
        result.runtime_available ? 'info' : 'warning');
      if (result.items.length === 0) {
        list.replaceChildren(h('li', { class: 'empty' },
          h('p', {}, '你还没有创建智能体。'),
          h('a', { class: 'btn btn-primary', href: '#/app/new' }, '创建新智能体')));
      } else {
        list.replaceChildren(...result.items.map(agentCard));
      }
      if (result.items.some((agent) => agent.status === 'creating')) {
        await sleep(REFRESH_MS);
        if (!disposed) load();
      }
    } catch (error) {
      if (!disposed) setStatus(status, error.message, 'error');
    }
  };
  refresh.addEventListener('click', load);

  pane.replaceChildren(h('section', { class: 'panel' },
    h('header', { class: 'panel-head' }, h('h1', {}, '我的智能体列表'), refresh),
    h('p', { class: 'lead' }, '点击任意智能体，进入它的交互窗口。'),
    status, list));
  load();
  return () => { disposed = true; };
}

export function renderAgentConsole(pane, agentId) {
  let disposed = false;
  let terminal = null;
  const status = statusLine();
  const heading = h('h1', {}, '智能体');
  const badgeSlot = h('span', {});
  const meta = h('code', { class: 'agent-container' });
  const body = h('div', { class: 'console-body' });
  const modelLine = h('span', { class: 'agent-meta' });
  const pauseButton = h('button', { class: 'btn btn-ghost btn-small', type: 'button' }, '暂停');
  const resumeButton = h('button', { class: 'btn btn-primary btn-small', type: 'button' }, '恢复');
  const deleteButton = h('button', { class: 'btn btn-danger btn-small', type: 'button' }, '删除');
  const modelButton = h('button', { class: 'btn btn-ghost btn-small', type: 'button' }, '模型配置');
  for (const button of [pauseButton, resumeButton, deleteButton, modelButton]) button.hidden = true;
  let current = null;

  pane.replaceChildren(h('section', { class: 'panel panel-console' },
    h('a', { class: 'back-link', href: '#/app/agents' }, '← 我的智能体列表'),
    h('header', { class: 'panel-head' },
      h('div', { class: 'console-heading' }, h('div', { class: 'console-title' }, heading, badgeSlot), meta, modelLine),
      h('div', { class: 'console-actions' }, modelButton, pauseButton, resumeButton, deleteButton)),
    status, body));

  // Which actions the agent's state allows: running → pause; paused → resume; anything settled → delete.
  const showActions = (agent) => {
    badgeSlot.replaceChildren(statusBadge(agent));
    pauseButton.hidden = agent.status !== 'running';
    modelButton.hidden = agent.status !== 'running';
    resumeButton.hidden = agent.status !== 'paused';
    deleteButton.hidden = !['running', 'paused', 'failed'].includes(agent.status);
  };

  modelButton.addEventListener('click', async () => {
    try {
      const result = await openModelConfigDialog(current);
      if (!result || disposed) return;
      modelLine.textContent = modelSummaryText(result.config);
      if (result.applied) {
        setStatus(status, result.configured ? '模型配置已保存，智能体已用新配置重新启动。'
          : '模型配置已清除，智能体已恢复为镜像的默认配置并重新启动。', 'success');
      } else {
        setStatus(status, result.apply_error, 'warning');
      }
    } catch (error) {
      if (!disposed) setStatus(status, error.message, 'error');
    }
  });

  const showPaused = (agent) => {
    showActions(agent);
    setStatus(status, `该智能体已于 ${formatTime(agent.paused_at)} 暂停：记忆、会话和配置都已保留。`
      + '点击“恢复”继续使用。', 'info');
  };

  pauseButton.addEventListener('click', async () => {
    const confirmed = await confirmDialog({
      title: `暂停「${current.name}」？`,
      body: '这个智能体正在执行的命令会被中断，它的全部数据都会保留，之后可以随时恢复。'
        + '你的全部智能体都暂停后，你的容器会停止。'
        + '暂停期间仍占用你的智能体数量名额。',
      confirmLabel: '暂停智能体',
    });
    if (!confirmed || disposed) return;
    await withBusy(pauseButton, '正在暂停…', async () => {
      try {
        const agent = await api(`api/agents/${agentId}/pause`, { method: 'POST' });
        if (disposed) return;
        current = agent;
        showPaused(agent);
        terminal?.lock('该智能体已暂停。');
      } catch (error) {
        if (!disposed) setStatus(status, error.message, 'error');
      }
    });
  });

  resumeButton.addEventListener('click', async () => {
    await withBusy(resumeButton, '正在恢复…', async () => {
      try {
        await api(`api/agents/${agentId}/resume`, { method: 'POST' });
        if (disposed) return;
        terminal?.dispose();
        terminal = null;
        await show();
        if (!disposed) setStatus(status, '智能体已恢复运行，之前的记忆和会话都在。', 'success');
      } catch (error) {
        if (!disposed) setStatus(status, error.message, 'error');
      }
    });
  });

  // Two confirmations: a warning, then the agent's name typed by hand (also checked by the server).
  deleteButton.addEventListener('click', async () => {
    const name = current.name;
    const first = await confirmDialog({
      title: `删除「${name}」？`,
      body: '将永久删除这个智能体的全部数据：记忆、会话、技能、配置和对话记录（删除你的最后一个智能体时，同时删除你的容器）。此操作无法撤销。'
        + '如果之后还想使用，请改用“暂停”。已扣除的费用不退还。',
      confirmLabel: '继续删除',
    });
    if (!first || disposed) return;
    const typed = await typedConfirmDialog({
      title: '再次确认删除',
      body: '删除后数据无法恢复。',
      expected: name,
      confirmLabel: '永久删除',
    });
    if (typed === null || disposed) return;
    await withBusy(deleteButton, '正在删除…', async () => {
      try {
        await api(`api/agents/${agentId}`, { method: 'DELETE', body: { confirm_name: typed } });
        if (disposed) return;
        navigate('/app/agents');
      } catch (error) {
        if (!disposed) setStatus(status, error.message, 'error');
      }
    });
  });

  const show = async () => {
    let agent;
    try {
      agent = await api(`api/agents/${agentId}`);
    } catch (error) {
      if (disposed) return;
      if (error.status === 404) {
        navigate('/app/agents');
        return;
      }
      setStatus(status, error.message, 'error');
      return;
    }
    if (disposed) return;
    current = agent;
    heading.textContent = agent.name;
    showActions(agent);
    meta.textContent = `${agent.container_name} · ${agent.profile}`;
    modelLine.textContent = modelSummaryText(agent.model);
    if (agent.status === 'creating') {
      setStatus(status, '智能体正在创建，完成后会自动打开交互窗口…', 'info');
      await sleep(2000);
      if (!disposed) show();
      return;
    }
    if (agent.status === 'failed') {
      setStatus(status, `${agent.error ?? '创建失败'}。创建费用已退还，可以删除它后重新创建。`, 'error');
      return;
    }
    if (agent.status === 'deleting') {
      setStatus(status, '该智能体正在删除。', 'info');
      return;
    }
    const paused = agent.status === 'paused';
    if (paused) showPaused(agent);
    else setStatus(status, '');
    terminal = createTerminal(agent, { readOnly: paused });
    body.replaceChildren(terminal.element);
    terminal.focus();
  };
  show();
  return () => {
    disposed = true;
    terminal?.dispose();
  };
}
