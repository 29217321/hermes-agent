// Live console: the browser is an ACP (Agent Client Protocol) client of the agent's Hermes, through the
// server's guard (Server/acp_console.py), over plain HTTP: one streamed response brings the agent's messages
// (Server/console_routes.py), every message of ours is a POST to that stream's channel. The task the user submitted runs in the container's Hermes gateway,
// so it finishes even when this page is closed; reopening the page replays the conversation and follows
// a task that is still running.

import { api, streamGet } from './api.js';
import { h, stripAnsi } from './dom.js';

const RETRY_DELAYS = [1000, 2000, 5000, 10000, 20000];
const STOP_REASONS = {
  cancelled: '已停止', max_tokens: '已达到输出长度上限', max_turn_requests: '已达到单次任务轮数上限', refusal: '模型拒绝了此请求',
};
const TOOL_STATUS = { pending: '等待', in_progress: '执行中', completed: '完成', failed: '失败' };

export function createTerminal(agent, { readOnly = false } = {}) {
  let link = null;  // the open stream: { channel, abort }
  let sendChain = Promise.resolve();  // our messages reach the server in order
  let closed = false;
  let sessionId = null;
  let nextId = 1;
  let retries = 0;
  let retryTimer = null;
  let running = 0;
  const calls = new Map();
  const history = [];
  let historyIndex = 0;

  const output = h('div', { class: 'term-output', role: 'log', 'aria-live': 'polite', 'aria-label': '智能体输出' });
  const state = h('span', { class: 'term-state' }, '连接中…');
  const usage = h('span', { class: 'term-usage', hidden: true });
  const newChat = h('button', {
    class: 'term-bar-btn', type: 'button',
    title: '开始新话题：清空窗口，智能体不再带着之前的对话上下文回答。之前的对话仍保存在智能体的历史中，长期记忆不受影响。',
  }, '开始新话题');
  const input = h('textarea', {
    class: 'term-input', rows: 1, spellcheck: 'false', autocapitalize: 'off', autocomplete: 'off',
    placeholder: '输入问题或指令，Enter 发送，Shift+Enter 换行', 'aria-label': '发送给智能体的内容',
  });
  const send = h('button', { class: 'btn btn-primary btn-small term-send', type: 'submit' }, '发送');
  const stop = h('button', { class: 'btn btn-ghost btn-small term-stop', type: 'button', hidden: true }, '停止');
  const form = h('form', { class: 'term-inputline' }, h('span', { class: 'term-prompt', 'aria-hidden': 'true' }, '❯'),
    input, stop, send);

  // ---------- rendering ----------
  const nearBottom = () => output.scrollHeight - output.scrollTop - output.clientHeight < 48;
  const keepBottom = (stick) => { if (stick) output.scrollTop = output.scrollHeight; };
  const append = (node) => {
    const stick = nearBottom();
    output.append(node);
    keepBottom(stick);
    return node;
  };
  const notice = (text, cls = 'term-muted') => append(h('div', { class: `term-entry ${cls}` }, text));

  let userPre = null;   // the user message being replayed chunk by chunk
  let block = null;     // the agent's current reply
  function userLine(text) {
    userPre = h('pre', {}, text);
    append(h('div', { class: 'term-entry term-user' }, h('span', { class: 'term-who' }, `you@${agent.name} ❯`), userPre));
    block = null;
  }
  function agentBlock() {
    if (block) return block;
    const pre = h('pre', {});
    const el = append(h('div', { class: 'term-entry term-agent' }, pre));
    let run = null;
    let runKind = null;
    const tools = new Map();
    let plan = null;
    block = {
      text(kind, text) {
        const stick = nearBottom();
        if (runKind !== kind) {
          run = h('span', { class: kind === 'thought' ? 'term-thought' : 'term-stdout' });
          runKind = kind;
          pre.append(run);
        }
        run.append(stripAnsi(text));
        keepBottom(stick);
      },
      tool(update) {
        const stick = nearBottom();
        let tool = tools.get(update.toolCallId);
        if (!tool) {
          const title = h('span', { class: 'term-tool-title' });
          const status = h('span', { class: 'term-tool-status' });
          tool = { el: h('div', { class: 'term-tool' }, h('span', { 'aria-hidden': 'true' }, '⚙ '), title, ' ', status), title, status };
          tools.set(update.toolCallId, tool);
          pre.append(tool.el);
          runKind = null;
        }
        if (update.title) tool.title.textContent = update.title;
        if (update.status) {
          tool.status.textContent = `[${TOOL_STATUS[update.status] ?? update.status}]`;
          tool.el.dataset.status = update.status;
        }
        keepBottom(stick);
      },
      plan(entries) {
        plan ??= pre.appendChild(h('div', { class: 'term-plan' }));
        plan.replaceChildren(h('div', { class: 'term-muted' }, '计划：'),
          ...entries.map((e) => h('div', { 'data-status': e.status }, `${e.status === 'completed' ? '✓' : '·'} ${e.content}`)));
        runKind = null;
      },
      finish(reason) {
        if (!pre.textContent.trim()) pre.append(h('span', { class: 'term-muted' }, '（没有输出）'));
        if (reason && reason !== 'end_turn') el.append(h('div', { class: 'term-exit' }, STOP_REASONS[reason] ?? reason));
      },
      // In the flow of the reply: what the agent writes after it follows below.
      insert(node) {
        const stick = nearBottom();
        pre.append(node);
        runKind = null;
        keepBottom(stick);
      },
      fail(message) { el.append(h('div', { class: 'term-error', role: 'alert' }, message)); },
    };
    return block;
  }

  const textOf = (content) => (content?.type === 'text' ? content.text : '');
  const UPDATES = {
    user_message_chunk(update) {
      if (userPre && !block) userPre.append(textOf(update.content));
      else userLine(textOf(update.content));
    },
    agent_message_chunk(update) { agentBlock().text('message', textOf(update.content)); },
    agent_thought_chunk(update) { agentBlock().text('thought', textOf(update.content)); },
    tool_call(update) { agentBlock().tool(update); },
    tool_call_update(update) { agentBlock().tool(update); },
    plan(update) { agentBlock().plan(update.entries ?? []); },
    usage_update(update) {
      if (!update.size) return;
      usage.hidden = false;
      usage.textContent = `上下文 ${Math.round((update.used / update.size) * 100)}%`;
    },
  };

  function permissionCard(message) {
    const params = message.params ?? {};
    const card = h('div', { class: 'term-permission', role: 'group', 'aria-label': '需要你的确认' },
      h('div', { class: 'term-permission-title' }, `需要你的确认：${params.toolCall?.title ?? '智能体请求执行一项操作'}`));
    const buttons = (params.options ?? []).map((option) => h('button', {
      class: `btn btn-small ${option.kind?.startsWith('reject') ? 'btn-ghost' : 'btn-primary'}`, type: 'button',
      onClick: () => {
        reply(message.id, { outcome: { outcome: 'selected', optionId: option.optionId } });
        buttons.forEach((b) => { b.disabled = true; });
        card.append(h('div', { class: 'term-muted' }, `已选择：${option.name}`));
      },
    }, option.name));
    card.append(h('div', { class: 'term-permission-actions' }, buttons));
    agentBlock().insert(card);
  }

  // ---------- protocol ----------
  function post(message) {
    const current = link;
    if (!current?.channel) return Promise.reject(new Error('连接已断开'));
    const sent = sendChain.then(() => api(`api/agents/${agent.id}/console/channels/${current.channel}`,
      { method: 'POST', body: message }));
    sendChain = sent.catch(() => {});
    // The server no longer knows the channel: drop the stream, which reconnects.
    sent.catch((error) => { if (error.status === 404 && link === current) current.abort.abort(); });
    return sent;
  }
  function call(method, params) {
    const id = nextId++;
    return new Promise((resolve, reject) => {
      calls.set(id, { resolve, reject });
      post({ jsonrpc: '2.0', id, method, params }).catch((error) => {
        if (calls.delete(id)) reject(error);
      });
    });
  }
  const notify = (method, params) => { post({ jsonrpc: '2.0', method, params }).catch(() => {}); };
  const reply = (id, result) => { post({ jsonrpc: '2.0', id, result }).catch(() => {}); };

  async function onReady(remembered) {
    output.replaceChildren();
    userPre = null;
    block = null;
    sessionId = null;
    await call('initialize', {});
    if (remembered) {
      try {
        await call('session/load', { sessionId: remembered });
        sessionId = remembered;
      } catch (error) {
        // Never replace the conversation because loading failed (the gateway may still be starting): a new
        // session here would become the remembered one and the earlier conversation would stay out of reach.
        notice(`暂时无法载入之前的对话（${error.message}），稍后自动重试。如果想放弃它，可以点击“开始新话题”。`,
          'term-error');
        const current = link;
        const delay = RETRY_DELAYS[Math.min(retries, RETRY_DELAYS.length - 1)];
        retries += 1;
        retryTimer = setTimeout(() => { if (link === current) current.abort.abort(); }, delay);
        setBusy(false);
        return;
      }
    } else {
      sessionId = (await call('session/new', {})).sessionId;
    }
    if (!output.childElementCount) {
      notice(`已连接到智能体「${agent.name}」。输入问题或指令开始对话；关闭页面后，已提交的任务会继续在云端执行。`);
    }
    block = null;
    retries = 0;
    setBusy(false);
    if (!form.hidden) input.focus();
  }

  function onMessage(message) {
    if (message.method === '_mum/ready') {
      if (link) link.channel = message.params?.channel ?? null;
      onReady(message.params?.sessionId ?? null).catch((error) => notice(`连接失败：${error.message}`, 'term-error'));
    } else if (message.method === 'session/update') {
      // A task of the previous session may still be streaming after "开始新话题"; it is not this conversation.
      if (message.params?.sessionId && sessionId && message.params.sessionId !== sessionId) return;
      UPDATES[message.params?.update?.sessionUpdate]?.(message.params.update);
    } else if (message.method === 'session/request_permission' && message.id !== undefined) {
      permissionCard(message);
    } else if (message.id !== undefined && calls.has(message.id)) {
      const { resolve, reject } = calls.get(message.id);
      calls.delete(message.id);
      if (message.error) reject(new Error(message.error.message ?? '请求失败'));
      else resolve(message.result ?? {});
    }
  }

  function onClosed(error) {
    link = null;
    for (const { reject } of calls.values()) reject(new Error('连接已断开'));
    calls.clear();
    running = 0;
    setBusy(false);
    if (closed) return;
    if ([401, 404, 409].includes(error?.status)) {
      lock(error.message, '已断开');
      return;
    }
    state.textContent = '重新连接中…';
    if (retries === 0) {
      notice(error?.status === 429 ? error.message : '连接中断，正在重新连接…（已提交的任务仍在云端执行）');
    }
    scheduleConnect();
  }

  function scheduleConnect() {
    const delay = RETRY_DELAYS[Math.min(retries, RETRY_DELAYS.length - 1)];
    retries += 1;
    retryTimer = setTimeout(connect, delay);
  }

  async function connect() {
    retryTimer = null;
    if (closed) return;
    const current = { channel: null, abort: new AbortController() };
    link = current;
    let failure = null;
    try {
      await streamGet(`api/agents/${agent.id}/console/stream`, onMessage, current.abort.signal);
    } catch (error) {
      failure = error;
    }
    if (link === current) onClosed(failure);
  }

  // ---------- input ----------
  function setBusy(busy) {
    state.textContent = busy ? '执行中…' : (link?.channel ? '就绪' : state.textContent);
    state.classList.toggle('busy', busy);
    stop.hidden = !busy;
    newChat.disabled = busy;
  }

  async function submit() {
    const text = input.value;
    if (!text.trim()) return;
    if (!link?.channel || !sessionId) {
      notice('尚未连接到智能体，请稍候再发送。');
      return;
    }
    history.push(text);
    historyIndex = history.length;
    input.value = '';
    autosize();
    userLine(text);
    const answer = agentBlock();
    running += 1;
    setBusy(true);
    try {
      const result = await call('session/prompt', { sessionId, prompt: [{ type: 'text', text }] });
      answer.finish(result.stopReason);
    } catch (error) {
      answer.fail(error.message === '连接已断开'
        ? '连接已断开：任务仍在云端继续执行，重新连接后可以看到结果。' : error.message);
    } finally {
      running = Math.max(0, running - 1);
      if (!running) setBusy(false);
      if (block === answer) block = null;
    }
  }

  function autosize() {
    input.style.height = 'auto';
    input.style.height = `${Math.min(input.scrollHeight, 160)}px`;
  }

  form.addEventListener('submit', (event) => {
    event.preventDefault();
    submit();
  });
  stop.addEventListener('click', () => { if (sessionId) notify('session/cancel', { sessionId }); });

  // A fresh Hermes session on the open connection (the server's guard lets session/new switch to it and
  // remembers it). Without a connection, the next one starts fresh: the server has forgotten the old one.
  async function startNewSession() {
    if (!link?.channel) return;
    clearTimeout(retryTimer);  // a pending retry of a failed load: this replaces that conversation
    sessionId = (await call('session/new', {})).sessionId;
    retries = 0;
    output.replaceChildren();
    userPre = null;
    block = null;
    notice('已开始新话题。之前的对话仍保存在智能体的历史中，长期记忆不受影响。');
    if (!form.hidden) input.focus();
  }

  newChat.addEventListener('click', async () => {
    newChat.disabled = true;
    try {
      await api(`api/agents/${agent.id}/console/new-session`, { method: 'POST' });
      await startNewSession();
    } catch (error) {
      notice(error.message, 'term-error');
    } finally {
      newChat.disabled = running > 0;
    }
  });
  input.addEventListener('input', autosize);
  input.addEventListener('keydown', (event) => {
    // isComposing: Enter that confirms a Chinese IME candidate must not send the message.
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
      event.preventDefault();
      submit();
      return;
    }
    const singleLine = !input.value.includes('\n');
    if (event.key === 'ArrowUp' && singleLine && historyIndex > 0) {
      event.preventDefault();
      historyIndex -= 1;
      input.value = history[historyIndex];
    } else if (event.key === 'ArrowDown' && singleLine && historyIndex < history.length) {
      event.preventDefault();
      historyIndex += 1;
      input.value = history[historyIndex] ?? '';
    }
  });

  // Read-only: no connection, the input line goes away.
  function lock(message, label = '已暂停') {
    closed = true;
    clearTimeout(retryTimer);
    link?.abort.abort();
    link = null;
    form.hidden = true;
    newChat.hidden = true;
    state.textContent = label;
    state.classList.remove('busy');
    if (message) notice(message);
  }

  const element = h('section', { class: 'terminal', 'aria-label': `${agent.name} 交互窗口` },
    h('div', { class: 'term-bar' },
      h('span', { class: 'term-dots', 'aria-hidden': 'true' }, h('i', {}), h('i', {}), h('i', {})),
      h('span', { class: 'term-title' }, `${agent.profile}@${agent.container_name}`), usage, newChat, state),
    output, form);

  if (readOnly) lock('智能体已暂停，恢复后可以继续对话并查看之前的记录。');
  else connect();

  return {
    element,
    lock,
    startNewSession,
    focus: () => { if (!form.hidden) input.focus(); },
    dispose: () => {
      closed = true;
      clearTimeout(retryTimer);
      link?.abort.abort();
      link = null;
    },
  };
}
