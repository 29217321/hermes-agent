// "账户信息": user id, email, balance, sign-in methods (link / unlink WeChat and QQ, bind an email)
// and the billing ledger.

import { api, auth } from '../api.js';
import { confirmDialog, formatMoney, formatTime, h, setStatus, statusLine, withBusy } from '../dom.js';
import { SSO_ERRORS } from './auth.js';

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

function field(label, input, hint) {
  return h('label', { class: 'field' }, h('span', { class: 'field-label' }, label), input,
    hint ? h('span', { class: 'field-hint' }, hint) : null);
}

// Two steps: address + new password → code from the mailbox. ``onBound`` reloads the account.
function bindEmailForm(status, onBound) {
  const email = h('input', { type: 'email', name: 'email', autocomplete: 'email', required: true });
  const password = h('input', { type: 'password', name: 'new-password', autocomplete: 'new-password',
    required: true, minlength: 8, maxlength: 128 });
  const confirm = h('input', { type: 'password', name: 'confirm-password', autocomplete: 'new-password',
    required: true, minlength: 8, maxlength: 128 });
  const send = h('button', { class: 'btn btn-primary', type: 'submit' }, '发送验证码');
  const code = h('input', { type: 'text', name: 'code', inputmode: 'numeric', autocomplete: 'one-time-code',
    pattern: '\\d{6}', maxlength: 6, required: true, placeholder: '6 位数字' });
  const verify = h('button', { class: 'btn btn-primary', type: 'submit' }, '验证并绑定');
  const step2 = h('form', { class: 'auth-form' },
    h('p', { class: 'lead' }, '验证码已发送，请查收邮件并在有效期内输入。'), field('验证码', code), verify);
  step2.hidden = true;
  const step1 = h('form', { class: 'auth-form' },
    field('邮箱', email), field('登录密码', password, '至少 8 个字符'), field('确认密码', confirm), send);

  step1.addEventListener('submit', (event) => {
    event.preventDefault();
    if (password.value !== confirm.value) {
      setStatus(status, '两次输入的密码不一致。', 'error');
      confirm.focus();
      return;
    }
    withBusy(send, '正在发送…', async () => {
      try {
        await api('/api/account/email', { method: 'POST', body: { email: email.value.trim(), password: password.value } });
        setStatus(status, '', 'info');
        step2.hidden = false;
        code.focus();
      } catch (error) {
        setStatus(status, error.message, 'error');
      }
    });
  });
  step2.addEventListener('submit', (event) => {
    event.preventDefault();
    withBusy(verify, '正在验证…', async () => {
      try {
        await api('/api/account/email/verify', { method: 'POST', body: { code: code.value.trim() } });
        setStatus(status, '邮箱已绑定，现在也可以用邮箱和密码登录。', 'success');
        onBound();
      } catch (error) {
        setStatus(status, error.message, 'error');
      }
    });
  });
  return h('details', { class: 'bind-email' },
    h('summary', {}, '绑定邮箱和密码'),
    h('p', { class: 'field-hint' }, '绑定后可以用邮箱登录，也可以解绑微信或 QQ。'), step1, step2);
}

export function renderAccount(pane, params = new URLSearchParams()) {
  let disposed = false;
  const status = statusLine();
  // Result of returning from a provider's link page; shown once, then dropped from the address.
  if (params.get('linked')) {
    setStatus(status, `已绑定${PROVIDER_LABELS[params.get('linked')] ?? '第三方账号'}，以后可以用它直接登录。`, 'success');
  } else if (params.get('sso_error')) {
    setStatus(status, SSO_ERRORS[params.get('sso_error')] ?? '绑定失败，请重试。', 'error');
  }
  if (params.toString()) history.replaceState(null, '', '#/app/account');
  const cards = h('div', { class: 'info-grid' });
  const methods = h('ul', { class: 'chips' });
  const bindArea = h('div', { class: 'bind-area' });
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

  const unlink = async (identity) => {
    const ok = await confirmDialog({
      title: `解绑${PROVIDER_LABELS[identity.provider]}`,
      body: '解绑后将不能再用这个账号登录当前账户。',
      confirmLabel: '解绑',
    });
    if (!ok) return;
    try {
      await api(`/api/account/identities/${identity.id}`, { method: 'DELETE' });
      setStatus(status, `已解绑${PROVIDER_LABELS[identity.provider]}。`, 'success');
      load();
    } catch (error) {
      setStatus(status, error.message, 'error');
    }
  };

  const link = async (provider, button) => {
    await withBusy(button, '正在跳转…', async () => {
      try {
        const { authorize_url: url } = await api(`/api/account/identities/${provider}/link`, { method: 'POST' });
        location.assign(url);
      } catch (error) {
        setStatus(status, error.message, 'error');
      }
    });
  };

  const renderMethods = (account) => {
    const linked = new Set(account.identities.map((identity) => identity.provider));
    const canUnlink = account.has_password || account.identities.length > 1;
    const linkButtons = h('div', { class: 'sso-buttons' });
    methods.replaceChildren(
      account.has_password ? h('li', { class: 'chip' }, `邮箱密码 · ${account.email}`) : null,
      ...account.identities.map((identity) => {
        const remove = h('button', { class: 'btn btn-link btn-small', type: 'button',
          disabled: !canUnlink, title: canUnlink ? '' : '这是唯一的登录方式，不能解绑' }, '解绑');
        remove.addEventListener('click', () => unlink(identity));
        return h('li', { class: 'chip' },
          identity.avatar_url?.startsWith('https://')
            ? h('img', { src: identity.avatar_url, alt: '', width: 20, height: 20, referrerpolicy: 'no-referrer' }) : null,
          `${PROVIDER_LABELS[identity.provider]}${identity.nickname ? ` · ${identity.nickname}` : ''}`, remove);
      }));
    bindArea.replaceChildren(account.has_password ? '' : bindEmailForm(status, load), linkButtons);
    auth.providers().then((enabled) => {
      if (disposed) return;
      for (const provider of ['wechat', 'qq']) {
        if (!enabled[provider] || linked.has(provider)) continue;
        const button = h('button', { class: `btn btn-sso btn-${provider}`, type: 'button' },
          `绑定${PROVIDER_LABELS[provider]}`);
        button.addEventListener('click', () => link(provider, button));
        linkButtons.append(button);
      }
    }).catch(() => {});
  };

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
      renderMethods(account);
      await loadBilling();
    } catch (error) {
      if (!disposed) setStatus(status, error.message, 'error');
    }
  };

  pane.replaceChildren(h('section', { class: 'panel' },
    h('header', { class: 'panel-head' }, h('h1', {}, '账户信息')),
    status, cards,
    h('h2', {}, '登录方式'), methods, bindArea,
    h('h2', {}, '账单明细'),
    h('div', { class: 'table-wrap' },
      h('table', { class: 'billing' },
        h('thead', {}, h('tr', {}, ['时间', '类型', '说明', '金额', '余额'].map((label) => h('th', { scope: 'col' }, label)))),
        rows)),
    more));
  load();
  return () => { disposed = true; };
}
