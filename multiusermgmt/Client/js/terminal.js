// The server keeps the PTY alive across disconnects. Only its designated writer
// may forward input or change the PTY dimensions.
import { Terminal } from '../vendor/xterm/xterm.js';
import { FitAddon } from '../vendor/xterm/addon-fit.js';
import { api } from './api.js';
import { attachments } from './attachments.js';
import { h } from './dom.js';

const RETRY_DELAYS = [1000, 2000, 5000, 10000, 20000];
const CLOSE_REASONS = {
  4401: '连接凭证已过期，正在重新连接…',
  4403: '来源或主机隔离检查未通过，请刷新页面或联系管理员。',
  4409: '智能体未在运行。',
  4412: '暂无可用模型。请在“配置智能体 → 模型配置”中选择其他模型或联系管理员。',
  4429: '该智能体打开的窗口过多（刚断开的连接可能尚未释放），稍后自动重试…',
  4503: '与智能体的连接中断，正在重新连接…',
};
const FINAL_CLOSE = new Set([4403, 4409, 4412]);
const THEMES = {
  dark: {
    background: '#0b1716', foreground: '#d8efe7', cursor: '#79e2bc', cursorAccent: '#0b1716',
    selectionBackground: '#30584f', black: '#152522', red: '#ff9085', green: '#79e2bc',
    yellow: '#ffd07b', blue: '#8dbaff', magenta: '#daa6ff', cyan: '#72d9ec', white: '#d8efe7',
  },
  light: {
    background: '#fafcfb', foreground: '#18332d', cursor: '#00634f', cursorAccent: '#ffffff',
    selectionBackground: '#bce6db', black: '#162b26', red: '#b42318', green: '#00634f',
    yellow: '#895100', blue: '#174ea6', magenta: '#85349c', cyan: '#006476', white: '#465c56',
    brightBlack: '#596d68', brightRed: '#ca302a', brightGreen: '#007452', brightYellow: '#975c00',
    brightBlue: '#215fc2', brightMagenta: '#903ab0', brightCyan: '#007284', brightWhite: '#344e47',
  },
};

export function consolePrefs(agent) {
  try {
    return {
      follow: localStorage.getItem(`console:${agent.id}:follow`) !== 'off',
      theme: localStorage.getItem(`console:${agent.id}:theme`) === 'light' ? 'light' : 'dark',
    };
  } catch (error) {
    if (error.name !== 'SecurityError') throw error;
    console.warn('浏览器已禁用本地存储，无法读取控制台偏好。');
    return { follow: true, theme: 'dark' };
  }
}

