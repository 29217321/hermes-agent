// Web console: xterm.js showing the agent's Hermes command-line chat, which runs on a pseudo-terminal kept by
// the server (Server/terminal_sessions.py). This page only attaches to it over a WebSocket: closing the page,
// reloading it or losing the network leaves the program and its task running; reattaching replays the
// recent output, then follows live. Only a server-approved native writer sends xterm input directly.

import { Terminal } from '../vendor/xterm/xterm.js';
import { FitAddon } from '../vendor/xterm/addon-fit.js';
import { api } from './api.js';
import { attachments } from './attachments.js';
import { h } from './dom.js';

const RETRY_DELAYS = [1000, 2000, 5000, 10000, 20000];
const CLOSE_REASONS = {
  4401: '连接凭证已过期，正在重新连接…',
  4403: '来源、授权或主机隔离检查未通过，请刷新页面或联系管理员。',
  4409: '智能体未在运行。',
  4412: '暂无可用模型。请在“配置智能体 → 模型选择”中选择其他模型或联系管理员。',
  4429: '该智能体打开的窗口过多（刚断开的连接可能尚未释放），稍后自动重试…',
  4503: '与智能体的连接中断，正在重新连接…',
};
const FINAL_CLOSE = new Set([4403, 4409, 4412]);
const THEME = {
  background: '#0b1716', foreground: '#d8ece5', cursor: 'transparent', selectionBackground: '#2d4a43',
  black: '#0b1716', brightBlack: '#5d7d74', green: '#4fc49a', brightGreen: '#8ee6c4', yellow: '#e9b949',
  red: '#e2635a', blue: '#6fa8dc', cyan: '#7fd8b8', magenta: '#c391e6', white: '#d8ece5',
};

function hideSessionTitle(row) {
  const text = row.textContent;
  const match = /web-console(?:-\d+)?(?= ─\s*$)/.exec(text);
  if (!match) return;
  const walker = document.createTreeWalker(row, NodeFilter.SHOW_TEXT);
  let node;
  let offset = 0;
  while ((node = walker.nextNode())) {
    const end = offset + node.length;
    const startInNode = Math.max(0, match.index - offset);
    const endInNode = Math.min(node.length, match.index + match[0].length - offset);
    if (startInNode < endInNode) {
      node.replaceData(startInNode, endInNode - startInNode, '─'.repeat(endInNode - startInNode));
    }
    offset = end;
  }
}

// Hermes redraws its composer in place with ANSI cursor movements. Leave the PTY and
// xterm buffer intact so redraws, menu selection and scrollback keep their coordinates.
function installChatView(term, screen, profile, isNative) {
  const rows = screen.querySelector('.xterm-rows');
  if (!rows || !profile) return;
  const prefix = `${profile} ❯`;
  const welcome = h('div', { class: 'term-welcome', hidden: true },
    h('strong', {}, '欢迎使用您的云端智能体-唐狗'), h('span', {}, '我能帮您做什么？'));
  screen.append(welcome);
  let hidden = new Set();
  let movedStatus = null;
  term.onRender(() => {
    const buffer = term.buffer.active;
    const line = index => buffer.getLine(buffer.viewportY + index)?.translateToString(true).trim() ?? '';
    const hide = new Set();
    let empty = false;
    const y = buffer.baseY + buffer.cursorY - buffer.viewportY;
    if (!isNative() && buffer.type === 'normal' && y > 0 && y < term.rows) {
      const prompt = line(y);
      const top = line(y - 1);
      const normal = prompt.startsWith(prefix);
      const working = /^☤(?: ❯|$)/.test(prompt);
      const menu = /^(?:⚠|✎|\?)(?: ❯|$)/.test(prompt);
      const bottom = /^─+$/.test(line(y + 1));
      const status = line(y + (bottom ? 2 : 1));
      const statusRow = y + (bottom ? 2 : 1);
      if (working && /^──\s.*\sweb-console(?:-\d+)? ─$/.test(top)
          && /^☤\s/.test(status) && buffer.viewportY === buffer.baseY && rows.children[y - 1]) {
        hideSessionTitle(rows.children[y - 1]);
      }
      if ((normal || working || menu) && /^─{4,}(?: web-console(?:-\d+)? ─)?$/.test(top)
          && /^☤\s/.test(status) && buffer.viewportY === buffer.baseY) {
        hide.add(y - 1);
        // Leave recalled history, typed choices and interactive prompts visible.
        const idle = normal && buffer.cursorX <= prefix.length + 1;
        if (idle || (working && /^☤(?: ❯)?$/.test(prompt))) hide.add(y);
        if (bottom) hide.add(y + 1);
        empty = idle && buffer.viewportY === buffer.baseY && /^─+(?: web-console(?:-\d+)? ─)?$/.test(top);
        for (let i = y - 2; empty && i >= 0; i--) {
          const text = line(i);
          if (text && !/^⚠️?\s*update available$/i.test(text)) empty = false;
        }
        if (empty) for (let i = 0; i < y - 1; i++) if (line(i)) hide.add(i);
      }
      if (movedStatus) movedStatus.style.transform = '';
      movedStatus = empty ? rows.children[statusRow] : null;
      if (movedStatus) movedStatus.style.transform = `translateY(${(term.rows - 1 - statusRow) * 100}%)`;
    } else {
      if (movedStatus) movedStatus.style.transform = '';
      movedStatus = null;
    }
    for (const i of hidden) {
      if (!hide.has(i) && rows.children[i]) rows.children[i].style.visibility = '';
    }
    for (const i of hide) {
      if (rows.children[i]) rows.children[i].style.visibility = 'hidden';
    }
    hidden = hide;
    welcome.hidden = !empty;
  });
}

