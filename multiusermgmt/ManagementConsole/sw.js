const shell = ["./", "./style.css", "./app.js", "./nodes.js", "./icons/icon-192.png", "./manifest.webmanifest"]
  .map(path => new URL(path, self.registration.scope).href);
const cacheName = "tanggou-management-v26";
self.addEventListener("install", event => {
  event.waitUntil(caches.open(cacheName).then(cache => cache.addAll(shell)));
});
self.addEventListener("fetch", event => {
  if (event.request.method !== "GET" || !shell.includes(event.request.url)) return;
  event.respondWith(fetch(event.request).catch(async () => (await caches.open(cacheName)).match(event.request)));
});
