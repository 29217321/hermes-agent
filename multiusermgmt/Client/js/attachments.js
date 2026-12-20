import { api } from './api.js';
import { confirmDialog, h, formatTime, isPhone } from './dom.js';

const button = (text, onClick) => h('button', { class: 'btn btn-small', type: 'button', onClick }, text);
const size = bytes => bytes < 1024 ** 2 ? `${Math.ceil(bytes / 1024)} KB` : `${(bytes / 1024 ** 2).toFixed(2)} MB`;
const labels = { ready: '未发送', attached: '已发送', generated: '智能体生成' };
const fileTypes = [
  { key: 'images_mb', description: '图片', accept: { 'image/png': ['.png'], 'image/jpeg': ['.jpg', '.jpeg'] } },
  { key: 'files_mb', description: '文件', accept: {
    'text/plain': ['.txt', '.log'], 'text/markdown': ['.md'], 'text/csv': ['.csv'],
    'application/json': ['.json'], 'application/pdf': ['.pdf'],
    'application/vnd.openxmlformats-officedocument.wordprocessingml.document': ['.docx'],
    'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet': ['.xlsx'],
    'application/vnd.openxmlformats-officedocument.presentationml.presentation': ['.pptx'],
  } },
  { key: 'audio_mb', description: '音频', accept: {
    'audio/mpeg': ['.mp3'], 'audio/mp4': ['.m4a'], 'audio/wav': ['.wav'],
    'audio/flac': ['.flac'], 'audio/ogg': ['.ogg'], 'audio/aac': ['.aac'],
  } },
  { key: 'video_mb', description: '视频', accept: {
    'video/x-msvideo': ['.avi'], 'video/x-matroska': ['.mkv'], 'video/mp4': ['.mp4'],
    'video/webm': ['.webm'], 'video/quicktime': ['.mov'], 'video/x-m4v': ['.m4v'],
    'video/x-flv': ['.flv'], 'video/mpeg': ['.mpg', '.mpeg'],
  } },
];
const limitKeys = new Map(fileTypes.flatMap(({ key, accept }) =>
  Object.values(accept).flat().map(ext => [ext.slice(1), key])));

