// Service worker registration and the "install as app" button (Chrome/Edge/Android).

import { h } from './dom.js';

let deferredPrompt = null;

function refreshButtons() {
  document.querySelectorAll('.install-btn').forEach((button) => { button.hidden = !deferredPrompt; });
}

export function setupPwa() {
  if ('serviceWorker' in navigator) {
    navigator.serviceWorker.register('/sw.js').catch((error) => console.warn('service worker', error));
  }
  window.addEventListener('beforeinstallprompt', (event) => {
    event.preventDefault();
    deferredPrompt = event;
    refreshButtons();
  });
  window.addEventListener('appinstalled', () => {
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
