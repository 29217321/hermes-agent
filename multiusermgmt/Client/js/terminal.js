// Console-style chat with one agent: transcript, streamed output and an input line.

import { api, streamApi } from './api.js';
import { formatTime, h, stripAnsi } from './dom.js';

export function createTerminal(agent, { readOnly = false } = {}) {
  let controller = null;
  let busy = false;
  const history = [];
  let historyIndex = 0;

  const output = h('div', { class: 'term-output', role: 'log', 'aria-live': 'polite', 'aria-label': 'Agent 输出' });
  const state = h('span', { class: 'term-state' }, '就绪');
  const input = h('textarea', {
    class: 'term-input', rows: 1, spellcheck: 'false', autocapitalize: 'off', autocomplete: 'off',
    placeholder: '输入问题或指令，Enter 发送，Shift+Enter 换行', 'aria-label': '发送给 Agent 的内容',
  });
  const send = h('button', { class: 'btn btn-primary btn-small term-send', type: 'submit' }, '发送');
  const form = h('form', { class: 'term-inputline' }, h('span', { class: 'term-prompt', 'aria-hidden': 'true' }, '❯'), input, send);

  const nearBottom = () => output.scrollHeight - output.scrollTop - output.clientHeight < 48;
  const append = (node) => {
    const stick = nearBottom();
    output.append(node);
    if (stick) output.scrollTop = output.scrollHeight;
    return node;
  };
  const userLine = (text, time) => append(h('div', { class: 'term-entry term-user' },
    h('span', { class: 'term-who' }, `you@${agent.name} ❯`), h('pre', {}, text),
    time ? h('time', { datetime: time }, formatTime(time)) : null));

  function agentBlock() {
    const pre = h('pre', {});
    const block = append(h('div', { class: 'term-entry term-agent' }, pre));
    let current = null;
    return {
      write(stream, text) {
        const stick = nearBottom();
        if (!current || current.dataset.stream !== stream) {
          current = h('span', { class: `term-${stream}`, 'data-stream': stream });
          pre.append(current);
        }
        current.append(stripAnsi(text));
        if (stick) output.scrollTop = output.scrollHeight;
      },
      finish(exitCode) {
        if (!pre.textContent.trim()) pre.append(h('span', { class: 'term-muted' }, '（没有输出）'));
        if (exitCode !== 0) {
          block.append(h('div', { class: 'term-exit' }, exitCode === null ? '执行被中断' : `退出码 ${exitCode}`));
        }
      },
      fail(message) {
        block.append(h('div', { class: 'term-error', role: 'alert' }, message));
      },
    };
  }

  function setBusy(value) {
    busy = value;
    send.disabled = value;
    state.textContent = value ? '执行中…' : '就绪';
    state.classList.toggle('busy', value);
  }

  async function submit() {
    const text = input.value;
    if (busy || !text.trim()) return;
    history.push(text);
    historyIndex = history.length;
    input.value = '';
    autosize();
    userLine(text, new Date().toISOString());
    const block = agentBlock();
    setBusy(true);
    controller = new AbortController();
    let finished = false;
    try {
      await streamApi(`/api/agents/${agent.id}/messages`, { text }, (event) => {
        if (event.type === 'output') block.write(event.stream, event.text);
        else if (event.type === 'done') { finished = true; block.finish(event.exit_code); }
        else if (event.type === 'error') { finished = true; block.fail(event.message); }
      }, controller.signal);
      if (!finished) block.fail('连接已断开，输出可能不完整。');
    } catch (error) {
      if (error.name !== 'AbortError') block.fail(error.message);
    } finally {
      controller = null;
      setBusy(false);
      input.focus();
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

  api(`/api/agents/${agent.id}/messages`).then((messages) => {
    if (!messages.length) {
      append(h('div', { class: 'term-entry term-muted' },
        `已连接到 ${agent.container_name} 中的 Hermes Agent。输入问题或指令开始对话。`));
      return;
    }
    for (const message of messages) {
      if (message.role === 'user') {
        userLine(message.content, message.created_at);
      } else {
        const block = agentBlock();
        block.write('stdout', message.content);
        block.finish(message.exit_code);
      }
    }
    output.scrollTop = output.scrollHeight;
  }).catch((error) => append(h('div', { class: 'term-error' }, `无法加载历史记录：${error.message}`)));

  if (agent.busy) state.textContent = '上一条命令可能仍在执行';

  // Read-only: the transcript stays visible, the input line goes away.
  function lock(notice, label = '已暂停') {
    controller?.abort();
    form.hidden = true;
    state.textContent = label;
    state.classList.remove('busy');
    if (notice) append(h('div', { class: 'term-entry term-muted' }, notice));
  }

  const element = h('section', { class: 'terminal', 'aria-label': `${agent.name} 交互窗口` },
    h('div', { class: 'term-bar' },
      h('span', { class: 'term-dots', 'aria-hidden': 'true' }, h('i', {}), h('i', {}), h('i', {})),
      h('span', { class: 'term-title' }, `hermes@${agent.container_name}`), state),
    output, form);

  if (readOnly) lock();

  return {
    element,
    lock,
    focus: () => { if (!form.hidden) input.focus(); },
    dispose: () => controller?.abort(),
  };
}
