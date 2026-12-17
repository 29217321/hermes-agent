import { api } from '../api.js';
import { h, setStatus, statusLine } from '../dom.js';
import { modelFields } from './model-config.js';
import { consolePrefs } from '../terminal.js';

const TABS = [
  { key: 'connectors', label: '连接器' },
  { key: 'model', label: '模型选择' },
  { key: 'identity', label: '身份与性格' },
  { key: 'tasks', label: '任务与工具' },
  { key: 'memory', label: '记忆与上下文' },
  { key: 'console', label: '控制台窗口' },
];

export async function openAgentConfigDialog(agent, { onSessionChange, onConsolePrefs } = {}) {
  const close = h('button', { class: 'btn btn-ghost', type: 'button' }, '关闭');
  const tabList = h('div', { class: 'tabs', role: 'tablist', 'aria-label': '配置项' });
  const panels = h('div', { class: 'tab-panels' });
  const dialog = h('dialog', { class: 'confirm-dialog config-dialog', 'aria-labelledby': 'config-dialog-title' },
    h('div', { class: 'config-form' },
      h('h2', { id: 'config-dialog-title' }, `配置智能体 · ${agent.name}`),
      tabList, panels,
      h('div', { class: 'dialog-actions' }, close)));
  document.body.append(dialog);

  const settingsPanel = settingsPanels(agent, onSessionChange);
  const builders = { connectors: () => connectorsPanel(agent), model: () => modelPanel(agent, onSessionChange),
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
          'aria-labelledby': `config-tab-${key}` }, builders[key] ? builders[key]() : settingsPanel(key));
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

// ---------- 模型选择 ----------

function modelPanel(agent, onSessionChange) {
  const root = h('div', {}, h('p', { class: 'dialog-note' }, '正在读取…'));
  api('api/models').then((catalog) => {
    const fields = modelFields(catalog, agent);
    const status = statusLine();
    const save = h('button', { class: 'btn btn-primary btn-small', type: 'submit' }, '保存');
    const form = h('form', { class: 'model-form' },
      h('p', { class: 'dialog-note' }, '跟随平台默认时，管理员更换默认模型后会自动切换。保存后将开始新话题，保留记忆和对话记录。'),
      fields.element, status, h('div', { class: 'dialog-actions' }, save));
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      form.inert = true;
      setStatus(status, '正在保存…');
      try {
        const result = await api(`api/agents/${agent.id}/model`, {
          method: 'PUT', body: { selected_model_id: fields.value() } });
        setStatus(status, result.applied ? '模型选择已保存。' : `已保存，但未生效：${result.apply_error}`,
          result.applied ? 'success' : 'warning');
        onSessionChange?.();
      } catch (error) {
        setStatus(status, error.message, 'error');
      } finally {
        form.inert = false;
      }
    });
    root.replaceChildren(form);
  }).catch((error) => root.replaceChildren(h('p', { class: 'form-status error' }, error.message)));
  return root;
}

function category(key) {
  if (key.startsWith('memory.') || key.startsWith('compression.')) return 'memory';
  if (key.startsWith('display.')) return 'identity';
  return 'tasks';
}

const choiceLabels = {
  true: '开启', false: '关闭', minimal: '最低', low: '低', medium: '中', high: '高', xhigh: '最高',
  web: '联网', search: '搜索', vision: '图像理解', image_gen: '图像生成', browser: '浏览器', terminal: '终端',
  file: '文件', code_execution: '代码执行', skills: '技能', memory: '记忆', session_search: '会话搜索',
  cronjob: '定时任务', delegation: '任务委派', todo: '待办事项', tts: '语音合成',
};

function settingControl(field, value) {
  const { type, minimum, maximum, choices, key } = field;
  const hint = h('span', { class: 'field-hint' }, field.help);
  if (type === 'list') {
    const boxes = choices.map((choice) => h('input', { type: 'checkbox', value: choice, checked: value?.includes(choice) }));
    return {
      element: h('fieldset', { class: 'tool-choices' }, h('legend', {}, field.label), hint,
        h('div', {}, boxes.map((box) => h('label', { class: 'field field-check' }, box, choiceLabels[box.value] || box.value)))),
      read: () => boxes.filter((box) => box.checked).map((box) => box.value),
    };
  }
  const numeric = type === 'int' || type === 'float';
  let input;
  if (type === 'bool' || type === 'enum') {
    const options = type === 'bool' ? ['true', 'false'] : choices;
    input = h('select', { name: key }, h('option', { value: '' }, '跟随默认'),
      options.map((item) => h('option', { value: item }, choiceLabels[item] || item)));
    input.value = value ?? '';
  } else {
    input = h('input', { name: key, value: value ?? '', type: numeric ? 'number' : 'text',
      min: minimum, max: maximum, step: type === 'float' ? 'any' : undefined,
      maxlength: type === 'name' ? 40 : 64, placeholder: '留空跟随默认' });
    if (numeric) hint.append(`（${minimum}～${maximum}）`);
  }
  return {
    element: h('label', { class: 'field' }, h('span', { class: 'field-label' }, field.label), input, hint),
    read: () => !input.value.trim() ? null : numeric ? input.valueAsNumber : type === 'bool' ? input.value === 'true' : input.value.trim(),
  };
}