export function createTerminal(agent, { paused = false } = {}) {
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
  let writable = false;
  let replaying = false;
  let exited = false;
  let closeReason = '';

  const screen = h('div', { class: 'term-screen' });
  const state = h('span', { class: 'term-state', role: 'status' }, '连接中…');
  const notice = h('p', { class: 'term-notice', role: 'status', hidden: true });
  const newChat = h('button', {
    class: 'term-bar-btn', type: 'button', hidden: true, onClick: startNewSession,
    title: '开始新话题：智能体在新的会话中回答，不再带着之前的对话上下文。之前的对话仍保存在智能体的历史中，长期记忆不受影响。',
  }, '开始新话题');
  const latest = h('button', { class: 'term-bar-btn term-latest', type: 'button', hidden: true,
    onClick: () => { term.scrollToBottom(); focus(); } }, '↓ 最新');
  const element = h('section', { class: 'terminal', 'aria-label': `${agent.name} 交互窗口` },
    h('div', { class: 'term-bar' },
      h('span', { class: 'term-dots', 'aria-hidden': 'true' }, h('i', {}), h('i', {}), h('i', {})),
      h('span', { class: 'term-title' }, agent.name), newChat, state),
    screen, notice);
  const files = attachments(agent, element, latest, sendJson, showNotice);
  function applyFrameTheme() {
    element.dataset.theme = prefs.theme;
    element.style.setProperty('--term-bg', THEMES[prefs.theme].background);
  }
  applyFrameTheme();
  const term = new Terminal({
    disableStdin: true, cursorBlink: true, altClickMovesCursor: false,
    scrollback: 10000, convertEol: false, allowProposedApi: false, minimumContrastRatio: 4.5,
    theme: THEMES[prefs.theme],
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

  // Scroll xterm's buffer, not the page or the hidden input focused by a tap.
  let touchY = null;
  screen.addEventListener('touchstart', event => {
    touchY = event.touches.length === 1 ? event.touches[0].clientY : null;
  }, { passive: true });
  screen.addEventListener('touchmove', event => {
    if (touchY === null || event.touches.length !== 1) return;
    const rowHeight = screen.querySelector('.xterm-screen')?.clientHeight / term.rows;
    if (!rowHeight) return;
    const lines = Math.trunc((touchY - event.touches[0].clientY) / rowHeight);
    if (!lines) return;
    event.preventDefault();
    event.stopPropagation();
    term.scrollLines(lines);
    touchY -= lines * rowHeight;
  }, { passive: false });

  function showNotice(text, tone = 'info') {
    notice.textContent = text;
    notice.dataset.tone = tone;
    notice.hidden = !text;
  }
  function focus() {
    if (writable && !mobile.matches) term.focus();
  }
  function setWriter(enabled) {
    writable = enabled;
    newChat.hidden = !enabled;
    files.setWritable(enabled);
    term.options.disableStdin = !enabled;
    if (term.textarea) {
      term.textarea.readOnly = !enabled;
      term.textarea.tabIndex = enabled ? 0 : -1;
      term.textarea.inputMode = enabled ? 'text' : 'none';
    }
    if (enabled) {
      sentSize = '';
      refit();
    }
  }
  function sendJson(message) {
    if (!writable || ws?.readyState !== WebSocket.OPEN) return false;
    ws.send(JSON.stringify(message));
    return true;
  }
  term.onData(data => {
    if (!writable || !data || (exited && data !== '\r')) return;
    // Bound JSON size even when control characters require six-byte escapes.
    for (let i = 0; i < data.length;) {
      let end = Math.min(i + 8192, data.length);
      if (end < data.length && /[\uD800-\uDBFF]/.test(data[end - 1])) end--;
      if (!sendJson({ type: 'input', data: data.slice(i, end) })) break;
      i = end;
    }
  });

  function refit() {
    if (disposed || fitFrame !== null) return;
    fitFrame = requestAnimationFrame(() => {
      fitFrame = null;
      if (!screen.isConnected || !screen.clientWidth || !screen.clientHeight) return;
      fit.fit();
      updateLatest();
      const size = `${term.cols}x${term.rows}`;
      if (size !== sentSize && sendJson({ type: 'resize', cols: term.cols, rows: term.rows })) sentSize = size;
    });
  }
  const resizeObserver = new ResizeObserver(refit);
  const onBreakpoint = () => {
    term.options.fontSize = mobile.matches ? 13 : 14;
    refit();
  };
  const onVisible = () => { if (document.visibilityState === 'visible') { refit(); if (!ws && !closed) connect(); } };

  function onMessage(event) {
    if (closed || closeReason) return;
    if (typeof event.data !== 'string') {
      const buffer = term.buffer.active;
      const pinned = !prefs.follow && buffer.viewportY === buffer.baseY ? buffer.viewportY : null;
      // xterm may parse scrollback after the server has already granted input.
      const replayQuery = replaying ? term.parser.registerOscHandler(11, data => data === '?') : null;
      term.write(new Uint8Array(event.data), () => {
        replayQuery?.dispose();
        if (disposed) return;
        if (pinned !== null && buffer.viewportY === buffer.baseY) term.scrollToLine(pinned);
        updateLatest();
      });
      return;
    }
    let message;
    try { message = JSON.parse(event.data); } catch { return; }
    if (message.type === 'readonly') {
      replaying = false;
      setWriter(message.active === false);
      state.textContent = writable ? (exited ? '已退出 · 按回车重新启动' : '就绪') : '只读 · 另一窗口正在使用控制台';
      if (writable) focus();
    } else if (message.type === 'attached') {
      replaying = true;
      // The output that follows starts with scrollback. Wait for the server's
      // readonly event before allowing input, even on a reconnect.
      term.reset();
      exited = false;
      setWriter(false);
      retries = 0;
      state.textContent = '连接中…';
      showNotice('');
    } else if (message.type === 'reset') {
      files.reset();
      term.reset();
      exited = false;
      if (writable) state.textContent = '就绪';
      // Keep the PTY height stable while Hermes draws its first frame.
      showNotice('');
      term.scrollToBottom();
      refit();
      focus();
    } else if (message.type === 'exited') {
      exited = true;
      files.release();
      if (writable) {
        state.textContent = '已退出 · 按回车重新启动';
        focus();
      }
    } else if (message.type === 'submitted') {
      files.reset();
      term.scrollToBottom();
      showNotice('');
      focus();
    } else if (message.type === 'rejected') {
      files.release();
      showNotice(message.message, 'warning');
    } else if (message.type === 'closed') {
      setWriter(false);
      closeReason = message.reason || '连接已关闭。';
      state.textContent = '已断开';
      showNotice(closeReason, 'warning');
    }
  }

  function onClose(event) {
    ws = null;
    if (closed) return;
    setWriter(false);
    if (FINAL_CLOSE.has(event.code)) {
      lock(closeReason || CLOSE_REASONS[event.code], '已断开');
      return;
    }
    state.textContent = '重新连接中…';
    if (!retries) showNotice(closeReason || CLOSE_REASONS[event.code] || '连接中断，正在重新连接…（已提交的任务仍在云端执行）', 'warning');
    const delay = RETRY_DELAYS[Math.min(retries, RETRY_DELAYS.length - 1)];
    retries += 1;
    retryTimer = setTimeout(connect, delay);
  }

  async function connect() {
    if (closed || ws || connecting) return;
    clearTimeout(retryTimer);
    closeReason = '';
    connecting = true;
    let ticket;
    try {
      const access = await api(`api/agents/${agent.id}/console/ticket`, { method: 'POST' });
      ticket = access.ticket;
    } catch (error) {
      if (closed) return;
      if ([401, 403, 409, 404].includes(error.status)) { lock(error.message, '已断开'); return; }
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
    const initialTheme = prefs.theme;
    url.searchParams.set('theme', initialTheme);
    ws = new WebSocket(url);
    ws.binaryType = 'arraybuffer';
    ws.addEventListener('open', ({ target }) => {
      if (target === ws && prefs.theme !== initialTheme) sendTheme();
    });
    ws.addEventListener('message', onMessage);
    ws.addEventListener('close', onClose);
  }

  function sendTheme() {
    // Read-only viewers also keep their own preference for a future handover.
    if (ws?.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: 'theme', theme: prefs.theme }));
  }

  async function startNewSession() {
    if (!writable || newChat.disabled) return;
    newChat.disabled = true;
    try {
      await api(`api/agents/${agent.id}/console/new-session`, { method: 'POST' });
    } catch (error) {
      if (!closed) showNotice(error.message, 'error');
    } finally {
      newChat.disabled = false;
    }
  }

  function lock(message, label = '已暂停') {
    closed = true;
    setWriter(false);
    clearTimeout(retryTimer);
    ws?.close(1000, 'locked');
    ws = null;
    state.textContent = label;
    showNotice(message, label === '已暂停' ? 'info' : 'warning');
  }

  requestAnimationFrame(() => {
    if (disposed) return;
    term.open(screen);
    setWriter(false);
    mobile.addEventListener('change', onBreakpoint);
    refit();
    resizeObserver.observe(screen);
    window.visualViewport?.addEventListener('resize', refit);
    window.addEventListener('orientationchange', refit);
    document.addEventListener('visibilitychange', onVisible);
    document.fonts?.ready.then(refit);
    if (paused) lock('智能体已暂停，恢复后可以继续对话并查看之前的记录。');
    else connect();
  });

  return {
    element,
    lock,
    setPrefs: (next) => {
      const changed = next.theme !== prefs.theme;
      if (next.follow && !prefs.follow) term.scrollToBottom();
      prefs = next;
      if (changed) {
        applyFrameTheme();
        term.options.theme = THEMES[prefs.theme];
        sendTheme();
      }
    },
    dispose: () => {
      files.reset();
      closed = true;
      disposed = true;
      clearTimeout(retryTimer);
      cancelAnimationFrame(fitFrame);
      mobile.removeEventListener('change', onBreakpoint);
      resizeObserver.disconnect();
      window.visualViewport?.removeEventListener('resize', refit);
      window.removeEventListener('orientationchange', refit);
      document.removeEventListener('visibilitychange', onVisible);
      ws?.close(1000, 'left');
      ws = null;
      term.dispose();
    },
  };
}
