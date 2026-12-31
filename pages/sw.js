self.addEventListener('install', event => event.waitUntil(self.skipWaiting()));

self.addEventListener('activate', event => {
  event.waitUntil((async () => {
    const scope = new URL(self.registration.scope);
    for (const key of await caches.keys()) {
      if (!key.startsWith('nostradamus-')) continue;
      const cache = await caches.open(key);
      for (const request of await cache.keys()) {
        if (request.url.startsWith(scope.href)) await cache.delete(request);
      }
    }
    await self.registration.unregister();
  })());
});
