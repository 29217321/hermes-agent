// Web console: xterm.js showing the agent's Hermes command-line chat, which runs on a pseudo-terminal kept by
// the server (Server/terminal_sessions.py). This page only attaches to it over a WebSocket: closing the page,
// reloading it or losing the network leaves the program and its task running; reattaching replays the
// recent output, then follows live. Typed text goes through the input line at the bottom of the terminal
// (each line is checked by the server before Hermes sees it, so raw keystrokes never reach Hermes); only a few
// keys pass directly (Enter, ↑/↓, Esc, Ctrl-C, digits) for Hermes' menus and for stopping a task.

import { Terminal } from '../vendor/xterm/xterm.js';
import { FitAddon } from '../vendor/xterm/addon-fit.js';
import { api } from './api.js';
import { h } from './dom.js';

const RETRY_DELAYS = [1000, 2000, 5000, 10000, 20000];
const CLOSE_REASONS = {
  4401: '连接凭证已过期，正在重新连接…',
  4403: '当前网址不被允许连接，请从平台首页进入。',
  4409: '智能体未在运行。',
  4412: '这个智能体还没有可用的模型。请点击右上角“配置智能体 → 模型参数”配置模型后再使用。',
  4429: '该智能体打开的窗口过多（刚断开的连接可能尚未释放），稍后自动重试…',
  4503: '与智能体的连接中断，正在重新连接…',
};
const FINAL_CLOSE = new Set([4403, 4409, 4412]);
// What a key typed in the terminal sends; everything else typed there moves to the input line.
const TERMINAL_KEYS = {
  '\r': 'enter', '\x1b[A': 'up', '\x1bOA': 'up', '\x1b[B': 'down', '\x1bOB': 'down', '\x1b': 'esc', '\x03': 'interrupt',
};
const THEME = {
  background: '#0b1716', foreground: '#d8ece5', cursor: '#7fd8b8', selectionBackground: '#2d4a43',
  black: '#0b1716', brightBlack: '#5d7d74', green: '#4fc49a', brightGreen: '#8ee6c4', yellow: '#e9b949',
  red: '#e2635a', blue: '#6fa8dc', cyan: '#7fd8b8', magenta: '#c391e6', white: '#d8ece5',
};