export function consolePrefs(agent) {
  try {
    return {
      layout: agent.show_console_keys ? 'open' : localStorage.getItem(`console:${agent.id}:layout`) || 'auto',
      follow: localStorage.getItem(`console:${agent.id}:follow`) !== 'off',
    };
  } catch (error) {
    if (error.name !== 'SecurityError') throw error;
    console.warn('浏览器已禁用本地存储，无法读取控制台偏好。');
    return { layout: agent.show_console_keys ? 'open' : 'auto', follow: true };
  }
}

export function createTerminal(agent, { readOnly: paused = false, switchButton } = {}) {
  const mobile = window.matchMedia('(max-width: 760px)');
  let prefs = consolePrefs(agent);
  let ws = null;
  let closed = false;
  let disposed = false;
  let connecting = false;
  let retries = 0;
  let retryTimer = null;
  let fitFrame = null;
  let sentSize = '';
  let native = false;
  let readOnly = false;
  let switching = false;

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
  const form = h('form', { class: 'term-inputline' }, input, send);
  const keyButton = (label, key, title) => h('button', {
    class: 'term-key', type: 'button', title, onClick: () => sendKey(key),
  }, label);
  const digits = h('div', { class: 'term-digits', hidden: true },
    [...'1234567890'].map(n => keyButton(n, n, `发送按键 ${n}`)));
  const numbers = h('button', { class: 'term-key', type: 'button', 'aria-expanded': 'false',
    onClick: () => {
      digits.hidden = !digits.hidden;
      numbers.setAttribute('aria-expanded', String(!digits.hidden));
      if (!digits.hidden) keys.scrollLeft = keys.scrollWidth;
    } }, '123');
  const controls = h('div', { class: 'term-controls' },
    keyButton('↑', 'up', '上一个选项 / 上一条输入'), keyButton('↓', 'down', '下一个选项 / 下一条输入'),
    keyButton('空格', 'space', '切换勾选'), keyButton('确认', 'enter', '确认（Enter）'),
    keyButton('取消', 'esc', '取消（Esc）'), numbers);
  const toggle = h('button', { class: 'term-key', type: 'button',
    onClick: () => expandKeys(controls.hidden) }, '功能键');
  const latest = h('button', { class: 'term-key term-latest', type: 'button', hidden: true,
    onClick: () => term.scrollToBottom() }, '↓ 最新');
  const keys = h('div', { class: 'term-keys', role: 'group', 'aria-label': '终端按键' },
    toggle, controls, latest, digits);
  function expandKeys(open) {
    toggle.setAttribute('aria-expanded', String(open));
    controls.hidden = !open;
    digits.hidden = true;
    numbers.setAttribute('aria-expanded', 'false');
  }
  function applyLayout() {
    expandKeys(prefs.layout === 'open' || (prefs.layout === 'auto' && !mobile.matches));
  }
  applyLayout();

  const term = new Terminal({
    disableStdin: true, cursorBlink: false, cursorInactiveStyle: 'none', altClickMovesCursor: false,
    scrollback: 10000, convertEol: false, allowProposedApi: false, theme: THEME,
    fontSize: mobile.matches ? 13 : 14,
    fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Consolas, "Noto Sans Mono CJK SC", "Microsoft YaHei Mono", monospace',
  });
  const fit = new FitAddon();
  term.loadAddon(fit);
  function updateLatest() {
    const buffer = term.buffer.active;
    latest.hidden = buffer.viewportY >= buffer.baseY;
  }
  term.onScroll(updateLatest);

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
  function setMode(enabled) {
    native = enabled;
    switching = false;
    if (switchButton) {
      switchButton.disabled = false;
      switchButton.setAttribute('aria-pressed', String(native));
      switchButton.title = native ? '切换到受控 Console' : '切换到原生 Console（允许容器内 Shell）';
    }
    form.hidden = keys.hidden = native || closed;
    state.textContent = native ? '原生 Console' : '就绪';
    term.options.disableStdin = !native;
    term.options.cursorInactiveStyle = native ? 'outline' : 'none';
    term.options.theme = { ...THEME, cursor: native ? THEME.foreground : 'transparent' };
    term.textarea.readOnly = !native;
    term.textarea.tabIndex = native ? 0 : -1;
    term.textarea.inputMode = native ? 'text' : 'none';
    term.refresh(0, term.rows - 1);
    sentSize = '';
    refit();
  }
  term.onData(data => {
    if (!native || switching || closed || !data) return;
    // Bound JSON size even when control characters require six-byte escapes.
    for (let i = 0; i < data.length;) {
      let end = Math.min(i + 8192, data.length);
      if (end < data.length && /[\uD800-\uDBFF]/.test(data[end - 1])) end--;
      if (!sendJson({ type: 'input', data: data.slice(i, end) })) break;
      i = end;
    }
  });
  function sendKey(key) {
    if (native || switching || readOnly) return;
    sendJson({ type: 'key', key });
  }
  function submit() {
    if (native || switching || readOnly) return;
    if (files.submit(sendJson)) return;
    const text = input.value;
    if (!text.trim()) {
      sendKey('enter');  // an empty line confirms the highlighted choice of a menu
      return;
    }
    if (sendJson({ type: 'line', text })) {
      term.scrollToBottom();
      input.value = '';
      autosize();
      showNotice('');
    }
  }

  // ---------- size ----------
  function refit() {
    if (disposed || fitFrame !== null) return;
    fitFrame = requestAnimationFrame(() => {
      fitFrame = null;
      if (!screen.isConnected || !screen.clientWidth || !screen.clientHeight) return;
      fit.fit();
      updateLatest();
      const size = `${term.cols}x${term.rows}`;
      if (size !== sentSize && ws?.readyState === WebSocket.OPEN) {
        sentSize = size;
        ws.send(JSON.stringify({ type: 'resize', cols: term.cols, rows: term.rows }));
      }
    });
  }
  const resizeObserver = new ResizeObserver(refit);
  const onViewport = () => { autosize(); refit(); };
  const onBreakpoint = () => {
    term.options.fontSize = mobile.matches ? 13 : 14;
    applyLayout();
    onViewport();
  };
  const onVisible = () => { if (document.visibilityState === 'visible') { refit(); if (!ws && !closed) connect(); } };

  // ---------- connection ----------
  function onMessage(event) {
    if (typeof event.data !== 'string') {
      // xterm follows output only at the bottom. When pinned, retain the current row even there.
      const buffer = term.buffer.active;
      const pinned = !native && !prefs.follow && buffer.viewportY === buffer.baseY ? buffer.viewportY : null;
      term.write(new Uint8Array(event.data), () => {
        if (disposed) return;
        if (pinned !== null && buffer.viewportY === buffer.baseY) term.scrollToLine(pinned);
        updateLatest();
      });
      return;
    }
    let message;
    try { message = JSON.parse(event.data); } catch { return; }
    if (message.type === 'mode') {
      setMode(message.native);
      showNotice('');
      if (native) term.focus();
      else if (!mobile.matches) input.focus({ preventScroll: true });
    } else if (message.type === 'readonly') {
      readOnly = message.active;
      form.hidden = keys.hidden = readOnly || closed;
      if (switchButton) switchButton.disabled = readOnly || switching;
      state.textContent = readOnly ? '只读 · 另一窗口正在使用原生 Console' : '就绪';
      sentSize = '';
      refit();
    } else if (message.type === 'attached') {
      // The output that follows starts with the server's scrollback: a fresh screen avoids showing it twice.
      term.reset();
      readOnly = false;
      setMode(false);
      retries = 0;
      state.textContent = '就绪';
      showNotice('');
      sentSize = `${message.cols}x${message.rows}`;
      refit();
    } else if (message.type === 'reset') {
      files.reset();
      term.reset();
      showNotice('已开始新话题。之前的对话仍保存在智能体的历史中，长期记忆不受影响。', 'success');
    } else if (message.type === 'exited') {
      state.textContent = '已退出';
      local('[智能体程序已退出，按回车或发送内容即可重新启动，对话会接着之前的继续]');
    } else if (message.type === 'submitted') {
      files.reset();
      input.value = '';
      autosize();
      term.scrollToBottom();
      showNotice('');
    } else if (message.type === 'rejected') {
      switching = false;
      if (switchButton) switchButton.disabled = readOnly;
      files.release();
      showNotice(message.message, 'warning');
    } else if (message.type === 'closed') {
      showNotice(message.reason, 'warning');
    }
  }

  function onClose(event) {
    files.release();
    ws = null;
    if (closed) return;
    if (switchButton) switchButton.hidden = true;
    if (native || switching) setMode(false);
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
      const access = await api(`api/agents/${agent.id}/console/ticket`, { method: 'POST' });
      ticket = access.ticket;
      if (!closed && switchButton) {
        switchButton.hidden = !access.native_allowed;
        switchButton.disabled = true;
      }
    } catch (error) {
      if (closed) return;
      if ([401, 409, 404].includes(error.status)) { lock(error.message, '已断开'); return; }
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
    input.style.height = `${input.scrollHeight + input.offsetHeight - input.clientHeight}px`;
    refit();
  }
  form.addEventListener('submit', (event) => {
    event.preventDefault();
    submit();
  });
  input.addEventListener('input', autosize);
  input.addEventListener('keydown', (event) => {
    // isComposing: Enter that confirms a Chinese IME candidate must not send the message.
    if (event.isComposing || event.keyCode === 229) return;
    if (event.key === 'Enter' && !event.shiftKey) {
      event.preventDefault();
      if (!event.repeat) submit();
    } else if (!input.value && ['ArrowUp', 'ArrowDown', 'Escape'].includes(event.key)) {
      // On an empty input line the arrows and Esc work Hermes' menus and input history.
      event.preventDefault();
      sendKey({ ArrowUp: 'up', ArrowDown: 'down', Escape: 'esc' }[event.key]);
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
    if (switchButton) switchButton.hidden = true;
    if (native || switching) setMode(false);
    clearTimeout(retryTimer);
    ws?.close(1000, 'locked');
    ws = null;
    form.hidden = true;
    keys.hidden = true;
    newChat.hidden = true;
    state.textContent = label;
    if (message) showNotice(message, 'info');
  }

  const element = h('section', { class: 'terminal', 'aria-label': `${agent.name} 交互窗口` },
    h('div', { class: 'term-bar' },
      h('span', { class: 'term-dots', 'aria-hidden': 'true' }, h('i', {}), h('i', {}), h('i', {})),
      h('span', { class: 'term-title' }, agent.name), newChat, state),
    screen, notice, keys, form);
  const files = attachments(agent, element, form, input, showNotice);

  // xterm measures its cell size when opened: open once the element is in the page.
  requestAnimationFrame(() => {
    if (disposed) return;
    term.open(screen);
    installChatView(term, screen, agent.profile, () => native);
    term.textarea.readOnly = true;
    term.textarea.tabIndex = -1;
    term.textarea.inputMode = 'none';
    mobile.addEventListener('change', onBreakpoint);
    refit();
    resizeObserver.observe(screen);
    window.visualViewport?.addEventListener('resize', onViewport);
    window.addEventListener('orientationchange', onViewport);
    document.addEventListener('visibilitychange', onVisible);
    document.fonts?.ready.then(refit);
    if (paused) lock('智能体已暂停，恢复后可以继续对话并查看之前的记录。');
    else connect();
  });

  return {
    element,
    toggleMode: () => {
      if (closed || switching || switchButton?.hidden || switchButton?.disabled) return;
      if (sendJson({ type: 'mode', native: !native })) {
        switching = true;
        if (switchButton) switchButton.disabled = true;
      }
    },
    lock,
    startNewSession,
    setPrefs: (next) => {
      prefs = next;
      applyLayout();
      if (prefs.follow) term.scrollToBottom();
      refit();
    },
    focus: () => { if (!form.hidden && !mobile.matches) input.focus({ preventScroll: true }); },
    dispose: () => {
      if (switchButton) switchButton.hidden = true;
      files.reset();
      closed = true;
      disposed = true;
      clearTimeout(retryTimer);
      cancelAnimationFrame(fitFrame);
      mobile.removeEventListener('change', onBreakpoint);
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
