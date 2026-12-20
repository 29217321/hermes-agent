import { dialogHeader, h } from './dom.js';

const LANGUAGE = { langs: ['zh-CN'], processLocally: true, quality: 'dictation' };
const UNAVAILABLE = '此设备或浏览器暂不支持本地中文听写。不会切换到云端识别，请使用键盘输入。';
const ERRORS = {
  'not-allowed': '请在浏览器和系统设置中允许本站使用麦克风，再重新长按。',
  'service-not-allowed': '浏览器不允许使用本地语音识别，请检查站点权限。',
  'audio-capture': '无法使用麦克风，请检查设备是否连接或被占用。',
  'no-speech': '没有听清，请重新长按并说话。',
  'language-not-supported': UNAVAILABLE,
  'network': '本地识别不可用，未切换到云端。',
};

export function voiceInput(element, send) {
  const Recognition = window.SpeechRecognition ?? window.webkitSpeechRecognition;
  const button = h('button', {
    type: 'button', class: 'term-bar-btn term-voice', disabled: true,
    title: '本机中文听写 · 松开编辑，上滑取消', onContextMenu: event => event.preventDefault(),
  }, '长按语音输入');
  const message = h('p', { role: 'status' });
  const draft = h('textarea', {
    rows: 4, 'aria-label': '编辑语音文字', spellcheck: 'false', autocomplete: 'off',
  });
  const confirm = h('button', { type: 'button', class: 'btn btn-primary' });
  const cancel = h('button', { type: 'button', class: 'btn btn-ghost', onClick: () => dialog.close() }, '取消');
  const dialog = h('dialog', { class: 'confirm-dialog voice-dialog', 'aria-labelledby': 'voice-title' },
    h('form', { method: 'dialog' }, dialogHeader('本地语音输入', 'voice-title'), message,
      h('label', { class: 'field' }, draft), h('div', { class: 'dialog-actions' }, cancel, confirm)));
  element.append(dialog);
  let session = null;
  let generation = 0;

  function show(text, action = '', run = null) {
    message.textContent = text;
    draft.parentElement.hidden = true;
    confirm.hidden = !run;
    confirm.textContent = action;
    confirm.onclick = run;
    cancel.textContent = run ? '取消' : '关闭';
    if (!dialog.open) dialog.showModal();
  }
  function edit(text) {
    if (!text.trim()) return show(ERRORS['no-speech']);
    show('文字仅在本机编辑。按 Enter 或点发送，将文字追加到控制台当前输入并回车。', '发送', () => {
      // The remote PTY interprets control characters as keystrokes.
      const line = draft.value.replace(/[\x00-\x1f\x7f-\x9f]/g, ' ').trim();
      if (!line) {
        message.textContent = '请输入文字后再发送。';
        draft.focus();
      } else if (send(line)) dialog.close();
      else message.textContent = '控制台未就绪，文字未发送。';
    });
    draft.value = text;
    draft.parentElement.hidden = false;
    draft.focus();
    draft.setSelectionRange(text.length, text.length);
  }
  draft.onkeydown = event => {
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
      event.preventDefault();
      confirm.click();
    }
  };
  dialog.onclose = () => { draft.value = ''; generation++; };

  async function install() {
    const version = generation;
    show('正在安装中文离线语言包…');
    try {
      const installed = await Recognition.install(LANGUAGE);
      if (version === generation && dialog.open) {
        show(installed ? '安装完成，请关闭提示后重新长按。' : '未能安装中文离线语言包，请稍后重试。');
      }
    } catch (error) {
      if (version === generation && dialog.open) show(`离线语言包安装失败：${error.message}`);
    }
  }

  function clear() {
    clearTimeout(session?.timer);
    session = null;
    button.textContent = '长按语音输入';
    delete button.dataset.state;
  }
  function abort() {
    const recognition = session?.recognition;
    clear();
    recognition?.abort();
  }
  async function listen(current) {
    if (!window.isSecureContext) {
      clear();
      return show('本地听写需要安全连接，请通过可信的 HTTPS 地址打开唐狗。');
    }
    if (!Recognition?.available || !('processLocally' in Recognition.prototype)) {
      clear();
      return show(UNAVAILABLE);
    }
    button.textContent = '检查语言包…';
    try {
      const status = await Recognition.available(LANGUAGE);
      if (session !== current) return;
      if (status !== 'available') {
        clear();
        if (status === 'downloadable' && Recognition.install) {
          return show('首次使用需要联网下载中文离线语言包。语音仅在本机识别。', '下载语言包', install);
        }
        return show(status === 'downloading' ? '中文语言包正在下载，请稍后重试。' : UNAVAILABLE);
      }
      const rec = new Recognition();
      rec.lang = LANGUAGE.langs[0];
      rec.processLocally = true;
      if (rec.processLocally !== true) {
        clear();
        return show(UNAVAILABLE);
      }
      if ('quality' in rec) rec.quality = LANGUAGE.quality;
      rec.continuous = true;
      rec.interimResults = false;
      current.recognition = rec;
      button.textContent = '正在启动…';
      rec.onstart = () => {
        if (session !== current || current.stopping) return;
        button.dataset.state = 'listening';
        button.textContent = '松开编辑 ↑取消';
      };
      rec.onresult = event => {
        if (session === current) current.text = Array.from(event.results, result => result[0].transcript).join('');
      };
      rec.onerror = event => {
        if (session !== current) return;
        clear();
        show(ERRORS[event.error] ?? `本地识别失败：${event.error}`);
      };
      rec.onend = () => {
        if (session !== current) return;
        clear();
        edit(current.text);
      };
      rec.start();
      current.timer = setTimeout(stop, 60000);
    } catch (error) {
      if (session !== current) return;
      abort();
      show(`本地听写启动失败：${error.message}`);
    }
  }
  function start(id, y) {
    if (button.disabled || session) return;
    const current = { id, y, text: '' };
    session = current;
    current.timer = setTimeout(() => listen(current), 300);
  }
  function stop() {
    if (!session || session.stopping) return;
    if (!session.recognition) {
      clear();
      return show('请长按按钮，等出现“松开编辑”后再说话。松开可编辑，上滑可取消。');
    }
    session.stopping = true;
    button.textContent = '正在识别…';
    clearTimeout(session.timer);
    session.timer = setTimeout(() => {
      abort();
      show('本地识别超时，请重试。');
    }, 8000);
    try {
      session.recognition.stop();
    } catch (error) {
      abort();
      show(`结束本地听写失败：${error.message}`);
    }
  }
  button.onpointerdown = event => {
    if (event.button !== 0 || !event.isPrimary || session) return;
    event.preventDefault();
    button.setPointerCapture(event.pointerId);
    start(event.pointerId, event.clientY);
  };
  button.onpointermove = event => {
    if (event.pointerId === session?.id && session.y - event.clientY >= 48) abort();
  };
  button.onpointerup = event => { if (event.pointerId === session?.id) stop(); };
  button.onlostpointercapture = button.onpointercancel = event => {
    if (event.pointerId === session?.id && !session.stopping) abort();
  };
  button.onkeydown = event => {
    if (event.key !== ' ' && event.key !== 'Enter') return;
    event.preventDefault();
    if (!event.repeat) start(event.key);
  };
  button.onkeyup = event => { if (event.key === session?.id) stop(); };
  button.onblur = () => { if (typeof session?.id === 'string' && !session.stopping) abort(); };
  function reset() {
    abort();
    dialog.close();
  }
  return {
    button, abort, reset,
    enable(value) {
      button.disabled = !value;
      if (!value) reset();
    },
  };
}
