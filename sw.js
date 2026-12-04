// PM Dashboard service worker: always loads today's copy from GitHub when online, and keeps a copy for offline use.
// The cached page is the same encrypted file that's on GitHub, so nothing readable is stored. Only this site's own files
// and the exercise demo pictures are cached; Supabase and the AI calls always go to the network.
const V = 'pmd-v2';
self.addEventListener('install', (e) => { self.skipWaiting(); });
self.addEventListener('activate', (e) => { e.waitUntil((async () => { for (const k of await caches.keys()) if (k !== V) await caches.delete(k); await self.clients.claim(); })()); });

const PAGE = new URL('./', self.registration.scope).href;
// Network first: show the fresh copy when online. The saved copy is used only offline or if GitHub takes over 8 seconds.
async function page(req) {
  const cache = await caches.open(V);
  const net = fetch(req, {cache: 'no-store'}).then(async (res) => {
    if (res.ok) await cache.put(PAGE, res.clone());
    return res;
  });
  const slow = new Promise((r) => setTimeout(() => r(null), 8000));
  try {
    const res = await Promise.race([net, slow]);
    if (res && res.ok) return res;
  } catch (e) {}
  const hit = await cache.match(PAGE);
  if (hit) {
    net.then(async (res) => { if (res && res.ok) for (const c of await self.clients.matchAll({type: 'window'})) c.postMessage('pmd-updated'); }).catch(() => {});
    return hit;
  }
  return net;
}
self.addEventListener('fetch', (e) => {
  const r = e.request; if (r.method !== 'GET') return;
  const u = new URL(r.url);
  if (r.mode === 'navigate' && u.origin === location.origin && (u.href.split('#')[0].split('?')[0] === PAGE || u.pathname.endsWith('/index.html'))) return e.respondWith(page(r));
  if ((u.origin === location.origin && /\.(png|ico)$/.test(u.pathname)) || (u.hostname === 'cdn.jsdelivr.net' && /\.(jpe?g|png|gif)$/.test(u.pathname))) {
    e.respondWith(caches.open(V).then(async (c) => (await c.match(r)) || fetch(r).then((res) => { if (res.ok || res.type === 'opaque') c.put(r, res.clone()); return res; })));
  }
});