export function attachments(agent, element, inputControls, latest, send, notice) {
  const path = `api/agents/${agent.id}/attachments`;
  const tray = h('div', { class: 'file-tray', hidden: true });
  const dialog = document.querySelector('#file-dialog').content.firstElementChild.cloneNode(true);
  const content = dialog.querySelector('.file-content');
  const error = content.querySelector('[role=alert]');
  const pickers = content.querySelector('.file-pickers');
  const [picker, camera] = pickers.querySelectorAll('input');
  const [choose, photo] = pickers.querySelectorAll('button');
  choose.onclick = async () => {
    if (!window.showOpenFilePicker) return picker.click();
    const version = epoch;
    try {
      const handles = await window.showOpenFilePicker({ multiple: true, excludeAcceptAllOption: true, types: fileTypes });
      const selected = await Promise.all(handles.map(handle => handle.getFile()));
      if (version === epoch && dialog.open) {
        dialog.close();
        await add(selected);
      }
    } catch (e) {
      if (e.name !== 'AbortError') report(e);
    }
  };
  photo.onclick = () => camera.click();
  photo.hidden = !isPhone;
  dialog.querySelector('.dialog-close').onclick = () => dialog.close();
  const hint = content.querySelector('.file-limits');
  const countLabel = content.querySelector('h4 span');
  const panels = content.querySelectorAll('[role=tabpanel]');
  const tabs = dialog.querySelectorAll('[role=tab]');
  tabs.forEach((tab, index) => {
    tab.onclick = () => select(index);
    tab.onkeydown = event => {
      if (['ArrowLeft', 'ArrowRight'].includes(event.key)) {
        event.preventDefault();
        tabs[1 - index].focus();
        tabs[1 - index].click();
      }
    };
  });
  let uploadInfo;
  let request = 0;
  dialog.addEventListener('close', () => {
    if (dialog.open) return;
    request++;
    uploadInfo = null;
  });
  const drafts = new Set();
  let connected = false;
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
    if (item.id && writable) await api(`${path}/${item.id}`, { method: 'DELETE' });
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
    if (!files.length || pending || !connected) return;
    const version = epoch;
    try {
      const { limits, vision, extensions } = await (uploadInfo ?? api(path));
      if (version !== epoch || pending) return;
      if (!limits.enabled) throw new Error('平台未开启附件功能');
      if (drafts.size + files.length > limits.count) throw new Error(`每条消息最多 ${limits.count} 个附件`);
      for (const file of files) {
        const ext = file.name.split('.').pop().toLowerCase();
        const key = limitKeys.get(ext);
        if (!key || !extensions.includes(ext)) throw new Error(`不支持该格式：${file.name}`);
        if (key === 'images_mb' && !vision) throw new Error('当前模型不支持图片，请先切换模型');
        const max = limits[key];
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
      panels[i].hidden = i !== index;
    });
    const rows = panels[index].querySelector('.file-rows');
    content.scrollTop = 0;
    error.textContent = '';
    rows.textContent = '加载中…';
    if (!index) {
      countLabel.textContent = '';
      pickers.hidden = true;
      hint.textContent = '正在读取上传限制…';
      uploadInfo = api(path);
    }
    try {
      const data = await (index ? api(`${path}/exports`) : uploadInfo);
      if (version !== request) return;
      rows.replaceChildren();
      if (index) showDownloads(data, rows);
      else showUploads(data, rows);
    } catch (e) {
      if (version !== request) return;
      rows.replaceChildren();
      if (!index) {
        hint.textContent = '';
        uploadInfo = null;
      }
      report(e);
    }
  }
  function showDownloads(names, rows) {
    if (!names.length) rows.textContent = '暂无生成文件';
    for (const name of names) {
      rows.append(h('div', { class: 'file-history' }, h('strong', { title: name }, name),
        action('下载', () => download(`exports/download?name=${encodeURIComponent(name)}`, name.split('/').pop()))));
    }
  }
  function showUploads(data, rows) {
    const canAdd = data.limits.enabled && connected && !pending;
    picker.accept = data.extensions.map(ext => `.${ext}`).join(',');
    pickers.hidden = !canAdd;
    if (canAdd) {
      const limits = fileTypes.map(({ key, description }) => `${description}小于 ${data.limits[key]} MiB`);
      hint.textContent = (writable ? '' : '可上传。关闭占用控制台的其他窗口，取得输入权后即可发送。') +
        `每次最多 ${data.limits.count} 个附件，${limits.join('，')}。` +
        (data.vision ? '单次发送图片合计不超过 30 MiB。' : '当前模型不支持图片，请先切换模型。');
    } else {
      hint.textContent = !data.limits.enabled ? '平台未开启附件功能' : pending ? '正在发送附件…' : '控制台未连接，连接后可上传。';
    }
    countLabel.textContent = `（${data.items.length}）`;
    if (!data.items.length) rows.textContent = '暂无历史附件';
    for (const file of data.items) {
      const draft = [...drafts].find(d => d.id === file.id);
      const actions = h('div', { class: 'file-actions' }, action('下载', () => download(file.id, file.original_name)));
      const row = h('div', { class: 'file-history' },
        h('strong', { title: `${file.original_name} · ${labels[file.status]}` }, file.original_name),
        h('span', {}, size(file.size_bytes)),
        h('time', { datetime: file.created_at }, `上传 ${formatTime(file.created_at)}`),
        h('time', { datetime: file.expires_at }, `过期 ${formatTime(file.expires_at)}`), actions);
      if (writable && !pending) actions.append(action('删除', async () => {
        if (!await confirmDialog({ title: '删除附件', body: `确认删除「${file.original_name}」？`, confirmLabel: '删除' })) return;
        if (draft) await remove(draft);
        else await api(`${path}/${file.id}`, { method: 'DELETE' });
        if (dialog.open && tabs[0].tabIndex === 0) await select(0);
      }));
      if (canAdd && !draft && file.current_session && file.status === 'ready') {
        actions.append(action('加入', () => {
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
  const files = button(dialog.querySelector('h2').textContent, () => {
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
    tray, files, inputControls, submit, latest), dialog);
  function busy(value) {
    pending = tray.inert = value;
    submit.disabled = value || !writable;
    submit.textContent = writable ? '发送附件' : '等待输入权';
  }
  function reset() {
    epoch++;
    busy(false);
    dialog.close();
    drafts.forEach(forget);
  }
  return {
    setAccess(online, writer) {
      if (connected === online && writable === writer) return;
      connected = online;
      writable = writer;
      if (!connected) reset();
      else {
        busy(pending);
        if (dialog.open && !panels[0].hidden) select(0);
      }
    },
    release() { busy(false); },
    reset,
  };
}
