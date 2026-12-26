(() => {
  'use strict';
  const root = document.getElementById('support-chat');
  if (!root) return;
  const queue = document.getElementById('support-queue');
  const messages = document.getElementById('support-messages');
  const status = document.getElementById('support-status');
  const note = document.getElementById('support-update-note');
  let version = root.dataset.version || '';
  let busy = false;
  let unread = root.dataset.unread === '1';
  let lastRead = '';
  let lastQueue = null;
  function nearBottom() { return !messages || messages.scrollHeight - messages.scrollTop - messages.clientHeight < 80; }
  function scrollBottom() { if (messages) messages.scrollTop = messages.scrollHeight; }
  async function markRead() {
    if (!root.dataset.read || !version || !unread || lastRead === version || document.hidden || !nearBottom()) return;
    const seen = version;
    try {
      const res = await fetch(root.dataset.read, {method:'POST', credentials:'same-origin', body:new URLSearchParams({action:'read', csrf_token:root.dataset.csrf, version:seen})});
      if (res.ok) { lastRead = seen; if (version === seen) unread = false; }
    } catch (_) { /* Retry on the next update. */ }
  }
  async function refresh() {
    if (busy || document.hidden) return;
    busy = true;
    try {
      const url = new URL(root.dataset.feed, location.origin);
      if (version) url.searchParams.set('version', version);
      const response = await fetch(url, {credentials:'same-origin', cache:'no-store', headers:{Accept:'application/json'}});
      if (!response.ok) throw new Error('unavailable');
      const data = await response.json();
      if (lastQueue !== data.queue) { queue.innerHTML = data.queue; lastQueue = data.queue; }
      if (status && typeof data.status === 'string') status.innerHTML = data.status;
      const bottom = nearBottom();
      if (messages && typeof data.messages === 'string') {
        const previous = messages.scrollTop;
        messages.innerHTML = data.messages;
        if (bottom) scrollBottom(); else messages.scrollTop = previous;
      }
      if (data.version !== undefined) version = String(data.version);
      unread = Boolean(data.unread);
      for (const [action, flag] of [['send','can_send'],['claim','can_claim'],['resolve','can_resolve'],['confirm','can_confirm']]) {
        const el = root.querySelector(`[data-control="${action}"]`);
        if (el) el.hidden = !data[flag];
      }
      // Do not silently advance the version of a resolution already being typed.
      for (const el of root.querySelectorAll('[data-version-field]')) {
        const form = el.closest('form');
        if (!form.querySelector('textarea')?.value.trim()) el.value = version;
      }
      if (note) note.textContent = '';
      await markRead();
    } catch (_) { if (note) note.textContent = 'Не удалось обновить чат. Повторим автоматически.'; }
    finally { busy = false; }
  }
  scrollBottom();
  markRead();
  if (messages) messages.addEventListener('scroll', markRead, {passive:true});
  document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });
  setInterval(refresh, 4000);
})();
