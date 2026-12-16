import { h } from '../dom.js';

export function modelSummaryText(agent) {
  const label = agent.selected_model_id ? '' : '跟随平台默认 · ';
  return `模型：${label}${agent.model_name || '暂无可用模型'}`;
}

export function modelFields({ models, default_model_id }, agent) {
  const label = (model) => `${model.name} · ${model.version}`;
  const fallback = models.find((item) => item.id === default_model_id);
  const select = h('select', { name: 'selected_model_id' },
    h('option', { value: '' }, `跟随平台默认（${fallback ? label(fallback) : '暂未设置'}）`),
    models.map((item) => h('option', { value: item.id }, label(item))));
  if (agent?.selected_model_id && !models.some((item) => item.id === agent.selected_model_id)) {
    select.append(h('option', { value: agent.selected_model_id, disabled: true },
      `${agent.model_name || '原模型'}（已停用，请重新选择）`));
  }
  select.value = agent?.selected_model_id ?? '';
  const details = h('div', { class: 'field-hint', 'aria-live': 'polite' });
  const refresh = () => {
    const model = select.value ? models.find((item) => item.id === select.value) : fallback;
    select.setCustomValidity(select.value && !model ? '请选择其他模型或跟随平台默认。' : '');
    if (!model) {
      details.textContent = '当前选择暂无可用模型，智能体将无法对话。请选择其他模型或联系管理员。';
      return;
    }
    const features = [model.supports_vision && '图像理解', model.supports_tools && '工具调用',
      model.supports_reasoning && '推理'].filter(Boolean);
    details.replaceChildren(h('div', {}, model.description),
      h('div', {}, `上下文：${model.context_length.toLocaleString('zh-CN')} tokens`,
        features.length ? ` · 支持${features.join('、')}` : ''));
  };
  select.addEventListener('change', refresh);
  refresh();
  return {
    element: h('div', { class: 'model-fields' },
      h('label', { class: 'field' }, h('span', { class: 'field-label' }, '选择模型'), select), details),
    value: () => select.value || null,
  };
}
