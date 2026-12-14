// Sign in, email registration, email verification and WeChat / QQ entry points.

import { ApiError, auth } from '../api.js';
import { h, setStatus, statusLine, withBusy } from '../dom.js';
import { installButton } from '../pwa.js';
import { navigate } from '../router.js';

// The password typed at registration, kept in memory only, so the verify step need not ask again.
let pendingRegistration = null;

export const SSO_ERRORS = {
  sso_cancelled: '已取消第三方登录。',
  state_invalid: '登录请求已过期或无效，请重新发起。',
  provider_unreachable: '暂时无法连接第三方登录服务，请稍后再试。',
  provider_token_failed: '第三方登录验证失败，请重试。',
  provider_profile_failed: '无法读取第三方账号信息，请重试。',
  provider_bad_response: '第三方登录服务返回异常，请稍后再试。',
  sso_disabled: '该登录方式尚未开通。',
  account_disabled: '该账户已被停用。',
  identity_in_use: '这个第三方账号已登录过另一个账户，不能再绑定到当前账户。如需使用当前账户，请先在另一个账户中解绑它。',
};

const isMobile = /android|iphone|ipad|mobile/i.test(navigator.userAgent);
const inWeChat = /micromessenger/i.test(navigator.userAgent);

function field(label, input, hint) {
  return h('label', { class: 'field' }, h('span', { class: 'field-label' }, label), input,
    hint ? h('span', { class: 'field-hint' }, hint) : null);
}

function brand() {
  return h('header', { class: 'auth-brand' },
    h('img', { class: 'auth-logo', src: 'icons/icon_full.png', alt: '唐狗 Tang Gou', width: 960, height: 451 }),
    h('div', {}, h('h1', {}, '您的云端智能体服务平台'),
      h('div', { class: 'auth-tagline' },
        h('p', { class: 'tagline-lead' }, '您的专属 AI 助理，常驻云端、安全隔离。'),
        h('p', { class: 'tagline-body' }, h('span', {}, '随时随地用手机或任意设备交代一句，'),
          h('span', {}, '它就开始在云端工作。')),
        h('p', { class: 'tagline-badge' }, h('span', {}, '24 小时在线，从不下班')))));
}

function tabs(active) {
  const tab = (key, label) => h('a', {
    href: `#/${key}`, class: `auth-tab${active === key ? ' active' : ''}`,
    'aria-current': active === key ? 'page' : null,
  }, label);
  return h('nav', { class: 'auth-tabs', 'aria-label': '登录或注册' }, tab('login', '登录'), tab('register', '注册'));
}

function ssoSection(status) {
  const wechat = h('a', { class: 'btn btn-sso btn-wechat', href: 'api/auth/sso/wechat/start', 'aria-disabled': 'true' },
    h('span', { class: 'sso-mark', 'aria-hidden': 'true' }, '微'), '微信登录');
  const qq = h('a', { class: 'btn btn-sso btn-qq', href: 'api/auth/sso/qq/start', 'aria-disabled': 'true' },
    h('span', { class: 'sso-mark', 'aria-hidden': 'true' }, 'Q'), 'QQ 登录');
  const note = h('p', { class: 'sso-note' });
  note.hidden = true;

  auth.providers().then((enabled) => {
    for (const [button, on] of [[wechat, enabled.wechat], [qq, enabled.qq]]) {
      button.setAttribute('aria-disabled', String(!on));
      if (!on) button.title = '管理员尚未配置该登录方式';
    }
    if (enabled.wechat && isMobile && !inWeChat) {
      note.textContent = '提示：手机浏览器中的微信登录需要扫码，建议在微信内打开本页面。';
      note.hidden = false;
    }
  }).catch(() => setStatus(status, '无法获取登录方式，请检查网络。', 'error'));

  // A disabled link must not navigate.
  for (const button of [wechat, qq]) {
    button.addEventListener('click', (event) => {
      if (button.getAttribute('aria-disabled') === 'true') event.preventDefault();
    });
  }
  return h('section', { class: 'sso', 'aria-label': '第三方登录' },
    h('p', { class: 'divider' }, h('span', {}, '或使用以下账号登录')),
    h('div', { class: 'sso-buttons' }, wechat, qq), note);
}

function loginForm(route, status) {
  const email = h('input', { type: 'email', name: 'email', autocomplete: 'email', required: true,
    value: route.params.get('email') ?? '' });
  const password = h('input', { type: 'password', name: 'password', autocomplete: 'current-password', required: true });
  const submit = h('button', { class: 'btn btn-primary btn-block', type: 'submit' }, '登录');
  const form = h('form', { class: 'auth-form', novalidate: false },
    field('邮箱', email), field('密码', password), submit);

  form.addEventListener('submit', (event) => {
    event.preventDefault();
    withBusy(submit, '正在登录…', async () => {
      try {
        await auth.login(email.value.trim(), password.value);
        navigate('/app/agents');
      } catch (error) {
        if (error instanceof ApiError && error.code === 'email_not_verified') {
          navigate(`/verify?email=${encodeURIComponent(email.value.trim())}`);
          return;
        }
        setStatus(status, error.message, 'error');
      }
    });
  });
  return form;
}

