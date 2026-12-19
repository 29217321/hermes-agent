// Signed-in layout: top bar, the left menu and the right-hand business pane.

import { api, auth, session } from '../api.js';
import { AGENTS_CHANGED, h, STATUS_LABELS } from '../dom.js';
import { installButton, installHint } from '../pwa.js';
import { navigate } from '../router.js';
import { renderAccount } from './account.js';
import { renderAgentConsole, renderAgentList } from './agents.js';
import { renderCreateAgent } from './create-agent.js';

const MENU = [
  { key: 'new', label: '创建新智能体', short: '新建', icon: '＋' },
  { key: 'agents', label: '我的智能体列表', short: '我的智能体', icon: '☰' },
  { key: 'account', label: '账户信息', short: '账户', icon: '◎' },
];

function pickView(route) {
  const [, section, id] = route.parts;
  if (section === 'new') return { menu: 'new', render: renderCreateAgent };
  if (section === 'account') return { menu: 'account', render: (pane) => renderAccount(pane, route.params) };
  if (section === 'agents' && id) return { menu: 'agents', agentId: id, render: (pane) => renderAgentConsole(pane, id) };
  return { menu: 'agents', render: renderAgentList };
}

// The user's agents by name under "我的智能体列表" (desktop only: on phones the menu is a tab bar).
// Filled once the list arrives and refreshed on AGENTS_CHANGED; hidden when there are none or the request fails.
function agentSubmenu(currentId) {
  const list = h('ul', { class: 'submenu', 'aria-label': '我的智能体', hidden: true });
  const load = () => api('api/agents').then(({ items }) => {
    list.replaceChildren(...items.map((agent) => h('li', {},
      h('a', {
        href: `#/app/agents/${agent.id}`, class: `submenu-item${agent.id === currentId ? ' active' : ''}`,
        'aria-current': agent.id === currentId ? 'page' : null,
        title: `${agent.name}（${STATUS_LABELS[agent.status] ?? agent.status}）`,
      }, h('span', { class: `submenu-dot dot-${agent.status}`, 'aria-hidden': 'true' }),
        h('span', { class: 'submenu-name' }, agent.name)))));
    list.hidden = !items.length;
  }).catch(() => {});
  load();
  window.addEventListener(AGENTS_CHANGED, load);
  return { element: list, dispose: () => window.removeEventListener(AGENTS_CHANGED, load) };
}

let collapsed = false;

export function renderShell(root, route) {
  const view = pickView(route);
  const submenu = agentSubmenu(view.agentId);
  const pane = h('main', { class: 'content', id: 'content', tabindex: '-1' });
  const logout = h('button', { class: 'btn btn-ghost btn-small', type: 'button' }, '退出');
  logout.addEventListener('click', async () => {
    logout.disabled = true;
    await auth.logout();
    navigate('/login');
  });

  const menu = h('nav', { class: 'sidebar', id: 'main-menu', 'aria-label': '功能菜单' },
    h('ul', {}, MENU.map((item) => h('li', {},
      h('a', {
        href: `#/app/${item.key}`, class: `menu-item${view.menu === item.key ? ' active' : ''}`,
        'aria-current': view.menu === item.key && !view.agentId ? 'page' : null,
      }, h('span', { class: 'menu-icon', 'aria-hidden': 'true' }, item.icon),
        h('span', { class: 'menu-label' }, item.label), h('span', { class: 'menu-short' }, item.short)),
      item.key === 'agents' ? submenu.element : null))),
    installHint(!view.agentId));

  const toggle = h('button', { class: 'menu-toggle', type: 'button', 'aria-controls': menu.id });
  function setCollapsed(value) {
    collapsed = menu.hidden = value;
    toggle.title = value ? '展开菜单' : '收起菜单';
    toggle.setAttribute('aria-label', toggle.title);
    toggle.setAttribute('aria-expanded', String(!value));
  }
  toggle.onclick = () => setCollapsed(!collapsed);
  setCollapsed(collapsed);
  root.replaceChildren(h('div', { class: 'shell' },
    h('header', { class: 'topbar' },
      h('a', { class: 'topbar-brand', href: '#/app/agents' },
        h('img', { src: 'icons/icon-192.png', alt: '', width: 32, height: 32 }),
        h('span', { class: 'brand-text' }, h('span', { class: 'brand-name' }, '唐狗（Tang Gou）'),
          h('span', { class: 'brand-sub' }, '您的云端AI智能体，7x24小时在线，安全隔离运行。'))),
      h('div', { class: 'topbar-actions' },
        installButton(),
        h('a', { class: 'user-chip', href: '#/app/account', title: '账户信息' },
          session.user?.display_name || session.user?.email || '账户信息'),
        logout)),
    menu,
    toggle,
    pane));
  const disposeView = view.render(pane);
  return () => {
    submenu.dispose();
    disposeView?.();
  };
}
