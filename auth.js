'use strict';

const byId = id => document.getElementById(id);
const params = new URLSearchParams(location.search);

let currentMode = params.get('mode') === 'register' ? 'register' : 'login';
let registrationOpen = true;

function safeNextUrl() {
  const raw = params.get('next');
  if (!raw || !raw.startsWith('/') || raw.startsWith('//') || raw.startsWith('/auth.html')) {
    return '/live.html';
  }
  return raw;
}

function showError(message) {
  const box = byId('auth-error');
  if (!message) {
    box.textContent = '';
    box.hidden = true;
    return;
  }
  box.textContent = message;
  box.hidden = false;
}

function setMode(mode) {
  currentMode = mode === 'register' ? 'register' : 'login';
  showError('');
  const isLogin = currentMode === 'login';
  byId('tab-login').classList.toggle('active', isLogin);
  byId('tab-login').setAttribute('aria-selected', String(isLogin));
  byId('tab-register').classList.toggle('active', !isLogin);
  byId('tab-register').setAttribute('aria-selected', String(!isLogin));

  byId('auth-heading').textContent = isLogin ? '登录个人空间' : '创建个人空间';
  byId('login-form').hidden = !isLogin;
  byId('register-panel').hidden = isLogin;
  if (!isLogin) {
    byId('register-closed').hidden = registrationOpen;
    byId('register-form').hidden = !registrationOpen;
  }
  byId('auth-switch-btn').textContent = isLogin ? '使用邀请码注册新账号' : '已有账号？返回登录';
  document.title = (isLogin ? '登录' : '注册') + ' · 观市';

  const focusEl = isLogin ? byId('login-email') : (registrationOpen ? byId('reg-name') : null);
  if (focusEl) focusEl.focus();
}

async function postJson(url, payload) {
  const res = await fetch(url, {
    method: 'POST',
    cache: 'no-store',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(payload),
  });
  let data = null;
  if (res.headers.get('content-type')?.includes('application/json')) {
    data = await res.json();
  }
  if (!res.ok) {
    const msg = data && typeof data.error === 'string' ? data.error : `请求失败（${res.status}）`;
    throw new Error(msg);
  }
  return data;
}

function formatInviteInput(value) {
  const clean = value.replace(/[^a-zA-Z0-9]/g, '').toUpperCase().slice(0, 12);
  const parts = [];
  for (let i = 0; i < clean.length; i += 4) parts.push(clean.slice(i, i + 4));
  return parts.join('-');
}

for (const tab of document.querySelectorAll('.auth-seg button')) {
  tab.onclick = () => setMode(tab.dataset.mode);
}

byId('auth-switch-btn').onclick = () => setMode(currentMode === 'login' ? 'register' : 'login');

for (const btn of document.querySelectorAll('[data-toggle-pwd]')) {
  btn.onclick = () => {
    const target = byId(btn.dataset.togglePwd);
    const showing = target.type === 'text';
    target.type = showing ? 'password' : 'text';
    btn.textContent = showing ? '显示' : '隐藏';
    btn.setAttribute('aria-label', showing ? '显示密码' : '隐藏密码');
  };
}

byId('reg-invite').addEventListener('input', event => {
  const input = event.target;
  input.value = formatInviteInput(input.value);
});

byId('login-form').onsubmit = async event => {
  event.preventDefault();
  showError('');
  const email = byId('login-email').value.trim();
  const password = byId('login-password').value;
  if (!email || !password) {
    showError('请输入邮箱与登录密码');
    return;
  }
  const btn = byId('login-submit');
  btn.disabled = true;
  btn.textContent = '正在验证…';
  try {
    await postJson('/api/auth/login', {email, password});
    location.replace(safeNextUrl());
  } catch (err) {
    showError(err instanceof TypeError ? '连接失败，请检查网络后重试。' : err.message);
    btn.disabled = false;
    btn.textContent = '进入工作台';
  }
};

byId('register-form').onsubmit = async event => {
  event.preventDefault();
  showError('');
  const displayName = byId('reg-name').value.trim();
  const email = byId('reg-email').value.trim();
  const password = byId('reg-password').value;
  const confirm = byId('reg-password-confirm').value;
  const inviteCode = byId('reg-invite').value.trim();

  if (!displayName) {
    showError('请输入称呼');
    return;
  }
  if (!email) {
    showError('请输入有效的邮箱地址');
    return;
  }
  if (password.length < 8) {
    showError('密码长度至少需要 8 位');
    return;
  }
  if (password !== confirm) {
    showError('两次输入的密码不一致');
    return;
  }
  if (!inviteCode) {
    showError('请输入管理员提供的注册邀请码');
    return;
  }

  const btn = byId('reg-submit');
  btn.disabled = true;
  btn.textContent = '正在创建个人空间…';
  try {
    await postJson('/api/auth/register', {
      display_name: displayName,
      email,
      password,
      invite_code: inviteCode,
    });
    location.replace(safeNextUrl());
  } catch (err) {
    showError(err instanceof TypeError ? '连接失败，请检查网络后重试。' : err.message);
    btn.disabled = false;
    btn.textContent = '创建个人空间';
  }
};

async function initAuthPage() {
  setMode(currentMode);
  try {
    const res = await fetch('/api/auth/session', {cache: 'no-store'});
    if (!res.ok) return;
    const session = await res.json();
    if (session.authenticated) {
      location.replace(safeNextUrl());
      return;
    }
    registrationOpen = session.registration_open !== false;
    if (currentMode === 'register') setMode('register');
  } catch (_) {
    // 离线或服务暂未响应时保持表单可用，由提交时反馈具体网络错误。
  }
}

initAuthPage();