function registerForm(status) {
  const displayName = h('input', { type: 'text', name: 'nickname', autocomplete: 'nickname', maxlength: 64 });
  const email = h('input', { type: 'email', name: 'email', autocomplete: 'email', required: true });
  const password = h('input', { type: 'password', name: 'new-password', autocomplete: 'new-password',
    required: true, minlength: 8, maxlength: 128 });
  const confirm = h('input', { type: 'password', name: 'confirm-password', autocomplete: 'new-password',
    required: true, minlength: 8, maxlength: 128 });
  const submit = h('button', { class: 'btn btn-primary btn-block', type: 'submit' }, '注册并发送验证码');
  const form = h('form', { class: 'auth-form' },
    field('昵称（可选）', displayName), field('邮箱', email),
    field('密码', password, '至少 8 个字符'), field('确认密码', confirm), submit);

  form.addEventListener('submit', (event) => {
    event.preventDefault();
    if (password.value !== confirm.value) {
      setStatus(status, '两次输入的密码不一致。', 'error');
      confirm.focus();
      return;
    }
    withBusy(submit, '正在提交…', async () => {
      try {
        const result = await auth.register(email.value.trim(), password.value, displayName.value.trim());
        pendingRegistration = { email: result.email, password: password.value };
        navigate(`/verify?email=${encodeURIComponent(result.email)}`);
      } catch (error) {
        setStatus(status, error.message, 'error');
      }
    });
  });
  return form;
}

function verifyForm(route, status) {
  const address = (route.params.get('email') ?? '').toLowerCase();
  const remembered = pendingRegistration?.email === address ? pendingRegistration.password : null;
  const email = h('input', { type: 'email', name: 'email', autocomplete: 'email', required: true, value: address });
  const code = h('input', { type: 'text', name: 'code', inputmode: 'numeric', autocomplete: 'one-time-code',
    pattern: '\\d{6}', maxlength: 6, required: true, placeholder: '6 位数字' });
  const password = h('input', { type: 'password', name: 'password', autocomplete: 'current-password', required: true });
  const submit = h('button', { class: 'btn btn-primary btn-block', type: 'submit' }, '验证并登录');
  const resend = h('button', { class: 'btn btn-link', type: 'button' }, '重新发送验证码');

  let cooldownTimer = null;
  const startCooldown = (seconds) => {
    clearInterval(cooldownTimer);
    let left = seconds;
    resend.disabled = left > 0;
    resend.textContent = left > 0 ? `重新发送（${left}s）` : '重新发送验证码';
    cooldownTimer = setInterval(() => {
      left -= 1;
      if (!resend.isConnected || left <= 0) {
        clearInterval(cooldownTimer);
        resend.disabled = false;
        resend.textContent = '重新发送验证码';
        return;
      }
      resend.textContent = `重新发送（${left}s）`;
    }, 1000);
  };
  if (remembered) startCooldown(60);

  resend.addEventListener('click', async () => {
    try {
      const result = await auth.resendCode(email.value.trim());
      setStatus(status, '如果该邮箱正在等待验证，新的验证码已发送。', 'success');
      startCooldown(result.resend_after_seconds);
    } catch (error) {
      setStatus(status, error.message, 'error');
    }
  });

  const form = h('form', { class: 'auth-form' },
    h('p', { class: 'lead' }, '验证码已发送到你的邮箱，请在有效期内输入。'),
    field('邮箱', email), field('验证码', code),
    remembered ? null : field('注册时设置的密码', password),
    submit, h('div', { class: 'form-links' }, resend, h('a', { href: '#/login', class: 'btn btn-link' }, '返回登录')));

  form.addEventListener('submit', (event) => {
    event.preventDefault();
    withBusy(submit, '正在验证…', async () => {
      try {
        await auth.verifyEmail(email.value.trim(), code.value.trim(), remembered ?? password.value);
        pendingRegistration = null;
        navigate('/app/agents');
      } catch (error) {
        setStatus(status, error.message, 'error');
      }
    });
  });
  return form;
}

export function renderAuth(route) {
  const [page] = route.parts;
  const status = statusLine();
  const ssoError = route.params.get('sso_error');
  if (ssoError) setStatus(status, SSO_ERRORS[ssoError] ?? '第三方登录失败，请重试。', 'error');
  if (route.params.get('expired')) setStatus(status, '登录已过期，请重新登录。', 'info');

  const body = { login: () => loginForm(route, status), register: () => registerForm(status),
    verify: () => verifyForm(route, status) }[page]();
  const title = { login: null, register: null, verify: h('h2', { class: 'auth-title' }, '验证邮箱') }[page];

  return h('main', { class: 'auth-page' },
    h('section', { class: 'auth-card' },
      brand(),
      page === 'verify' ? title : tabs(page),
      status,
      body,
      page === 'verify' ? null : ssoSection(status),
      h('footer', { class: 'auth-footer' }, installButton())));
}
