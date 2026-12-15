// The backend LLM fields (endpoint, model name, access token): the create form and 配置智能体 → 模型参数.

import { h } from '../dom.js';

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

export function modelSummaryText(model) {
  if (!model) return '模型：未配置';
  let host = model.base_url;
  try {
    host = new URL(model.base_url).host;
  } catch {
    // Shown as stored.
  }
  return model.platform_default ? `模型：平台默认 · ${model.model}` : `模型：${model.model} · ${host}`;
}
