// App-shell cache for offline start and PWA install. API calls always go to the network:
// they carry per-user data and credentials and must never be served from a cache.
// Paths are relative to this script, so the app works at the site root or under a prefix such as
// /AgentService/ (behind BackendService).
const CACHE_PREFIX = 'hermes-mum-shell-';
const CACHE = `${CACHE_PREFIX}v35`;
const API_PREFIX = new URL('api/', self.location).pathname;
const SHELL = [
  './',
  'index.html',
  'manifest.webmanifest',
  'css/app.css',
  'js/app.js',
  'js/api.js',
  'js/dom.js',
  'js/pwa.js',
  'js/router.js',
  'js/terminal.js',
  'js/voice.js',
  'js/attachments.js',
  'js/views/account.js',
  'js/views/agent-config.js',
  'js/views/agents.js',
  'js/views/auth.js',
  'js/views/create-agent.js',
  'js/views/model-config.js',
  'js/views/shell.js',
  'vendor/xterm/xterm.js',
  'vendor/xterm/addon-fit.js',
  'vendor/xterm/xterm.css',
  'icons/favicon.ico',
  'icons/favicon-32.png',
  'icons/icon-192.png',
  'icons/icon-512.png',
  'icons/icon-maskable-512.png',
  'icons/apple-touch-icon.png',
  'icons/icon_full.png',
];

self.addEventListener('install', (event) => {
  event.waitUntil(caches.open(CACHE).then((cache) => cache.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', (event) => {
  // Cache Storage belongs to the whole origin: behind BackendService the /stock PWA keeps its caches here too.
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((key) => key.startsWith(CACHE_PREFIX) && key !== CACHE)
        .map((key) => caches.delete(key))))
      .then(() => self.clients.claim()),
  );
});

self.addEventListener('fetch', (event) => {
  const { request } = event;
  const url = new URL(request.url);
  if (request.method !== 'GET' || url.origin !== self.location.origin || url.pathname.startsWith(API_PREFIX)
      || url.pathname === '/AgentService/AgentConnectorDownload') {
    return;
  }
  // Network first, so a deploy reaches users on their next load; the cache keeps the app opening offline.
  event.respondWith(
    fetch(request)
      .then((response) => {
        if (response.ok && request.mode !== 'navigate') {
          const copy = response.clone();
          caches.open(CACHE).then((cache) => cache.put(request, copy));
        }
        return response;
      })
      .catch(async () => (await caches.match(request)) ?? (request.mode === 'navigate' ? caches.match('index.html') : Response.error())),
  );
});
