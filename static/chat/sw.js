// Retire pre-v6 workers that cached authenticated pages on shared devices.
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', event => event.waitUntil((async () => {
  for (const key of await caches.keys()) if (/^chat-v\d+$/.test(key)) await caches.delete(key);
  await self.registration.unregister();
})()));
