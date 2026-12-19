// Service worker registration and the "install as app" button (Chrome/Edge/Android).

import { h } from './dom.js';

let deferredPrompt = null;
let installed = false;

export function installHint(expanded = true) {
  if (installed || navigator.standalone || matchMedia('(display-mode: standalone), (display-mode: fullscreen), (display-mode: minimal-ui)').matches) return null;
  const ua = navigator.userAgent;
  const ios = /iPhone|iPod/i.test(ua);
  if (!ios && !(/Android/i.test(ua) && /Mobile/i.test(ua))) return null;

  const browser = ios ? 'Safari' : 'Chrome';
  const embedded = /MicroMessenger|QQ\/|;\s*wv\b/i.test(ua);
  const start = embedded ? `先从右上角菜单选择用 ${browser} 打开。` : `在 ${browser} 中，`;
  const steps = ios
    ? '点「分享」（方框向上箭头）→「添加到主屏幕」→「添加」。若有「作为网页 App 打开」，请保持开启。'
    : '点右上角「⋮」→「添加到主屏幕」或「安装应用」，再点「安装」或「添加」。';
  return h('details', { class: 'install-hint', open: expanded },
    h('summary', {}, h('img', { src: 'icons/icon-192.png', width: 24, height: 24, alt: '' }),
      '安装此应用为主屏幕 App 小提示'),
    h('p', {}, start + steps));
}

function refreshButtons() {
  document.querySelectorAll('.install-btn').forEach((button) => { button.hidden = !deferredPrompt; });
}

export function setupPwa() {
  if ('serviceWorker' in navigator) {
    navigator.serviceWorker.register('sw.js').catch((error) => console.warn('service worker', error));
  }
  window.addEventListener('beforeinstallprompt', (event) => {
    event.preventDefault();
    deferredPrompt = event;
    refreshButtons();
  });
  window.addEventListener('appinstalled', () => {
    installed = true;
    document.querySelectorAll('.install-hint').forEach((hint) => hint.remove());
    deferredPrompt = null;
    refreshButtons();
  });
}

export function installButton() {
  const button = h('button', {
    class: 'btn btn-ghost install-btn',
    type: 'button',
    onclick: async () => {
      if (!deferredPrompt) return;
      deferredPrompt.prompt();
      await deferredPrompt.userChoice;
      deferredPrompt = null;
      refreshButtons();
    },
  }, '安装为应用');
  button.hidden = !deferredPrompt;
  return button;
}