// PUT replaces the whole record. Each tab merges just its edits into the last successful save.
function settingsPanels(agent, onSessionChange) {
  const path = `api/agents/${agent.id}/settings`;
  let loading;
  let saved;
  let saving = false;
  return (key) => {
    const root = h('div', {}, '正在读取…');
    loading ??= Promise.all([api('api/agents/settings-schema'), api(path)]);
    loading.then(([schema, initial]) => {
      saved ??= initial;
      const fields = schema.fields.filter((field) => category(field.key) === key);
      const controls = fields.map((field) => settingControl(field, saved.settings[field.key]));
      const soul = key === 'identity' ? h('textarea', { name: 'soul', rows: 7, maxlength: schema.soul_max_chars,
        value: saved.soul ?? '', placeholder: '例如：你是一位耐心的老师，请用中文和生活中的例子解释概念。' }) : null;
      const fresh = h('input', { type: 'checkbox' });
      const status = statusLine();
      const form = h('form', { class: 'model-form' },
        h('p', { class: 'dialog-note' }, '只保存此页配置。留空或选择跟随默认可恢复默认值，平台设置的限制始终有效。'),
        soul && h('label', { class: 'field' }, h('span', { class: 'field-label' }, '身份设定（SOUL.md）'), soul,
          h('span', { class: 'field-hint' }, `描述角色、目标和交流方式，最多 ${schema.soul_max_chars} 个字符。`)),
        controls.map((control) => control.element),
        h('label', { class: 'field field-check' }, fresh, '保存后立即开始新话题，否则下个话题生效'),
        status, h('div', { class: 'dialog-actions' }, h('button', { class: 'btn btn-primary btn-small' }, '保存本页')));
      form.addEventListener('submit', async (event) => {
        event.preventDefault();
        if (saving) {
          setStatus(status, '其他页面正在保存，请稍后再试。', 'warning');
          return;
        }
        const settings = { ...saved.settings };
        fields.forEach((field, index) => { settings[field.key] = controls[index].read(); });
        saving = form.inert = true;
        setStatus(status, '正在保存…');
        try {
          saved = await api(path, { method: 'PUT', body: {
            settings, soul: soul ? soul.value.trim() || null : saved.soul, new_session: fresh.checked } });
          setStatus(status, saved.applied ? '已保存。' : `已保存，但未生效：${saved.apply_error}`,
            saved.applied ? 'success' : 'warning');
          if (fresh.checked) onSessionChange?.();
          fresh.checked = false;
        } catch (error) {
          setStatus(status, error.message, 'error');
        } finally {
          saving = form.inert = false;
        }
      });
      root.replaceChildren(form);
    }).catch((error) => root.replaceChildren(statusLine(error.message, 'error')));
    return root;
  };
}

// ---------- 控制台窗口 ----------

function consolePanel(agent, onConsolePrefs) {
  const status = statusLine();
  const prefs = consolePrefs(agent);
  const layout = h('select', {},
    h('option', { value: 'auto' }, '自动（桌面展开，手机收起）'),
    h('option', { value: 'open' }, '始终展开'),
    h('option', { value: 'closed' }, '默认收起'));
  layout.value = prefs.layout;
  const follow = h('input', { type: 'checkbox', checked: prefs.follow });
  async function save() {
    layout.disabled = follow.disabled = true;
    try {
      const open = layout.value === 'open';
      if (open !== agent.show_console_keys) {
        const updated = await api(`api/agents/${agent.id}/console-prefs`, {
          method: 'PUT', body: { show_console_keys: open } });
        agent.show_console_keys = updated.show_console_keys;
      }
      localStorage.setItem(`console:${agent.id}:layout`, layout.value === 'closed' ? 'closed' : 'auto');
      localStorage.setItem(`console:${agent.id}:follow`, follow.checked ? 'on' : 'off');
      prefs.layout = layout.value;
      prefs.follow = follow.checked;
      onConsolePrefs?.(prefs);
      setStatus(status, '已保存。', 'success');
    } catch (error) {
      layout.value = prefs.layout;
      follow.checked = prefs.follow;
      setStatus(status, error.message, 'error');
    } finally {
      layout.disabled = follow.disabled = false;
    }
  }
  layout.addEventListener('change', save);
  follow.addEventListener('change', save);
  return h('div', { class: 'model-form' },
    h('label', { class: 'field' }, '功能键显示方式', layout),
    h('label', { class: 'field field-check' }, follow, h('span', {}, '自动跟随最新输出（向上滚动时暂停）')),
    h('p', { class: 'field-hint' }, '“始终展开”跨设备生效；其他偏好保存在本浏览器。随时点“功能键”切换。'
      + '用 ↑ ↓ 移动、空格勾选、确认或取消；数字快捷键在“123”中。输入框里的数字按消息发送。'),
    status);
}
