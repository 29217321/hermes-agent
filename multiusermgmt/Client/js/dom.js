// Small DOM and formatting helpers. Text is always inserted as text nodes, never as HTML.

export const isPhone = navigator.userAgentData?.mobile ?? /Android.+Mobile|iPhone|iPod/i.test(navigator.userAgent);

export function h(tag, props = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(props ?? {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === 'class') el.className = value;
    else if (key.startsWith('on') && typeof value === 'function') el.addEventListener(key.slice(2).toLowerCase(), value);
    else if (key === 'value') el.value = value;
    else if (value === true) el.setAttribute(key, '');
    else el.setAttribute(key, String(value));
  }
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return el;
}

export function formatMoney(cents, currency = 'CNY') {
  return new Intl.NumberFormat('zh-CN', { style: 'currency', currency }).format(cents / 100);
}

const dateTime = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'medium', timeStyle: 'short' });
export function formatTime(iso) {
  return dateTime.format(new Date(iso));
}

// Terminal colour and cursor sequences are noise in an HTML log.
export function stripAnsi(text) {
  return text
    .replace(/\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)/g, '')
    .replace(/\x1b\[[0-?]*[ -/]*[@-~]/g, '')
    .replace(/\r(?!\n)/g, '\n');
}

export function statusLine(message = '', tone = 'info') {
  const el = h('p', { class: `form-status ${tone}`, role: tone === 'error' ? 'alert' : 'status' }, message);
  el.hidden = !message;
  return el;
}

export function setStatus(el, message, tone = 'info') {
  el.textContent = message;
  el.className = `form-status ${tone}`;
  el.setAttribute('role', tone === 'error' ? 'alert' : 'status');
  el.hidden = !message;
}

// Disable a submit button while ``task`` runs, showing ``busyLabel``.
export async function withBusy(button, busyLabel, task) {
  const label = button.textContent;
  button.disabled = true;
  button.textContent = busyLabel;
  try {
    return await task();
  } finally {
    button.disabled = false;
    button.textContent = label;
  }
}

export const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

export const STATUS_LABELS = {
  creating: '创建中',
  running: '运行中',
  failed: '创建失败',
  paused: '已暂停',
  deleting: '删除中',
  exited: '已停止',
  paused: '已暂停',
  missing: '智能体运行环境缺失',
};

export function statusBadge(agent) {
  const state = agent.status === 'running' && agent.container_state ? agent.container_state : agent.status;
  return h('span', { class: `badge badge-${state}` }, STATUS_LABELS[state] ?? state);
}

// Sent after the user's agents change (created, paused, resumed, failed…); the left menu lists them again.
export const AGENTS_CHANGED = 'mum:agents-changed';
export const agentsChanged = () => window.dispatchEvent(new Event(AGENTS_CHANGED));

let dialogCount = 0;

export function dialogHeader(title, id) {
  return h('div', { class: 'dialog-head' },
    h('h2', { id }, title),
    h('button', { type: 'button', class: 'dialog-close', 'aria-label': '关闭', title: '关闭',
      onClick: event => event.currentTarget.closest('dialog').close('cancel') }, '×'));
}

// Modal confirmation; resolves true only for the confirm button (Esc and "取消" resolve false).
export function confirmDialog({ title, body, confirmLabel }) {
  const titleId = `dialog-title-${++dialogCount}`;
  const dialog = h('dialog', { class: 'confirm-dialog', 'aria-labelledby': titleId },
    h('form', { method: 'dialog' },
      dialogHeader(title, titleId),
      h('p', {}, body),
      h('div', { class: 'dialog-actions' },
        h('button', { class: 'btn btn-ghost', value: 'cancel', autofocus: true }, '取消'),
        h('button', { class: 'btn btn-danger', value: 'confirm' }, confirmLabel))));
  document.body.append(dialog);
  // Explicit, because browsers differ on when Esc may close a modal dialog.
  dialog.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') {
      event.preventDefault();
      dialog.close('cancel');
    }
  });
  dialog.showModal();
  return new Promise((resolve) => {
    dialog.addEventListener('close', () => {
      resolve(dialog.returnValue === 'confirm');
      dialog.remove();
    }, { once: true });
  });
}

// Second confirmation for irreversible actions: the confirm button stays disabled until ``expected`` is typed.
export function typedConfirmDialog({ title, body, expected, confirmLabel }) {
  const titleId = `dialog-title-${++dialogCount}`;
  const input = h('input', { type: 'text', autocomplete: 'off', spellcheck: 'false', 'aria-label': '确认名称' });
  const confirm = h('button', { class: 'btn btn-danger', value: 'confirm', disabled: true }, confirmLabel);
  const dialog = h('dialog', { class: 'confirm-dialog', 'aria-labelledby': titleId },
    h('form', { method: 'dialog' },
      dialogHeader(title, titleId),
      h('p', {}, body),
      h('label', { class: 'field' }, h('span', { class: 'field-label' }, `请输入「${expected}」以确认`), input),
      h('div', { class: 'dialog-actions' },
        h('button', { class: 'btn btn-ghost', value: 'cancel' }, '取消'),
        confirm)));
  input.addEventListener('input', () => { confirm.disabled = input.value !== expected; });
  // Enter in the text box must not submit before the name matches.
  input.addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && confirm.disabled) event.preventDefault();
  });
  document.body.append(dialog);
  dialog.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') {
      event.preventDefault();
      dialog.close('cancel');
    }
  });
  dialog.showModal();
  input.focus();
  return new Promise((resolve) => {
    dialog.addEventListener('close', () => {
      resolve(dialog.returnValue === 'confirm' && input.value === expected ? input.value : null);
      dialog.remove();
    }, { once: true });
  });
}
