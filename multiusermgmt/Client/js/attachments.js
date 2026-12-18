import { api } from './api.js';
import { h, formatTime } from './dom.js';

const button = (text, onClick) => h('button', { class: 'btn btn-small', type: 'button', onClick }, text);
const size = bytes => `${Math.ceil(bytes / 1024)} KiB`;
const labels = { ready: '未发送', attached: '已发送', generated: '智能体生成' };

export function attachments(agent, element, latest, send, notice) {
  const path = `api/agents/${agent.id}/attachments`;
  const tray = h('div', { class: 'file-tray', hidden: true });
  const list = h('div');
  const error = h('p', { role: 'alert' });
  const picker = h('input', { type: 'file', multiple: true, hidden: true });
  const camera = h('input', { type: 'file', accept: 'image/*', capture: 'environment', hidden: true });
  const dialog = h('dialog', { class: 'file-panel' }, button('关闭', () => dialog.close()),
    h('h3', {}, '智能体文件'), error, list, picker, camera);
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
        const image = ['jpg', 'jpeg', 'png', 'webp'].includes(ext);
        if (!extensions.includes(ext)) throw new Error(`不支持该格式：${file.name}`);
        if (image && !vision) throw new Error('当前模型不支持图片，请先切换模型');
        const max = image ? limits.images_mb : limits.files_mb;
        if (!file.size || file.size > max * 1024 ** 2) throw new Error(`${file.name} 不能为空或超过 ${max} MiB`);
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

  async function download(file) {
    const url = URL.createObjectURL(await api(`${path}/${file.id}`, { download: true }));
    h('a', { href: url, download: file.original_name }).click();
    setTimeout(() => URL.revokeObjectURL(url), 30000);
  }
  async function open() {
    if (!dialog.open) dialog.showModal();
    list.textContent = '加载中…';
    const data = await api(path);
    const canAdd = data.limits.enabled && writable && !pending;
    picker.accept = data.extensions.map(ext => `.${ext}`).join(',');
    list.replaceChildren();
    if (canAdd) {
      list.append(button('选择图片或文件', () => picker.click()));
      if (data.vision) list.append(button('拍照', () => camera.click()));
      list.append(h('p', {}, `每次 ${data.limits.count} 个，文档 ≤ ${data.limits.files_mb} MiB。` +
        (data.vision ? `图片 ≤ ${data.limits.images_mb} MiB，合计 ≤ 30 MiB。` : '当前模型不支持图片。')),
        h('small', {}, data.extensions.join(' · ')),
        h('p', {}, '发送时将图片和文档预览交给当前模型。请勿上传敏感信息。'),
        h('h4', {}, '智能体生成文件'), h('p', {}, `请让智能体把文件保存到 ${data.exports}/，再扫描导入。原件留在工作区。`));
      const results = h('div');
      list.append(action('扫描生成目录', async () => {
        const names = await api(`${path}/exports`);
        results.textContent = names.length ? '' : '未发现可导入文件';
        for (const name of names) results.append(action(`导入 ${name}`, async () => {
          await api(`${path}?export=${encodeURIComponent(name)}`, { method: 'POST' });
          await open();
        }));
      }), results);
    }
    list.append(h('h4', {}, `历史附件（${data.items.length}）`));
    for (const file of data.items) {
      const draft = [...drafts].find(d => d.id === file.id);
      const row = h('div', { class: 'file-history' }, h('strong', {}, file.original_name),
        h('small', {}, `${labels[file.status]} · ${size(file.size_bytes)} · ${formatTime(file.expires_at)} 到期`),
        action('下载', () => download(file)));
      if (writable && !pending) row.append(action('删除', async () => {
        if (!confirm(`删除附件 ${file.original_name}？`)) return;
        if (draft) await remove(draft);
        else await api(`${path}/${file.id}`, { method: 'DELETE' });
        await open();
      }));
      if (canAdd && !draft && file.current_session && file.status === 'ready') {
        row.append(action('加入待发送附件', () => {
          if (drafts.size >= data.limits.count) throw new Error('已达附件数量限制');
          const item = card(file.original_name, file.size_bytes);
          item.id = file.id;
          item.progress.textContent = '就绪';
          dialog.close();
        }));
      }
      list.append(row);
    }
  }
  const files = action('附件与下载', open);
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
