// Hash routes: #/login, #/register, #/verify?email=…, #/app/new, #/app/agents, #/app/agents/<id>, #/app/account

export function currentRoute() {
  const raw = location.hash.replace(/^#/, '') || '/app/agents';
  const [path, query = ''] = raw.split('?');
  return { parts: path.split('/').filter(Boolean), params: new URLSearchParams(query) };
}

export function navigate(path) {
  if (location.hash === `#${path}`) {
    window.dispatchEvent(new HashChangeEvent('hashchange'));
  } else {
    location.hash = path;
  }
}
