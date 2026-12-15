// "配置智能体": one dialog with tabs — 连接器 (connectors.py on the server), 模型参数 (the backend model) and
// 控制台窗口 (preferences of the web console).

import { api } from '../api.js';
import { h, setStatus, statusLine } from '../dom.js';
import { modelFields } from './model-config.js';

const TABS = [
  { key: 'connectors', label: '连接器' },
  { key: 'model', label: '模型参数' },
  { key: 'console', label: '控制台窗口' },
];

// callbacks: onModel(ModelConfigOut) after the model was saved or cleared; onConsolePrefs(agentOut).
export async function openAgentConfigDialog(agent, { onModel, onConsolePrefs } = {}) {
  const close = h('button', { class: 'btn btn-ghost', type: 'button' }, '关闭');
  const tabList = h('div', { class: 'tabs', role: 'tablist', 'aria-label': '配置项' });
  const panels = h('div', { class: 'tab-panels' });
  const dialog = h('dialog', { class: 'confirm-dialog config-dialog', 'aria-labelledby': 'config-dialog-title' },
    h('div', { class: 'config-form' },
      h('h2', { id: 'config-dialog-title' }, `配置智能体 · ${agent.name}`),
      tabList, panels,
      h('div', { class: 'dialog-actions' }, close)));
  document.body.append(dialog);

  const builders = { connectors: () => connectorsPanel(agent), model: () => modelPanel(agent, onModel),
    console: () => consolePanel(agent, onConsolePrefs) };
  const built = {};
  const buttons = TABS.map((tab) => h('button', {
    class: 'tab', type: 'button', role: 'tab', id: `config-tab-${tab.key}`, 'aria-controls': `config-panel-${tab.key}`,
    onClick: () => select(tab.key),
  }, tab.label));
  tabList.append(...buttons);

  function select(key) {
    TABS.forEach((tab, index) => {
      const active = tab.key === key;
      buttons[index].setAttribute('aria-selected', String(active));
      buttons[index].tabIndex = active ? 0 : -1;
      if (active && !built[key]) {
        built[key] = h('div', { class: 'tab-panel', role: 'tabpanel', id: `config-panel-${key}`,
          'aria-labelledby': `config-tab-${key}` }, builders[key]());
        panels.append(built[key]);
      }
      if (built[tab.key]) built[tab.key].hidden = !active;
    });
  }
  tabList.addEventListener('keydown', (event) => {
    const index = buttons.indexOf(document.activeElement);
    if (index < 0 || !['ArrowLeft', 'ArrowRight'].includes(event.key)) return;
    const next = (index + (event.key === 'ArrowRight' ? 1 : TABS.length - 1)) % TABS.length;
    select(TABS[next].key);
    buttons[next].focus();
  });

  close.addEventListener('click', () => dialog.close());
  select('connectors');
  dialog.showModal();
  return new Promise((resolve) => {
    dialog.addEventListener('close', () => { dialog.remove(); resolve(); }, { once: true });
  });
}

// ---------- 连接器 ----------

function connectorsPanel(agent) {
  const root = h('div', { class: 'connector-list' }, h('p', { class: 'dialog-note' }, '正在读取…'));
  Promise.all([api('api/agents/connectors-schema'), api(`api/agents/${agent.id}/connectors`)])
    .then(([kinds, saved]) => {
      const byKind = Object.fromEntries(saved.items.map((item) => [item.kind, item]));
      root.replaceChildren(
        h('p', { class: 'dialog-note' }, '连接器让智能体为你使用你的电脑、网盘和邮箱。凭据加密保存，页面不会再显示；'
          + '智能体只在你要求时使用它们，改动外部数据前会先向你确认。保存后从下一个话题起智能体会自动知道，当前话题中也可以直接告诉它使用哪个连接器。'),
        ...kinds.map((kind) => connectorGroup(agent, kind, byKind[kind.kind])));
    })
    .catch((error) => root.replaceChildren(h('p', { class: 'form-status error' }, error.message)));
  return root;
}

