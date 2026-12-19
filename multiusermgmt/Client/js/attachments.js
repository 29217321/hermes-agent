import { api } from './api.js';
import { confirmDialog, dialogHeader, h, formatTime } from './dom.js';

const button = (text, onClick) => h('button', { class: 'btn btn-small', type: 'button', onClick }, text);
const size = bytes => `${Math.ceil(bytes / 1024)} KiB`;
const labels = { ready: '未发送', attached: '已发送', generated: '智能体生成' };

export function attachments(agent, element, latest, send, notice) {
  const path = `api/agents/${agent.id}/attachments`;
  const tray = h('div', { class: 'file-tray', hidden: true });
  const list = h('div', { role: 'tabpanel', id: 'file-list' });
  const error = h('p', { role: 'alert' });
  const picker = h('input', { type: 'file', multiple: true, hidden: true });
  const camera = h('input', { type: 'file', accept: 'image/*', capture: 'environment', hidden: true });
  const fileTitle = '上传与下载';
  const tabs = ['上传', '下载'].map((text, index) => h('button', {
    class: 'tab', type: 'button', role: 'tab', id: `file-tab-${index}`, 'aria-controls': list.id,
    onClick: () => select(index),
    onKeyDown: event => {
      if (['ArrowLeft', 'ArrowRight'].includes(event.key)) {
        event.preventDefault();
        tabs[1 - index].focus();
        tabs[1 - index].click();
      }
    },
  }, text));
  const content = h('div', { class: 'file-content' }, error, list, picker, camera);
  const dialog = h('dialog', { class: 'confirm-dialog file-panel', 'aria-label': fileTitle },
    dialogHeader(fileTitle), h('div', { class: 'tabs', role: 'tablist', 'aria-label': fileTitle }, tabs), content);
  let request = 0;
  dialog.addEventListener('close', () => { request++; });
  const drafts = new Set();
  let writable = false;
  let pending = false;
  let epoch = 0;
  const report = e => {
    if (dialog.open) error.textContent = e.message;
    else notice(e.message, 'warning');
  };
  const action = (text, run) => button(text, async event => {
    const btn = event.currentTarget;
    btn.disabled = true;
    error.textContent = '';
    try { await run(); } catch (e) { report(e); } finally { btn.disabled = false; }
  });
  function forget(item) {
    item.controller.abort();
    if (item.url) URL.revokeObjectURL(item.url);
    item.card.remove();
    drafts.delete(item);
    tray.hidden = submit.hidden = !drafts.size;
  }
  async function remove(item) {
    if (pending) return;
    if (item.id) await api(`${path}/${item.id}`, { method: 'DELETE' });
    forget(item);
  }
  function card(name, bytes) {
    const progress = h('small', {}, '等待上传');
    const item = { controller: new AbortController(), progress };
    item.card = h('div', { class: 'file-card' }, h('span', { title: name }, name), size(bytes),
      progress, action('×', () => remove(item)));
    tray.append(item.card);
    drafts.add(item);
    tray.hidden = submit.hidden = false;
    return item;
  }
  async function add(files) {
    if (!files.length || pending || !writable) return;
    const version = epoch;
    try {
      const { limits, vision, extensions } = await api(path);
      if (version !== epoch || pending) return;
      if (!limits.enabled) throw new Error('平台未开启附件功能');
      if (drafts.size + files.length > limits.count) throw new Error(`每条消息最多 ${limits.count} 个附件`);
      for (const file of files) {
        const ext = file.name.split('.').pop().toLowerCase();
        const image = ['jpg', 'jpeg', 'png'].includes(ext);
        if (!extensions.includes(ext)) throw new Error(`不支持该格式：${file.name}`);
        if (image && !vision) throw new Error('当前模型不支持图片，请先切换模型');
        const max = image ? limits.images_mb : limits.files_mb;
        if (!file.size || file.size >= max * 1024 ** 2) throw new Error(`${file.name} 不能为空且须小于 ${max} MiB`);
      }
      const queue = files.map(file => [file, card(file.name, file.size)]);
      for (const [file, item] of queue) {
        if (!drafts.has(item)) continue;
        const body = new FormData();
        body.append('file', file);
        try {
          const result = await api(path, { method: 'POST', body, signal: item.controller.signal,
            progress: n => { item.progress.textContent = n === 100 ? '校验中' : `${n}%`; } });
          if (!drafts.has(item)) continue;
          item.id = result.id;
          item.progress.textContent = '就绪';
          if (result.mime_type.startsWith('image/')) {
            item.url = URL.createObjectURL(file);
            item.card.prepend(h('img', { src: item.url, alt: '' }));
          }
        } catch (e) {
          forget(item);
          if (e.name !== 'AbortError') report(e);
        }
      }
    } catch (e) { report(e); }
  }
  for (const control of [picker, camera]) control.onchange = () => {
    dialog.close();
    add([...control.files]);
    control.value = '';
  };
  element.addEventListener('paste', e => {
    if (e.clipboardData.files.length) {
      e.preventDefault();
      e.stopPropagation();
      add([...e.clipboardData.files]);
    }
  }, true);
  element.addEventListener('dragover', e => e.preventDefault());
  element.addEventListener('drop', e => { e.preventDefault(); add([...e.dataTransfer.files]); });

  async function download(endpoint, name) {
    const url = URL.createObjectURL(await api(`${path}/${endpoint}`, { download: true }));
    h('a', { href: url, download: name }).click();
    setTimeout(() => URL.revokeObjectURL(url), 30000);
  }
  async function select(index) {
    const version = ++request;
    tabs.forEach((tab, i) => {
      tab.setAttribute('aria-selected', String(i === index));
      tab.tabIndex = i === index ? 0 : -1;
    });
    list.setAttribute('aria-labelledby', tabs[index].id);
    content.scrollTop = 0;
    error.textContent = '';
    list.textContent = '加载中…';
    try {
      const data = await api(index ? `${path}/exports` : path);
      if (version !== request) return;
      list.replaceChildren();
      if (index) showDownloads(data);
      else showUploads(data);
    } catch (e) {
      if (version !== request) return;
      list.replaceChildren();
      report(e);
    }
  }
  function showDownloads(names) {
    const rows = h('div', { class: 'file-rows file-exports' });
    list.append(h('p', {}, `默认生成目录：/opt/data/profiles/${agent.profile}/exports/`), rows);
    if (!names.length) rows.textContent = '暂无生成文件';
    for (const name of names) {
      rows.append(h('div', { class: 'file-history' }, h('strong', { title: name }, name),
        action('下载', () => download(`exports/download?name=${encodeURIComponent(name)}`, name.split('/').pop()))));
    }
  }
  function showUploads(data) {
    const canAdd = data.limits.enabled && writable && !pending;
    picker.accept = data.extensions.map(ext => `.${ext}`).join(',');
    if (canAdd) {
      list.append(button('选取图片或文件', () => picker.click()));
      if (navigator.userAgentData?.mobile ?? /Android.+Mobile|iPhone|iPod/i.test(navigator.userAgent)) {
        list.append(button('拍照', () => camera.click()));
      }
      const { count, images_mb: images, files_mb: files } = data.limits;
      const limit = images === files ? `单文件小于${files}M` : `图片小于${images}M，文档小于${files}M`;
      list.append(h('small', {}, `提醒：每次最多上传${count}个文件，${limit}，仅限${data.extensions.join('/')}.`),
        h('small', {}, data.vision ? '单次发送图片合计不超过30M。' : '当前模型不支持图片，请先切换模型。'));
    } else {
      list.append(h('small', {}, !data.limits.enabled ? '平台未开启附件功能' : pending ? '正在发送附件…' : '当前窗口只读'));
    }
    const rows = h('div', { class: 'file-rows' });
    list.append(h('h4', {}, `历史附件（${data.items.length}）`), rows);
    if (!data.items.length) rows.textContent = '暂无历史附件';
    for (const file of data.items) {
      const draft = [...drafts].find(d => d.id === file.id);
      const info = `${labels[file.status]} · ${size(file.size_bytes)} · ${formatTime(file.expires_at)} 到期`;
      const row = h('div', { class: 'file-history' }, h('strong', { title: `${file.original_name} · ${info}` }, file.original_name),
        action('下载', () => download(file.id, file.original_name)));
      if (writable && !pending) row.append(action('删除', async () => {
        if (!await confirmDialog({ title: '删除附件', body: `确认删除「${file.original_name}」？`, confirmLabel: '删除' })) return;
        if (draft) await remove(draft);
        else await api(`${path}/${file.id}`, { method: 'DELETE' });
        if (dialog.open && tabs[0].tabIndex === 0) await select(0);
      }));
      if (canAdd && !draft && file.current_session && file.status === 'ready') {
        row.append(action('加入', () => {
          if (drafts.size >= data.limits.count) throw new Error('已达附件数量限制');
          const item = card(file.original_name, file.size_bytes);
          item.id = file.id;
          item.progress.textContent = '就绪';
          dialog.close();
        }));
      }
      rows.append(row);
    }
  }
  const files = button(fileTitle, () => {
    select(0);
    dialog.showModal();
  });
  files.className = 'term-bar-btn';
  const submit = button('发送附件', () => {
    if (!writable || pending || !drafts.size) return;
    const ids = [...drafts].map(item => item.id);
    if (ids.includes(undefined)) notice('请等待所有附件上传完成', 'warning');
    else if (send({ type: 'attachments', attachment_ids: ids })) busy(true);
  });
  submit.classList.add('btn-primary');
  submit.hidden = true;
  element.append(h('div', { class: 'file-toolbar', role: 'group', 'aria-label': '智能体文件' },
    tray, files, submit, latest), dialog);
  function busy(value) {
    pending = tray.inert = submit.disabled = value;
  }
  function reset() {
    epoch++;
    busy(false);
    dialog.close();
    drafts.forEach(forget);
  }
  return {
    setWritable(value) {
      if (writable !== value) reset();
      writable = value;
    },
    release() { busy(false); },
    reset,
  };
}
