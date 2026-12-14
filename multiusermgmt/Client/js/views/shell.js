// Signed-in layout: top bar, the left menu and the right-hand business pane.

import { auth, session } from '../api.js';
import { h } from '../dom.js';
import { installButton } from '../pwa.js';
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
  if (section === 'agents' && id) return { menu: 'agents', render: (pane) => renderAgentConsole(pane, id) };
  return { menu: 'agents', render: renderAgentList };
}

export function renderShell(root, route) {
  const view = pickView(route);
  const pane = h('main', { class: 'content', id: 'content', tabindex: '-1' });
  const logout = h('button', { class: 'btn btn-ghost btn-small', type: 'button' }, '退出');
  logout.addEventListener('click', async () => {
    logout.disabled = true;
    await auth.logout();
    navigate('/login');
  });

  const menu = h('nav', { class: 'sidebar', 'aria-label': '功能菜单' },
    h('ul', {}, MENU.map((item) => h('li', {},
      h('a', {
        href: `#/app/${item.key}`, class: `menu-item${view.menu === item.key ? ' active' : ''}`,
        'aria-current': view.menu === item.key ? 'page' : null,
      }, h('span', { class: 'menu-icon', 'aria-hidden': 'true' }, item.icon),
        h('span', { class: 'menu-label' }, item.label), h('span', { class: 'menu-short' }, item.short))))));

  root.replaceChildren(h('div', { class: 'shell' },
    h('header', { class: 'topbar' },
      h('a', { class: 'topbar-brand', href: '#/app/agents', 'aria-label': 'Tang Gou（唐狗）您的云端智能体' },
        h('img', { src: 'icons/icon-192.png', alt: '', width: 32, height: 32 }),
        h('span', { class: 'brand-text' }, h('span', { class: 'brand-name' }, 'Tang Gou（唐狗）'),
          h('span', { class: 'brand-sub' }, '您的云端智能体'))),
      h('div', { class: 'topbar-actions' },
        installButton(),
        h('span', { class: 'user-chip', title: session.user?.email ?? '' }, session.user?.display_name ?? ''),
        logout)),
    menu,
    pane));
  return view.render(pane) ?? null;
}
