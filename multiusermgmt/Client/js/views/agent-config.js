import { api } from '../api.js';
import { setStatus } from '../dom.js';
import { consolePrefs } from '../terminal.js';
import { bindModelFields } from './model-config.js';

function bindTabs(dialog, signal) {
  const tabs = [...dialog.querySelectorAll('[role="tab"]')];
  function select(tab) {
    for (const button of tabs) {
      const active = button === tab;
      button.setAttribute('aria-selected', String(active));
      button.tabIndex = active ? 0 : -1;
      document.getElementById(button.getAttribute('aria-controls')).hidden = !active;
    }
    dialog.scrollTop = 0;
    dialog.querySelector('.tab-panels').scrollTop = 0;
  }
  tabs.forEach((tab, index) => {
    tab.addEventListener('click', () => select(tab), { signal });
    tab.addEventListener('keydown', (event) => {
      if (!['ArrowLeft', 'ArrowRight'].includes(event.key)) return;
      event.preventDefault();
      const next = tabs[(index + (event.key === 'ArrowRight' ? 1 : -1) + tabs.length) % tabs.length];
      select(next);
      next.focus();
    }, { signal });
  });
  select(tabs[0]);
}

function resetDialog(dialog) {
  dialog.querySelector('h2 span').textContent = '';
  for (const form of dialog.querySelectorAll('form')) {
    form.reset();
    form.inert = true;
  }
  for (const status of dialog.querySelectorAll('.form-status')) setStatus(status, '');
  for (const field of dialog.querySelectorAll('[data-secret]')) field.placeholder = '';
  for (const row of dialog.querySelectorAll('[data-auth]')) row.hidden = row.dataset.auth !== 'key';
  for (const group of dialog.querySelectorAll('details')) {
    group.open = false;
    const badge = group.querySelector('.connector-badge');
    badge.textContent = '';
    delete badge.dataset.state;
    const remove = group.querySelector('button[type="button"]');
    remove.hidden = true;
    remove.textContent = '删除';
  }
  dialog.querySelector('[name="selected_model_id"]').replaceChildren();
  for (const line of dialog.querySelectorAll('.model-fields .field-hint > div')) line.textContent = '';
}

export async function openAgentConfigDialog(agent, { onSessionChange, onConsolePrefs } = {}) {
  const dialog = document.getElementById('agent-config');
  if (dialog.open) return;
  const controller = new AbortController();
  const { signal } = controller;
  const path = `api/agents/${agent.id}`;
  const connectors = dialog.querySelector('#config-panel-connectors');
  const model = dialog.querySelector('#config-panel-model form');
  const settings = [...dialog.querySelectorAll('[data-settings]')];
  dialog.querySelector('h2 span').textContent = agent.name;
  bindTabs(dialog, signal);
  bindConsole(dialog.querySelector('#config-panel-console'), agent, onConsolePrefs, signal);
  const close = () => dialog.close();
  dialog.querySelector('[data-close]').addEventListener('click', close, { signal });
  window.addEventListener('hashchange', close, { signal });
  dialog.showModal();

  // Tabs work immediately. Enable each form independently as its values arrive.
  async function load(url, panels, bind) {
    const statuses = panels.map((panel) => panel.querySelector('.form-status'));
    statuses.forEach((status) => setStatus(status, '正在读取…'));
    try {
      const data = await api(url, { signal });
      if (signal.aborted) return;
      bind(data);
      statuses.forEach((status) => setStatus(status, ''));
    } catch (error) {
      if (!signal.aborted) statuses.forEach((status) => setStatus(status, error.message, 'error'));
    }
  }
  load(`${path}/connectors`, [connectors], ({ items }) => {
    for (const form of connectors.querySelectorAll('form')) {
      const kind = form.dataset.kind;
      bindConnector(form, `${path}/connectors/${kind}`, items.find((item) => item.kind === kind), signal);
    }
  });
  load('api/models', [model], (catalog) => {
    bindModelFields(model, catalog, agent, signal);
    bindSubmit(model, signal, async () => {
      const selected_model_id = model.elements.selected_model_id.value || null;
      const result = await api(`${path}/model`, { method: 'PUT', body: { selected_model_id } });
      onSessionChange?.();
      return result;
    }, '模型配置已保存。');
  });
  load(`${path}/settings`, settings, (saved) => bindSettings(settings, `${path}/settings`, saved, onSessionChange, signal));
  return new Promise((resolve) => {
    dialog.addEventListener('close', () => {
      controller.abort();
      resetDialog(dialog);
      resolve();
    }, { once: true });
  });
}

// Let writes complete even if the user closes the dialog, but never update another agent's form.
async function save(form, signal, write, message) {
  if (form.inert) return;
  const status = form.querySelector('.form-status');
  form.inert = true;
  setStatus(status, '正在保存…');
  try {
    const result = await write();
    if (signal.aborted) return;
    setStatus(status, result.applied ? message : `已保存，但未生效：${result.apply_error}`,
      result.applied ? 'success' : 'warning');
  } catch (error) {
    if (signal.aborted) return;
    setStatus(status, error.message, 'error');
    form.inert = false;
    if (error.fields?.length) form.elements.namedItem(error.fields[0])?.focus?.();
  } finally {
    if (!signal.aborted) form.inert = false;
  }
}