export function createTerminal(agent, { readOnly = false, showKeys = false } = {}) {
  let ws = null;
  let closed = false;
  let disposed = false;
  let connecting = false;
  let retries = 0;
  let retryTimer = null;
  let fitTimer = null;
  let sentSize = '';

  const screen = h('div', { class: 'term-screen' });
  const state = h('span', { class: 'term-state' }, '连接中…');
  const notice = h('p', { class: 'term-notice', role: 'status', hidden: true });
  const newChat = h('button', {
    class: 'term-bar-btn', type: 'button',
    title: '开始新话题：智能体在新的会话中回答，不再带着之前的对话上下文。之前的对话仍保存在智能体的历史中，长期记忆不受影响。',
  }, '开始新话题');
  const input = h('textarea', {
    class: 'term-input', rows: 1, spellcheck: 'false', autocapitalize: 'off', autocomplete: 'off',
    placeholder: '输入问题或指令，Enter 发送，Shift+Enter 换行', 'aria-label': '发送给智能体的内容',
    enterkeyhint: 'send',
  });
  // Always shown: the obvious way to submit, also where Enter on a soft keyboard only adds a line break.
  const send = h('button', { class: 'btn btn-primary btn-small term-send', type: 'submit',
    title: '发送（Enter）；输入为空时相当于按回车，确认菜单中的当前选项' }, '发送');
  const form = h('form', { class: 'term-inputline' }, h('span', { class: 'term-prompt', 'aria-hidden': 'true' }, '❯'), input, send);
  // Optional (配置智能体 → 控制台窗口): moving through and answering Hermes' menus without a keyboard.
  const keyButton = (label, key, title) => h('button', {
    class: 'term-key', type: 'button', title, onClick: () => { sendKey(key); input.focus(); },
  }, label);
  const keys = h('div', { class: 'term-keys', role: 'toolbar', 'aria-label': '终端按键' },
    keyButton('↑', 'up', '上一个选项 / 上一条输入'), keyButton('↓', 'down', '下一个选项 / 下一条输入'),
    keyButton('确认', 'enter', '选定当前选项（回车）'), keyButton('取消', 'esc', '取消当前选择（Esc）'));
  keys.hidden = !showKeys;
  // Ctrl+C for the current task only; the agent stays running (unlike 暂停, which stops the whole agent).
  const stopTask = h('button', {
    class: 'term-bar-btn', type: 'button',
    title: '停止智能体正在执行的这一个任务（相当于 Ctrl+C）。智能体本身继续运行，可以接着交代新任务；“暂停”则会停止整个智能体。',
    onClick: () => sendKey('interrupt'),
  }, '停止任务');

  const term = new Terminal({
    cursorBlink: true, scrollback: 10000, convertEol: false, allowProposedApi: false, theme: THEME,
    fontSize: window.matchMedia('(max-width: 760px)').matches ? 13 : 14,
    fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Consolas, "Noto Sans Mono CJK SC", "Microsoft YaHei Mono", monospace',
  });
  const fit = new FitAddon();
  term.loadAddon(fit);

  const showNotice = (text, tone = 'info') => {
    notice.textContent = text;
    notice.dataset.tone = tone;
    notice.hidden = !text;
  };
  const local = (text) => term.write(`\r\n\x1b[2m${text}\x1b[0m\r\n`);  // shown here only, never sent

  // ---------- sending ----------
  const sendJson = (message) => {
    if (ws?.readyState !== WebSocket.OPEN) {
      showNotice('尚未连接到智能体，请稍候再发送。', 'warning');
      return false;
    }
    ws.send(JSON.stringify(message));
    return true;
  };
  function sendKey(key) {
    sendJson({ type: 'key', key });
  }
  function submit() {
    const text = input.value;
    if (!text.trim()) {
      sendKey('enter');  // an empty line confirms the highlighted choice of a menu
      return;
    }
    if (/^\s*[1-9]\s*$/.test(text)) {
      // A menu choice by its number (phones have no key bar by default).
      if (sendJson({ type: 'key', key: text.trim() })) { input.value = ''; autosize(); }
      return;
    }
    if (sendJson({ type: 'line', text })) {
      input.value = '';
      autosize();
      showNotice('');
    }
  }

  term.onData((data) => {
    const key = TERMINAL_KEYS[data] ?? (/^[1-9]$/.test(data) ? data : null);
    if (key) {
      sendJson({ type: 'key', key });
      return;
    }
    if (data.startsWith('\x1b')) return;  // other keys (←, →, F1, …) are not passed on
    // Text typed or pasted in the terminal goes to the input line, where it is sent as a checked line.
    const text = data.replace(/[\x00-\x09\x0b-\x1f\x7f]/g, '');
    if (!text || form.hidden) return;
    input.value += text;
    autosize();
    input.focus();
  });
  // The input line is where typing goes: a click on the terminal (not a text selection) moves there.
  screen.addEventListener('mouseup', () => { if (!term.hasSelection() && !form.hidden) input.focus(); });

  // ---------- size ----------
  function refit() {
    clearTimeout(fitTimer);
    fitTimer = setTimeout(() => {
      if (!screen.isConnected || !screen.clientWidth || !screen.clientHeight) return;
      fit.fit();
      const size = `${term.cols}x${term.rows}`;
      if (size !== sentSize && ws?.readyState === WebSocket.OPEN) {
        sentSize = size;
        ws.send(JSON.stringify({ type: 'resize', cols: term.cols, rows: term.rows }));
      }
    }, 120);
  }
  const resizeObserver = new ResizeObserver(refit);
  const onViewport = () => refit();
  const onVisible = () => { if (document.visibilityState === 'visible') { refit(); if (!ws && !closed) connect(); } };

  // ---------- connection ----------
  function onMessage(event) {
    if (typeof event.data !== 'string') {
      term.write(new Uint8Array(event.data));
      return;
    }
    let message;
    try { message = JSON.parse(event.data); } catch { return; }
    if (message.type === 'attached') {
      // The output that follows starts with the server's scrollback: a fresh screen avoids showing it twice.
      term.reset();
      retries = 0;
      state.textContent = '就绪';
      showNotice('');
      sentSize = `${message.cols}x${message.rows}`;
      refit();
    } else if (message.type === 'reset') {
      term.reset();
      showNotice('已开始新话题。之前的对话仍保存在智能体的历史中，长期记忆不受影响。', 'success');
    } else if (message.type === 'exited') {
      state.textContent = '已退出';
      local('[智能体程序已退出，按回车或发送内容即可重新启动，对话会接着之前的继续]');
    } else if (message.type === 'rejected') {
      showNotice(message.message, 'warning');
    } else if (message.type === 'closed') {
      showNotice(message.reason, 'warning');
    }
  }

  function onClose(event) {
    ws = null;
    if (closed) return;
    if (FINAL_CLOSE.has(event.code)) {
      lock(CLOSE_REASONS[event.code], '已断开');
      return;
    }
    state.textContent = '重新连接中…';
    if (retries === 0) showNotice(CLOSE_REASONS[event.code] ?? '连接中断，正在重新连接…（已提交的任务仍在云端执行）', 'warning');
    const delay = RETRY_DELAYS[Math.min(retries, RETRY_DELAYS.length - 1)];
    retries += 1;
    retryTimer = setTimeout(connect, delay);
  }

  async function connect() {
    retryTimer = null;
    if (closed || ws || connecting) return;
    connecting = true;
    let ticket;
    try {
      ticket = (await api(`api/agents/${agent.id}/console/ticket`, { method: 'POST' })).ticket;
    } catch (error) {
      if (closed) return;
      if (error.status === 409 || error.status === 404) { lock(error.message, '已断开'); return; }
      onClose({ code: 0 });
      return;
    } finally {
      connecting = false;
    }
    if (closed || ws) return;
    if (screen.clientWidth && screen.clientHeight) fit.fit();
    const url = new URL(`api/agents/${agent.id}/console/terminal`, location.href);
    url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
    url.searchParams.set('ticket', ticket);
    url.searchParams.set('cols', term.cols);
    url.searchParams.set('rows', term.rows);
    ws = new WebSocket(url);
    ws.binaryType = 'arraybuffer';
    ws.addEventListener('message', onMessage);
    ws.addEventListener('close', onClose);
  }

  // ---------- input line ----------
  function autosize() {
    input.style.height = 'auto';
    input.style.height = `${Math.min(input.scrollHeight, 140)}px`;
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
    } else if (!input.value && ['ArrowUp', 'ArrowDown', 'Escape'].includes(event.key)) {
      // On an empty input line the arrows and Esc work Hermes' menus and input history.
      event.preventDefault();
      sendKey({ ArrowUp: 'up', ArrowDown: 'down', Escape: 'esc' }[event.key]);
      input.focus();
    }
  });
  newChat.addEventListener('click', startNewSession);

  async function startNewSession() {
    newChat.disabled = true;
    try {
      await api(`api/agents/${agent.id}/console/new-session`, { method: 'POST' });  // the server restarts the program
    } catch (error) {
      showNotice(error.message, 'error');
    } finally {
      newChat.disabled = false;
    }
  }

  // Read-only: no connection, the input line goes away.
  function lock(message, label = '已暂停') {
    closed = true;
    clearTimeout(retryTimer);
    ws?.close(1000, 'locked');
    ws = null;
    form.hidden = true;
    keys.hidden = true;
    newChat.hidden = true;
    stopTask.hidden = true;
    state.textContent = label;
    if (message) showNotice(message, 'info');
  }

  const element = h('section', { class: 'terminal', 'aria-label': `${agent.name} 交互窗口` },
    h('div', { class: 'term-bar' },
      h('span', { class: 'term-dots', 'aria-hidden': 'true' }, h('i', {}), h('i', {}), h('i', {})),
      h('span', { class: 'term-title' }, `${agent.profile}@${agent.container_name}`), stopTask, newChat, state),
    screen, notice, keys, form);

  // xterm measures its cell size when opened: open once the element is in the page.
  requestAnimationFrame(() => {
    if (disposed) return;
    term.open(screen);
    refit();
    resizeObserver.observe(screen);
    window.visualViewport?.addEventListener('resize', onViewport);
    window.addEventListener('orientationchange', onViewport);
    document.addEventListener('visibilitychange', onVisible);
    document.fonts?.ready.then(refit);
    if (readOnly) lock('智能体已暂停，恢复后可以继续对话并查看之前的记录。');
    else connect();
  });

  return {
    element,
    lock,
    startNewSession,
    setShowKeys: (show) => { keys.hidden = !show || form.hidden; refit(); },
    focus: () => { if (!form.hidden) input.focus(); },
    dispose: () => {
      closed = true;
      disposed = true;
      clearTimeout(retryTimer);
      clearTimeout(fitTimer);
      resizeObserver.disconnect();
      window.visualViewport?.removeEventListener('resize', onViewport);
      window.removeEventListener('orientationchange', onViewport);
      document.removeEventListener('visibilitychange', onVisible);
      ws?.close(1000, 'left');
      ws = null;
      term.dispose();
    },
  };
}