function connectorGroup(agent, kind, saved) {
  const status = statusLine();
  const badge = h('span', { class: 'connector-badge' });
  const inputs = {};
  const rows = [];
  const enabled = h('input', { type: 'checkbox', checked: saved?.configured ? saved.enabled : true });
  const save = h('button', { class: 'btn btn-primary btn-small', type: 'submit' }, '保存');
  const remove = h('button', { class: 'btn btn-ghost btn-small btn-danger-text', type: 'button' }, '删除');

  const showBadge = (item) => {
    badge.textContent = !item?.configured ? '未配置' : item.enabled ? '已启用' : '已停用';
    badge.dataset.state = !item?.configured ? 'none' : item.enabled ? 'on' : 'off';
    remove.hidden = !item?.configured;
  };

  for (const field of kind.fields) {
    const value = saved?.config?.[field.key] ?? field.default ?? '';
    const isSet = saved?.secrets_set?.includes(field.key);
    let input;
    if (field.type === 'select') {
      input = h('select', {}, field.options.map((o) => h('option', { value: o.value, selected: o.value === value }, o.label)));
    } else if (field.type === 'bool') {
      input = h('input', { type: 'checkbox', checked: Boolean(value) });
    } else if (field.type === 'textarea') {
      input = h('textarea', { rows: 4, maxlength: field.max_length, spellcheck: 'false', autocomplete: 'off',
        placeholder: isSet ? '已保存，留空表示不修改' : '' });
    } else {
      input = h('input', {
        type: field.type === 'password' ? 'password' : field.type === 'number' ? 'number' : 'text',
        maxlength: field.max_length, autocomplete: field.secret ? 'new-password' : 'off', spellcheck: 'false',
        value: field.secret ? '' : String(value),
        placeholder: field.secret && isSet ? '已保存，留空表示不修改' : '',
      });
    }
    inputs[field.key] = input;
    const label = field.type === 'bool'
      ? h('label', { class: 'field field-check' }, input, h('span', {}, field.label))
      : h('label', { class: 'field' }, h('span', { class: 'field-label' }, field.label, field.required ? ' *' : ''), input);
    rows.push({ field, el: h('div', {}, label, field.hint ? h('span', { class: 'field-hint' }, field.hint) : null) });
  }
  const refreshVisibility = () => {
    for (const { field, el } of rows) {
      el.hidden = Boolean(field.show_if) && inputs[field.show_if[0]].value !== field.show_if[1];
    }
  };
  Object.values(inputs).forEach((input) => input.addEventListener('change', refreshVisibility));
  refreshVisibility();
  showBadge(saved);

  const form = h('form', { class: 'connector-form' },
    h('p', { class: 'field-hint' }, kind.description),
    rows.map((row) => row.el),
    h('label', { class: 'field field-check' }, enabled, h('span', {}, '启用这个连接器')),
    status,
    h('div', { class: 'dialog-actions' }, remove, save));

  const after = (result) => {
    const item = result.items.find((i) => i.kind === kind.kind);
    showBadge(item);
    for (const { field } of rows) {
      if (field.secret) {
        inputs[field.key].value = '';
        inputs[field.key].placeholder = item?.secrets_set?.includes(field.key) ? '已保存，留空表示不修改' : '';
      }
    }
    setStatus(status, result.applied ? (item?.configured ? '已保存并写入智能体。' : '已删除。') : result.apply_error,
      result.applied ? 'success' : 'warning');
  };

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const config = {};
    const secrets = {};
    for (const { field } of rows) {
      const input = inputs[field.key];
      if (field.secret) secrets[field.key] = input.value || null;
      else if (field.type === 'bool') config[field.key] = input.checked;
      else if (field.type === 'number') config[field.key] = Number.parseInt(input.value, 10);
      else config[field.key] = input.value;
    }
    save.disabled = true;
    try {
      after(await api(`api/agents/${agent.id}/connectors/${kind.kind}`, {
        method: 'PUT', body: { enabled: enabled.checked, config, secrets } }));
    } catch (error) {
      setStatus(status, error.message, 'error');
      const bad = error.fields?.[0];
      inputs[bad]?.focus();
    } finally {
      save.disabled = false;
    }
  });

  let confirmRemove = false;
  remove.addEventListener('click', async () => {
    if (!confirmRemove) {
      confirmRemove = true;
      remove.textContent = '确认删除？';
      return;
    }
    remove.disabled = true;
    try {
      after(await api(`api/agents/${agent.id}/connectors/${kind.kind}`, { method: 'DELETE' }));
      for (const { field } of rows) {
        if (!field.secret && field.type !== 'bool' && field.type !== 'select') inputs[field.key].value = field.default ?? '';
      }
    } catch (error) {
      setStatus(status, error.message, 'error');
    } finally {
      confirmRemove = false;
      remove.textContent = '删除';
      remove.disabled = false;
    }
  });

  return h('details', { class: 'connector-group' },
    h('summary', {}, h('span', { class: 'connector-title' }, kind.title), badge), form);
}

