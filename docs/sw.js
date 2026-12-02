const CACHE = "morse-dashboard-v2";
const SHELL = ["./", "./index.html", "./manifest.json", "./phrasebook.json"];

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)));
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k)))
    )
  );
  self.clients.claim();
});

self.addEventListener("fetch", (event) => {
  if (event.request.method !== "GET") return;
  event.respondWith(
    caches.match(event.request).then((cached) => {
      const fetchPromise = fetch(event.request)
        .then((resp) => {
          if (resp.ok) caches.open(CACHE).then((c) => c.put(event.request, resp.clone()));
          return resp;
        })
        .catch(() => cached);
      return cached || fetchPromise;
    })
  );
});
