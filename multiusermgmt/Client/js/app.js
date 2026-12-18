import { ApiError, onSignedOut, refreshSession, session } from './api.js';
import { h, statusLine } from './dom.js';
import { setupPwa } from './pwa.js';
import { currentRoute, navigate } from './router.js';
import { renderAuth } from './views/auth.js';
import { renderShell } from './views/shell.js';

const root = document.getElementById('app');
const AUTH_PAGES = new Set(['login', 'register', 'verify']);
let disposeView = null;

function render() {
  const route = currentRoute();
  disposeView?.();
  disposeView = null;
  const [section] = route.parts;

  if (section === 'app') {
    if (!session.signedIn) {
      navigate('/login');
      return;
    }
    disposeView = renderShell(root, route);
    return;
  }
  if (!AUTH_PAGES.has(section)) {
    navigate(session.signedIn ? '/app/agents' : '/login');
    return;
  }
  if (session.signedIn && section !== 'verify') {
    navigate('/app/agents');
    return;
  }
  root.replaceChildren(renderAuth(route));
}

// Phones: the visible area shrinks with the browser's bars and the soft keyboard, but 100dvh does not follow
// the keyboard on iOS. The app is sized to the visual viewport so the console's input line stays in view.
function trackViewport() {
  const viewport = window.visualViewport;
  if (!viewport) return;
  const update = () => {
    document.documentElement.style.setProperty('--app-height', `${Math.round(viewport.height)}px`);
    document.documentElement.classList.toggle('short-viewport', viewport.height < 600);
    document.documentElement.classList.toggle('tiny-viewport', viewport.height < 350);
    if (viewport.offsetTop) window.scrollTo(0, 0);
  };
  viewport.addEventListener('resize', update);
  viewport.addEventListener('scroll', update);
  update();
}

async function boot() {
  root.setAttribute('aria-busy', 'true');
  root.replaceChildren(h('p', { class: 'boot-text' }, '正在加载…'));
  try {
    await refreshSession();
  } catch (error) {
    root.removeAttribute('aria-busy');
    const message = error instanceof ApiError ? error.message : '无法检查登录状态，请检查网络后重试。';
    root.replaceChildren(h('div', {}, statusLine(message, 'error'),
      h('button', { class: 'btn btn-primary', onclick: boot }, '重新加载')));
    return;
  }
  onSignedOut(() => navigate('/login?expired=1'));
  window.addEventListener('hashchange', render);
  root.classList.remove('boot');
  root.removeAttribute('aria-busy');
  render();
}

setupPwa();
trackViewport();
boot();
