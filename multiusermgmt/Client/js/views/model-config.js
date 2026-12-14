// "模型配置" dialog: the agent's backend LLM endpoint, model name and access token.

import { api } from '../api.js';
import { h, setStatus, statusLine } from '../dom.js';

// required: false for the create form, where the whole section is optional.
export function modelFields(current = null, { required = true } = {}) {
  const baseUrl = h('input', { type: 'url', name: 'model-base-url', required, maxlength: 500,
    placeholder: 'https://api.example.com/v1', autocomplete: 'off', value: current?.base_url ?? '' });
  const model = h('input', { type: 'text', name: 'model-name', required, maxlength: 200,
    placeholder: '例如：qwen-max', autocomplete: 'off', value: current?.model ?? '' });
  const token = h('input', { type: 'password', name: 'model-token', maxlength: 4096, autocomplete: 'new-password',
    placeholder: current?.token_set ? `已保存（${current.token_hint}），留空表示不修改` : '可选，本地模型服务可留空' });
  const field = (label, input, hint) => h('label', { class: 'field' }, h('span', { class: 'field-label' }, label), input,
    hint ? h('span', { class: 'field-hint' }, hint) : null);
  return {
    element: h('div', { class: 'model-fields' },
      field('API 地址', baseUrl, '兼容 OpenAI 接口的地址，通常以 /v1 结尾'),
      field('模型名称', model),
      field('访问 Token', token, 'Token 加密保存，任何页面和接口都不会再显示它的完整内容')),
    // null when nothing was entered (the create form treats that as "no configuration").
    value() {
      if (!baseUrl.value.trim() && !model.value.trim() && !token.value.trim()) return null;
      return { base_url: baseUrl.value.trim(), model: model.value.trim(), api_token: token.value.trim() || null };
    },
    focus: () => baseUrl.focus(),
  };
}

// Resolves with the server's ModelConfigOut after a save or clear, or null when closed without changes.
export async function openModelConfigDialog(agent) {
  const current = (await api(`api/agents/${agent.id}/model-config`)).config;
  const fields = modelFields(current);
  const status = statusLine();
  const save = h('button', { class: 'btn btn-primary', type: 'submit' }, '保存并重启智能体');
  const clear = h('button', { class: 'btn btn-ghost btn-danger-text', type: 'button' }, '清除配置');
  clear.hidden = !current;
  const close = h('button', { class: 'btn btn-ghost', type: 'button' }, '取消');
  const form = h('form', { class: 'model-form' },
    h('h2', { id: 'model-dialog-title' }, `模型配置 · ${agent.name}`),
    h('p', { class: 'dialog-note' },
      '保存后，新配置直接写入这个智能体，不重启智能体运行环境，你的其他智能体不受影响。记忆和对话记录都会保留；交互窗口从新的会话开始使用新模型。'),
    fields.element, status,
    h('div', { class: 'dialog-actions' }, clear, close, save));
  const dialog = h('dialog', { class: 'confirm-dialog model-dialog', 'aria-labelledby': 'model-dialog-title' }, form);
  document.body.append(dialog);

  let result = null;
  const finish = () => dialog.close();
  close.addEventListener('click', finish);
  dialog.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') {
      event.preventDefault();
      finish();
    }
  });

  const apply = async (button, busyLabel, request) => {
    const label = button.textContent;
    for (const b of [save, clear, close]) b.disabled = true;
    button.textContent = busyLabel;
    try {
      result = await request();
      if (result.applied) {
        finish();
        return;
      }
      setStatus(status, result.apply_error, 'warning');
      close.textContent = '关闭';
    } catch (error) {
      setStatus(status, error.message, 'error');
    } finally {
      for (const b of [save, clear, close]) b.disabled = false;
      button.textContent = label;
    }
  };

  form.addEventListener('submit', (event) => {
    event.preventDefault();
    const value = fields.value();
    if (!value?.base_url || !value.model) {
      setStatus(status, '请填写 API 地址和模型名称。', 'error');
      return;
    }
    apply(save, '正在保存并重启…', () => api(`api/agents/${agent.id}/model-config`, { method: 'PUT', body: value }));
  });

  let confirmClear = false;
  clear.addEventListener('click', () => {
    if (!confirmClear) {
      confirmClear = true;
      clear.textContent = '确认清除？';
      return;
    }
    apply(clear, '正在清除…', () => api(`api/agents/${agent.id}/model-config`, { method: 'DELETE' }));
  });

  dialog.showModal();
  fields.focus();
  return new Promise((resolve) => {
    dialog.addEventListener('close', () => {
      dialog.remove();
      resolve(result);
    }, { once: true });
  });
}

export function modelSummaryText(model) {
  if (!model) return '模型：镜像默认配置';
  let host = model.base_url;
  try {
    host = new URL(model.base_url).host;
  } catch {
    // Shown as stored.
  }
  return `模型：${model.model} · ${host}`;
}