function bindSubmit(form, signal, write, message) {
  form.addEventListener('submit', (event) => {
    event.preventDefault();
    save(form, signal, write, message);
  }, { signal });
  form.inert = false;
}

function bindConnector(form, path, saved, signal) {
  const badge = form.closest('details').querySelector('.connector-badge');
  const remove = form.querySelector('button[type="button"]');
  const inputs = [...form.querySelectorAll('[name]:not([name="enabled"])')];
  const refreshAuth = () => {
    for (const row of form.querySelectorAll('[data-auth]')) row.hidden = form.elements.auth.value !== row.dataset.auth;
  };
  form.elements.auth?.addEventListener('change', refreshAuth, { signal });
  let confirming = false;
  function populate(item) {
    form.reset();
    confirming = false;
    remove.hidden = !item?.configured;
    remove.textContent = '删除';
    badge.textContent = !item?.configured ? '未配置' : item.enabled ? '已启用' : '已停用';
    badge.dataset.state = !item?.configured ? 'none' : item.enabled ? 'on' : 'off';
    form.elements.enabled.checked = item?.configured ? item.enabled : true;
    for (const input of inputs) {
      const value = item?.config?.[input.name];
      if (input.hasAttribute('data-secret')) {
        input.placeholder = item?.secrets_set?.includes(input.name) ? '已保存，留空表示不修改' : '';
      } else if (input.type === 'checkbox') input.checked = Boolean(value);
      else if (value != null) input.value = value;
    }
    refreshAuth();
  }
  populate(saved);
  async function update(options) {
    const result = await api(path, options);
    if (!signal.aborted) populate(result.items.find((item) => item.kind === form.dataset.kind));
    return result;
  }
  bindSubmit(form, signal, () => {
    const config = {};
    const secrets = {};
    for (const input of inputs) {
      if (input.hasAttribute('data-secret')) secrets[input.name] = input.closest('[hidden]') ? null : input.value || null;
      else if (input.type === 'checkbox') config[input.name] = input.checked;
      else if (input.type === 'number') config[input.name] = input.valueAsNumber;
      else config[input.name] = input.value;
    }
    return update({ method: 'PUT', body: { enabled: form.elements.enabled.checked, config, secrets } });
  }, '已保存并写入智能体。');
  remove.addEventListener('click', () => {
    if (!confirming) {
      confirming = true;
      remove.textContent = '确认删除？';
      return;
    }
    confirming = false;
    remove.textContent = '删除';
    save(form, signal, () => update({ method: 'DELETE' }), '已删除。');
  }, { signal });
}

// PUT replaces the whole record. Merge only this tab's fields into the last successful save.
function bindSettings(forms, path, saved, onSessionChange, signal) {
  let saving = false;
  for (const form of forms) {
    const { soul, new_session: fresh } = form.elements;
    if (soul) soul.value = saved.soul ?? '';
    const fields = form.querySelectorAll('select, input:not([type="checkbox"])');
    const tools = form.querySelectorAll('[name="agent.disabled_toolsets"]');
    for (const input of fields) {
      input.value = saved.settings[input.name] ?? '';
    }
    for (const tool of tools) {
      tool.checked = saved.settings[tool.name]?.includes(tool.value) ?? false;
    }
    bindSubmit(form, signal, async () => {
      if (saving) throw new Error('其他页面正在保存，请稍后再试。');
      const settings = { ...saved.settings };
      if (tools.length) settings['agent.disabled_toolsets'] = new FormData(form).getAll('agent.disabled_toolsets');
      for (const input of fields) {
        const key = input.name;
        if (!input.value.trim()) settings[key] = null;
        else if (input.type === 'number') settings[key] = input.valueAsNumber;
        else if (input.hasAttribute('data-bool')) settings[key] = input.value === 'true';
        else settings[key] = input.value.trim();
      }
      const body = { settings, soul: soul ? soul.value.trim() || null : saved.soul, new_session: fresh.checked };
      saving = true;
      try {
        saved = await api(path, { method: 'PUT', body });
        if (body.new_session) onSessionChange?.();
        if (!signal.aborted) fresh.checked = false;
        return saved;
      } finally {
        saving = false;
      }
    }, '已保存。');
  }
}

function bindConsole(panel, agent, onConsolePrefs, signal) {
  const status = panel.querySelector('.form-status');
  const follow = panel.querySelector('[name="follow"]');
  const theme = panel.querySelector('[name="theme"]');
  const prefs = consolePrefs(agent);
  follow.checked = prefs.follow;
  theme.value = prefs.theme;
  panel.addEventListener('change', ({ target }) => {
    const value = target === follow ? (follow.checked ? 'on' : 'off') : theme.value;
    try {
      localStorage.setItem(`console:${agent.id}:${target.name}`, value);
    } catch (error) {
      follow.checked = prefs.follow;
      theme.value = prefs.theme;
      setStatus(status, error.message, 'error');
      return;
    }
    prefs.follow = follow.checked;
    prefs.theme = theme.value;
    onConsolePrefs?.({ ...prefs });
    setStatus(status, '已保存。', 'success');
  }, { signal });
}
