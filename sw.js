// PM Dashboard service worker: opens the page instantly from the phone's cache, then quietly fetches today's copy.
// The cached page is the same encrypted file that's on GitHub, so nothing readable is stored. Only this site's own files
// and the exercise demo pictures are cached; Supabase and the AI calls always go to the network.
const V = 'pmd-v1';
self.addEventListener('install', (e) => { self.skipWaiting(); e.waitUntil(caches.open(V).then((c) => c.add(new URL('./', self.registration.scope).href)).catch(() => {})); });
self.addEventListener('activate', (e) => { e.waitUntil((async () => { for (const k of await caches.keys()) if (k !== V) await caches.delete(k); await self.clients.claim(); })()); });

const PAGE = new URL('./', self.registration.scope).href;
const same = (a, b) => a && b && a === b;
async function page(req) {
  const cache = await caches.open(V);
  const hit = await cache.match(PAGE);
  const net = fetch(req, {cache: 'no-cache'}).then(async (res) => {
    if (!res.ok) return res;
    const body = await res.clone().text();
    const old = hit ? await hit.clone().text() : null;
    await cache.put(PAGE, res.clone());
    if (hit && !same(old, body)) { for (const c of await self.clients.matchAll({type: 'window'})) c.postMessage('pmd-updated'); }
    return res;
  });
  if (hit) { net.catch(() => {}); return hit; }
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
