/* chat.js — клиент зашифрованного чата v6.
   Зависимости: window.sodium (libsodium), window.io (socket.io). */

(async function () {
  'use strict';
  const CHAT_VERSION = 'v6';
  console.log('[chat] version', CHAT_VERSION);

  if (!window.sodium) {
    document.body.innerHTML =
      '<div style="padding:24px;font-family:system-ui;color:#c00">' +
      '<h2>sodium не загружен</h2>' +
      '<p>Проверьте /static/js/sodium.js (UMD-сборка libsodium).</p></div>';
    return;
  }
  await window.sodium.ready;
  const S = window.sodium;

  const ME = window.CURRENT_USER_ID;
  const ME_NAME = window.CURRENT_USER_NAME || `user#${ME}`;

  // ---------- base64 ----------
  function b64encode(bytes) {
    let bin = '';
    for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
    return btoa(bin);
  }
  function b64decode(s) {
    s = String(s).trim().replace(/-/g, '+').replace(/_/g, '/');
    while (s.length % 4) s += '=';
    const bin = atob(s);
    const out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
    return out;
  }
  const utf8 = s => S.from_string(s);
  const utf8dec = b => S.to_string(b);
  function concat(...arrs) {
    const len = arrs.reduce((s, a) => s + a.length, 0);
    const out = new Uint8Array(len);
    let off = 0;
    for (const a of arrs) { out.set(a, off); off += a.length; }
    return out;
  }

  // ---------- идентичность ----------
  function loadIdentity() {
    try {
      const raw = localStorage.getItem('chat_identity');
      if (raw) {
        const id = JSON.parse(raw);
        if (id && typeof id.pub === 'string' && typeof id.priv === 'string') {
          const pub = b64decode(id.pub);
          const priv = b64decode(id.priv);
          if (pub.length === 32 && priv.length === 32) return id;
        }
      }
    } catch (e) { console.warn('[chat] identity invalid, recreating', e); }
    localStorage.removeItem('chat_identity');
    const kp = S.crypto_box_keypair();
    const id = { pub: b64encode(kp.publicKey), priv: b64encode(kp.privateKey) };
    localStorage.setItem('chat_identity', JSON.stringify(id));
    return id;
  }
  const identity = loadIdentity();
  const myPriv = b64decode(identity.priv);

  // ---------- рэтчет ----------
  const sha512 = (...a) => S.crypto_hash_sha512(concat(...a));
  const msgKey = (c, n) => sha512(c, utf8('msg'), utf8(String(n))).slice(0, 32);
  const nextChain = c => sha512(c, utf8('chain')).slice(0, 32);

  // ---------- состояние ----------
  const keyState = {};
  function state(roomId) {
    if (!keyState[roomId]) keyState[roomId] = { my: null, received: {}, myVersion: 0 };
    return keyState[roomId];
  }
  function getMyState(roomId) {
    const s = state(roomId);
    if (!s.my) {
      const initial = S.randombytes_buf(32);
      s.my = { initialChain: initial, chain: initial.slice(), counter: 0 };
      s.myVersion = 0;
    }
    return s.my;
  }

  // ---------- конверты ----------
  function wrapForRecipient(payloadStr, recipientPubB64) {
    const nonce = S.randombytes_buf(S.crypto_box_NONCEBYTES);
    const box = S.crypto_box_easy(utf8(payloadStr), nonce,
                                  b64decode(recipientPubB64), myPriv);
    return b64encode(concat(nonce, box));
  }
  function unwrap(envelopeB64) {
    const raw = b64decode(envelopeB64);
    const nonce = raw.slice(0, S.crypto_box_NONCEBYTES);
    const box = raw.slice(S.crypto_box_NONCEBYTES);
    return utf8dec(S.crypto_box_open_easy(box, nonce, b64decode(identity.pub), myPriv));
  }

  // ---------- состояние UI ----------
  let currentRoom = null;
  let rooms = [];
  let currentMessages = [];
  let favorites = new Set();
  const pubKeyCache = {};

  // ---------- API ----------
  async function api(path, opts = {}) {
    const token = document.querySelector('meta[name="csrf-token"]');
    const headers = { 'Content-Type': 'application/json' };
    if (token && token.content) headers['X-CSRFToken'] = token.content;
    const r = await fetch(`/chat${path}`, Object.assign(
      { headers, credentials: 'same-origin' }, opts));
    let data = null;
    try { data = await r.json(); }
    catch (e) { throw new Error(`HTTP ${r.status}: сервер вернул не JSON`); }
    if (!r.ok) throw new Error(data && data.error ? data.error : `HTTP ${r.status}`);
    return data;
  }

  // ---------- toast ----------
  function toast(text, kind) {
    const el = document.createElement('div');
    el.className = 'toast ' + (kind || '');
    el.textContent = text;
    document.body.appendChild(el);
    requestAnimationFrame(() => el.classList.add('show'));
    setTimeout(() => {
      el.classList.remove('show');
      setTimeout(() => el.remove(), 250);
    }, 3000);
  }
  window.toast = toast;

  // ---------- socket ----------
  const socket = io({ transports: ['websocket', 'polling'] });

  socket.on('connect', () => {
    console.log('[chat] socket connected', socket.id);
    socket.emit('register_identity', { public_key: identity.pub });
    if (currentRoom) {
      socket.emit('join_room', { room_id: currentRoom });
      requestKeys(currentRoom);
    }
  });
  socket.on('connect_error', e => console.error('[chat] socket:', e.message));

  socket.on('new_message', msg => {
    if (msg.room_id !== currentRoom) return;
    if (msg.sender_id === ME) {
      const i = currentMessages.findIndex(m => m.pending && m.counter === msg.counter);
      if (i >= 0) {
        currentMessages[i] = Object.assign({}, currentMessages[i], msg, { pending: false });
        renderMessages();
        return;
      }
    }
    if (currentMessages.some(m => m.id === msg.id)) return;
    currentMessages.push(msg);
    renderMessages();
  });

  socket.on('message_deleted', ({ message_id }) => {
    currentMessages = currentMessages.filter(m => m.id !== message_id);
    renderMessages();
  });

  socket.on('sender_keys_bundle', ({ room_id, keys }) => {
    const s = state(room_id);
    const map = {};
    let errCount = 0;
    for (const k of keys) {
      try {
        const payload = JSON.parse(unwrap(k.wrapped_payload));
        if (!map[k.sender_id]) map[k.sender_id] = [];
        map[k.sender_id].push({
          version: k.version,
          chain_b64: payload.chain_b64,
          counter: payload.counter,
        });
      } catch (e) { errCount++; }
    }
    s.received = map;
    syncStats.received[room_id] = Object.keys(map).length;
    syncStats.save();
    if (errCount) {
      console.warn(`[chat] ${errCount} конвертов не расшифрованы — ` +
                   `у отправителя мог устареть мой публичный ключ`);
    }
    if (room_id === currentRoom) { renderMessages(); updateSyncLabel(); }
  });

  socket.on('sender_key_available', ({ room_id, sender_id, version }) => {
    if (sender_id === ME) { state(room_id).myVersion = version; return; }
    if (room_id === currentRoom) requestKeys(room_id);
  });

  socket.on('member_added', ({ room_id, user_id }) => {
    if (user_id === ME) {
      loadRooms();
      if (room_id === currentRoom) requestKeys(currentRoom);
      return;
    }
    redistribute(room_id);
  });

  socket.on('member_removed', ({ room_id, user_id }) => {
    if (user_id === ME) {
      if (room_id === currentRoom) showRoom(null);
      loadRooms();
      return;
    }
    if (room_id === currentRoom && membersPanelVisible) renderMembersPanel();
  });

  socket.on('peer_rekeyed', ({ room_id }) => {
    for (const k of Object.keys(pubKeyCache)) delete pubKeyCache[k];
    redistribute(room_id);
    requestKeys(room_id);
  });

  socket.on('room_deleted', ({ room_id }) => {
    if (room_id === currentRoom) showRoom(null);
    loadRooms();
  });

  socket.on('typing', ({ room_id, user_id, username }) => {
    if (room_id !== currentRoom || user_id === ME) return;
    const el = document.getElementById('typing-label');
    if (el) {
      el.textContent = `${username} печатает…`;
      clearTimeout(el._t);
      el._t = setTimeout(() => el.textContent = '', 3000);
    }
  });

  // ---------- ключи ----------
  function requestKeys(roomId) {
    socket.emit('request_sender_keys', { room_id: roomId });
  }

  async function redistribute(roomId) {
    const my = getMyState(roomId);
    const payload = JSON.stringify({
      chain_b64: b64encode(my.initialChain),
      counter: 0,
    });
    const members = await api(`/api/rooms/${roomId}/members`);
    const envs = [];
    const skipped = [];
    for (const m of members) {
      if (m.user_id === ME) continue;
      if (m.role === 'virtual') continue;   // виртуальным не шлём — они не в комнате
      const pub = await getPub(m.user_id);
      let valid = false;
      if (pub) {
        try { valid = b64decode(pub).length === 32; } catch { valid = false; }
      }
      if (!valid) {
        skipped.push(m.username || m.user_id);
        delete pubKeyCache[m.user_id];
        continue;
      }
      envs.push({
        recipient_id: m.user_id,
        wrapped_payload: wrapForRecipient(payload, pub),
      });
    }
    if (skipped.length) {
      console.warn('[chat] пропущены без корректного ключа:', skipped);
    }
    if (!envs.length) return;
    socket.emit('distribute_sender_key', { room_id: roomId, envelopes: envs });
    syncStats.sent[roomId] = (syncStats.sent[roomId] || 0) + envs.length;
    syncStats.save();
    updateSyncLabel();
  }

  async function getPub(userId) {
    if (pubKeyCache[userId]) return pubKeyCache[userId];
    try {
      const r = await api(`/api/identities/${userId}`);
      pubKeyCache[userId] = r.public_key;
      return r.public_key;
    } catch (e) { return null; }
  }

  // ---------- отправка ----------
  function sendMessage(text, fileData) {
    if (!currentRoom) return;
    const my = getMyState(currentRoom);
    const payload = fileData ? { type: 'file', ...fileData } : { type: 'text', text };
    const key = msgKey(my.chain, my.counter);
    const nonce = S.randombytes_buf(S.crypto_secretbox_NONCEBYTES);
    const box = S.crypto_secretbox_easy(utf8(JSON.stringify(payload)), nonce, key);
    const ciphertext = b64encode(concat(nonce, box));

    const msg = {
      id: 'pending_' + Date.now(),
      room_id: currentRoom,
      sender_id: ME,
      sender_username: ME_NAME,
      plaintext: payload,
      counter: my.counter,
      key_version: state(currentRoom).myVersion,
      created_at: new Date().toISOString(),
      pending: true,
    };
    currentMessages.push(msg);
    renderMessages();

    socket.emit('send_message', {
      room_id: currentRoom,
      ciphertext,
      counter: my.counter,
      key_version: msg.key_version,
      message_type: fileData ? 'file' : 'text',
    });
    my.chain = nextChain(my.chain);
    my.counter++;
  }

  // ---------- расшифровка ----------
  function tryDecrypt(m) {
    if (m.sender_id === ME) return null;
    const states = (state(m.room_id).received[m.sender_id]) || [];
    const cands = states
      .filter(st => st.counter <= m.counter)
      .sort((a, b) => b.counter - a.counter);
    for (const st of cands) {
      try {
        let chain = b64decode(st.chain_b64);
        for (let i = st.counter; i < m.counter; i++) chain = nextChain(chain);
        const key = msgKey(chain, m.counter);
        const raw = b64decode(m.ciphertext);
        const nonce = raw.slice(0, S.crypto_secretbox_NONCEBYTES);
        const ct = raw.slice(S.crypto_secretbox_NONCEBYTES);
        const opened = S.crypto_secretbox_open_easy(ct, nonce, key);
        if (!opened) continue;
        return JSON.parse(utf8dec(opened));
      } catch (e) { continue; }
    }
    return null;
  }

  // ---------- синхронизация ----------
  const syncStats = {
    received: JSON.parse(localStorage.getItem('chat_sync_recv') || '{}'),
    sent: JSON.parse(localStorage.getItem('chat_sync_sent') || '{}'),
    save() {
      localStorage.setItem('chat_sync_recv', JSON.stringify(this.received));
      localStorage.setItem('chat_sync_sent', JSON.stringify(this.sent));
    },
  };
  async function doSync() {
    if (!currentRoom) return;
    syncStats.received[currentRoom] = 0;
    syncStats.save();
    updateSyncLabel();
    requestKeys(currentRoom);
    await redistribute(currentRoom);
    toast('Синхронизация ключей запущена', 'ok');
  }
  function updateSyncLabel() {
    const el = document.getElementById('sync-label');
    if (!el) return;
    el.textContent =
      `получено: ${syncStats.received[currentRoom] || 0} / ` +
      `передано: ${syncStats.sent[currentRoom] || 0}`;
  }

  // ---------- файлы ----------
  const MAX_FILE_SIZE = 5 * 1024 * 1024;
  function sendFile(file) {
    if (file.size > MAX_FILE_SIZE) return toast('Файл больше 5 МБ', 'warn');
    const reader = new FileReader();
    reader.onload = () => {
      sendMessage('', {
        name: file.name,
        mime: file.type || 'application/octet-stream',
        size: file.size,
        data_b64: reader.result.split(',')[1],
      });
    };
    reader.readAsDataURL(file);
  }
  window.sendFile = sendFile;

  // ---------- избранное ----------
  async function toggleFavorite(messageId) {
    if (typeof messageId !== 'number') return;
    try {
      if (favorites.has(messageId)) {
        favorites.delete(messageId);
        await api(`/api/favorites/${messageId}`, { method: 'DELETE' });
      } else {
        favorites.add(messageId);
        await api('/api/favorites', { method: 'POST',
          body: JSON.stringify({ message_id: messageId }) });
      }
      renderMessages();
    } catch (e) { toast('Ошибка избранного: ' + e.message, 'error'); }
  }
  async function loadFavorites() {
    try { favorites = new Set(await api('/api/favorites')); }
    catch (e) { favorites = new Set(); }
  }

  // ---------- контакты ----------
  async function loadContacts() {
    try {
      const list = await api('/api/contacts');
      const el = document.getElementById('contacts-list');
      if (!el) return;
      el.innerHTML = list.length
        ? list.map(c => `
          <div class="contact-item" onclick="openDM(${c.user_id})">
            <span class="avatar" style="background:${avatarColor(c.user_id)}">${esc(firstLetter(c.username))}</span>
            <span class="contact-name">${esc(c.username)}
              ${c.has_identity ? '<span class="badge ok">🔑</span>' : '<span class="badge warn">⚠</span>'}
            </span>
            <button class="btn-del-contact" data-uid="${c.user_id}" title="удалить">✕</button>
          </div>`).join('')
        : '<div class="muted" style="padding:8px 16px">Контактов пока нет</div>';
    } catch (e) {
      const el = document.getElementById('contacts-list');
      if (el) el.innerHTML = '<div class="muted">Ошибка загрузки контактов</div>';
    }
  }
  async function addContact(userId) {
    try {
      await api('/api/contacts', { method: 'POST',
        body: JSON.stringify({ user_id: userId }) });
      loadContacts();
    } catch (e) { toast('Не удалось добавить контакт: ' + e.message, 'error'); }
  }
  function addContactPrompt() {
    api('/api/users').then(users => {
      const list = users.map(u => `${u.id}: ${u.username}`).join('\n');
      const id = prompt('ID пользователя:\n' + list);
      if (id) addContact(parseInt(id, 10));
    });
  }
  document.addEventListener('click', e => {
    const btn = e.target.closest('.btn-del-contact');
    if (btn) {
      e.stopPropagation();
      api(`/api/contacts/${btn.dataset.uid}`, { method: 'DELETE' }).then(loadContacts);
    }
  });

  // ---------- утилиты ----------
  function esc(s) {
    const d = document.createElement('div');
    d.textContent = String(s ?? '');
    return d.innerHTML;
  }
  function firstLetter(s) {
    s = String(s || '?').trim();
    return s ? s[0].toUpperCase() : '?';
  }
  function avatarColor(id) {
    const palette = ['#ef4444','#f59e0b','#10b981','#3b82f6',
                     '#8b5cf6','#ec4899','#14b8a6','#f97316'];
    return palette[(Number(id) || 0) % palette.length];
  }

  // ---------- рендер сообщений ----------
  function renderMessages() {
    const box = document.getElementById('messages');
    if (!box) return;
    if (!currentMessages.length) {
      box.innerHTML = '<div class="empty-chat">Выберите чат слева</div>';
      return;
    }
    box.innerHTML = currentMessages.map(m => {
      const plain = m.plaintext || tryDecrypt(m);
      const mine = m.sender_id === ME;
      const starred = favorites.has(m.id);
      let body;
      if (plain && plain.type === 'file') {
        const blob = new Blob([b64decode(plain.data_b64)], { type: plain.mime });
        const url = URL.createObjectURL(blob);
        body = `<a class="file-link" href="${url}" download="${esc(plain.name)}">📎 ${esc(plain.name)} <span class="muted">(${Math.ceil(plain.size/1024)} КБ)</span></a>`;
      } else if (plain) {
        body = esc(plain.text);
      } else {
        body = '<i class="muted">🔒 не удалось расшифровать — нажмите «Синхронизация»</i>';
      }
      return `
        <div class="msg ${mine ? 'mine' : ''}">
          <span class="avatar" style="background:${avatarColor(m.sender_id)}">${esc(firstLetter(mine ? 'Я' : (m.sender_username || m.sender_id)))}</span>
          <div class="msg-body">
            <div class="msg-head">
              <b>${esc(mine ? 'Вы' : (m.sender_username || m.sender_id))}</b>
              <span class="muted">${(m.created_at || '').slice(11, 16)}</span>
              ${m.pending ? '<span class="muted">⏳</span>' : ''}
            </div>
            <div class="msg-text">${body}</div>
            ${!m.pending ? `
              <div class="msg-actions">
                <button class="msg-btn ${starred ? 'on' : ''}" title="избранное"
                  onclick="toggleFavorite(${typeof m.id === 'number' ? m.id : -1})">★</button>
                ${mine ? `<button class="msg-btn del" title="удалить"
                  onclick="deleteOwn(${JSON.stringify(m.id)})">✕</button>` : ''}
              </div>` : ''}
          </div>
        </div>`;
    }).join('');
    box.scrollTop = box.scrollHeight;
  }

  function deleteOwn(id) {
    if (!confirm('Удалить это сообщение?')) return;
    if (String(id).startsWith('pending_')) {
      currentMessages = currentMessages.filter(m => m.id !== id);
      renderMessages();
      return;
    }
    socket.emit('delete_message', { message_id: id });
  }

  // ---------- комнаты ----------
  async function loadRooms() {
    try { rooms = await api('/api/rooms'); }
    catch (e) { console.error('loadRooms:', e); return; }
    const el = document.getElementById('rooms-list');
    if (!el) return;
    el.innerHTML = rooms.length ? rooms.map(r => `
      <div class="room-item ${r.id === currentRoom ? 'active' : ''}">
        <span class="room-name" onclick="openRoom(${r.id})">
          ${r.is_group ? '👥' : '💬'} ${esc(r.name)}${r.is_private ? ' 🔒' : ''}
        </span>
        <span class="room-actions">
          <button class="btn-leave" title="выйти" onclick="leaveRoom(${r.id})">⎋</button>
          <button class="btn-delete" title="удалить" onclick="deleteRoom(${r.id})">🗑</button>
        </span>
      </div>`).join('') : '<div class="muted" style="padding:12px 16px">Чатов пока нет</div>';
  }

  async function openRoom(roomId) {
    const room = rooms.find(r => r.id === roomId);
    currentRoom = roomId;
    document.getElementById('chat-title').textContent = room ? room.name : '';
    currentMessages = [];
    socket.emit('join_room', { room_id: roomId });
    loadRooms();
    try {
      currentMessages = await api(`/api/rooms/${roomId}/messages`);
    } catch (e) { toast('Не удалось загрузить историю: ' + e.message, 'error'); }
    await loadFavorites();
    requestKeys(roomId);
    await redistribute(roomId);
    renderMessages();
    updateSyncLabel();
  }

  function showRoom(id) {
    currentRoom = id;
    currentMessages = [];
    document.getElementById('chat-title').textContent = '';
    renderMessages();
    loadRooms();
  }

  // ---------- создание комнаты (упрощённое) ----------
  async function openCreateRoomDialog() {
    const name = prompt('Название чата:');
    if (!name) return;
    const isPrivate = confirm(
      'Сделать чат приватным?\n' +
      'ОК — приватный (видят только участники)\n' +
      'Отмена — публичный (видят все в организации)');
    try {
      const body = { name, is_private: isPrivate };
      const m = document.cookie.match(/(?:^|;\s*)current_org_id=([^;]+)/);
      if (m) {
        const v = decodeURIComponent(m[1]);
        if (v && v !== 'all') body.organization_id = Number(v);
      }
      const r = await api('/api/rooms', {
        method: 'POST', body: JSON.stringify(body),
      });
      await loadRooms();
      await openRoom(r.id);
      toast('Чат создан. Откройте «👥 участники», чтобы добавить людей.', 'ok');
    } catch (e) {
      alert('Не удалось создать чат: ' + e.message);
    }
  }

  // ---------- модалка «добавить участников» ----------
  let addMemberList = [];

  async function openAddMemberDialog() {
    if (!currentRoom) return;
    const overlay = document.getElementById('add-member-overlay');
    if (!overlay) return toast('Модалка не найдена в разметке', 'error');

    document.getElementById('add-member-search').value = '';
    document.getElementById('add-member-list').innerHTML =
      '<div class="muted">Загрузка…</div>';
    overlay.style.display = 'flex';

    try {
      addMemberList = await api(`/api/users?room_id=${currentRoom}`);
      renderAddMemberList('');
    } catch (e) {
      document.getElementById('add-member-list').innerHTML =
        `<div class="muted">Ошибка: ${esc(e.message)}</div>`;
    }
  }

  function renderAddMemberList(query) {
    const list = document.getElementById('add-member-list');
    const q = String(query || '').toLowerCase().trim();

    let filtered = addMemberList;
    if (q) {
      filtered = addMemberList.filter(u =>
        (u.username || '').toLowerCase().includes(q) ||
        (u.organization_name || '').toLowerCase().includes(q)
      );
    }

    if (!filtered.length) {
      list.innerHTML = '<div class="muted" style="padding:12px">' +
                       (q ? 'Никого не найдено' : 'Нет доступных пользователей') +
                       '</div>';
      return;
    }

    // Группировка по организации
    const byOrg = {};
    for (const u of filtered) {
      const key = u.organization_name || 'Без организации';
      (byOrg[key] ||= []).push(u);
    }

    list.innerHTML = Object.keys(byOrg).sort().map(orgName => `
      <div class="org-group">
        <div class="org-label">${esc(orgName)}</div>
        ${byOrg[orgName].map(u => `
          <div class="user-row">
            <span class="avatar" style="background:${avatarColor(u.id)}">${esc(firstLetter(u.username))}</span>
            <span class="user-name">${esc(u.username)}</span>
            ${u.has_identity ? '<span class="badge ok" title="есть ключ">🔑</span>'
                             : '<span class="badge warn" title="нет ключа — пользователь ещё не открывал чат">⚠</span>'}
            <button class="btn-add-user" data-uid="${u.id}">добавить</button>
          </div>`).join('')}
      </div>`).join('');
  }

  function closeAddMemberDialog() {
    const overlay = document.getElementById('add-member-overlay');
    if (overlay) overlay.style.display = 'none';
  }

  async function addMemberById(userId) {
    try {
      const r = await api(`/api/rooms/${currentRoom}/members`, {
        method: 'POST', body: JSON.stringify({ user_id: userId }),
      });
      if (r && r.ok === false) {
        toast(r.message || 'Не добавлен', 'warn');
        return;
      }
      addMemberList = addMemberList.filter(u => u.id !== userId);
      renderAddMemberList(document.getElementById('add-member-search').value);
      await redistribute(currentRoom);
      if (membersPanelVisible) await renderMembersPanel();
      toast('Участник добавлен', 'ok');
    } catch (e) {
      toast('Ошибка добавления: ' + e.message, 'error');
    }
  }

  // ---------- DM ----------
  async function openDM(userId) {
    try {
      const r = await api(`/api/dm/${userId}`, { method: 'POST' });
      await loadRooms();
      await openRoom(r.id);
    } catch (e) { toast('Не удалось открыть личный чат: ' + e.message, 'error'); }
  }

  // ---------- удаление / выход ----------
  async function deleteRoom(roomId) {
    const room = rooms.find(r => r.id === roomId);
    if (!confirm(`Удалить чат «${room ? room.name : roomId}»?\n` +
                 'Сообщения и ключи будут удалены безвозвратно.')) return;
    try {
      await api(`/api/rooms/${roomId}`, { method: 'DELETE' });
      if (currentRoom === roomId) showRoom(null);
      loadRooms();
    } catch (e) { toast('Не удалось удалить чат: ' + e.message, 'error'); }
  }
  async function leaveRoom(roomId) {
    if (!confirm('Выйти из этого чата?')) return;
    try {
      await api(`/api/rooms/${roomId}/leave`, { method: 'POST' });
      if (currentRoom === roomId) showRoom(null);
      loadRooms();
    } catch (e) { toast('Не удалось выйти: ' + e.message, 'error'); }
  }

  // ---------- панель участников ----------
  let membersPanelVisible = false;

  function toggleMembersPanel() {
    membersPanelVisible = !membersPanelVisible;
    const el = document.getElementById('members-panel');
    if (!el) return;
    if (membersPanelVisible) {
      if (!currentRoom) { el.style.display = 'none'; return; }
      renderMembersPanel();
    } else {
      el.style.display = 'none';
    }
  }

  async function renderMembersPanel() {
    const el = document.getElementById('members-panel');
    if (!el) return;
    el.style.display = 'block';
    el.innerHTML = '<div class="muted">Загрузка…</div>';
    try {
      const members = await api(`/api/rooms/${currentRoom}/members`);
      const explicit = members.filter(m => m.role !== 'virtual');
      const virtual = members.filter(m => m.role === 'virtual');
      const amOwner = explicit.some(
        m => m.user_id === ME && (m.role === 'owner' || m.role === 'moderator'));
      el.innerHTML = `
        <b>Участники (${explicit.length})</b>
        ${explicit.map(m => `
          <div class="member-item">
            <span class="avatar" style="background:${avatarColor(m.user_id)}">${esc(firstLetter(m.username))}</span>
            <span>${esc(m.username)}${m.role === 'owner' ? ' <b class="badge ok">владелец</b>' : ''}</span>
            ${amOwner && m.role !== 'owner'
              ? `<button class="btn-kick" data-uid="${m.user_id}" title="удалить из чата">✕</button>` : ''}
          </div>`).join('')}
        ${virtual.length ? `
          <div class="muted" style="margin-top:10px">Доступ через организацию:</div>
          ${virtual.map(m => `
            <div class="member-item">
              <span class="avatar" style="background:${avatarColor(m.user_id)}">${esc(firstLetter(m.username))}</span>
              <span>${esc(m.username)}</span>
              <button class="btn-add-here" data-uid="${m.user_id}" title="добавить в чат">＋</button>
            </div>`).join('')}` : ''}
        ${amOwner ? `<button class="btn-add" onclick="openAddMemberDialog()">＋ добавить участника</button>` : ''}
      `;
    } catch (e) {
      el.innerHTML = `<div class="muted">Ошибка: ${esc(e.message)}</div>`;
    }
  }

  // делегирование кликов по панели
  document.addEventListener('click', async e => {
    const kick = e.target.closest('.btn-kick');
    if (kick) {
      e.stopPropagation();
      try {
        await api(`/api/rooms/${currentRoom}/members/${kick.dataset.uid}`,
                  { method: 'DELETE' });
        await renderMembersPanel();
      } catch (err) { toast('Не удалось удалить: ' + err.message, 'error'); }
      return;
    }
    const addHere = e.target.closest('.btn-add-here');
    if (addHere) {
      e.stopPropagation();
      try {
        await api(`/api/rooms/${currentRoom}/members`, {
          method: 'POST',
          body: JSON.stringify({ user_id: parseInt(addHere.dataset.uid, 10) }),
        });
        await renderMembersPanel();
        await redistribute(currentRoom);
      } catch (err) { toast('Не удалось добавить: ' + err.message, 'error'); }
    }
    const addUser = e.target.closest('.btn-add-user');
    if (addUser) {
      e.stopPropagation();
      addMemberById(parseInt(addUser.dataset.uid, 10));
    }
  });

  // ---------- экспорт в window ----------
  Object.assign(window, {
    loadRooms, loadContacts, openRoom, openDM,
    openCreateRoomDialog,
    openAddMemberDialog, closeAddMemberDialog, addMemberById,
    deleteRoom, leaveRoom, toggleFavorite, deleteOwn,
    toggleMembersPanel, doSync, addContactPrompt,
    sendFromInput: function () {
      const inp = document.getElementById('msg-input');
      const text = inp.value.trim();
      if (!text) return;
      sendMessage(text, null);
      inp.value = '';
      socket.emit('typing', { room_id: currentRoom, stop: true });
    },
  });

  // поиск в модалке
  const searchInput = document.getElementById('add-member-search');
  if (searchInput) {
    searchInput.addEventListener('input', e =>
      renderAddMemberList(e.target.value));
  }

  // индикатор «печатает»
  let typingTimer = null;
  document.addEventListener('input', e => {
    if (e.target.id !== 'msg-input' || !currentRoom) return;
    if (typingTimer) return;
    socket.emit('typing', { room_id: currentRoom });
    typingTimer = setTimeout(() => typingTimer = null, 1500);
  });

  // старт
  loadRooms();
  loadContacts();
  console.log('[chat] ready');
})();