// ---------- 模型参数 ----------

function modelPanel(agent, onModel) {
  const root = h('div', {}, h('p', { class: 'dialog-note' }, '正在读取…'));
  api(`api/agents/${agent.id}/model-config`).then(({ config: current, platform_default: platform }) => {
    const fields = modelFields(current);
    const status = statusLine();
    const save = h('button', { class: 'btn btn-primary btn-small', type: 'submit' }, '保存');
    const clear = h('button', { class: 'btn btn-ghost btn-small btn-danger-text', type: 'button' },
      platform ? '改用平台默认模型' : '清除配置');
    clear.hidden = !current;
    const fallback = platform
      ? `不单独配置时，使用平台默认模型：${platform.model}（${new URL(platform.base_url).host}）。`
      : '平台没有默认模型：必须配置模型，智能体才能对话。';
    const form = h('form', { class: 'model-form' },
      h('p', { class: 'dialog-note' }, '保存后新配置直接写入这个智能体，不影响你的其他智能体；记忆和对话记录都会保留，'
        + `交互窗口会用新模型开始一个新话题。${fallback}`),
      fields.element, status, h('div', { class: 'dialog-actions' }, clear, save));
    const apply = async (button, request) => {
      for (const b of [save, clear]) b.disabled = true;
      try {
        const result = await request();
        clear.hidden = !result.configured;
        setStatus(status, result.applied ? '已保存，交互窗口已用新模型开始新话题。' : result.apply_error,
          result.applied ? 'success' : 'warning');
        onModel?.(result);
      } catch (error) {
        setStatus(status, error.message, 'error');
      } finally {
        for (const b of [save, clear]) b.disabled = false;
      }
    };
    form.addEventListener('submit', (event) => {
      event.preventDefault();
      const value = fields.value();
      if (!value?.base_url || !value.model) {
        setStatus(status, '请填写 API 地址和模型名称。', 'error');
        return;
      }
      apply(save, () => api(`api/agents/${agent.id}/model-config`, { method: 'PUT', body: value }));
    });
    let confirmClear = false;
    const clearLabel = clear.textContent;
    clear.addEventListener('click', () => {
      if (!confirmClear) {
        confirmClear = true;
        clear.textContent = `确认${clearLabel}？`;
        return;
      }
      confirmClear = false;
      clear.textContent = clearLabel;
      apply(clear, () => api(`api/agents/${agent.id}/model-config`, { method: 'DELETE' }));
    });
    root.replaceChildren(form);
  }).catch((error) => root.replaceChildren(h('p', { class: 'form-status error' }, error.message)));
  return root;
}

// ---------- 控制台窗口 ----------

function consolePanel(agent, onConsolePrefs) {
  const status = statusLine();
  const keys = h('input', { type: 'checkbox', checked: Boolean(agent.show_console_keys) });
  keys.addEventListener('change', async () => {
    keys.disabled = true;
    try {
      const updated = await api(`api/agents/${agent.id}/console-prefs`, {
        method: 'PUT', body: { show_console_keys: keys.checked } });
      agent.show_console_keys = updated.show_console_keys;
      onConsolePrefs?.(updated);
      setStatus(status, '已保存。', 'success');
    } catch (error) {
      keys.checked = !keys.checked;
      setStatus(status, error.message, 'error');
    } finally {
      keys.disabled = false;
    }
  });
  return h('div', { class: 'model-form' },
    h('label', { class: 'field field-check' }, keys, h('span', {}, '在输入行上方显示按键栏（↑ ↓ 确认 取消）')),
    h('p', { class: 'field-hint' }, '智能体请你从几个选项中选择（例如是否允许执行某个命令）时，用 ↑ ↓ 移动、“确认”选定、“取消”放弃。'
      + '不显示按键栏时：在输入行为空时按键盘的 ↑ ↓、回车和 Esc 效果相同；在手机上也可以直接发送选项前的数字，例如 1。'),
    status);
}
