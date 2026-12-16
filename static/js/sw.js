const CACHE_NAME = "afisbot-pwa-v1";
const STATIC_ASSETS = [
  "/manifest.json",
  "/assets/afisbot.png",
  "/static/css/home.css?v=14",
  "/static/css/dashboard.css?v=2",
  "/static/js/theme.js?v=2"
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(STATIC_ASSETS)).catch(() => {})
  );
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)))
    )
  );
  self.clients.claim();
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);

  // Never intercept or cache live SSE / JSON API endpoints
  if (url.pathname.startsWith("/api/")) return;

  // Network-first for HTML pages so live server state is always fresh
  if (req.mode === "navigate" || (req.headers.get("accept") || "").includes("text/html")) {
    event.respondWith(
      fetch(req).catch(() => caches.match(req))
    );
    return;
  }

  // Cache-first with network fallback for static CSS/JS/icons
  event.respondWith(
    caches.match(req).then((cached) => cached || fetch(req))
  );
});
