// "账户信息": user id, email, balance, linked sign-in methods and the billing ledger.

import { api } from '../api.js';
import { formatMoney, formatTime, h, setStatus, statusLine } from '../dom.js';

const KIND_LABELS = {
  signup_bonus: '注册赠送',
  agent_create: '创建 Agent',
  agent_message: '执行命令',
  refund: '退款',
  top_up: '充值',
  adjustment: '调整',
};
const PROVIDER_LABELS = { wechat: '微信', qq: 'QQ' };

function infoCard(label, ...value) {
  return h('div', { class: 'info-card' }, h('span', { class: 'info-label' }, label), h('div', { class: 'info-value' }, value));
}

function billingRow(record, currency) {
  const amountClass = record.amount_cents > 0 ? 'amount credit' : 'amount debit';
  const sign = record.amount_cents > 0 ? '+' : '';
  return h('tr', {},
    h('td', { 'data-label': '时间' }, formatTime(record.created_at)),
    h('td', { 'data-label': '类型' }, KIND_LABELS[record.kind] ?? record.kind),
    h('td', { 'data-label': '说明' }, record.description),
    h('td', { 'data-label': '金额', class: amountClass }, sign + formatMoney(record.amount_cents, currency)),
    h('td', { 'data-label': '余额' }, formatMoney(record.balance_after_cents, currency)));
}

export function renderAccount(pane) {
  let disposed = false;
  const status = statusLine();
  const cards = h('div', { class: 'info-grid' });
  const methods = h('ul', { class: 'chips' });
  const rows = h('tbody', {});
  const more = h('button', { class: 'btn btn-ghost', type: 'button' }, '加载更多');
  more.hidden = true;
  let nextBeforeId = null;
  let currency = 'CNY';

  const loadBilling = async () => {
    const query = new URLSearchParams({ limit: '20' });
    if (nextBeforeId) query.set('before_id', String(nextBeforeId));
    more.disabled = true;
    try {
      const page = await api(`/api/account/billing?${query}`);
      if (disposed) return;
      rows.append(...page.items.map((record) => billingRow(record, currency)));
      if (!rows.children.length) {
        rows.append(h('tr', {}, h('td', { colspan: 5, class: 'empty' }, '暂无账单记录')));
      }
      nextBeforeId = page.next_before_id;
      more.hidden = !nextBeforeId;
    } catch (error) {
      if (!disposed) setStatus(status, error.message, 'error');
    } finally {
      more.disabled = false;
    }
  };
  more.addEventListener('click', loadBilling);

  const load = async () => {
    try {
      const account = await api('/api/account');
      if (disposed) return;
      currency = account.currency;
      const copy = h('button', { class: 'btn btn-link btn-small', type: 'button' }, '复制');
      copy.addEventListener('click', async () => {
        try {
          await navigator.clipboard.writeText(account.user_id);
          copy.textContent = '已复制';
        } catch {
          copy.textContent = '复制失败';
        }
      });
      cards.replaceChildren(
        infoCard('用户 ID', h('code', { class: 'user-id' }, account.user_id), copy),
        infoCard('邮箱', account.email ?? '未绑定邮箱',
          account.email ? h('span', { class: `badge ${account.email_verified ? 'badge-running' : 'badge-creating'}` },
            account.email_verified ? '已验证' : '未验证') : null),
        infoCard('账户余额', h('span', { class: 'balance' }, formatMoney(account.balance_cents, account.currency))),
        infoCard('注册时间', formatTime(account.created_at)));
      methods.replaceChildren(
        account.email ? h('li', { class: 'chip' }, '邮箱密码') : null,
        ...account.identities.map((identity) => h('li', { class: 'chip' },
          identity.avatar_url?.startsWith('https://')
            ? h('img', { src: identity.avatar_url, alt: '', width: 20, height: 20, referrerpolicy: 'no-referrer' }) : null,
          `${PROVIDER_LABELS[identity.provider]}${identity.nickname ? ` · ${identity.nickname}` : ''}`)));
      await loadBilling();
    } catch (error) {
      if (!disposed) setStatus(status, error.message, 'error');
    }
  };

  pane.replaceChildren(h('section', { class: 'panel' },
    h('header', { class: 'panel-head' }, h('h1', {}, '账户信息')),
    status, cards,
    h('h2', {}, '登录方式'), methods,
    h('h2', {}, '账单明细'),
    h('div', { class: 'table-wrap' },
      h('table', { class: 'billing' },
        h('thead', {}, h('tr', {}, ['时间', '类型', '说明', '金额', '余额'].map((label) => h('th', { scope: 'col' }, label)))),
        rows)),
    more));
  load();
  return () => { disposed = true; };
}
