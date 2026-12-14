// "创建新智能体": submit, then follow provisioning until the container runs, then open its console.

import { api } from '../api.js';
import { agentsChanged, h, setStatus, sleep, statusLine } from '../dom.js';
import { navigate } from '../router.js';
import { modelFields } from './model-config.js';

const POLL_MS = 2000;
const POLL_LIMIT_MS = 10 * 60 * 1000;

function step(label) {
  return h('li', { class: 'step' }, h('span', { class: 'step-dot', 'aria-hidden': 'true' }), label);
}

export function renderCreateAgent(pane) {
  let disposed = false;
  const status = statusLine();
  const name = h('input', { type: 'text', name: 'agent-name', maxlength: 64, required: true,
    placeholder: '例如：代码助手', autocomplete: 'off' });
  const submit = h('button', { class: 'btn btn-primary', type: 'submit' }, '创建并启动');
  const steps = [step('提交创建请求并扣费'), step('创建智能体安全隔离运行环境'), step('启动智能体')];
  const progress = h('ol', { class: 'steps', 'aria-label': '创建进度' }, steps);
  progress.hidden = true;

  const mark = (index, state) => { steps[index].className = `step ${state}`; };

  const model = modelFields(null, { required: false });
  const modelSection = h('details', { class: 'model-section' },
    h('summary', {}, '配置后端大模型（可选）'),
    h('p', { class: 'field-hint' }, '填写后，创建时会把这组配置写入智能体。不填则使用镜像的默认配置，创建后也可以在智能体页面右上角修改。'),
    model.element);
  const form = h('form', { class: 'create-form' },
    h('label', { class: 'field' }, h('span', { class: 'field-label' }, '智能体名称'), name), modelSection, submit);

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const modelConfig = model.value();
    if (modelConfig && (!modelConfig.base_url || !modelConfig.model)) {
      modelSection.open = true;
      setStatus(status, '配置后端大模型时，API 地址和模型名称都需要填写。', 'error');
      return;
    }
    submit.disabled = true;
    name.disabled = true;
    progress.hidden = false;
    setStatus(status, '');
    steps.forEach((_, index) => mark(index, ''));
    mark(0, 'active');
    try {
      let agent = await api('api/agents', { method: 'POST', body: { name: name.value, model_config: modelConfig } });
      agentsChanged();
      mark(0, 'done');
      mark(1, 'active');
      const started = Date.now();
      while (!disposed && agent.status === 'creating' && Date.now() - started < POLL_LIMIT_MS) {
        await sleep(POLL_MS);
        agent = await api(`api/agents/${agent.id}`);
      }
      if (disposed) return;
      agentsChanged();
      if (agent.status === 'running') {
        mark(1, 'done');
        mark(2, 'done');
        setStatus(status, '创建成功，正在打开交互窗口…', 'success');
        navigate(`/app/agents/${agent.id}`);
        return;
      }
      mark(1, 'error');
      setStatus(status, agent.status === 'failed' ? `${agent.error ?? '创建失败'}（费用已退回）`
        : '创建仍在进行，可稍后在“我的智能体列表”中查看。', agent.status === 'failed' ? 'error' : 'info');
    } catch (error) {
      steps.forEach((item, index) => { if (item.classList.contains('active')) mark(index, 'error'); });
      setStatus(status, error.message, 'error');
    }
    submit.disabled = false;
    name.disabled = false;
  });


  pane.replaceChildren(h('section', { class: 'panel' },
    h('header', { class: 'panel-head' }, h('h1', {}, '创建新智能体')),
    h('p', { class: 'lead' },
      '你的所有智能体运行在你专属的智能体运行环境中（第一次创建时建立），每个智能体有独立的模型、配置、记忆、技能和会话，数据持久保存。',
      '创建会从账户余额中扣费，失败会自动退款。'),
    form, status, progress));
  name.focus();
  return () => { disposed = true; };
}
