/* One live chat socket and one audio coordinator per authenticated page.
 * Notification metadata is server-authorized; no decrypted content is loaded.
 */
(() => {
  'use strict';
  const box = document.getElementById('global-chat-alerts');
  if (!box || !window.io || window.chatAlertSocket) return;
  const account = Number(box.dataset.accountId);
  if (!Number.isSafeInteger(account) || account <= 0) return;
  const socket = window.chatAlertSocket = window.io({transports:['websocket','polling']});
  const audio = new Audio(box.dataset.alertSound);
  audio.preload = 'auto';
  let unlocked = false, unlocking = false, hideTimer;
  const soundKey = 'chat.sound.' + account;
  const seenKey = 'chat.alert.played.' + account;
  const tabId = String(Date.now()) + '-' + Math.random().toString(36).slice(2);
  const localSeen = new Set();
  const validId = n => Number.isSafeInteger(n) && n > 0;
  const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
  const roomEnabled = id => {
    try { return (JSON.parse(localStorage.getItem(soundKey) || '{}') || {})[id] !== false; }
    catch (_) { return true; }
  };
  async function unlock() {
    if (unlocked || unlocking) return;
    unlocking = true;
    try {
      audio.muted = true;
      await audio.play();
      audio.pause(); audio.currentTime = 0;
      unlocked = true;
    } catch (_) { /* Browser requires a fresh interaction. */ }
    finally { audio.muted = false; unlocking = false; }
  }
  document.addEventListener('pointerdown', unlock);
  document.addEventListener('keydown', unlock);
  function readSeen() {
    const value = JSON.parse(localStorage.getItem(seenKey) || '{}');
    const cutoff = Date.now() - 10 * 60 * 1000;
    return Object.fromEntries(Object.entries(value || {}).filter(([,at]) => typeof at === 'number' && at > cutoff).slice(-255));
  }
  async function play(id, room) {
    if (!socket.connected || localSeen.has(id) || !roomEnabled(room)) return;
    // Foreground, interacted-with pages win over background tabs; a tab not
    // yet allowed to play can still show the clickable visual notification.
    if (document.hidden || !document.hasFocus()) await wait(180);
    if (!unlocked) await wait(250);
    const attempt = async () => {
      if (!socket.connected || !roomEnabled(room) || localSeen.has(id)) return;
      let seen;
      try { seen = readSeen(); if (seen[id]) return; }
      catch (_) { if (!document.hasFocus()) return; }
      try {
        audio.muted = false;
        audio.pause(); audio.currentTime = 0;
        await audio.play();
        unlocked = true; localSeen.add(id);
        if (localSeen.size > 256) localSeen.delete(localSeen.values().next().value);
        if (seen) { seen[id] = Date.now(); localStorage.setItem(seenKey, JSON.stringify(seen)); }
      } catch (_) { /* An eligible activated tab may still handle it. */ }
    };
    if (navigator.locks?.request) {
      // Web Locks serialize across all same-origin tabs, including the chat.
      await navigator.locks.request(seenKey, attempt);
    } else {
      // Older browsers: short per-message contention window. Storage failure
      // falls back to the focused page only.
      const claimKey = seenKey + '.claim.' + id;
      try {
        if (readSeen()[id]) return;
        localStorage.setItem(claimKey, tabId);
        await wait(80);
        if (localStorage.getItem(claimKey) !== tabId) return;
        try { await attempt(); }
        finally { if (localStorage.getItem(claimKey) === tabId) localStorage.removeItem(claimKey); }
      } catch (_) { if (document.hasFocus()) await attempt(); }
    }
  }
  const link = document.getElementById('global-chat-alert-link');
  const dismiss = () => { clearTimeout(hideTimer); box.hidden = true; };
  document.getElementById('global-chat-alert-close').addEventListener('click', dismiss);
  socket.on('chat_notice', notice => {
    if (notice?.account_id !== account || !validId(notice.room_id) || !validId(notice.message_id)
        || !roomEnabled(notice.room_id)) return;
    link.href = '/chat/?room=' + notice.room_id + '&account=' + account;
    box.hidden = false;
    clearTimeout(hideTimer); hideTimer = setTimeout(dismiss, 10000);
    void play(notice.message_id, notice.room_id).catch(() => {});
  });
  socket.on('disconnect', dismiss);
  navigator.serviceWorker?.addEventListener('message', async event => {
    const data = event.data;
    if (data?.type !== 'chat-live-audio-status' || data.account_id !== account
        || !validId(data.message_id) || !event.ports?.[0]) return;
    const port = event.ports[0];
    const played = () => {
      if (localSeen.has(data.message_id)) return true;
      try { return Boolean(readSeen()[data.message_id]); } catch (_) { return false; }
    };
    // Let an active/background tab finish its short election and playback.
    if (!played()) await wait(550);
    try { port.postMessage(played()); } finally { port.close(); }
  });
})();
