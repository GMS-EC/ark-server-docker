// Service Worker para ARK Server Manager (PWA) — versión automática desde ?v=<CHANGELOG.md>
const SW_VERSION = (() => {
  try {
    return new URL(self.location.href).searchParams.get('v') || '2.3.0';
  } catch (_) {
    return '2.3.0';
  }
})();
const CACHE_NAME = `ark-manager-cache-v${SW_VERSION}`;

const STATIC_ASSETS = [
  '/static/css/style.css',
  '/static/img/logo-ark.svg',
  '/static/manifest.json',
  '/static/js/i18n.js',
  '/static/js/i18n-ext/i18n-core.js',
  '/static/js/i18n-ext/i18n-tabs.js',
  '/static/js/app.js',
  '/static/js/hub.js',
  '/static/js/logs.js',
  '/static/js/console.js',
  '/static/js/metrics.js',
  '/static/js/players.js',
  '/static/js/tasks.js',
  '/static/js/backups.js',
  '/static/js/webhooks.js',
  '/static/js/mods.js',
  '/static/js/settings.js',
  '/static/js/installer.js',
  '/static/js/files.js',
  '/static/js/users.js',
  '/static/js/monitor.js',
  '/static/js/notifications.js'
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then((cache) => cache.addAll(STATIC_ASSETS))
      .catch(() => {})
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) => {
      return Promise.all(
        keys
          .filter((key) => key !== CACHE_NAME)
          .map((key) => caches.delete(key))
      );
    }).then(() => self.clients.claim())
  );
});

// Network-only para APIs, WebSockets y activos dinámicos con query string
self.addEventListener('fetch', (event) => {
  // Dejar pasar directamente todas las peticiones a la red para que no se congele el código
  return;
});
