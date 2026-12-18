import { h } from '../dom.js';

export function modelSummaryText(agent) {
  const label = agent.selected_model_id ? '' : '跟随平台默认 · ';
  return `模型：${label}${agent.model_name || '暂无可用模型'}`;
}

export function modelFields(catalog) {
  const select = h('select', { name: 'selected_model_id' });
  const element = h('div', { class: 'model-fields' },
    h('label', { class: 'field' }, h('span', { class: 'field-label' }, '选择模型'), select),
    h('div', { class: 'field-hint', 'aria-live': 'polite' }, h('div'), h('div')));
  bindModelFields(element, catalog);
  return { element, value: () => select.value || null };
}

export function bindModelFields(element, { models, default_model_id }, agent, signal) {
  const label = (model) => `${model.name} · ${model.version}`;
  const fallback = models.find((item) => item.id === default_model_id);
  const select = element.querySelector('select');
  select.replaceChildren(new Option(`跟随平台默认（${fallback ? label(fallback) : '暂未设置'}）`, ''),
    ...models.map((item) => new Option(label(item), item.id)));
  if (agent?.selected_model_id && !models.some((item) => item.id === agent.selected_model_id)) {
    const previous = new Option(`${agent.model_name || '原模型'}（已停用，请重新选择）`, agent.selected_model_id);
    previous.disabled = true;
    select.append(previous);
  }
  select.value = agent?.selected_model_id ?? '';
  const [description, context] = element.querySelectorAll('.field-hint > div');
  const refresh = () => {
    const model = select.value ? models.find((item) => item.id === select.value) : fallback;
    select.setCustomValidity(select.value && !model ? '请选择其他模型或跟随平台默认。' : '');
    if (!model) {
      description.textContent = '当前选择暂无可用模型，智能体将无法对话。请选择其他模型或联系管理员。';
      context.textContent = '';
      return;
    }
    const features = [model.supports_vision && '图像理解', model.supports_tools && '工具调用',
      model.supports_reasoning && '推理'].filter(Boolean);
    description.textContent = model.description;
    context.textContent = `上下文：${model.context_length.toLocaleString('zh-CN')} tokens`
      + (features.length ? ` · 支持${features.join('、')}` : '');
  };
  select.addEventListener('change', refresh, { signal });
  refresh();
}
