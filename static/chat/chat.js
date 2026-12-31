/* chat.js — клиент зашифрованного чата v7.
   Зависимости: window.sodium (libsodium), window.io (socket.io).
   Оба грузятся с локального сервера. */

(async function () {
  'use strict';
  const CHAT_VERSION = 'v12';
  console.log('[chat] version', CHAT_VERSION);

  // ---------- ждём sodium ----------
  if (!window.sodium) {
    document.body.innerHTML =
      '<div data-ui="padding-24px-font-family-system-ui-color-c00">' +
      '<h2>sodium не загружен</h2>' +
      '<p>Проверьте /static/js/sodium.js (UMD-сборка libsodium).</p></div>';
    return;
  }
  await window.sodium.ready;
  const S = window.sodium;
  console.log('[chat] sodium', S.SODIUM_LIBRARY_VERSION_MAJOR + '.' +
              S.SODIUM_LIBRARY_VERSION_MINOR);

  const ME = window.CURRENT_USER_ID;
  const socket = window.chatAlertSocket || (window.io ? window.io({transports: ['websocket', 'polling']}) : null);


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

  let currentRoom = null, rooms = [], currentMessages = [], favorites = new Set();
  let communitiesCache = [];
  const roomPreviews = new Map();
  let roomFilter = 'all';
  let lastRoomMarkup = null;
  let identity, myPriv, legacy = [], sequence = 0;
  const slot = 'chat.identity.' + ME;
  const soundSettingsKey = 'chat.sound.' + ME;
  const getSoundSettings = () => { try { return JSON.parse(localStorage.getItem(soundSettingsKey) || '{}') || {}; } catch (_) { return {}; } };
  const roomColorsKey = 'chat.colors.' + ME;
  const roomColors = (() => { try { return JSON.parse(localStorage.getItem(roomColorsKey) || '{}'); } catch (_) { return {}; } })();
  for (const [roomId, storedColors] of Object.entries(roomColors)) {
    if (!storedColors || typeof storedColors !== 'object') { delete roomColors[roomId]; continue; }
    const colors = {...storedColors};
    for (const key of ['text', 'background']) {
      if (colors[key] && !/^#[0-9a-f]{6}$/i.test(colors[key])) delete colors[key];
    }
    if (!colors.text && !colors.background) delete roomColors[roomId];
    else roomColors[roomId] = colors;
  }
  const colorPresets = [
    {name:'По умолчанию', text:'', background:''},
    {name:'Лавандовый', text:'#4c1d95', background:'#ede9fe'},
    {name:'Мятный', text:'#065f46', background:'#d1fae5'},
    {name:'Персиковый', text:'#9a3412', background:'#ffedd5'},
    {name:'Голубой', text:'#075985', background:'#e0f2fe'},
    {name:'Розовый', text:'#9d174d', background:'#fce7f3'},
    {name:'Солнечный', text:'#713f12', background:'#fef3c7'},
  ];
  const soundEnabled = roomId => getSoundSettings()[roomId] !== false;
  const status = text => document.getElementById('sync-label').textContent = text;
  const createKeyButton = document.getElementById('create-device-key');
  // ---------- API ----------
  async function api(path, opts = {}) {
    const token = document.querySelector('meta[name="csrf-token"]');
    const headers = { 'Content-Type': 'application/json', 'X-Chat-User': String(ME) };
    if (token && token.content) headers['X-CSRFToken'] = token.content;
    const r = await fetch(`/chat${path}`, Object.assign(
      { headers, credentials: 'same-origin' }, opts));
    let data = null;
    try { data = await r.json(); }
    catch (e) {
      throw Object.assign(new Error(`HTTP ${r.status}: запрос не выполнен`), {status:r.status});
    }
    if (!r.ok) throw Object.assign(new Error(data?.error || `HTTP ${r.status}`), {status:r.status});
    return data;
  }

  function checkKey(id) {
    return id && b64encode(S.crypto_scalarmult_base(b64decode(id.priv))) === id.pub;
  }
  function offerNewDeviceKey(message) {
    status(message);
    createKeyButton.hidden = false;
    createKeyButton.textContent = 'Сгенерировать ключ';
    createKeyButton.onclick = async () => {
      if (createKeyButton.disabled) return;
      createKeyButton.disabled = true;
      try {
        if (!window.isSecureContext || !crypto.subtle) throw Error('Для безопасной генерации ключа откройте сайт по HTTPS (localhost допустим).');
        const remote = await api('/api/me/key');
        const replacing = Boolean(remote.public_key);
        if (replacing && !confirm('У аккаунта уже есть ключ, но его закрытая часть не найдена. Если продолжить, старые сообщения на этом аккаунте станут недоступны. Создать новый ключ для дальнейшей переписки?')) return;
        if (!confirm('Ключ чата будет сохранён на сервере в зашифрованном виде для автоматического подключения устройств. Оператор с доступом и к базе, и к CHAT_KEY_ENCRYPTION_KEY может восстановить его и прочитать историю. После создания экспортируйте резервную копию ключа и храните файл и пароль отдельно. Продолжить?')) return;
        const pair = S.crypto_box_keypair();
        const id = {pub:b64encode(pair.publicKey), priv:b64encode(pair.privateKey)};
        await api('/api/me/key', {method:'POST', body:JSON.stringify({public_key:id.pub, private_key:id.priv, replace_existing:replacing})});
        localStorage.setItem(slot, JSON.stringify(id));
        identity=id; myPriv=b64decode(id.priv);
        await draftSync.start();
        createKeyButton.hidden=true;
        status(replacing ? 'Создан новый ключ. Старая история не расшифруется; можно отправлять новые сообщения.' : 'Ключ создан на этом ПК. Можно отправлять сообщения.');
        updateComposer();
        await Promise.all([loadRooms(), loadContacts()]);
      } catch (e) {
        status('Не удалось создать ключ: '+e.message);
      } finally {
        createKeyButton.disabled=false;
      }
    };
  }
  const pairing = window.setupChatPairing({S, me:ME, api, encode:b64encode, decode:b64decode, status});
  async function initIdentity() {
    const remote = await api('/api/me/key');
    const public_key = remote.public_key;
    function readKey(name) {
      try { const k=JSON.parse(localStorage.getItem(name)); return checkKey(k) ? k : null; }
      catch {return null;}
    }
    let id = readKey(slot);
    if (!id && public_key) {
      const old = readKey('chat_identity');
      if (old?.pub === public_key && checkKey(old)) id=old;
    }
    if (!id && public_key && remote.private_key) {
      const restored={pub:public_key,priv:remote.private_key};
      if(checkKey(restored)) id=restored;
    }
    if (!id || !checkKey(id) || (public_key && public_key !== id.pub)) {
      offerNewDeviceKey(public_key
        ? 'Закрытый ключ не найден на этом устройстве, и серверная копия отсутствует. Для старой истории восстановите ключ из резервной копии; либо сгенерируйте новый для дальнейшей переписки.'
        : 'Чат доступен. Для отправки сообщений сначала сгенерируйте ключ.');
      return;
    }
    await api('/api/me/key', {method:'POST', body:JSON.stringify({public_key:id.pub, private_key:id.priv})});
    localStorage.setItem(slot,JSON.stringify(id)); identity=id; myPriv=b64decode(id.priv);
    pairing.trusted(id);
    createKeyButton.hidden=true;
    status('Ключ готов. Сохраните зашифрованную резервную копию.');
  }
  // Password-protected portable backup. Separately, the server stores a Fernet-encrypted
  // copy for automatic device recovery; this is not secrecy from an operator with the vault key.
  async function backupKey(password,salt) {
    const material=await crypto.subtle.importKey('raw',utf8(password),'PBKDF2',false,['deriveKey']);
    return crypto.subtle.deriveKey({name:'PBKDF2',hash:'SHA-256',salt,iterations:600000},material,
      {name:'AES-GCM',length:256},false,['encrypt','decrypt']);
  }
  // Backup is an explicit manual action, never a side effect of login,
  // key recovery, refresh, draft sync, notifications or scripted click events.
  const backupButton=document.getElementById('backup');
  const backupStatus=document.getElementById('backup-status');
  const backupMarker='chat.backup.requested.'+ME;
  let backupBusy=false, lastBackupPub=null;
  function requestedBackup(pub){
    if(lastBackupPub===pub)return true;
    try{return localStorage.getItem(backupMarker)===pub;}catch(_){return false;}
  }
  backupButton.addEventListener('click',async event=>{
    if(!event.isTrusted || backupBusy)return;
    backupBusy=true; backupButton.disabled=true;
    try {
      if(!identity)throw Error('На этом устройстве нет ключа');
      if(!window.isSecureContext || !crypto.subtle)throw Error('Для экспорта ключа откройте сайт по HTTPS.');
      const snapshot={pub:identity.pub,priv:identity.priv};
      if(requestedBackup(snapshot.pub) && !confirm('Резервная копия этого ключа уже запрашивалась в этом браузере. Создать ещё один файл?'))return;
      const pw=prompt('Задайте пароль не короче 12 символов. Сохраните файл в защищённом месте, а пароль — отдельно.');
      if(!pw)return; if(pw.length<12)throw Error('Пароль слишком короткий');
      const salt=S.randombytes_buf(16),iv=S.randombytes_buf(12);
      const data=await crypto.subtle.encrypt({name:'AES-GCM',iv},await backupKey(pw,salt),utf8(JSON.stringify(snapshot)));
      if(identity?.pub!==snapshot.pub)throw Error('Ключ изменился во время экспорта. Запросите экспорт новой копии.');
      const a=document.createElement('a'); a.download=`chat-key-${ME}.json`;
      const url=URL.createObjectURL(new Blob([JSON.stringify({v:1,salt:b64encode(salt),iv:b64encode(iv),data:b64encode(new Uint8Array(data))})],{type:'application/json'}));
      a.href=url;
      try{a.click();}finally{setTimeout(()=>URL.revokeObjectURL(url),30000);}
      // Only a public key is stored here, never a password or exported private key.
      // Browsers need not disclose whether the user accepted/saved a download.
      lastBackupPub=snapshot.pub;
      try{localStorage.setItem(backupMarker,snapshot.pub);}catch(_){}
      if(backupStatus)backupStatus.textContent='Скачивание запрошено. Проверьте, что файл сохранён в защищённом месте.';
    }catch(e){alert(e.message);}
    finally{backupBusy=false;backupButton.disabled=false;}
  });
  document.getElementById('restore').onchange=async e=>{
    try{
      const file=e.target.files[0]; if(!file || file.size>4096)throw Error('Неверный файл ключа');
      const obj=JSON.parse(await file.text()); if(obj.v!==1)throw Error('Неизвестный формат');
      const pw=prompt('Пароль резервной копии'); if(!pw)return;
      const data=await crypto.subtle.decrypt({name:'AES-GCM',iv:b64decode(obj.iv)},await backupKey(pw,b64decode(obj.salt)),b64decode(obj.data));
      const id=JSON.parse(utf8dec(new Uint8Array(data))); const {public_key}=await api('/api/me/key');
      if(!checkKey(id)||id.pub!==public_key) throw Error('Ключ не принадлежит текущему аккаунту');
      localStorage.setItem(slot,JSON.stringify(id)); location.reload();
    }catch(err){alert('Импорт не выполнен: '+err.message);}finally{e.target.value='';}
  };
  async function send(rid,plain,broadcast=null) {
    if(!rid) throw Error('Сначала откройте чат в списке.');
    if(!identity) throw Error('Нажмите «Сгенерировать ключ», чтобы начать отправлять сообщения.');
    const members=await api(`/api/rooms/${rid}/members`), keys={}, envelopes={};
    if(broadcast && (members.length!==2 || !members.some(m=>m.user_id===ME && m.public_key===identity.pub) || !members.some(m=>m.user_id===broadcast.peer_id && m.public_key))) throw Error('Состав личного диалога изменился');
    const key=S.randombytes_buf(32), nonce=S.randombytes_buf(24);
    for(const m of members){
      if(!m.public_key)continue;
      keys[m.user_id]=m.public_key; const n=S.randombytes_buf(24);
      envelopes[m.user_id]=b64encode(concat(n,S.crypto_box_easy(key,n,b64decode(m.public_key),myPriv)));
    }
    const content=utf8(JSON.stringify({...plain,room_id:rid,sender_id:ME}));
    await api(`/api/rooms/${rid}/messages`,{method:'POST',body:JSON.stringify({keys,envelopes,...(broadcast?{broadcast}:{}),...(plain.type==='poll'?{poll_option_ids:plain.poll.options.map(option=>option.id)}:{}),
      ciphertext:b64encode(concat(nonce,S.crypto_secretbox_easy(content,nonce,key))),message_type:plain.type,...(plain.type==='poll'?{poll_multiple_choice:Boolean(plain.poll.multiple_choice)}:{})})});
    if(!broadcast)await refresh();
  }
  async function sendPoll(rid, poll) {
    await send(rid, {type:'poll', poll});
  }
  async function encryptForRoom(rid, plain) {
    if (!identity) throw Error('Для редактирования нужен ключ чата.');
    const members = await api(`/api/rooms/${rid}/members`), keys = {}, envelopes = {};
    const key = S.randombytes_buf(32), messageNonce = S.randombytes_buf(24);
    const ciphertext = b64encode(concat(messageNonce, S.crypto_secretbox_easy(utf8(JSON.stringify({...plain, room_id:rid, sender_id:ME})), messageNonce, key)));
    for (const member of members) {
      if (!member.public_key) continue;
      keys[member.user_id] = member.public_key;
      const nonce = S.randombytes_buf(24);
      envelopes[member.user_id] = b64encode(concat(nonce, S.crypto_box_easy(key, nonce, b64decode(member.public_key), myPriv)));
    }
    if (!ciphertext || (rooms.find(room=>room.id===rid)?.is_private && Object.keys(keys).length !== members.length)) {
      throw Error('Сначала всем участникам нужно создать ключи.');
    }
    return {ciphertext, envelopes, keys};
  }
  window.deleteOwn = async function(id) {
    if (!confirm('Удалить сообщение у всех участников? Это действие необратимо.')) return;
    try { await api(`/api/messages/${id}`, {method:'DELETE'}); currentMessages=currentMessages.filter(item=>item.id!==id); await refresh(); }
    catch (error) { alert('Не удалось удалить сообщение: '+error.message); }
  };
  function unbox(env,pub) {
    const raw=b64decode(env);return S.crypto_box_open_easy(raw.slice(24),raw.slice(0,24),b64decode(pub),myPriv);
  }
  function decodeMessage(m,key){
    const raw=b64decode(m.ciphertext);return JSON.parse(utf8dec(S.crypto_secretbox_open_easy(raw.slice(24),raw.slice(0,24),key)));
  }
  async function sendLargeAttachment(rid,file,quoted,displayMode='link',extra={}){
    const members=await api(`/api/rooms/${rid}/members`),keys={};
    for(const member of members)if(member.public_key)keys[member.user_id]=member.public_key;
    if(!keys[ME]||Object.keys(keys).length!==members.length)throw Error('Сначала все участники должны открыть чат и создать ключи.');
    const chunkSize=256*1024,count=Math.ceil(file.size/chunkSize),metadata={type:'file',room_id:rid,sender_id:ME,name:file.name,mime:file.type||'application/octet-stream',size:file.size,chunk_count:count,display_mode:displayMode,...extra,...(quoted?{reply:quoted}:{})};
    const fileKey=S.randombytes_buf(32),messageKey=S.randombytes_buf(32),fileEnvelopes={},envelopes={};
    for(const [uid,pub] of Object.entries(keys)){let n=S.randombytes_buf(24);fileEnvelopes[uid]=b64encode(concat(n,S.crypto_box_easy(fileKey,n,b64decode(pub),myPriv)));n=S.randombytes_buf(24);envelopes[uid]=b64encode(concat(n,S.crypto_box_easy(messageKey,n,b64decode(pub),myPriv)));}
    const packet={keys,envelopes,ciphertext:'',message_type:'file',file_envelopes:fileEnvelopes,chunk_count:count,size:file.size};
    const messageNonce=S.randombytes_buf(24);
    packet.ciphertext=b64encode(concat(messageNonce,S.crypto_secretbox_easy(utf8(JSON.stringify(metadata)),messageNonce,messageKey)));
    const created=await api(`/api/rooms/${rid}/attachments`,{method:'POST',body:JSON.stringify(packet)});
    for(let i=0;i<count;i++){
      const bytes=new Uint8Array(await file.slice(i*chunkSize,Math.min((i+1)*chunkSize,file.size)).arrayBuffer()),n=S.randombytes_buf(24),cipher=concat(n,S.crypto_secretbox_easy(bytes,n,fileKey));
      const headers={'Content-Type':'application/octet-stream','X-Chat-User':String(ME)},csrf=document.querySelector('meta[name="csrf-token"]')?.content;if(csrf)headers['X-CSRFToken']=csrf;
      const response=await fetch(`/chat/api/attachments/${created.id}/chunks/${i}`,{method:'PUT',credentials:'same-origin',headers,body:cipher});
      if(!response.ok)throw Error(`Ошибка загрузки части ${i+1}: HTTP ${response.status}`);status(`Загрузка файла: ${Math.round((i+1)/count*100)}%`);
    }
    await api(`/api/attachments/${created.id}/complete`,{method:'POST',body:JSON.stringify({})});await refresh();status('Файл отправлен.');
  }
  function tryDecrypt(m,oldKeys=legacy){
    if(!identity)return null;
    try{
      if(m.key_version===-2){if(!m.envelope)return null;const plain=decodeMessage(m,unbox(m.envelope,m.sender_key));return plain.room_id===m.room_id&&plain.sender_id===m.sender_id?plain:null;}
      if(m.key_version===-1){
        if(!m.envelope)return null;
        const plain=decodeMessage(m,unbox(m.envelope,m.sender_key));
        return plain.room_id===m.room_id && plain.sender_id===m.sender_id ? plain : null;
      }
      for(const k of oldKeys.filter(k=>k.sender_id===m.sender_id)){
        try{
          const p=JSON.parse(utf8dec(unbox(k.envelope,k.sender_key))); let chain=b64decode(p.chain_b64);
          if(!Number.isInteger(p.counter)||p.counter<0||m.counter<p.counter||m.counter-p.counter>10000)continue;
          for(let i=p.counter;i<m.counter;i++)chain=S.crypto_hash_sha512(concat(chain,utf8('chain'))).slice(0,32);
          return decodeMessage(m,S.crypto_hash_sha512(concat(chain,utf8('msg'),utf8(String(m.counter)))).slice(0,32));
        }catch(_){}
      }
    }catch(_){}return null;
  }
  let beforeId = null;
  let openingUnreadRoom = null;
  let displayedRoom = null, displayedBeforeId = null, latestTransitionRoom = null;
  let refreshInFlight = false;
  let refreshPending = false;
  let roomListPromise = null;
  let roomListVersion = 0;
  let keepMessagesAtBottom = true;
  let roomListPending = false;
  let suppressScrollUpdates = false;
  let suppressScrollTimer = 0;
  let bottomScrollEpoch = 0;
  let quoteNavVersion = 0, quoteReturn = null, quoteHighlightId = null, quoteHighlightTimer = 0;
  const quoteReturnButton = document.getElementById('quote-return');
  function clearQuoteNavigation() {
    ++quoteNavVersion;
    quoteReturn=null;quoteReturnButton.hidden=true;
    clearTimeout(quoteHighlightTimer);
    quoteHighlightId=null;
    document.querySelectorAll('.quote-jump-highlight').forEach(row=>row.classList.remove('quote-jump-highlight'));
  }
  function highlightQuoteTarget(id) {
    clearTimeout(quoteHighlightTimer);
    document.querySelectorAll('.quote-jump-highlight').forEach(row=>row.classList.remove('quote-jump-highlight'));
    quoteHighlightId=id;
    document.getElementById('message-'+id)?.classList.add('quote-jump-highlight');
    quoteHighlightTimer=setTimeout(()=>{
      quoteHighlightId=null;
      document.querySelectorAll('.quote-jump-highlight').forEach(row=>row.classList.remove('quote-jump-highlight'));
    },1800);
  }
  const messagesBox = document.getElementById('messages');
  const readConfirmed = new Map(), readInFlight = new Set();
  let readTimer = 0;
  function scheduleReadCursor() {
    clearTimeout(readTimer);
    readTimer=setTimeout(syncVisibleReadCursor,100);
  }
  async function syncVisibleReadCursor() {
    const rid=currentRoom;
    if(!rid || document.hidden || beforeId || displayedRoom!==rid || displayedBeforeId!==null ||
       latestTransitionRoom===rid || !identity || readInFlight.has(rid) ||
       historyCriteria().any || !messagesBox.getClientRects().length ||
       document.getElementById('media-gallery').open || document.getElementById('media-viewer').open) return;
    const message=[...currentMessages].reverse().find(item=>Number(item.id)>0 && !item.pending);
    if(!message || !(message.plaintext || tryDecrypt(message,legacy))) return;
    const row=document.getElementById('message-'+message.id);
    if(!row) return;
    const bounds=messagesBox.getBoundingClientRect(), rect=row.getBoundingClientRect();
    // Only advance at the newest actually visible message. Opening an older
    // history page, a background tab or a filtered view must not mark new text read.
    if(rect.top>=bounds.bottom || rect.bottom<=bounds.top || rect.bottom>bounds.bottom+3) return;
    const room=rooms.find(item=>item.id===rid);
    if(!room || !room.joined || Number(message.id)<=Math.max(Number(room.read_cursor_id||0),readConfirmed.get(rid)||0))return;
    readInFlight.add(rid);
    let ok=false;
    try {
      const result=await api(`/api/rooms/${rid}/read-cursor`,{method:'PUT',body:JSON.stringify({message_id:message.id})});
      const cursor=Number(result.message_id)||0;
      readConfirmed.set(rid,Math.max(cursor,readConfirmed.get(rid)||0));
      const current=rooms.find(item=>item.id===rid);
      // A newer cursor than the room-list snapshot can invalidate its count.
      // Keep the snapshot intact until the list is reloaded, unless everything
      // in that snapshot is confirmed read.
      if(current && cursor>=Number(current.last_message_id||0)){
        current.read_cursor_id=Math.max(Number(current.read_cursor_id||0),cursor);current.unread_count=0;
      }
      updateLatestButton();
      ok=true;
      await loadRooms();
    } catch(error) {console.warn('[chat] read cursor sync failed',error.status || '');}
    finally {readInFlight.delete(rid);if(ok && currentRoom===rid)scheduleReadCursor();}
  }
  function unreadNavigationState() {
    const empty={count:0, firstId:null, complete:false};
    const room=rooms.find(item=>item.id===currentRoom);
    if(!currentRoom || !room?.joined || room.is_saved || room.is_favorites || historyCriteria().any)
      return empty;
    const cursor=Number(room.read_cursor_id||0), count=Number(room.unread_count||0);
    // Do not guess a count from local rows or use a stale room-list count
    // after a newer read cursor was confirmed by the server.
    if(!Number.isSafeInteger(cursor) || cursor<0 || !Number.isSafeInteger(count) || count<=0 ||
       (readConfirmed.get(currentRoom)||0)>cursor) return empty;
    const last=Number(room.last_message_id||0);
    if(!Number.isSafeInteger(last) || last<=cursor)return empty;
    if(displayedRoom!==currentRoom || displayedBeforeId!==beforeId || latestTransitionRoom===currentRoom)
      return {...empty,count};
    const incoming=currentMessages.filter(message=>message.room_id===currentRoom && !message.pending &&
      message.sender_id!==ME && Number(message.id)>cursor && Number(message.id)<=last);
    // A paginated page can contain only part of the unread history.
    // Label that boundary honestly rather than claiming the global first unread.
    return {count,firstId:incoming.length && incoming.length<=count ? incoming[0].id : null,
      complete:incoming.length===count};
  }
  function updateUnreadNavigation(preserveAnchor=true) {
    const state=unreadNavigationState(), badge=document.getElementById('latest-unread-count');
    const latest=document.getElementById('latest'), jump=document.getElementById('unread-jump');
    const countText=state.count>99?'99+':String(state.count||'');
    if(badge.textContent!==countText)badge.textContent=countText;
    if(badge.hidden===Boolean(state.count))badge.hidden=!state.count;
    const latestLabel='К последним сообщениям'+(state.count?'; непрочитанных: '+state.count:'');
    if(latest.title!==latestLabel){latest.setAttribute('aria-label',latestLabel);latest.title=latestLabel;}
    const row=state.firstId===null?null:document.getElementById('message-'+state.firstId);
    let marker=document.getElementById('unread-divider');
    if(jump.hidden===Boolean(row))jump.hidden=!row;
    const label=state.complete?'Непрочитанные сообщения':'Непрочитанные на этой странице';
    const jumpLabel=state.complete?'К началу непрочитанных':'К непрочитанным на этой странице';
    if(jump.title!==jumpLabel){jump.setAttribute('aria-label',jumpLabel);jump.title=jumpLabel;}
    // Keep an on-screen bubble in place if confirmation or a live update
    // moves/removes the divider. Never rebuild message DOM or restart media.
    if((!marker&&!row)||(marker && marker.nextElementSibling===row && row)){
      if(marker && marker.textContent!==label){marker.textContent=label;marker.setAttribute('aria-label',label);}
      return state;
    }
    const atBottom=keepMessagesAtBottom&&!beforeId;
    const anchor=preserveAnchor&&!atBottom&&[...messagesBox.querySelectorAll('.msg[id]')].find(
      item=>item.getBoundingClientRect().bottom>messagesBox.getBoundingClientRect().top);
    const offset=anchor?anchor.getBoundingClientRect().top:0;
    marker?.remove();
    if(row){
      marker=document.createElement('div');marker.id='unread-divider';marker.className='unread-divider';
      marker.setAttribute('role','separator');marker.setAttribute('aria-label',label);marker.textContent=label;
      row.before(marker);
    }
    if(anchor)messagesBox.scrollTop+=anchor.getBoundingClientRect().top-offset;
    else if(preserveAnchor&&atBottom)messagesBox.scrollTop=messagesBox.scrollHeight;
    return state;
  }
  function updateLatestButton() {
    updateUnreadNavigation();
    const awayFromBottom = messagesBox.scrollHeight - messagesBox.scrollTop - messagesBox.clientHeight > 120;
    document.getElementById('latest').hidden = currentRoom === null || (!beforeId && latestTransitionRoom!==currentRoom && !awayFromBottom);
  }
  function cancelBottomScroll() {
    ++bottomScrollEpoch;clearTimeout(suppressScrollTimer);
    suppressScrollUpdates=false;keepMessagesAtBottom=false;
  }
  function jumpToLoadedUnread() {
    updateUnreadNavigation();
    const marker=document.getElementById('unread-divider');
    if(!marker)return false;
    cancelBottomScroll();
    messagesBox.scrollTop+=marker.getBoundingClientRect().top-messagesBox.getBoundingClientRect().top;
    updateLatestButton();scheduleReadCursor();
    return true;
  }
  document.getElementById('unread-jump').onclick=()=>{clearQuoteNavigation();jumpToLoadedUnread();};
  messagesBox?.addEventListener('scroll', () => {
    if (suppressScrollUpdates) return;
    keepMessagesAtBottom = messagesBox.scrollHeight - messagesBox.scrollTop - messagesBox.clientHeight < 80;
    updateLatestButton();
    scheduleReadCursor();
  }, {passive: true});
  function appendLiveMessage(message) {
    if (!message || message.room_id !== currentRoom || currentMessages.some(item => item.id === message.id)) return;
    // A paginated older page must not mix in messages from the newest page.
    if (beforeId || displayedRoom!==currentRoom || displayedBeforeId!==null) { updateLatestButton(); return; }
    const wasAtBottom = messagesBox.scrollHeight - messagesBox.scrollTop - messagesBox.clientHeight < 80;
    currentMessages.push({...message, plaintext:tryDecrypt(message, legacy)});
    keepMessagesAtBottom = wasAtBottom;
    renderMessages();
    if (wasAtBottom) stickToBottomSoon();
    else updateLatestButton();
  }
  socket?.on('new_message', appendLiveMessage);
  socket?.on('connect_error', error => console.error('[chat] Socket.IO:', error.message));
  let typingLastSent = 0;
  let typingStopTimer = 0;
  function sendTypingState() {
    if (!socket?.connected || !currentRoom || currentRoom === 0 || !identity) return;
    const now = Date.now();
    if (now - typingLastSent > 1800) {
      socket.emit('typing', {room_id:currentRoom});
      typingLastSent = now;
    }
    clearTimeout(typingStopTimer);
    typingStopTimer = setTimeout(() => {
      if (socket.connected && currentRoom && currentRoom !== 0) {
        socket.emit('typing', {room_id:currentRoom, stopped:true});
      }
    }, 3500);
  }
  document.getElementById('msg-input').addEventListener('input', sendTypingState);
  socket?.on('typing', data => {
    if (data.room_id !== currentRoom || data.user_id === ME) return;
    const label = document.getElementById('typing-label');
    if (data.stopped) {
      clearTimeout(label._typingTimer);
      label.textContent = '';
      return;
    }
    label.textContent = `${data.username} печатает…`;
    clearTimeout(label._typingTimer);
    label._typingTimer = setTimeout(() => { label.textContent = ''; }, 3000);
  });
  function scrollMessagesToBottom() {
    const box = document.getElementById('messages');
    if (!box) return;
    keepMessagesAtBottom = true;
    suppressScrollUpdates = true;
    clearTimeout(suppressScrollTimer);
    const epoch=++bottomScrollEpoch;
    box.scrollTop = box.scrollHeight;
    updateLatestButton();
    requestAnimationFrame(() => {
      if(epoch!==bottomScrollEpoch)return;
      box.scrollTop = box.scrollHeight;
      requestAnimationFrame(() => {
        if(epoch!==bottomScrollEpoch)return;
        box.scrollTop = box.scrollHeight;
        suppressScrollTimer = setTimeout(() => {
          if(epoch!==bottomScrollEpoch)return;
          suppressScrollUpdates = false;
          scheduleReadCursor();
        }, 100);
      });
    });
  }
  function stickToBottomSoon() {
    if (!keepMessagesAtBottom) return;
    scrollMessagesToBottom();
    [50, 150].forEach(delay => setTimeout(() => {
      if (keepMessagesAtBottom) scrollMessagesToBottom();
    }, delay));
  }
  document.getElementById('older').onclick=()=>{
    clearQuoteNavigation();
    if(currentMessages.length){cancelBottomScroll();latestTransitionRoom=null;beforeId=currentMessages[0].id;refresh();}
  };
  document.getElementById('latest').onclick=()=>{
    clearQuoteNavigation();
    if(beforeId || displayedBeforeId!==null || latestTransitionRoom===currentRoom){
      // A periodic refresh may still be returning an older page. Do not mix
      // or mark those rows read while the newest page is being fetched.
      cancelBottomScroll();latestTransitionRoom=currentRoom;beforeId=null;
      updateLatestButton();refresh();return;
    }
    scrollMessagesToBottom();
  };
  async function refresh(){
    if (refreshInFlight) { refreshPending = true; return; }
    refreshInFlight = true;
    const rid=currentRoom, seq=++sequence;
    try{
      await loadRooms(); if(rid === null || sequence!==seq)return;
      if(!rooms.some(r=>r.id===rid)){showRoom(null);return;}
      const requestBefore=beforeId, hadCursor=Boolean(requestBefore);
      const requestRoomId = rid === 0 ? 0 : rid;
      const list=await api(`/api/rooms/${requestRoomId}/messages?limit=40${requestBefore ? `&before_id=${requestBefore}` : ''}`);
      const old=rid!==0 && list.some(m=>m.key_version!==-1)?await api(`/api/rooms/${rid}/legacy-keys`):[];
      const previousById = new Map(currentMessages.map(message => [message.id, message]));
      const wasAtBottom = !beforeId && messagesBox.scrollHeight - messagesBox.scrollTop - messagesBox.clientHeight < 80;
      for (const message of list) {
        const previous = previousById.get(message.id);
        const previousPollVotes = previous?.poll_votes;
        const previousVotesChanged = JSON.stringify(previousPollVotes || null) !== JSON.stringify(message.poll_votes || null);
        message.plaintext = previous && previous.ciphertext === message.ciphertext
          ? previous.plaintext
          : tryDecrypt(message,old || []);
        if (previous && !previousVotesChanged) message.poll_votes = previousPollVotes;
        if (previous) message._previousPosition = previous._previousPosition;
        else message._previousPosition = messagesBox.scrollHeight;
      }
      if(currentRoom!==rid||sequence!==seq||requestBefore!==beforeId)return;
      const signature = messages => messages.map(message => `${message.id}:${message.ciphertext}:${message.pending ? 1 : 0}:${message.edited_at || ''}:${JSON.stringify(message.reactions || [])}:${JSON.stringify(message.read_receipts || null)}`).join('|');
      const changed = signature(list) !== signature(currentMessages) || list.some(message=>{
        const previous=previousById.get(message.id);
        return JSON.stringify(message.poll_votes||null)!==JSON.stringify(previous?.poll_votes||null);
      });
      currentMessages=list;legacy=old;displayedRoom=rid;displayedBeforeId=requestBefore;
      const explicitLatest=latestTransitionRoom===rid&&!hadCursor;
      if(explicitLatest){latestTransitionRoom=null;openingUnreadRoom=null;}
      const opening=openingUnreadRoom===rid&&!hadCursor;
      if(opening)openingUnreadRoom=null;
      const startAtUnread=opening&&unreadNavigationState().firstId!==null;
      if (changed) {
        keepMessagesAtBottom = explicitLatest || (wasAtBottom && !hadCursor && !startAtUnread);
        renderMessages();
      }
      if(explicitLatest&&!changed)scrollMessagesToBottom();
      else if(startAtUnread)jumpToLoadedUnread();
      scheduleReadCursor();
      document.getElementById('older').hidden=list.length<40;
      updateLatestButton();
    }catch(e){if(sequence===seq)status(e.message);}
    finally {
      refreshInFlight = false;
      if (refreshPending) {
        refreshPending = false;
        queueMicrotask(() => refresh());
      }
    }
  }

  // ---------- избранное ----------
  async function toggleFavorite(messageId) {
    if (typeof messageId !== 'number') return;
    try {
      if (favorites.has(messageId)) {
        await api(`/api/favorites/${messageId}`, { method: 'DELETE' });
        favorites.delete(messageId);
      } else {
        await api('/api/favorites', { method: 'POST',
          body: JSON.stringify({ message_id: messageId }) });
        favorites.add(messageId);
      }
      await loadFavorites(); await loadRooms();
      if(currentRoom===0) await refresh(); else renderMessages();
    } catch (e) { alert('Ошибка отметок: ' + e.message); }
  }
  async function togglePinnedMessage(messageId) {
    const message = currentMessages.find(item => item.id === messageId);
    if (!message || !currentRoom) return;
    try {
      await api(`/api/rooms/${currentRoom}/pinned/${messageId}`, {method:message.pinned ? 'DELETE' : 'POST', body:JSON.stringify({})});
      message.pinned = !message.pinned;
      renderMessages();
      await loadPinnedMessages();
    } catch (error) { alert('Не удалось изменить закрепление: ' + error.message); }
  }
  async function toggleReaction(messageId, emoji, active) {
    try {
      await api(`/api/messages/${messageId}/reactions`, {
        method: active ? 'DELETE' : 'POST', body:JSON.stringify({emoji})
      });
      await refresh();
    } catch (error) { status('Не удалось изменить реакцию: '+error.message); }
  }
  window.castPollVote=async(messageId,optionId)=>{
    const message=currentMessages.find(item=>item.id===messageId);
    if(message?.poll_closed_at){status('Опрос закрыт.');return;}
    try { await api(`/api/messages/${messageId}/poll-vote`,{method:'POST',body:JSON.stringify({option_id:optionId})}); await refresh(); }
    catch(error){status('Не удалось проголосовать: '+error.message);}
  };
  window.togglePollClosed=async(messageId,closed)=>{
    try { await api(`/api/messages/${messageId}/poll-close`,{method:closed?'DELETE':'POST',body:JSON.stringify({})}); await refresh(); }
    catch(error){status('Не удалось изменить состояние опроса: '+error.message);}
  };
  window.toggleReaction = toggleReaction;
  let activePinnedMessageId = null;
  async function showPinnedMessages() {
    if (!currentRoom || currentRoom === 0) return;
    const rows = await loadPinnedMessages();
    if (!rows.length) { alert('В этом чате пока нет закреплённых сообщений.'); return; }
    const index = rows.findIndex(row => row.message.id === activePinnedMessageId);
    const row = rows[(index + 1 + rows.length) % rows.length];
    activePinnedMessageId = row.message.id;
    await navigateToPinned(row.message.id);
  }
  document.getElementById('show-pinned').onclick = showPinnedMessages;

  async function loadPinnedMessages() {
    const banner = document.getElementById('pinned-banner');
    const roomId = currentRoom;
    if (!roomId || roomId === 0) { banner.hidden = true; banner.replaceChildren(); return []; }
    try {
      const rows = await api(`/api/rooms/${roomId}/pinned`);
      if (currentRoom !== roomId) return [];
      if (!rows.some(row => row.message.id === activePinnedMessageId)) activePinnedMessageId = rows[0]?.message.id || null;
      const row = rows.find(item => item.message.id === activePinnedMessageId);
      banner.replaceChildren();
      if (!row) { banner.hidden = true; return rows; }
      const message = currentMessages.find(item => item.id === row.message.id);
      const plain = message && (message.plaintext || tryDecrypt(message, legacy));
      const preview = document.createElement('button');
      preview.type = 'button'; preview.className = 'pinned-preview';
      preview.setAttribute('aria-label', 'Перейти к закреплённому сообщению');
      const title = document.createElement('strong');
      const index = rows.findIndex(item => item.message.id === row.message.id);
      title.textContent = rows.length > 1 ? `Закреплено · ${index + 1} из ${rows.length}` : 'Закреплённое сообщение';
      const snippet = document.createElement('span');
      snippet.textContent = String(plain?.text || plain?.name || 'Нажмите, чтобы открыть сообщение');
      preview.append(title, snippet); preview.onclick = () => navigateToPinned(row.message.id);
      banner.append(preview);
      if (rows.length > 1) {
        const next = document.createElement('button');
        next.type = 'button'; next.className = 'pinned-next'; next.textContent = '›';
        next.setAttribute('aria-label', 'Следующее закреплённое сообщение');
        next.onclick = showPinnedMessages; banner.append(next);
      }
      banner.hidden = false;
      return rows;
    } catch (error) {
      banner.hidden = true; console.warn('[chat] pinned messages load failed:', error); return [];
    }
  }

  async function navigateToPinned(id) {
    clearQuoteNavigation();
    const roomId = currentRoom, version=quoteNavVersion;
    if (!roomId || roomId === 0) return;
    try {
      if (!currentMessages.some(message => message.id === id)) {
        let cursor = null, page = [];
        do {
          page = await api(`/api/rooms/${roomId}/messages?limit=40${cursor ? `&before_id=${cursor}` : ''}`);
          if (currentRoom !== roomId || version!==quoteNavVersion) return;
          if (page.some(message => message.id === id)) break;
          if (page.length < 40) { page = []; break; }
          cursor = page[0].id;
        } while (true);
        if (!page.length) throw Error('Закреплённое сообщение не найдено в истории.');
        const old = page.some(message => message.key_version !== -1) ? await api(`/api/rooms/${roomId}/legacy-keys`) : [];
        for (const message of page) message.plaintext = tryDecrypt(message, old || []);
        if (currentRoom !== roomId || version!==quoteNavVersion) return;
        cancelBottomScroll();latestTransitionRoom=null;
        legacy = old || []; beforeId = cursor; displayedRoom=roomId;displayedBeforeId=cursor;currentMessages = page; renderMessages();
      }
      activePinnedMessageId = id;
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
      if (currentRoom !== roomId || version!==quoteNavVersion) return;
      document.getElementById(`message-${id}`)?.scrollIntoView({block:'center'});
      await loadPinnedMessages();
    } catch (error) { alert('Не удалось открыть закреплённое сообщение: ' + error.message); }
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
          <div class="contact-item" onclick="openDM(${c.user_id})" data-contact-id="${c.user_id}">
            ${avatarMarkup(c.avatar, c.user_id, c.display_name || c.username)}
            <span class="contact-name">${esc(c.nickname || c.display_name || c.username)}
              ${c.has_identity ? '<span class="badge ok">🔑</span>' : '<span class="badge warn">⚠</span>'}
            </span>
            <button class="btn-edit-contact" data-uid="${c.user_id}" title="Изменить имя">✎</button>
            <button class="btn-share-contact" data-uid="${c.user_id}" title="Поделиться контактом">↗</button>
            <button class="btn-block-contact" data-uid="${c.user_id}" title="${c.is_blocked ? 'Разблокировать' : 'Заблокировать'}">${c.is_blocked ? '🔓' : '🚫'}</button>
            <button class="btn-del-contact" data-uid="${c.user_id}" title="Удалить контакт">✕</button>
          </div>`).join('')
        : '<div class="muted">Контактов пока нет</div>';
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
    } catch (e) { alert('Не удалось добавить контакт: ' + e.message); }
  }
  async function addContactPrompt() {
    const lastName = prompt('Введите фамилию сотрудника:');
    if (!lastName || !lastName.trim()) return;
    try {
      const candidates = await api('/api/contacts?last_name=' + encodeURIComponent(lastName.trim()));
      if (!candidates.length) { alert('Сотрудники с такой фамилией не найдены в вашей организации.'); return; }
      const choice = prompt('Выберите сотрудника по номеру:\n' + candidates.map((u, i) =>
        `${i + 1}: ${u.display_name} · ${u.organization_name}`).join('\n'));
      if (choice === null) return;
      const index = Number(choice) - 1;
      if (!Number.isInteger(index) || index < 0 || index >= candidates.length) {
        alert('Укажите номер сотрудника из списка.'); return;
      }
      await addContact(candidates[index].user_id);
    } catch (e) { alert('Не удалось найти сотрудника: ' + e.message); }
  }
  document.addEventListener('click', e => {
    const edit = e.target.closest('.btn-edit-contact');
    const block = e.target.closest('.btn-block-contact');
    const share = e.target.closest('.btn-share-contact');
    if (edit || block || share) {
      e.stopPropagation();
      const id = Number((edit || block || share).dataset.uid);
      const contact = e.target.closest('.contact-item');
      const name = contact?.querySelector('.contact-name')?.textContent.trim() || `#${id}`;
      if (edit) {
        const nickname = prompt('Имя контакта:', contact?.querySelector('.contact-name')?.textContent.trim() || name);
        if (nickname !== null) api(`/api/contacts/${id}`, {method:'PATCH', body:JSON.stringify({nickname})}).then(loadContacts).catch(error=>alert(error.message));
      } else if (block) {
        api('/api/contacts').then(list=>{
          const item=list.find(row=>row.user_id===id);
          if(!item)throw Error('Контакт не найден');
          return api(`/api/contacts/${id}`, {method:'PATCH', body:JSON.stringify({is_blocked:!item?.is_blocked})});
        }).then(loadContacts).catch(error=>alert(error.message));
      } else {
        if (!currentRoom || currentRoom === 0) { alert('Откройте чат, чтобы отправить карточку контакта.'); return; }
        api('/api/contacts').then(list=>{
          const item=list.find(row=>row.user_id===id);
          return send(currentRoom, {type:'contact', contact:{user_id:id, name:item?.display_name || name}});
        }).then(refresh).catch(error=>alert(error.message));
      }
      return;
    }
    const btn = e.target.closest('.btn-del-contact');
    if (btn) {
      e.stopPropagation();
      api(`/api/contacts/${btn.dataset.uid}`, { method: 'DELETE' }).then(loadContacts);
    }
  });

  // ---------- рендер ----------
  function esc(s) {
    const d = document.createElement('div');
    d.textContent = String(s ?? '');
    return d.innerHTML.replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }
  function chatDate(value) {
    if (!value) return null;
    const raw = String(value);
    const date = new Date(/(?:Z|[+-]\d{2}:?\d{2})$/i.test(raw) ? raw : raw + 'Z');
    return Number.isNaN(date.getTime()) ? null : date;
  }
  function timeLabel(value) {
    const date = chatDate(value);
    return date ? date.toLocaleTimeString('ru-RU', {hour:'2-digit', minute:'2-digit'}) : '';
  }
  function dayKey(date) {
    return date ? [date.getFullYear(), date.getMonth(), date.getDate()].join('-') : '';
  }
  function dayLabel(date) {
    if (!date) return '';
    const now = new Date(), yesterday = new Date(now);
    yesterday.setDate(yesterday.getDate() - 1);
    if (dayKey(date) === dayKey(now)) return 'Сегодня';
    if (dayKey(date) === dayKey(yesterday)) return 'Вчера';
    return date.toLocaleDateString('ru-RU', {day:'numeric', month:'long', ...(date.getFullYear() !== now.getFullYear() ? {year:'numeric'} : {})});
  }
  function roomTimeLabel(room) {
    if (!room.last_message_id) return '';
    const date = chatDate(room.last_message_at), now = new Date();
    if (!date) return '';
    return dayKey(date) === dayKey(now) ? timeLabel(room.last_message_at)
      : date.toLocaleDateString('ru-RU', {day:'2-digit', month:'2-digit', ...(date.getFullYear()!==now.getFullYear()?{year:'2-digit'}:{})});
  }
  function previewSignature(id, edited) { return String(id || 0) + ':' + (edited || ''); }
  function summarizePreview(message) {
    const plain = message.ciphertext ? tryDecrypt(message, []) : null;
    let text;
    if (plain?.type === 'text') text = plain.text || 'Сообщение';
    else if (plain?.type === 'file') text = voiceDuration(plain) && mediaKind(plain)==='audio' ?
      '🎙 Голосовое '+durationLabel(voiceDuration(plain)) : '📎 ' + (plain.name || 'Вложение');
    else if (plain?.type === 'poll') text = '📊 ' + (plain.poll?.question || 'Опрос');
    else if (plain?.type === 'contact') text = '👤 ' + (plain.contact?.name || 'Контакт');
    else if (message.message_type === 'file') text = '📎 Вложение';
    else if (message.message_type === 'poll') text = '📊 Опрос';
    else text = 'Зашифрованное сообщение';
    const prefix = message.sender_id === ME ? 'Вы: ' : '';
    return prefix + String(text).replace(/\s+/g,' ').trim().slice(0,160);
  }
  async function syncRoomPreviews(list) {
    const joined = new Set(list.filter(room=>room.joined && room.last_message_id).map(room=>room.id));
    for (const id of roomPreviews.keys()) if (!joined.has(id)) roomPreviews.delete(id);
    if (!identity) { roomPreviews.clear(); return; }
    const pending = list.filter(room=>joined.has(room.id) &&
      roomPreviews.get(room.id)?.signature !== previewSignature(room.last_message_id, room.last_message_edited_at)).slice(0,30);
    if (!pending.length) return;
    try {
      const items = await api('/api/rooms/previews?ids=' + pending.map(room=>room.id).join(','));
      for (const item of items) {
        if (!joined.has(item.room_id)) continue;
        roomPreviews.set(item.room_id, {signature:previewSignature(item.id,item.edited_at),text:summarizePreview(item)});
      }
    } catch (error) {
      // The room list remains usable on an older server or interrupted network.
      console.warn('[chat] room previews unavailable',error.status || '');
    }
  }
  function roomPreview(room) {
    const savedDraft=room.id!==currentRoom?drafts.get(room.id):null;
    const draft=savedDraft?.text?.trim()||(savedDraft?.reply?'Ответ':'');
    if (draft) return {text:'Черновик: '+draft.replace(/\s+/g,' ').slice(0,160),draft:true};
    const cached = roomPreviews.get(room.id);
    if (cached?.signature === previewSignature(room.last_message_id,room.last_message_edited_at)) return cached;
    return {text:!room.joined ? 'Открытый чат' : room.last_message_id ? 'Зашифрованное сообщение' : 'Нет сообщений'};
  }
  function firstLetter(s) {
    s = String(s || '?').trim();
    return s ? s[0].toUpperCase() : '?';
  }
  function avatarColor(id) {
    return (Number(id) || 0) % 8;
  }
  function avatarMarkup(url, id, label) {
    return url
      ? `<span class="avatar-wrap"><img class="avatar" src="${esc(url)}" alt="" loading="lazy" onerror="this.hidden=true"><span class="avatar avatar-fallback" data-avatar="${avatarColor(id)}">${esc(firstLetter(label))}</span></span>`
      : `<span class="avatar" data-avatar="${avatarColor(id)}">${esc(firstLetter(label))}</span>`;
  }
  document.getElementById('messages').addEventListener('error', event => {
    if (event.target.matches('.avatar-wrap img')) event.target.hidden = true;
  }, true);

  // The permanent Saved Messages entry exists even before its private room
  // is created. Creation is lazy and idempotent on an explicit open/forward.
  const savedRoomEntry=document.getElementById('saved-room-entry');
  let savedRoomOpening=null;
  function savedRoomIcon(){return '<span class="saved-room-icon" aria-hidden="true"><svg viewBox="0 0 24 24"><path d="M6 4h12v17l-6-4-6 4V4z"/></svg></span>';}
  function paintSavedRoom(){
    const saved=rooms.find(room=>room.is_saved);
    savedRoomEntry.setAttribute('aria-current',String(Boolean(saved&&currentRoom===saved.id)));
    document.getElementById('saved-room-preview').textContent=saved?.last_message_id||drafts.get(saved?.id)?.text||drafts.get(saved?.id)?.reply
      ? roomPreview(saved).text : 'Личные заметки и файлы';
  }
  async function ensureSavedRoom(){
    const existing=rooms.find(room=>room.is_saved);
    if(existing)return existing.id;
    if(savedRoomOpening)return savedRoomOpening;
    savedRoomOpening=(async()=>{
      const saved=await api('/api/me/saved-room',{method:'POST',body:JSON.stringify({})});
      await loadRooms();
      if(!rooms.some(room=>room.id===saved.id)){
        rooms.push({...saved,is_private:true,is_group:false,joined:true,creator_id:ME,member_count:1,can_manage_room:false});
      }
      paintSavedRoom();
      return saved.id;
    })();
    try{return await savedRoomOpening;}finally{savedRoomOpening=null;}
  }
  savedRoomEntry.onclick=async()=>{
    if(savedRoomEntry.disabled)return;
    savedRoomEntry.disabled=true;
    try{await openRoom(await ensureSavedRoom());}
    catch(error){showActionToast('Не удалось открыть Избранное: '+error.message);}
    finally{savedRoomEntry.disabled=false;paintSavedRoom();}
  };
  const search=document.getElementById('message-search'), starredOnly=document.getElementById('only-favorites');
  const roomSearch=document.getElementById('room-search');
  let reply=null;
  // Selection belongs only to the currently displayed room and loaded history.
  const selectedIds=new Set(), maxSelection=50;
  let selecting=false,selectionBusy=false,selectionRoom=null;
  const selectionBar=document.getElementById('message-selection');
  const selectCancel=document.getElementById('selection-cancel');
  const selectAll=document.getElementById('selection-all');
  const selectForward=document.getElementById('selection-forward');
  const selectCopy=document.getElementById('selection-copy');
  const selectFavorite=document.getElementById('selection-favorite');
  const selectDelete=document.getElementById('selection-delete');
  const plainOf=message=>message?.plaintext||tryDecrypt(message,legacy);
  const selectable=message=>Boolean(message&&!message.pending&&currentRoom&&message.room_id===currentRoom);
  const forwardable=message=>{
    if(!selectable(message))return false;
    const plain=plainOf(message);
    return Boolean((plain?.type==='text'&&typeof plain.text==='string'&&plain.text.length)
      ||(plain?.type==='file'&&(typeof plain.data_b64==='string'||(message.key_version===-2&&message.file_envelope))));
  };
  function selectedMessages(){
    return currentMessages.filter(message=>selectable(message)&&selectedIds.has(message.id)).sort((a,b)=>a.id-b.id);
  }
  function visibleSelectable(){
    return [...document.querySelectorAll('#messages .msg[data-selectable="1"]')].map(row=>Number(row.dataset.messageId));
  }
  function updateSelectionUI(){
    if(selecting&&selectionRoom!==currentRoom){selecting=false;selectedIds.clear();}
    const available=new Set(currentMessages.filter(selectable).map(message=>message.id));
    for(const id of selectedIds)if(!available.has(id))selectedIds.delete(id);
    const chosen=selectedMessages();
    selectionBar.hidden=!selecting;
    document.body.classList.toggle('message-selecting',selecting);
    document.getElementById('selection-count').textContent='Выбрано: '+chosen.length;
    const visible=visibleSelectable();
    const allVisible=visible.length>0&&visible.every(id=>selectedIds.has(id));
    selectAll.textContent=allVisible?'Снять все':'Выбрать все';
    selectAll.disabled=selectionBusy||!visible.length;
    selectCancel.disabled=selectionBusy;
    selectForward.disabled=selectionBusy||!identity||!chosen.length||!chosen.every(forwardable);
    selectCopy.disabled=selectionBusy||!chosen.length||!chosen.every(m=>plainOf(m)?.type==='text');
    selectFavorite.disabled=selectionBusy||!chosen.length;
    const allSaved=chosen.length>0&&chosen.every(m=>favorites.has(m.id));
    selectFavorite.querySelector('.selection-label').textContent=allSaved?'Снять отметки':'Отметить';
    selectFavorite.classList.toggle('is-saved',allSaved);
    selectDelete.disabled=selectionBusy||!chosen.length||!chosen.every(m=>m.sender_id===ME);
    for(const row of document.querySelectorAll('#messages .msg[data-message-id]')){
      const id=Number(row.dataset.messageId),checked=selectedIds.has(id);
      row.classList.toggle('selected',selecting&&checked);
      let check=row.querySelector(':scope > .message-check');
      if(selecting&&row.dataset.selectable==='1'){
        if(!check){check=document.createElement('button');check.type='button';check.className='message-check';check.dataset.checkMessage=String(id);check.textContent='✓';row.prepend(check);}
        check.setAttribute('aria-pressed',String(checked));
        check.setAttribute('aria-label',checked?'Снять выделение сообщения':'Выбрать сообщение');
      }else check?.remove();
    }
  }
  function resetSelection(){
    selectedIds.clear();selecting=false;selectionRoom=null;updateSelectionUI();
  }
  function startSelection(id=null){
    if(!currentRoom||selectionBusy)return false;
    if(activeEdit()||voiceSession){
      showActionToast('Сначала завершите редактирование или запись.');return false;
    }
    if(!selecting){selecting=true;selectionRoom=currentRoom;selectedIds.clear();emojiPicker.open=false;window.getSelection()?.removeAllRanges();}
    if(id!==null&&currentMessages.some(m=>m.id===id&&selectable(m)))selectedIds.add(id);
    document.querySelectorAll('.message-menu[open]').forEach(menu=>menu.open=false);
    updateSelectionUI();
    return true;
  }
  function toggleSelected(id){
    if(selectionBusy||!currentMessages.some(m=>m.id===id&&selectable(m)))return;
    if(selectedIds.has(id))selectedIds.delete(id);
    else if(selectedIds.size<maxSelection)selectedIds.add(id);
    else showActionToast('Можно выбрать до '+maxSelection+' сообщений.');
    updateSelectionUI();
  }
  selectCancel.onclick=resetSelection;
  selectAll.onclick=()=>{
    if(selectionBusy)return;
    const visible=visibleSelectable();
    if(visible.every(id=>selectedIds.has(id)))visible.forEach(id=>selectedIds.delete(id));
    else for(const id of visible){if(selectedIds.size>=maxSelection)break;selectedIds.add(id);}
    updateSelectionUI();
  };
  document.getElementById('room-menu-select').onclick=()=>{
    document.getElementById('room-header-menu').open=false;startSelection();
  };
  document.getElementById('messages').addEventListener('click',event=>{
    const choose=event.target.closest('[data-select-message]');
    if(choose){event.preventDefault();event.stopImmediatePropagation();startSelection(Number(choose.dataset.selectMessage));return;}
    if(!selecting)return;
    const row=event.target.closest('.msg[data-selectable="1"]');
    if(!row)return;
    if(Date.now()<selectionIgnoreClickUntil){selectionIgnoreClickUntil=0;event.preventDefault();event.stopImmediatePropagation();return;}
    event.preventDefault();event.stopImmediatePropagation();toggleSelected(Number(row.dataset.messageId));
  },true);
  // Long-press on touch, context menu on desktop. Links and media keep their
  // native controls outside selection mode; vertical scrolling cancels press.
  let selectionPress=null,selectionIgnoreClickUntil=0;
  function cancelSelectionPress(){if(selectionPress)clearTimeout(selectionPress.timer);selectionPress=null;}
  messagesBox.addEventListener('pointerdown',event=>{
    cancelSelectionPress();
    selectionIgnoreClickUntil=0;
    if(event.pointerType!=='touch'||selecting||event.target.closest('button,a,input,video,audio,summary'))return;
    const row=event.target.closest('.msg[data-selectable="1"]');
    if(!row)return;
    const press={id:event.pointerId,x:event.clientX,y:event.clientY};
    press.timer=setTimeout(()=>{
      if(selectionPress!==press)return;
      if(startSelection(Number(row.dataset.messageId)))selectionIgnoreClickUntil=Date.now()+1200;
      cancelSelectionPress();
    },500);
    selectionPress=press;
  });
  messagesBox.addEventListener('pointermove',event=>{
    if(selectionPress?.id===event.pointerId&&Math.hypot(event.clientX-selectionPress.x,event.clientY-selectionPress.y)>9)cancelSelectionPress();
  });
  for(const name of ['pointerup','pointercancel','scroll'])messagesBox.addEventListener(name,cancelSelectionPress,{passive:true});
  messagesBox.addEventListener('contextmenu',event=>{
    const row=event.target.closest('.msg[data-selectable="1"]');
    if(!row||event.target.closest('button,a,input,video,audio,summary')||window.getSelection()?.toString())return;
    event.preventDefault();
    if(selecting)return;
    const menu=row.querySelector('.message-menu');if(menu)menu.open=true;
  });
  document.addEventListener('keydown',event=>{
    if(event.key==='Escape'&&selecting&&!selectionBusy&&!document.querySelector('dialog[open]')){
      resetSelection();event.preventDefault();
    }
  });
  async function copySelection(){
    const messages=selectedMessages();
    if(!messages.length||!messages.every(m=>plainOf(m)?.type==='text'))return;
    const text=messages.map(m=>String(plainOf(m).text||'')).join('\n\n');
    try{await navigator.clipboard.writeText(text);showActionToast('Сообщения скопированы');}
    catch(_){const temp=document.createElement('textarea');temp.value=text;temp.style.position='fixed';temp.style.left='-9999px';document.body.append(temp);temp.select();let ok=false;try{ok=document.execCommand('copy');}catch(_){}temp.remove();showActionToast(ok?'Сообщения скопированы':'Не удалось скопировать сообщения');}
  }
  selectCopy.onclick=copySelection;
  selectFavorite.onclick=async()=>{
    const chosen=selectedMessages(),rid=currentRoom;
    if(selectionBusy||!chosen.length)return;
    const favorite=!chosen.every(m=>favorites.has(m.id));
    selectionBusy=true;updateSelectionUI();
    try{
      const data=await api(`/api/rooms/${rid}/favorites/bulk`,{method:'POST',body:JSON.stringify({message_ids:chosen.map(m=>m.id),favorite})});
      for(const id of data.message_ids){if(favorite)favorites.add(id);else favorites.delete(id);}
      if(currentRoom===rid){resetSelection();renderMessages();}
      await loadFavorites();await loadRooms();showActionToast(favorite?'Сообщения отмечены':'Отметки сняты');
    }catch(error){showActionToast('Не удалось изменить отметки: '+error.message);}
    finally{selectionBusy=false;updateSelectionUI();}
  };
  selectDelete.onclick=async()=>{
    const chosen=selectedMessages(),rid=currentRoom;
    if(selectionBusy||!chosen.length||!chosen.every(m=>m.sender_id===ME))return;
    if(!confirm(`Удалить у всех выбранные сообщения (${chosen.length})? Это необратимо.`))return;
    selectionBusy=true;updateSelectionUI();
    try{
      const data=await api(`/api/rooms/${rid}/messages/bulk-delete`,{method:'POST',body:JSON.stringify({message_ids:chosen.map(m=>m.id)})});
      if(currentRoom===rid){
        currentMessages=currentMessages.filter(m=>!data.deleted.includes(m.id));resetSelection();renderMessages();await refresh();
      }
      await loadFavorites();await loadRooms();showActionToast('Сообщения удалены');
    }catch(error){showActionToast('Не удалось удалить: '+error.message);}
    finally{selectionBusy=false;updateSelectionUI();}
  };

  const forwardDialog=document.getElementById('forward-dialog');
  const forwardList=document.getElementById('forward-room-list');
  const forwardSearch=document.getElementById('forward-room-search');
  const forwardHide=document.getElementById('forward-hide-author');
  const forwardSend=document.getElementById('forward-send');
  const forwardCancel=document.getElementById('forward-cancel');
  const forwardProgress=document.getElementById('forward-progress');
  let forwardJob=null;
  function paintForward(){
    if(!forwardJob)return;
    const job=forwardJob,query=forwardSearch.value.trim().toLocaleLowerCase();
    forwardList.replaceChildren();
    const saved=rooms.find(room=>room.is_saved);
    const candidates=[...(saved?[saved]:[{id:'saved',name:'Избранное',is_saved:true,joined:true}]),...rooms.filter(room=>!room.is_saved&&room.id>0)];
    const available=candidates.filter(room=>room.joined&&!room.is_favorites&&room.id!==job.source&&room.name.toLocaleLowerCase().includes(query));
    for(const room of available){
      const button=document.createElement('button');button.type='button';button.className='forward-room-choice';
      button.setAttribute('aria-pressed',String(room.id===job.target));button.disabled=job.busy||job.sent>0;
      const name=document.createElement('span');name.textContent=room.name;
      button.innerHTML=room.is_saved?savedRoomIcon():avatarMarkup(room.avatar_url||room.cover_url,room.avatar_id||room.id,room.name);button.append(name);
      button.onclick=()=>{job.target=room.id;paintForward();};forwardList.append(button);
    }
    if(!available.length){const empty=document.createElement('p');empty.className='muted';empty.textContent='Нет подходящих чатов';forwardList.append(empty);}
    forwardSend.disabled=job.busy||!job.target||!job.remaining.length;
    forwardSend.textContent=job.busy?'Пересылаю…':job.sent?'Переслать оставшиеся':'Переслать';
    forwardCancel.disabled=job.busy;forwardHide.disabled=job.busy||job.sent>0;forwardSearch.disabled=job.busy;
    document.getElementById('forward-summary').textContent=`Сообщений: ${job.remaining.length+job.sent} · будет создана новая зашифрованная копия`;
  }
  function openForward(messages){
    if(!identity||!currentRoom||!messages.length||!messages.every(forwardable)||forwardDialog.open)return;
    // Keep only identifiers; re-fetch each source under current permissions
    // immediately before forwarding. Never copy a source room name or reply ID.
    forwardJob={source:currentRoom,remaining:messages.map(m=>m.id).sort((a,b)=>a-b),target:null,sent:0,busy:false};
    forwardSearch.value='';forwardHide.checked=false;forwardProgress.textContent='';
    paintForward();forwardDialog.showModal();forwardSearch.focus();
  }
  window.forwardOwn=id=>{const message=currentMessages.find(m=>m.id===id);if(message)openForward([message]);};
  selectForward.onclick=()=>openForward(selectedMessages());
  forwardSearch.oninput=paintForward;
  forwardCancel.onclick=()=>{if(!forwardJob?.busy)forwardDialog.close();};
  forwardDialog.addEventListener('cancel',event=>{if(forwardJob?.busy)event.preventDefault();});
  forwardDialog.addEventListener('close',()=>{if(!forwardJob?.busy)forwardJob=null;});
  forwardSend.onclick=async()=>{
    const job=forwardJob;
    if(!job||job.busy||!job.target)return;
    job.busy=true;paintForward();
    const hideAuthor=forwardHide.checked;
    try{
      if(job.target==='saved')job.target=await ensureSavedRoom();
      while(job.remaining.length){
        const id=job.remaining[0];
        forwardProgress.textContent=`Переслано: ${job.sent}. Отправка следующего сообщения…`;
        const list=await api(`/api/rooms/${job.source}/messages?limit=1&before_id=${id+1}`);
        const message=list.find(m=>m.id===id&&m.room_id===job.source);
        if(!message)throw Error('Исходное сообщение недоступно.');
        const old=message.key_version>=0?await api(`/api/rooms/${job.source}/legacy-keys`):[];
        const plain=tryDecrypt(message,old);
        if(!plain)throw Error('Не удалось расшифровать исходное сообщение.');
        const forward=hideAuthor?{}:{author:String(message.sender_display_name||message.sender_username||'Участник').slice(0,160)};
        if(plain.type==='text'&&typeof plain.text==='string'){
          await send(job.target,{type:'text',text:plain.text,forward});
        }else if(plain.type==='file'){
          let blob;
          if(typeof plain.data_b64==='string')blob=new Blob([b64decode(plain.data_b64)],{type:plain.mime||'application/octet-stream'});
          else blob=await decryptLargeAttachment(message,plain);
          if(blob.size>200*1024*1024)throw Error('Слишком большой файл.');
          const file=new File([blob],String(plain.name||'Вложение').slice(0,255),{type:blob.type});
          const duration=voiceDuration(plain);
          await sendFile(file,{roomId:job.target,quoted:null,forward,displayMode:plain.display_mode==='inline'?'inline':'link',voiceNote:duration?{duration_ms:duration}:null});
        }else throw Error('Этот тип сообщения не поддерживает пересылку.');
        job.remaining.shift();job.sent++;
        if(currentRoom===job.source)selectedIds.delete(id);
        updateSelectionUI();
      }
      forwardProgress.textContent=`Переслано: ${job.sent}`;
      job.busy=false;forwardDialog.close();resetSelection();await loadRooms();
      showActionToast('Сообщения пересланы: '+job.sent);
    }catch(error){
      forwardProgress.textContent=`Переслано: ${job.sent}. Осталось: ${job.remaining.length}. ${error.message}`;
    }finally{job.busy=false;if(forwardJob===job)paintForward();}
  };
  function setReply(value){reply=value;document.getElementById('reply-bar').hidden=!value;
    document.getElementById('reply-preview').textContent=value?`${value.author}: ${value.quote}`:'';}
  async function jumpToMessage(messageId, options={}){
    messageId=Number(messageId);if(!Number.isSafeInteger(messageId)||messageId<1)return false;
    if(options.version===undefined)clearQuoteNavigation();
    const roomId=currentRoom, version=options.version??quoteNavVersion;
    const valid=()=>currentRoom===roomId&&quoteNavVersion===version;
    if(!valid())return false;
    function revealTarget(){
      let row=document.getElementById('message-'+messageId);
      if(!row && options.reveal && historyCriteria().any){
        // Like opening a search result: show actual history rather than
        // silently jumping to a row hidden by the active filter.
        stopScan();clearSearchFields();document.body.classList.remove('global-search-open');
        document.getElementById('chat-tools').open=false;
        renderMessages();row=document.getElementById('message-'+messageId);
      }
      if(!row){showActionToast('Сообщение больше недоступно');return false;}
      cancelBottomScroll();
      const bounds=messagesBox.getBoundingClientRect(), rect=row.getBoundingClientRect();
      messagesBox.scrollTop+=rect.top-bounds.top-(bounds.height-rect.height)/2;
      if(options.highlight)highlightQuoteTarget(messageId);
      updateLatestButton();
      return true;
    }
    if(displayedRoom===roomId&&currentMessages.some(message=>message.id===messageId))return revealTarget();
    let cursor=options.preferredPage===undefined?messageId+1:options.preferredPage;
    const fetchPage=page=>api('/api/rooms/'+roomId+'/messages?limit=40'+(page?'&before_id='+page:''));
    let list=await fetchPage(cursor);
    if(!valid())return false;
    if(!list.some(message=>message.id===messageId)&&cursor!==messageId+1){
      cursor=messageId+1;list=await fetchPage(cursor);
      if(!valid())return false;
    }
    if(!list.some(message=>message.id===messageId)){showActionToast('Сообщение больше недоступно');return false;}
    const old=list.some(message=>message.key_version>=0)?await api('/api/rooms/'+roomId+'/legacy-keys'):[];
    if(!valid())return false;
    cancelBottomScroll();latestTransitionRoom=null;openingUnreadRoom=null;
    beforeId=cursor;displayedRoom=roomId;displayedBeforeId=cursor;currentMessages=list;legacy=old;
    for(const message of list)message.plaintext=tryDecrypt(message,old);
    renderMessages();
    document.getElementById('older').hidden=list.length<40;
    return revealTarget();
  }
  async function navigateQuote(rowId, targetId){
    const origin=currentMessages.find(message=>message.id===rowId);
    if(currentRoom===null||displayedRoom!==currentRoom||!origin||rowId===targetId)return;
    // The existing aggregated favorites view is not a conversation. Its
    // authorized lookup remains available without storing a return context.
    if(currentRoom!==0&&origin.room_id!==currentRoom)return;
    const source={room:currentRoom,id:rowId,page:displayedBeforeId};
    clearQuoteNavigation();const version=quoteNavVersion;
    try{
      if(await jumpToMessage(targetId,{version,reveal:true,highlight:true})&&
          version===quoteNavVersion&&currentRoom===source.room&&currentRoom!==0&&
          Number.isSafeInteger(rowId)&&rowId>0&&!origin.pending){
        quoteReturn=source;quoteReturnButton.hidden=false;
      }
    }catch(_){if(version===quoteNavVersion)showActionToast('Не удалось открыть исходное сообщение');}
  }
  quoteReturnButton.onclick=async()=>{
    const source=quoteReturn;
    if(!source||source.room!==currentRoom)return;
    // Keep the original cursor when it still contains the reply; if the
    // newest page has moved, use the existing bounded message lookup.
    quoteReturnButton.disabled=true;
    clearQuoteNavigation();const version=quoteNavVersion;
    try{await jumpToMessage(source.id,{version,reveal:true,highlight:true,preferredPage:source.page});}
    catch(_){if(version===quoteNavVersion){quoteReturn=source;quoteReturnButton.hidden=false;showActionToast('Не удалось вернуться к ответу');}}
    finally{quoteReturnButton.disabled=false;}
  };
  const historyResults=document.getElementById('history-results'), historyStatus=document.getElementById('history-status');
  const searchSender=document.getElementById('message-sender'),searchKind=document.getElementById('message-kind'),
    searchFrom=document.getElementById('message-date-from'),searchTo=document.getElementById('message-date-to');
  const searchSenders=document.getElementById('search-senders');
  let scanVersion=0,scanController=null;
  function stopScan(clear=true){
    ++scanVersion;scanController?.abort();scanController=null;
    if(clear){historyResults.replaceChildren();historyStatus.textContent='';}
    document.getElementById('stop-search').hidden=true;
  }
  function clearSearchFields(){
    search.value='';starredOnly.checked=false;searchSender.value='';searchKind.value='';searchFrom.value='';searchTo.value='';
  }
  function resetTools(){stopScan();setReply(null);clearSearchFields();}
  function historyCriteria(){
    const criteria={needle:search.value.trim().toLocaleLowerCase(),sender:searchSender.value.trim().toLocaleLowerCase(),
      kind:searchKind.value,from:searchFrom.value,to:searchTo.value,favorite:starredOnly.checked};
    criteria.any=Boolean(criteria.needle||criteria.sender||criteria.kind||criteria.from||criteria.to||criteria.favorite);
    criteria.invalid=Boolean(criteria.from&&criteria.to&&criteria.from>criteria.to);
    return criteria;
  }
  function localDateString(date){
    if(!date)return '';
    return [String(date.getFullYear()).padStart(4,'0'),String(date.getMonth()+1).padStart(2,'0'),String(date.getDate()).padStart(2,'0')].join('-');
  }
  function historyType(plain){
    if(!plain)return '';
    if(plain.type==='file'){
      const kind=mediaKind(plain);
      return kind==='audio'&&voiceDuration(plain)?'voice':kind;
    }
    return plain.type||'';
  }
  function historyText(plain){
    if(!plain)return '';
    if(plain.type==='file'){const label=fileLabel(plain);return plain.name&&plain.name!==label?plain.name+' · '+label:label;}
    if(plain.type==='poll')return [plain.poll?.question,...(Array.isArray(plain.poll?.options)?plain.poll.options.map(o=>o.label):[])].filter(Boolean).join(' · ');
    if(plain.type==='contact')return String(plain.contact?.name||'Контакт');
    return String(plain.text||plain.name||'');
  }
  function historyMatches(message,plain,criteria){
    if(!criteria.any)return true;
    if(criteria.invalid||!plain||(criteria.favorite&&!favorites.has(message.id)))return false;
    if(criteria.sender){
      const author=String(message.sender_display_name||'').toLocaleLowerCase();
      const username=String(message.sender_username||'').toLocaleLowerCase();
      const word=criteria.sender.replace(/^@/,'');
      if(!word)return false;
      if(/^#\d+$/.test(criteria.sender)){
        if(Number(criteria.sender.slice(1))!==message.sender_id)return false;
      }else if(!author.includes(word)&&!username.includes(word)&&String(message.sender_id)!==word)return false;
    }
    if(criteria.from||criteria.to){
      const date=localDateString(chatDate(message.created_at));
      if(!date||(criteria.from&&date<criteria.from)||(criteria.to&&date>criteria.to))return false;
    }
    if(criteria.kind&&historyType(plain)!==criteria.kind)return false;
    return !criteria.needle||historyText(plain).toLocaleLowerCase().includes(criteria.needle);
  }
  function updateSearchSenders(){
    const list=new Map();
    for(const message of currentMessages){
      const name=message.sender_display_name||message.sender_username;
      if(name)list.set(message.sender_id,name);
    }
    searchSenders.replaceChildren();
    for(const [id,name] of list){
      const option=document.createElement('option');option.value='#'+id;option.label=name;searchSenders.append(option);
    }
  }
  function renderHistoryResult(room,message,plain){
    const button=document.createElement('button');button.type='button';button.className='history-result';
    const title=document.createElement('strong');title.textContent=room.name+' · '+(message.sender_display_name||message.sender_username||'Участник');
    const text=document.createElement('span');text.textContent=(historyText(plain)||'Сообщение').slice(0,160);
    const date=document.createElement('small');date.textContent=chatDate(message.created_at)?.toLocaleString('ru-RU',{dateStyle:'short',timeStyle:'short'})||'';
    button.append(title,text,date);
    button.onclick=async()=>{
      try{
        if(currentRoom!==room.id)await openRoom(room.id);
        if(currentRoom!==room.id)return;
        stopScan();clearSearchFields();document.body.classList.remove('global-search-open');
        document.getElementById('chat-tools').open=false;
        renderMessages();await jumpToMessage(message.id);
      }catch(error){showActionToast('Сообщение недоступно: '+error.message);}
    };
    historyResults.append(button);
  }
  async function runHistorySearch(scope){
    stopScan();
    const criteria=historyCriteria();
    if(criteria.invalid){historyStatus.textContent='Начальная дата должна быть не позже конечной.';return;}
    if(!criteria.any){historyStatus.textContent='Укажите текст, отправителя, тип, дату или отмеченные сообщения.';return;}
    if(!identity){historyStatus.textContent='Для поиска требуется ключ чата.';return;}
    let targets=rooms.filter(joinedForFolder);
    if(scope==='room'){targets=rooms.filter(r=>r.id===currentRoom&&r.id>0);}
    if(scope==='folder'){const folder=activeFolder();targets=folder?targets.filter(r=>folder.room_ids.includes(r.id)):[];}
    if(!targets.length){historyStatus.textContent='Нет доступных чатов для поиска.';return;}
    const version=scanVersion;
    const controller=new AbortController();scanController=controller;
    document.getElementById('stop-search').hidden=false;
    let checked=0,found=0,unavailable=0;
    try{
      for(const room of targets){
        let before=null,old=null;
        while(version===scanVersion){
          let page;
          try{
            page=await api(`/api/rooms/${room.id}/messages?limit=40${before?'&before_id='+before:''}`,{signal:controller.signal});
            if(old===null&&page.some(m=>m.key_version>=0))old=await api(`/api/rooms/${room.id}/legacy-keys`,{signal:controller.signal});
          }catch(error){
            if(version!==scanVersion)return;
            if(error.status===403||error.status===404){unavailable++;break;}
            throw error;
          }
          if(version!==scanVersion)return;
          for(const message of [...page].reverse()){
            const plain=tryDecrypt(message,old||[]);
            if(!plain||!historyMatches(message,plain,criteria))continue;
            renderHistoryResult(room,message,plain);
            if(++found>=100)break;
          }
          checked+=page.length;
          historyStatus.textContent=`Проверено: ${checked}. Найдено: ${found}.`;
          if(found>=100||page.length<40)break;
          const next=page[0]?.id;
          if(!next||(before!==null&&next>=before))break;
          before=next;
        }
        if(found>=100||version!==scanVersion)break;
      }
      if(version===scanVersion){
        historyStatus.textContent=`Проверено: ${checked}. Найдено: ${found}.`+(found>=100?' Показаны первые 100 совпадений.':' Поиск завершён.')+(unavailable?` Недоступных чатов: ${unavailable}.`:'');
        if(!found){const empty=document.createElement('p');empty.className='muted';empty.textContent='Совпадений не найдено.';historyResults.append(empty);}
      }
    }catch(error){if(version===scanVersion)historyStatus.textContent='Ошибка поиска: '+error.message;}
    finally{if(version===scanVersion){scanController=null;document.getElementById('stop-search').hidden=true;}}
  }
  document.getElementById('stop-search').onclick=()=>{
    stopScan(false);historyStatus.textContent=(historyStatus.textContent+' Поиск остановлен.').trim();
  };
  document.getElementById('search-reset').onclick=()=>{stopScan();clearSearchFields();renderMessages();};
  document.getElementById('show-favorites').onclick=()=>{
    document.getElementById('chat-tools').open=true;clearSearchFields();starredOnly.checked=true;renderMessages();runHistorySearch('all');
  };
  document.getElementById('history-search').onclick=()=>runHistorySearch('all');
  document.getElementById('room-history-search').onclick=()=>runHistorySearch('room');
  document.getElementById('folder-history-search').onclick=()=>runHistorySearch('folder');
  document.getElementById('global-search-open').onclick=()=>{
    document.body.classList.add('global-search-open');document.getElementById('chat-tools').open=true;
    updateSearchSenders();search.focus();
  };
  document.getElementById('search-close').onclick=()=>{
    stopScan();clearSearchFields();document.body.classList.remove('global-search-open');document.getElementById('chat-tools').open=false;renderMessages();
  };
  document.getElementById('chat-tools').addEventListener('toggle',event=>{
    if(!event.target.open&&(document.body.classList.contains('global-search-open')||historyCriteria().any||scanController)){
      stopScan();clearSearchFields();document.body.classList.remove('global-search-open');renderMessages();
    }
  });
  for(const field of [search,searchSender]){
    field.addEventListener('keydown',event=>{
      if(event.key==='Enter'){event.preventDefault();runHistorySearch(document.body.classList.contains('global-search-open')||!currentRoom?'all':'room');}
    });
  }

  // Account-owned folder metadata, independent of room membership.
  let folders=[],folderLoadVersion=0,folderLoadError='',folderTabsSignature='';
  const folderTabs=document.getElementById('folder-tabs');
  const folderDialog=document.getElementById('folder-dialog');
  const folderDialogTabs=document.getElementById('folder-dialog-tabs');
  const folderName=document.getElementById('folder-name');
  const folderRoomSearch=document.getElementById('folder-room-search');
  const folderRoomList=document.getElementById('folder-room-list');
  const folderStatus=document.getElementById('folder-status');
  const folderSave=document.getElementById('folder-save');
  const folderDelete=document.getElementById('folder-delete');
  const folderClose=document.getElementById('folder-close');
  let folderDraft=null,folderBusy=false,folderPreselect=null;
  const joinedForFolder=room=>Boolean(room.id>0&&(room.joined||room.community_id)&&!room.is_favorites);
  const folderAssignable=room=>joinedForFolder(room)&&!room.is_saved;
  const activeFolder=()=>roomFilter.startsWith('folder:')?folders.find(f=>f.id===Number(roomFilter.slice(7))):null;
  function paintFolderTabs(){
    if(roomFilter.startsWith('folder:')&&!activeFolder())roomFilter='all';
    document.querySelectorAll('#room-filters [data-filter]').forEach(button=>button.setAttribute('aria-pressed',String(button.dataset.filter===roomFilter)));
    document.getElementById('manage-folders').textContent=folders.length?'＋':'＋ Папки';
    const data=folders.map(folder=>({
      id:folder.id,name:folder.name,unread:rooms.filter(r=>folder.room_ids.includes(r.id)).reduce((count,r)=>count+Number(r.unread_count||0),0),
      active:roomFilter==='folder:'+folder.id,
    }));
    const signature=JSON.stringify(data);
    if(signature!==folderTabsSignature){
      folderTabsSignature=signature;
      const scroll=folderTabs.scrollLeft;
      folderTabs.replaceChildren();
      for(const folder of data){
        const button=document.createElement('button');button.type='button';button.dataset.folderId=String(folder.id);
        button.textContent=folder.name;button.title=folder.name;button.setAttribute('aria-pressed',String(folder.active));
        if(folder.unread){
          const badge=document.createElement('span');badge.className='folder-tab-count';badge.textContent=folder.unread>99?'99+':String(folder.unread);button.append(badge);
        }
        button.onclick=()=>{stopScan();roomFilter='folder:'+folder.id;paintFolderTabs();filterRoomList();};
        folderTabs.append(button);
      }
      folderTabs.scrollLeft=scroll;
    }
    const folderSearchButton=document.getElementById('folder-history-search');
    folderSearchButton.hidden=!activeFolder();
    if(activeFolder())folderSearchButton.textContent='В папке «'+activeFolder().name+'»';
  }
  async function loadFolders(){
    const version=++folderLoadVersion;
    try{
      const data=await api('/api/folders');
      if(version!==folderLoadVersion)return;
      folders=data;folderLoadError='';paintFolderTabs();filterRoomList();
    }catch(error){
      if(version===folderLoadVersion)folderLoadError='Папки недоступны: '+error.message;
    }
  }
  function draftDirty(){
    if(!folderDraft)return false;
    return folderName.value.trim()!==folderDraft.initialName||
      JSON.stringify([...folderDraft.roomIds].sort((a,b)=>a-b))!==JSON.stringify(folderDraft.initialIds);
  }
  function selectFolderDraft(folder){
    const initialIds=[...(folder?.room_ids||[])].sort((a,b)=>a-b);
    folderDraft={id:folder?.id||null,revision:folder?.revision||null,initialName:folder?.name||'',initialIds,roomIds:new Set(initialIds)};
    if(folderPreselect&&rooms.some(r=>r.id===folderPreselect&&folderAssignable(r)))folderDraft.roomIds.add(folderPreselect);
    folderName.value=folderDraft.initialName;folderRoomSearch.value='';folderStatus.textContent='';
    paintFolderDialog();
  }
  function paintFolderDialog(){
    folderDialogTabs.replaceChildren();
    for(const folder of [{id:null,name:'＋ Новая'},...folders]){
      const button=document.createElement('button');button.type='button';button.textContent=folder.name;
      button.dataset.folderEdit=folder.id===null?'new':String(folder.id);
      button.setAttribute('aria-pressed',String(folderDraft?.id===folder.id));button.disabled=folderBusy;
      button.onclick=()=>{
        if(folderBusy||folderDraft?.id===folder.id)return;
        if(draftDirty()&&!confirm('Не сохранять изменения этой папки?'))return;
        selectFolderDraft(folder.id===null?null:folder);
      };
      folderDialogTabs.append(button);
    }
    folderDelete.hidden=!folderDraft?.id;
    folderDelete.disabled=folderBusy;
    folderName.disabled=folderBusy||Boolean(folderLoadError);
    folderRoomSearch.disabled=folderBusy||Boolean(folderLoadError);
    folderClose.disabled=folderBusy;
    paintFolderRooms();
  }
  function paintFolderRooms(){
    folderRoomList.replaceChildren();
    if(!folderDraft)return;
    const query=folderRoomSearch.value.trim().toLocaleLowerCase();
    const available=rooms.filter(folderAssignable).filter(r=>r.name.toLocaleLowerCase().includes(query));
    for(const room of available){
      const label=document.createElement('label');label.className='folder-room-choice';label.dataset.folderRoom=String(room.id);
      const input=document.createElement('input');input.type='checkbox';input.checked=folderDraft.roomIds.has(room.id);input.disabled=folderBusy||Boolean(folderLoadError);
      const name=document.createElement('span');name.className='folder-room-name';name.textContent=room.name+(room.preference_state==='archived'?' · Архив':'');
      const avatar=document.createElement('span');avatar.innerHTML=avatarMarkup(room.avatar_url||room.cover_url,room.avatar_id||room.id,room.name);
      label.append(input,avatar,name);
      input.onchange=()=>{
        if(input.checked&&folderDraft.roomIds.size>=200){input.checked=false;folderStatus.textContent='Не более 200 чатов в папке.';return;}
        if(input.checked)folderDraft.roomIds.add(room.id);else folderDraft.roomIds.delete(room.id);
        updateFolderSave();
      };
      folderRoomList.append(label);
    }
    if(!available.length){
      const empty=document.createElement('p');empty.className='muted';empty.textContent='Нет подходящих чатов';folderRoomList.append(empty);
    }
    updateFolderSave();
  }
  function updateFolderSave(){
    const count=folderDraft?.roomIds.size||0;
    folderSave.disabled=folderBusy||Boolean(folderLoadError)||!folderName.value.trim()||count>200||(!folderDraft?.id&&folders.length>=20);
    folderSave.textContent=folderBusy?'Сохраняю…':'Сохранить · '+count;
  }
  async function openFolderManager(preselect=null){
    if(folderBusy||folderDialog.open)return;
    document.querySelectorAll('.room-more-menu[open]').forEach(menu=>menu.open=false);
    await loadFolders();
    folderPreselect=preselect;
    selectFolderDraft(activeFolder()||(preselect?folders[0]:null)||null);
    if(folderLoadError)folderStatus.textContent=folderLoadError;
    folderDialog.showModal();folderName.focus();
  }
  window.openFolderManager=openFolderManager;
  document.getElementById('manage-folders').onclick=()=>openFolderManager();
  folderName.oninput=updateFolderSave;
  folderRoomSearch.oninput=paintFolderRooms;
  function closeFolderDialog(){
    if(folderBusy)return;
    if(draftDirty()&&!confirm('Закрыть без сохранения изменений папки?'))return;
    folderDialog.close();
  }
  folderClose.onclick=closeFolderDialog;
  folderDialog.addEventListener('cancel',event=>{event.preventDefault();closeFolderDialog();});
  folderDialog.addEventListener('close',()=>{folderDraft=null;folderPreselect=null;});
  folderSave.onclick=async()=>{
    if(!folderDraft||folderBusy||folderSave.disabled)return;
    const draft=folderDraft,name=folderName.value.trim();
    const ids=[...draft.roomIds].sort((a,b)=>a-b);
    folderBusy=true;paintFolderDialog();
    try{
      const result=await api(draft.id?`/api/folders/${draft.id}`:'/api/folders',{method:draft.id?'PUT':'POST',body:JSON.stringify({name,room_ids:ids,...(draft.id?{revision:draft.revision}:{})})});
      // Invalidate any earlier list request before selecting the saved folder.
      ++folderLoadVersion;folders=[...folders.filter(f=>f.id!==result.id),result].sort((a,b)=>a.id-b.id);
      roomFilter='folder:'+result.id;paintFolderTabs();filterRoomList();
      folderBusy=false;folderDialog.close();showActionToast('Папка сохранена');await loadFolders();
    }catch(error){folderStatus.textContent=error.message; if(error.status===409||error.status===404){await loadFolders();}}
    finally{folderBusy=false;if(folderDialog.open)paintFolderDialog();}
  };
  folderDelete.onclick=async()=>{
    if(!folderDraft?.id||folderBusy||!confirm('Удалить только папку? Чаты и переписка останутся.'))return;
    const draft=folderDraft;
    folderBusy=true;paintFolderDialog();
    try{
      await api(`/api/folders/${draft.id}?revision=${draft.revision}`,{method:'DELETE'});
      ++folderLoadVersion;folders=folders.filter(f=>f.id!==draft.id);paintFolderTabs();filterRoomList();
      folderBusy=false;folderDialog.close();showActionToast('Папка удалена');await loadFolders();
    }catch(error){folderStatus.textContent=error.message;if(error.status===409||error.status===404)await loadFolders();}
    finally{folderBusy=false;if(folderDialog.open)paintFolderDialog();}
  };

  function filterRoomList() {
    const needle = roomSearch.value.trim().toLocaleLowerCase();
    const folder=activeFolder();
    const matchesKind = item => folder ? folder.room_ids.includes(Number(item.dataset.roomId)) : roomFilter === 'archive' ? item.dataset.preference === 'archived' :
      item.dataset.preference !== 'archived' && (roomFilter === 'all' ||
      (roomFilter === 'unread' && item.dataset.unread === '1') || roomFilter === item.dataset.kind);
    const items = [...document.querySelectorAll('#rooms-list .room-item')];
    items.forEach(item => {
      item.hidden = !matchesKind(item) || !String(item.dataset.roomName||'').toLocaleLowerCase().includes(needle);
    });
    document.querySelectorAll('#rooms-list .community-item').forEach(group => {
      if(folder){group.hidden=true;return;}
      const matchesGroup = (group.querySelector(':scope > summary')?.textContent || '').toLocaleLowerCase().includes(needle);
      const children = [...group.querySelectorAll('.community-room')];
      children.forEach(item => {
        item.hidden = !matchesKind(item) || !(matchesGroup || item.textContent.toLocaleLowerCase().includes(needle));
      });
      const visibleRooms = children.some(room => !room.hidden);
      group.hidden = !visibleRooms && !(roomFilter === 'all' && matchesGroup);
      if (needle && !group.hidden) group.open = true;
    });
    const empty = document.getElementById('room-list-empty');
    empty.textContent = folder&&!needle ? 'Папка пока пуста' : roomFilter === 'archive' && !needle ? 'Архив пока пуст' :
      needle || roomFilter !== 'all' ? 'Подходящих чатов нет' : rooms.some(r=>r.is_saved)?'Других чатов пока нет':'Чатов пока нет';
    empty.hidden = items.some(item=>!item.hidden) ||
      [...document.querySelectorAll('#rooms-list .community-item')].some(item=>!item.hidden);
    const archiveUnread=rooms.filter(room=>room.preference_state==='archived').reduce((n,room)=>n+Number(room.unread_count||0),0);
    const badge=document.getElementById('archive-unread');
    badge.hidden=!archiveUnread;
    badge.textContent=archiveUnread>99?'99+':String(archiveUnread);
  }
  document.getElementById('room-filters').addEventListener('click', event => {
    const filter = event.target.closest('[data-filter]');
    if (!filter) return;
    stopScan();roomFilter = filter.dataset.filter;
    paintFolderTabs();
    filterRoomList();
  });
  function applyRoomColors(roomId, colors) {
    for (const key of ['text', 'background']) {
      if (colors[key] && !/^#[0-9a-f]{6}$/i.test(colors[key])) return;
    }
    if (colors.text || colors.background) roomColors[roomId] = colors;
    else delete roomColors[roomId];
    localStorage.setItem(roomColorsKey, JSON.stringify(roomColors));
    loadRooms();
  }
  window.setRoomColorPreset = function(roomId, presetIndex) {
    const preset = colorPresets[Number(presetIndex)];
    if (preset) {
      const current = roomColors[roomId] || {};
      applyRoomColors(roomId, {text:preset.text || current.text || '', background:preset.background || current.background || ''});
    }
  };
  window.setRoomCustomColor = function(roomId, type, value) {
    const colors = {...(roomColors[roomId] || {})};
    colors[type] = value.toLowerCase();
    applyRoomColors(roomId, colors);
  };
  window.resetRoomColors = function(roomId) { applyRoomColors(roomId, {text:'', background:''}); };
  window.showRoomColors = function(roomId) {
    document.querySelectorAll('.room-color-control[open]').forEach(item=>{item.open=false;});
    const palette = document.getElementById(`room-colors-${roomId}`);
    if (palette) { palette.open = true; palette.querySelector('.room-color-panel')?.scrollIntoView({block:'nearest'}); }
  };
  document.getElementById('rooms-list').addEventListener('pointerdown', event => {
    if (event.target.closest('.room-color-control')) event.stopPropagation();
  });
  document.getElementById('rooms-list').addEventListener('click', event => {
    if (event.target.closest('.room-color-control')) event.stopPropagation();
  });
  document.getElementById('rooms-list').addEventListener('change', event => {
    if (event.target.closest('.room-color-control')) event.stopPropagation();
  });
  document.getElementById('rooms-list').addEventListener('toggle', event => {
    if (event.target.matches('.room-color-control')) event.stopPropagation();
  }, true);
  document.addEventListener('click', event => {
    if (!event.target.closest('.room-more-menu')) document.querySelectorAll('.room-more-menu[open]').forEach(menu=>{menu.open=false;});
  });
  roomSearch.oninput = filterRoomList;
  document.getElementById('reply-cancel').onclick=()=>{setReply(null);saveNormalDraft(currentRoom);};
  document.getElementById('create-poll').onclick=async()=>{
    const question=prompt('Вопрос опроса:')?.trim();
    if(!question)return;
    const raw=prompt('Введите варианты ответа, каждый с новой строки:');
    if(raw===null)return;
    const labels=[...new Set(raw.split(/\r?\n/).map(value=>value.trim()).filter(Boolean))];
    if(labels.length<2 || labels.length>10){alert('Нужно указать от 2 до 10 неповторяющихся вариантов.');return;}
    const multiple_choice=confirm('Разрешить выбирать несколько вариантов? ОК — да, Отмена — только один.');
    try {
      await send(currentRoom,{type:'poll',poll:{question,multiple_choice,options:labels.map(label=>({id:Array.from(S.randombytes_buf(16),byte=>byte.toString(16).padStart(2,'0')).join(''),label})),created_at:Date.now()}});
      document.getElementById('chat-tools').open=false;
    } catch(error){alert('Не удалось создать опрос: '+error.message);}
  };
  for(const field of [search,searchSender,searchKind,searchFrom,searchTo,starredOnly]){
    field.addEventListener('input',()=>{stopScan();renderMessages();if(historyCriteria().invalid)historyStatus.textContent='Начальная дата должна быть не позже конечной.';});
  }
  function replyToMessage(id){
    if(!currentRoom||!identity)return;
    if(activeEdit()){showActionToast('Сначала завершите редактирование.');return;}
    const msg=currentMessages.find(message=>message.id===id);
    const plain=msg&&(msg.plaintext||tryDecrypt(msg));
    if(!plain||msg.pending)return;
    setReply({id:msg.id,author:msg.sender_display_name || msg.sender_username,
      quote:String(plain.type==='file'?fileLabel(plain):plain.text || plain.name || '').slice(0,160)});
    saveNormalDraft(currentRoom);
    document.getElementById('msg-input').focus();
  }
  document.getElementById('messages').addEventListener('click',e=>{
    const jump=e.target.closest('[data-jump-message]');
    if(jump){
      const target=Number(jump.dataset.jumpMessage),row=jump.closest('.msg[data-message-id]');
      if(target>0&&row)navigateQuote(Number(row.dataset.messageId),target);
      return;
    }
    const copy=e.target.closest('[data-copy-message]');
    if(copy){copyMessage(Number(copy.dataset.copyMessage));return;}
    const btn=e.target.closest('[data-reply]');if(btn)replyToMessage(Number(btn.dataset.reply));
  });
  // A deliberate horizontal swipe on the message itself replies without
  // intercepting vertical scrolling, playback, links or other controls.
  let replyGesture=null;
  messagesBox.addEventListener('touchstart',event=>{
    if(selecting||event.touches.length!==1||event.target.closest('button,a,audio,video,input,textarea,.message-menu')){replyGesture=null;return;}
    const row=event.target.closest('.msg[id]');
    if(!row){replyGesture=null;return;}
    const touch=event.changedTouches[0];
    replyGesture={id:Number(row.id.replace('message-','')),touch:touch.identifier,x:touch.clientX,y:touch.clientY};
  },{passive:true});
  messagesBox.addEventListener('touchcancel',()=>{replyGesture=null;},{passive:true});
  messagesBox.addEventListener('touchend',event=>{
    const gesture=replyGesture;replyGesture=null;
    if(selecting||!gesture)return;
    const touch=[...event.changedTouches].find(item=>item.identifier===gesture.touch);
    if(!touch)return;
    const dx=Math.abs(touch.clientX-gesture.x),dy=Math.abs(touch.clientY-gesture.y);
    if(dx>=62&&dy<dx*.4)replyToMessage(gesture.id);
  },{passive:true});
  const mediaCache = new Map();
  function mediaKey(message){return `${message.room_id}:${message.id}`;}
  function voiceDuration(plain){
    const ms=Number(plain?.voice_note?.duration_ms);
    return Number.isFinite(ms)&&ms>0&&ms<=10*60*1000 ? ms : 0;
  }
  function durationLabel(ms){
    const seconds=Math.max(0,Math.round(Number(ms||0)/1000));
    return Math.floor(seconds/60)+':'+String(seconds%60).padStart(2,'0');
  }
  function mediaKind(plain){
    const mime=String(plain?.mime||'').toLowerCase();
    return mime.startsWith('image/')?'image':mime.startsWith('video/')?'video':mime.startsWith('audio/')?'audio':'file';
  }
  function clearMediaEntry(entry){
    entry?.controller?.abort();
    if(entry?.url)URL.revokeObjectURL(entry.url);
  }
  function clearMediaCache(){
    closeMediaViewer();
    closeMediaGallery();
    for(const entry of mediaCache.values())clearMediaEntry(entry);
    mediaCache.clear();
  }
  function pruneMediaCache(){
    const keys=new Set(currentMessages.map(mediaKey));
    for(const [key,entry] of mediaCache)if(!keys.has(key)){
      if(viewerKey===key)closeMediaViewer();
      clearMediaEntry(entry);mediaCache.delete(key);
    }
  }
  function getMediaEntry(message, plain){
    const key=mediaKey(message);
    let entry=mediaCache.get(key);
    if(entry)return entry;
    entry={state:'idle',url:null,error:null,controller:null,bytes:0};
    mediaCache.set(key,entry);
    if(plain.data_b64){
      try{
        const blob=new Blob([b64decode(plain.data_b64)],{type:plain.mime||'application/octet-stream'});
        entry.url=URL.createObjectURL(blob);entry.bytes=blob.size;entry.state='ready';
      }catch(_){entry.state='error';entry.error='Не удалось прочитать вложение.';}
    }
    return entry;
  }
  async function decryptLargeAttachment(message, plain, signal){
    const count=Number(plain.chunk_count), size=Number(plain.size);
    const maxSize=200*1024*1024;
    if(!Number.isInteger(count)||count<1||count>800||!Number.isInteger(size)||size<1||size>maxSize||
       !/^[a-f0-9]{32}$/i.test(String(message.attachment_id||''))||!message.file_envelope)
      throw Error('Некорректное зашифрованное вложение.');
    const fileKey=unbox(message.file_envelope,message.sender_key),parts=[];
    let total=0;
    for(let i=0;i<count;i++){
      const response=await fetch(`/chat/api/attachments/${message.attachment_id}/chunks/${i}`,{
        signal,credentials:'same-origin',headers:{'X-Chat-User':String(ME)}
      });
      if(!response.ok)throw Error('Не удалось получить файл.');
      const encrypted=new Uint8Array(await response.arrayBuffer());
      if(encrypted.length<40||encrypted.length>256*1024+40)throw Error('Некорректная часть файла.');
      const part=S.crypto_secretbox_open_easy(encrypted.slice(24),encrypted.slice(0,24),fileKey);
      total+=part.length;
      if(total>size)throw Error('Некорректный размер вложения.');
      parts.push(part);
    }
    if(total!==size)throw Error('Размер вложения не совпадает.');
    return new Blob(parts,{type:plain.mime||'application/octet-stream'});
  }
  async function loadEncryptedMedia(messageId){
    const message=currentMessages.find(item=>item.id===messageId);
    const plain=message && (message.plaintext||tryDecrypt(message));
    if(!plain || plain.type!=='file' || message.key_version!==-2)return;
    const key=mediaKey(message),entry=getMediaEntry(message,plain);
    if(entry.state==='ready'||entry.state==='loading')return;
    if([...mediaCache.values()].some(item=>item.state==='loading')){
      entry.state='error';entry.error='Сначала завершите текущую загрузку.';renderMessages();return;
    }
    entry.state='loading';entry.error=null;entry.controller=new AbortController();
    renderMessages();
    try{
      const blob=await decryptLargeAttachment(message,plain,entry.controller.signal);
      if(mediaCache.get(key)!==entry)return;
      entry.url=URL.createObjectURL(blob);entry.bytes=blob.size;entry.state='ready';
      // Keep at most a bounded set of loaded large files in memory. An active
      // player or open viewer is left untouched until the user finishes with it.
      let total=[...mediaCache.values()].reduce((sum,item)=>sum+item.bytes,0);
      for(const [oldKey,old] of mediaCache){
        if(total<=256*1024*1024)break;
        const playing=[...document.querySelectorAll('.chat-media-player')].some(player=>player.dataset.mediaKey===oldKey&&!player.paused);
        if(oldKey===key||oldKey===viewerKey||playing||!old.url)continue;
        total-=old.bytes;clearMediaEntry(old);mediaCache.delete(oldKey);
      }
    }catch(error){
      if(mediaCache.get(key)!==entry)return;
      entry.state=error.name==='AbortError'?'idle':'error';
      entry.error=error.name==='AbortError'?'Загрузка отменена.':error.message||'Не удалось получить вложение.';
    }finally{
      if(mediaCache.get(key)===entry){entry.controller=null;renderMessages();}
    }
  }
  function fileLabel(plain){
    const duration=voiceDuration(plain);
    return duration && mediaKind(plain)==='audio' ? 'Голосовое сообщение · '+durationLabel(duration) : String(plain.name||'Вложение');
  }
  function fileMarkup(message,plain){
    const entry=getMediaEntry(message,plain),id=Number(message.id);
    const kind=mediaKind(plain),name=fileLabel(plain),duration=voiceDuration(plain);
    const isVoice=kind==='audio'&&duration>0;
    const size=formatFileSize(Number(plain.size)||0);
    if(entry.state!=='ready'){
      const canLoad=message.key_version===-2;
      return `<div class="chat-file-card"><span class="chat-file-icon">${isVoice?'🎙':kind==='image'?'🖼':kind==='video'?'▶':'📎'}</span><div class="chat-file-info"><strong>${esc(name)}</strong><small>${esc(size)} · ${entry.state==='loading'?'Загрузка…':'Зашифрованный файл'}</small>${entry.error?`<small class="media-error">${esc(entry.error)}</small>`:''}</div>${canLoad?(entry.state==='loading'?`<button type="button" class="media-open-btn" data-cancel-media="${id}">Отмена</button>`:`<button type="button" class="media-open-btn" data-load-media="${id}">${entry.state==='error'?'Повторить':'Открыть'}</button>`):''}</div>`;
    }
    const url=entry.url,key=esc(mediaKey(message));
    const download=`<a class="file-link" href="${url}" download="${esc(plain.name||'attachment')}">⇩ ${esc(isVoice?'Скачать':plain.name||'Скачать файл')} <span class="muted">(${esc(size)})</span></a>`;
    if(kind==='audio')return `<div class="voice-message ${isVoice?'is-voice-note':''}"><div class="voice-message-heading"><span aria-hidden="true">${isVoice?'🎙':'♫'}</span><strong>${esc(name)}</strong></div><audio class="chat-media-player" data-media-key="${key}" controls preload="metadata" src="${url}" aria-label="${esc(name)}"></audio>${download}</div>`;
    if(kind==='image' && plain.display_mode==='inline')return `<button class="chat-image-open" type="button" data-open-media="${id}" aria-label="Открыть изображение ${esc(plain.name)}"><img class="chat-image" src="${url}" alt="${esc(plain.name||'Изображение')}" loading="lazy" onerror="this.hidden=true;this.parentElement.classList.add('image-unavailable')"></button>${download}`;
    if(kind==='video')return `<video class="chat-media-player chat-video" data-media-key="${key}" controls preload="metadata" playsinline src="${url}"></video><div class="media-file-actions"><button type="button" class="media-open-btn" data-open-media="${id}">Открыть видео</button>${download}</div>`;
    if(kind==='image')return `<div class="media-file-actions"><button type="button" class="media-open-btn" data-open-media="${id}">Открыть фото</button>${download}</div>`;
    return download;
  }
  const viewerDialog=document.getElementById('media-viewer');
  const viewerContent=document.getElementById('media-viewer-content');
  const galleryDialog=document.getElementById('media-gallery');
  let viewerKey=null, galleryRoom=null, galleryVersion=0, galleryBefore=null, galleryDone=false, galleryBusy=false, galleryFilter='all', galleryItems=[], galleryError='';
  const galleryUrls=[];
  const galleryList=document.getElementById('media-gallery-list');
  const galleryStatus=document.getElementById('media-gallery-status');
  const galleryMore=document.getElementById('media-gallery-more');

  function loadedImages(){
    return currentMessages.filter(message=>{
      const plain=message.plaintext||tryDecrypt(message);
      return plain?.type==='file'&&mediaKind(plain)==='image'&&mediaCache.get(mediaKey(message))?.state==='ready';
    });
  }
  function showMediaViewer(messageId){
    const message=currentMessages.find(item=>item.id===messageId);
    const plain=message && (message.plaintext||tryDecrypt(message));
    const entry=message&&mediaCache.get(mediaKey(message));
    if(!plain||entry?.state!=='ready'||!['image','video'].includes(mediaKind(plain)))return;
    viewerKey=mediaKey(message);
    const kind=mediaKind(plain);
    const element=document.createElement(kind==='image'?'img':'video');
    element.src=entry.url;
    if(kind==='image')element.alt=String(plain.name||'Изображение');
    else{element.controls=true;element.playsInline=true;element.preload='metadata';}
    viewerContent.querySelector('video')?.pause();
    viewerContent.replaceChildren(element);
    document.getElementById('media-viewer-title').textContent=String(plain.name||'Медиа');
    const download=document.getElementById('media-download');
    download.href=entry.url;download.download=String(plain.name||'attachment');
    const images=loadedImages(),index=images.findIndex(item=>mediaKey(item)===viewerKey);
    document.getElementById('media-prev').disabled=kind!=='image'||index<=0;
    document.getElementById('media-next').disabled=kind!=='image'||index<0||index>=images.length-1;
    if(!viewerDialog.open)viewerDialog.showModal();
  }
  function closeMediaViewer(){
    if(viewerDialog.open)viewerDialog.close();
    viewerContent.querySelector('video')?.pause();
    viewerContent.replaceChildren();viewerKey=null;
    document.getElementById('media-download').removeAttribute('href');
  }
  function galleryImages(){return galleryItems.filter(item=>item.kind==='image'&&item.thumbnailUrl);}
  function showGalleryImage(messageId){
    const images=galleryImages(),index=images.findIndex(item=>item.id===messageId),item=images[index];
    if(!item)return;
    viewerKey='gallery:'+item.id;
    const image=document.createElement('img');image.src=item.thumbnailUrl;image.alt=item.name;
    viewerContent.querySelector('video')?.pause();viewerContent.replaceChildren(image);
    document.getElementById('media-viewer-title').textContent=item.name;
    const download=document.getElementById('media-download');
    download.href=item.thumbnailUrl;download.download=item.name;
    document.getElementById('media-prev').disabled=index<=0;
    document.getElementById('media-next').disabled=index>=images.length-1;
    if(!viewerDialog.open)viewerDialog.showModal();
  }
  function stepMediaViewer(delta){
    if(viewerKey?.startsWith('gallery:')){
      const images=galleryImages(),index=images.findIndex(item=>'gallery:'+item.id===viewerKey);
      if(index>=0&&images[index+delta])showGalleryImage(images[index+delta].id);
      return;
    }
    const images=loadedImages(),index=images.findIndex(item=>mediaKey(item)===viewerKey);
    if(index>=0&&images[index+delta])showMediaViewer(images[index+delta].id);
  }
  document.getElementById('media-viewer-close').onclick=closeMediaViewer;
  document.getElementById('media-prev').onclick=()=>stepMediaViewer(-1);
  document.getElementById('media-next').onclick=()=>stepMediaViewer(1);
  viewerDialog.addEventListener('keydown',event=>{
    if(event.key==='ArrowLeft'){event.preventDefault();stepMediaViewer(-1);}
    if(event.key==='ArrowRight'){event.preventDefault();stepMediaViewer(1);}
  });
  viewerDialog.addEventListener('close',()=>{closeMediaViewer();scheduleReadCursor();});

  function renderGallery(){
    galleryList.replaceChildren();
    const filtered=galleryItems.filter(item=>galleryFilter==='all'||item.kind===galleryFilter);
    for(const item of filtered){
      const button=document.createElement('button');button.type='button';button.className='gallery-file';
      const icon=document.createElement('span');icon.className='gallery-icon';icon.textContent=item.kind==='image'?'🖼':item.kind==='video'?'▶':item.kind==='audio'?'🎙':'📎';
      if(item.thumbnailUrl){
        const thumb=document.createElement('img');thumb.src=item.thumbnailUrl;thumb.alt='';thumb.loading='lazy';
        icon.replaceChildren(thumb);icon.classList.add('gallery-thumbnail');
      }
      const info=document.createElement('span');info.className='gallery-file-info';
      const name=document.createElement('strong');name.textContent=item.name;
      const detail=document.createElement('small');detail.textContent=[formatFileSize(item.size),dayLabel(chatDate(item.created_at))].filter(Boolean).join(' · ');
      info.append(name,detail);button.append(icon,info);
      button.onclick=async()=>{
        if(item.thumbnailUrl){showGalleryImage(item.id);return;}
        const roomId=galleryRoom;
        closeMediaGallery();
        if(currentRoom!==roomId)return;
        try{await jumpToMessage(item.id);}
        catch(error){status('Не удалось открыть вложение: '+error.message);}
      };
      galleryList.append(button);
    }
    galleryStatus.textContent=galleryBusy?'Загрузка и расшифровка…':galleryError||(!filtered.length?
      (galleryDone?'В этой категории нет вложений.':'Пока нет вложений в загруженной части истории.'):
      `Найдено: ${filtered.length}${galleryDone?' · Вся история загружена':''}`);
    galleryMore.hidden=galleryDone;galleryMore.disabled=galleryBusy;
  }
  async function loadGalleryPage(){
    if(galleryBusy||galleryDone||!galleryRoom)return;
    const rid=galleryRoom,version=galleryVersion;
    galleryBusy=true;galleryError='';renderGallery();
    try{
      const list=await api(`/api/rooms/${rid}/messages?limit=40${galleryBefore?'&before_id='+galleryBefore:''}`);
      const old=list.some(message=>message.key_version>=0)?await api(`/api/rooms/${rid}/legacy-keys`):[];
      if(version!==galleryVersion||rid!==galleryRoom||rid!==currentRoom)return;
      for(const message of [...list].reverse()){
        const plain=tryDecrypt(message,old||[]);
        if(plain?.type!=='file'||galleryItems.some(item=>item.id===message.id))continue;
        // Only decrypted metadata is retained here; files are loaded in history on demand.
        const item={id:message.id,name:fileLabel(plain),kind:mediaKind(plain),
          size:Math.max(0,Number(plain.size)||0),created_at:message.created_at};
        // Inline photos already arrived encrypted with the page; build a local
        // thumbnail without fetching large file chunks. Bound memory by 60 images.
        if(item.kind==='image'&&plain.data_b64&&item.size<=512*1024&&galleryUrls.length<60){
          try{
            item.thumbnailUrl=URL.createObjectURL(new Blob([b64decode(plain.data_b64)],{type:plain.mime||'application/octet-stream'}));
            galleryUrls.push(item.thumbnailUrl);
          }catch(_){}
        }
        galleryItems.push(item);
      }
      galleryBefore=list[0]?.id||null;
      galleryDone=list.length<40||!galleryBefore;
    }catch(error){
      if(version!==galleryVersion)return;
      galleryError='Не удалось загрузить медиа. Попробуйте ещё раз.';
      galleryBusy=false;return;
    }finally{
      if(version===galleryVersion){galleryBusy=false;renderGallery();}
    }
  }
  function openMediaGallery(){
    if(!currentRoom||!identity)return;
    document.getElementById('room-header-menu').open=false;
    ++galleryVersion;galleryRoom=currentRoom;galleryBefore=null;galleryDone=false;galleryBusy=false;galleryFilter='all';galleryItems=[];galleryError='';
    document.querySelectorAll('#media-gallery-filters [data-media-filter]').forEach(button=>button.setAttribute('aria-pressed',String(button.dataset.mediaFilter==='all')));
    galleryDialog.showModal();loadGalleryPage();
  }
  function closeMediaGallery(){
    if(viewerKey?.startsWith('gallery:'))closeMediaViewer();
    ++galleryVersion;galleryRoom=null;galleryItems=[];galleryBusy=false;
    for(const url of galleryUrls.splice(0))URL.revokeObjectURL(url);
    if(galleryDialog.open)galleryDialog.close();
  }
  document.getElementById('room-menu-media').onclick=openMediaGallery;
  document.getElementById('media-gallery-close').onclick=closeMediaGallery;
  galleryDialog.addEventListener('close',()=>{if(galleryRoom!==null)closeMediaGallery();scheduleReadCursor();});
  galleryMore.onclick=loadGalleryPage;
  document.getElementById('media-gallery-filters').addEventListener('click',event=>{
    const button=event.target.closest('[data-media-filter]');
    if(!button)return;
    galleryFilter=button.dataset.mediaFilter;
    document.querySelectorAll('#media-gallery-filters [data-media-filter]').forEach(item=>item.setAttribute('aria-pressed',String(item===button)));
    renderGallery();
  });
  document.getElementById('messages').addEventListener('click',event=>{
    const cancel=event.target.closest('[data-cancel-media]');
    if(cancel){const message=currentMessages.find(item=>item.id===Number(cancel.dataset.cancelMedia));
      if(message)mediaCache.get(mediaKey(message))?.controller?.abort();return;}
    const load=event.target.closest('[data-load-media]');
    if(load){loadEncryptedMedia(Number(load.dataset.loadMedia));return;}
    const open=event.target.closest('[data-open-media]');
    if(open)showMediaViewer(Number(open.dataset.openMedia));
  });

  function readStatusMarkup(message) {
    const count=Number(message.read_receipts?.read_count||0);
    const total=Number(message.read_receipts?.recipient_count||0);
    if(total>0 && count>=total)return `<span class="message-sent message-read" title="Прочитано ${total} из ${total}" aria-label="Прочитано">✓✓</span>`;
    if(total>1 && count>0)return `<span class="message-sent message-partial" title="Прочитано ${count} из ${total}" aria-label="Прочитано ${count} из ${total}">✓ <small>${count}/${total}</small></span>`;
    return '<span class="message-sent" title="Сохранено в чате" aria-label="Отправлено">✓</span>';
  }
  function renderMessages() {
    const box = document.getElementById('messages');
    if (!box) return;
    const oldRows = [...box.querySelectorAll('.msg[id]')];
    const openMenuId=box.querySelector('.message-menu[open]')?.closest('.msg[id]')?.id;
    const anchor = oldRows.find(row => row.getBoundingClientRect().bottom > box.getBoundingClientRect().top);
    const anchorId = anchor?.id;
    const anchorOffset = anchor ? anchor.getBoundingClientRect().top - box.getBoundingClientRect().top : 0;
    // Reuse the media element itself on live history/receipt refreshes. Its
    // object URL remains valid, so playback does not restart with each message.
    const players=new Map([...box.querySelectorAll('.chat-media-player')].map(player=>[player.dataset.mediaKey,player]));
    pruneMediaCache();
    if (currentRoom===null){for(const player of players.values())player.pause();box.innerHTML='<div class="empty-chat welcome-state"><span aria-hidden="true">💬</span><strong>Выберите чат</strong><small>Начните переписку или откройте существующий диалог</small></div>';updateLatestButton();updateSelectionUI();return;}
    if (!currentMessages.length) {
      for(const player of players.values())player.pause();
      box.innerHTML = '<div class="empty-chat">Сообщений пока нет</div>';
      updateLatestButton();updateSelectionUI();
      return;
    }
    const criteria=historyCriteria();
    updateSearchSenders();
    let previousDay = null, previousMessage = null;
    box.innerHTML = currentMessages.map(m => {
      const plain = m.plaintext || tryDecrypt(m);
      const mine = m.sender_id === ME;
      const starred = favorites.has(m.id);
      if(!historyMatches(m,plain,criteria))return '';
      let body;
      if (plain && plain.type === 'file') {
        body = fileMarkup(m,plain);
      } else if (plain?.type === 'contact' && plain.contact) {
        body = esc(`👤 ${plain.contact.name || 'Контакт'} · пользователь #${plain.contact.user_id}`);
      } else if (plain?.type === 'poll' && plain.poll && Array.isArray(plain.poll.options)) {
        const votes=m.poll_votes || {counts:{},mine:null};
        const total=Object.values(votes.counts||{}).reduce((sum,count)=>sum+Number(count||0),0);
        const closed=Boolean(m.poll_closed_at);
        body=`<section class="poll-card ${closed?'closed':''}"><strong>📊 ${esc(plain.poll.question)}</strong>${closed?'<span class="poll-closed">Опрос закрыт</span>':''}${plain.poll.options.map(option=>{
          const count=Number(votes.counts?.[option.id]||0), percent=total?Math.round(count*100/total):0;
          const selected=(votes.mine||[]).includes(option.id);
          return `<button type="button" class="poll-option ${selected?'selected':''}" ${closed?'disabled':''} onclick="castPollVote(${m.id},'${esc(option.id)}')"><span>${esc(option.label)}</span><b>${count}</b><i style="width:${percent}%"></i></button>`;
        }).join('')}<small>${plain.poll.multiple_choice?'Можно выбрать несколько':'Один вариант'} · ${total} голосов</small></section>`;
        if(mine && !m.pending) body+=`<button type="button" class="poll-close-toggle" onclick="togglePollClosed(${m.id},${!closed})">${closed?'Открыть опрос':'Закрыть опрос'}</button>`;
      } else if (plain) {
        body = esc(plain.text);
      } else {
        body = '<i class="muted">🔒 Нет подходящего ключа для этого сообщения</i>';
      }
      const forwarded=plain?.forward;
      const date=chatDate(m.created_at), day=dayKey(date);
      const newDay=day && day!==previousDay;
      const grouped=!newDay && previousMessage && previousMessage.sender_id===m.sender_id &&
        date && previousMessage.date && Math.abs(date-previousMessage.date)<5*60*1000;
      previousDay=day; previousMessage={sender_id:m.sender_id,date};
      return `${newDay ? `<div class="message-date"><span>${esc(dayLabel(date))}</span></div>` : ''}
        <div id="message-${m.id}" data-message-id="${m.id}" data-selectable="${selectable(m)?1:0}" class="msg ${mine ? 'mine' : ''} ${grouped?'grouped':''} ${quoteHighlightId===m.id?'quote-jump-highlight':''}">
          ${avatarMarkup(m.sender_avatar, m.sender_id, mine ? 'Я' : (m.sender_display_name || m.sender_username || m.sender_id))}
          <div class="msg-body">
            <div class="msg-head">
              <b>${esc(mine ? 'Вы' : (m.sender_display_name || m.sender_username || m.sender_id))}</b>
              <span class="muted">${esc(timeLabel(m.created_at))}</span>${m.edited_at ? '<span class="muted">изменено</span>' : ''}
              ${m.pending ? '<span class="muted" title="Отправляется">⏳</span>' : mine ? readStatusMarkup(m) : ''}
            </div>
            ${plain?.reply ? `<button type="button" class="reply-quote" data-jump-message="${Number(plain.reply.id)||0}" ${Number(plain.reply.id)>0?'':'disabled'} aria-label="Перейти к исходному сообщению">${esc(plain.reply.author)}: ${esc(plain.reply.quote)}</button>` : ''}
            ${forwarded ? `<div class="forward-label">↗ ${forwarded.author ? `Переслано от ${esc(forwarded.author)}` : 'Пересланное сообщение'}</div>` : ''}
            ${!m.pending && plain && currentRoom ? `<button type="button" class="quick-reply" data-reply="${m.id}" title="Ответить" aria-label="Быстрый ответ">↩︎</button>` : ''}
            ${!m.pending ? `<details class="message-menu"><summary title="Действия с сообщением" aria-label="Действия с сообщением">⋯</summary><div class="msg-actions">${plain ? `<button class="msg-btn" data-reply="${m.id}">Ответить</button>` : ''}${forwardable(m) ? `<button type="button" class="msg-btn" onclick="forwardOwn(${m.id})">Переслать</button>` : ''}${selectable(m) ? `<button type="button" class="msg-btn" data-select-message="${m.id}">Выбрать</button>` : ''}${plain?.type==='text' ? `<button type="button" class="msg-btn" data-copy-message="${m.id}">Копировать текст</button>` : ''}${['👍','❤️','😂','😮','😢','🎉'].map(emoji=>`<button type="button" class="msg-btn" aria-label="Поставить реакцию ${emoji}" onclick="toggleReaction(${m.id},${JSON.stringify(emoji)},false)">${emoji}</button>`).join('')}<button class="msg-btn ${starred ? 'on' : ''}" title="Добавить/убрать из отмеченных" onclick="toggleFavorite(${m.id})">★</button><button type="button" class="msg-btn" aria-label="${m.pinned ? 'Открепить' : 'Закрепить'} сообщение" onclick="togglePinnedMessage(${m.id})">${m.pinned ? '📌 Открепить' : '📌 Закрепить'}</button>${mine ? `<button class="msg-btn del" title="Удалить у всех" onclick="window.deleteOwn(${m.id})">Удалить у всех</button>${plain?.type === 'text' ? `<button class="msg-btn" onclick="window.editOwn(${m.id})">Изменить</button>` : ''}` : ''}</div></details>` : ''}
            ${currentRoom===0 && m.source_room_name ? `<button type="button" class="favorite-source" onclick="openRoom(${m.source_room_id})">↗ ${esc(m.source_room_name)}</button>` : ''}
            <div class="msg-text">${body}</div>
            ${(m.reactions || []).length ? `<div class="msg-reactions">${m.reactions.map(reaction=>`<button type="button" class="msg-reaction ${reaction.mine?'mine':''}" aria-label="${esc(reaction.emoji)} ${reaction.count}" onclick="toggleReaction(${m.id},${JSON.stringify(reaction.emoji)},${reaction.mine})">${esc(reaction.emoji)} ${reaction.count}</button>`).join('')}</div>` : ''}
          </div>
        </div>`;
    }).join('') || '<div class="empty-chat">На этой странице совпадений нет</div>';
    for(const player of box.querySelectorAll('.chat-media-player')){
      const old=players.get(player.dataset.mediaKey);
      if(old && old.getAttribute('src')===player.getAttribute('src')){
        player.replaceWith(old);players.delete(player.dataset.mediaKey);
      }
    }
    for(const player of players.values())player.pause();
    if(openMenuId&&!selecting){const menu=document.getElementById(openMenuId)?.querySelector('.message-menu');if(menu)menu.open=true;}
    updateUnreadNavigation(false);
    if (keepMessagesAtBottom && !beforeId) {
      scrollMessagesToBottom();
    } else if (anchorId) {
      const restored = document.getElementById(anchorId);
      if (restored) {
        box.scrollTop += restored.getBoundingClientRect().top - box.getBoundingClientRect().top - anchorOffset;
      }
    }
    updateSelectionUI();
    updateLatestButton();
    scheduleReadCursor();
  }

  document.getElementById('messages').addEventListener('toggle', event => {
    if (event.target.matches('.message-menu[open]')) {
      document.querySelectorAll('.message-menu[open]').forEach(menu=>{if(menu!==event.target)menu.open=false;});
    }
  }, true);
  document.getElementById('messages').addEventListener('click', event=>{
    if(event.target.closest('.message-menu .msg-btn')) event.target.closest('.message-menu').open=false;
  });
  document.addEventListener('click', event=>{
    if(!event.target.closest('.message-menu'))document.querySelectorAll('.message-menu[open]').forEach(menu=>menu.open=false);
  });
  document.addEventListener('keydown', event=>{
    if(event.key==='Escape')document.querySelectorAll('.message-menu[open]').forEach(menu=>menu.open=false);
  });

  async function deleteOwn(id) {
    if (!confirm('Удалить сообщение у всех участников? Это действие необратимо.')) return;
    try {
      await api(`/api/messages/${id}`, {method:'DELETE'});
      currentMessages=currentMessages.filter(message=>message.id!==id);
      await refresh();
    } catch (error) { alert('Не удалось удалить сообщение: '+error.message); }
  }
  window.castPollVote=async(messageId,optionId)=>{
    try { await api(`/api/messages/${messageId}/poll-vote`,{method:'POST',body:JSON.stringify({option_id:optionId})}); await refresh(); }
    catch(error){status('Не удалось проголосовать: '+error.message);}
  };
  // ---------- комнаты ----------
  async function loadRooms() {
    if (roomListPromise) { roomListPending = true; return roomListPromise; }
    roomListPending = false;
    const renderVersion = ++roomListVersion;
    roomListPromise = (async () => {
      let communities = [];
      try {
        rooms = await api('/api/rooms');
        // Update the boundary and badge even when message ciphertext did not
        // change (e.g. another device confirmed read or an older page is open).
        updateLatestButton();
      } catch (e) { if(e.status===401 || e.status===403){location.reload();return;} status('Список чатов: '+e.message);return; }
      try { communities = await api('/api/communities'); communitiesCache = communities; } catch (_) { communities = []; }
      try {
        await loadFolders();
        const el = document.getElementById('rooms-list');
        if (!el) return;
        rooms.sort((a,b) => Number(b.preference_state==='pinned')-Number(a.preference_state==='pinned') ||
          ((a.preference_state==='pinned' && b.preference_state==='pinned') ?
            String(b.preference_updated_at||'').localeCompare(String(a.preference_updated_at||'')) : 0) ||
          Number(b.is_broadcast)-Number(a.is_broadcast) || Number(b.last_message_id||0)-Number(a.last_message_id||0) || b.id-a.id);
        await syncRoomPreviews(rooms);
        const communityMarkup = communities.map(community => `
          <details class="community-item" open>
            <summary><span>${esc(community.name)}</span>${community.joined && community.creator_id===ME ? `<button type="button" title="Создать чат в сообществе" onclick="event.stopPropagation();createCommunityRoom(${community.id})">＋</button><button type="button" title="Удалить сообщество" onclick="event.stopPropagation();deleteCommunity(${community.id})">🗑</button>` : ''}${community.joined && community.creator_id!==ME ? `<button type="button" title="Выйти из сообщества" onclick="event.stopPropagation();leaveCommunity(${community.id})">⎋</button>` : ''}</summary>
            ${community.joined ? (community.rooms.map(room=>`<div class="community-room" data-room-id="${room.id}" data-kind="group" data-preference="${esc(rooms.find(item=>item.id===room.id)?.preference_state || 'normal')}" data-unread="${rooms.find(item=>item.id===room.id)?.unread_count ? 1:0}" onclick="openRoom(${room.id})"># ${esc(room.name)}</div>`).join('') || '<div class="muted community-empty">Нет чатов</div>') : `<button type="button" onclick="joinCommunity(${community.id})">Вступить в сообщество</button>`}
          </details>`).join('');
        paintSavedRoom();
        const markup = rooms.length ? rooms.filter(r=>!r.is_saved).map(r => {
          const unreadCount = (r.unread_count ?? 0);
          const preference = r.preference_state || 'normal';
          const colors = roomColors[r.id] || {};
          const roomStyle = [colors.text ? `--room-text:${colors.text}` : '', colors.background ? `--room-bg:${colors.background}` : ''].filter(Boolean).join(';');
          const presetIndex = colorPresets.findIndex(p=>p.text===colors.text && p.background===colors.background);
          const preview = roomPreview(r);
          const kind = r.is_group || r.is_broadcast || !r.is_private ? 'group' : 'direct';
          return `
      <div class="room-item ${r.id === currentRoom ? 'active' : ''} ${r.is_broadcast ? 'broadcast-room' : ''} ${unreadCount ? 'has-unread' : ''}" data-room-id="${r.id}" data-room-name="${esc(r.name)}" data-kind="${kind}" data-preference="${esc(preference)}" data-unread="${unreadCount ? 1:0}" style="${roomStyle}">
        <button type="button" id="room-open-${r.id}" class="room-open" onclick="openRoom(${r.id})" aria-label="Открыть чат ${esc(r.name)}">
          <span class="room-avatar">${avatarMarkup(r.avatar_url || r.cover_url, r.avatar_id || r.id, r.name)}</span>
          <span class="room-lines"><span class="room-top"><span class="room-name">${preference==='pinned' ? '<span class="room-pin" title="Закреплённый чат" aria-label="Закреплённый чат">📌</span> ' : ''}${r.is_broadcast ? '📣 ' : ''}${esc(r.name)}${r.push_muted ? ' <span class="room-push-muted" title="Фоновые уведомления отключены" aria-label="Без push">🔕</span>' : ''}${r.is_private ? ' <span class="room-lock" aria-label="Приватный">🔒</span>' : ''}</span><span class="room-time">${esc(roomTimeLabel(r))}</span></span>
          <span class="room-bottom"><span class="room-preview ${preview.draft?'draft':''}">${esc(preview.text)}</span>${unreadCount ? `<b class="unread-badge" aria-label="${unreadCount} непрочитанных сообщений">${unreadCount>99?'99+':unreadCount}</b>` : ''}</span></span>
        </button>
        <span class="room-actions">
          <details class="room-more-menu" onclick="event.stopPropagation()">
            <summary title="Действия с чатом" aria-label="Действия с чатом">⋮</summary>
            <div class="room-action-panel" role="menu">
              <button type="button" role="menuitem" onclick="event.stopPropagation();toggleRoomSound(${r.id})">${soundEnabled(r.id) ? '🔔 Выключить звук' : '🔕 Включить звук'}</button>
              ${r.joined ? `<button type="button" role="menuitem" onclick="event.stopPropagation();toggleRoomPush(${r.id},${!r.push_muted})">${r.push_muted?'🔔 Включить push':'🔕 Отключить push'}</button>` : ''}
              ${unreadCount ? `<button type="button" role="menuitem" onclick="event.stopPropagation();markRoomRead(${r.id})">✓ Отметить прочитанным</button>` : ''}
              ${joinedForFolder(r)?`<button type="button" role="menuitem" onclick="event.stopPropagation();openFolderManager(${r.id})">📁 В папку…</button>`:''}
              <button type="button" role="menuitem" onclick="event.stopPropagation();showRoomColors(${r.id})">🎨 Изменить цвета</button>
              <button type="button" role="menuitem" onclick="event.stopPropagation();openRoomPinned(${r.id})">📌 Закреплённые сообщения</button>
              ${r.joined ? `<button type="button" role="menuitem" onclick="event.stopPropagation();setRoomPreference(${r.id},'${preference==='pinned'?'normal':'pinned'}')">${preference==='pinned'?'Открепить чат':'📌 Закрепить чат'}</button>
              <button type="button" role="menuitem" onclick="event.stopPropagation();setRoomPreference(${r.id},'${preference==='archived'?'normal':'archived'}')">${preference==='archived'?'Вернуть из архива':'📁 В архив'}</button>` : ''}
              ${r.creator_id === ME ? `<button type="button" role="menuitem" onclick="event.stopPropagation();deleteRoom(${r.id})">🗑 Удалить чат</button>` : `<button type="button" role="menuitem" onclick="event.stopPropagation();leaveRoom(${r.id})">⎋ Выйти из чата</button>`}
            </div>
          </details>
          <details class="room-color-control" id="room-colors-${r.id}">
            <summary title="Цвета чата" aria-label="Настроить цвета чата">🎨</summary>
            <div class="room-color-panel">
            <label>Схема
            <select aria-label="Цветовая схема чата ${esc(r.name)}" title="Выбрать готовую цветовую схему" onchange="setRoomColorPreset(${r.id},this.value)">
              ${colorPresets.map((p,i)=>`<option value="${i}" ${i===presetIndex?'selected':''}>${p.name}</option>`).join('')}
            </select>
            </label>
            <label>Название <input type="color" aria-label="Цвет названия" title="Цвет названия" value="${colors.text || '#212529'}" onchange="setRoomCustomColor(${r.id},'text',this.value)"></label>
            <label>Фон <input type="color" aria-label="Цвет фона" title="Цвет фона" value="${colors.background || '#ffffff'}" onchange="setRoomCustomColor(${r.id},'background',this.value)"></label>
            <button type="button" class="room-color-reset" title="Сбросить цвета" aria-label="Сбросить цвета чата" onclick="event.stopPropagation();resetRoomColors(${r.id})">Сбросить</button>
            </div>
          </details>
        </span>
      </div>`;
        }).join('') : '';
        const fullMarkup = markup+'<div class="communities-list">'+communityMarkup+'</div>';
        const openedColorControls = [...el.querySelectorAll('.room-color-control[open]')].map(item => item.id);
        const openedRoomMenus = [...el.querySelectorAll('.room-more-menu[open]')].map(item => item.closest('.room-item').dataset.roomId);
        if (lastRoomMarkup !== fullMarkup) {
          const active = document.activeElement;
          const hadFocus = el.contains(active);
          const focusId = hadFocus ? active.id : '';
          const selectionStart = hadFocus && typeof active.selectionStart === 'number' ? active.selectionStart : null;
          const selectionEnd = hadFocus && typeof active.selectionEnd === 'number' ? active.selectionEnd : null;
          if (renderVersion !== roomListVersion) return;
          el.innerHTML = fullMarkup;
          lastRoomMarkup = fullMarkup;
          filterRoomList();
          if (focusId) {
            const replacement = document.getElementById(focusId);
            replacement?.focus({preventScroll:true});
            if (selectionStart !== null && replacement?.setSelectionRange) replacement.setSelectionRange(selectionStart, selectionEnd);
          }
          for (const id of openedColorControls) {
            const control = document.getElementById(id);
            if (control) control.open = true;
          }
          for (const id of openedRoomMenus) {
            const menu = el.querySelector(`.room-item[data-room-id="${Number(id)}"] .room-more-menu`);
            if (menu) menu.open = true;
          }
        }
      } catch (error) {
        console.error('[chat] room list rendering failed', error);
      }
    })();
    try { await roomListPromise; }
    finally {
      roomListPromise = null;
      if (roomListPending) { roomListPending = false; queueMicrotask(() => loadRooms()); }
    }
  }
  window.toggleRoomSound = function (roomId) {
    const soundSettings = getSoundSettings();
    soundSettings[roomId] = !soundEnabled(roomId);
    localStorage.setItem(soundSettingsKey, JSON.stringify(soundSettings));
    loadRooms();
  };
  window.toggleRoomPush=async function(roomId,muted){
    document.querySelectorAll('.room-more-menu[open]').forEach(menu=>menu.open=false);
    try{
      await api(`/api/rooms/${roomId}/push-muted`,{method:'PUT',body:JSON.stringify({muted})});
      showActionToast(muted?'Фоновые уведомления чата выключены':'Фоновые уведомления чата включены');
      await loadRooms();
    }catch(error){showActionToast(error.message);}
  };
  window.setRoomPreference = async function(roomId,state) {
    document.querySelectorAll('.room-more-menu[open]').forEach(menu=>menu.open=false);
    try {
      await api(`/api/rooms/${roomId}/preference`,{method:'PUT',body:JSON.stringify({state})});
      if(state==='archived' && currentRoom===roomId)showRoom(null);
      await loadRooms();
      status(state==='archived'?'Чат перенесён в архив.':state==='pinned'?'Чат закреплён.':'Чат возвращён в обычный список.');
    } catch(error) {status('Не удалось изменить список чатов: '+error.message);}
  };
  window.markRoomRead = async function(roomId) {
      const room = rooms.find(r => r.id === roomId);
      if (!room || room.is_favorites || !room.last_message_id) return;
    try {
      const result=await api(`/api/rooms/${roomId}/read-cursor`, {method:'PUT', body:JSON.stringify({message_id:room.last_message_id})});
      readConfirmed.set(roomId,Math.max(Number(result.message_id)||0,readConfirmed.get(roomId)||0));
      updateLatestButton();
      await loadRooms();
    } catch (error) { status('Не удалось отметить чат прочитанным: '+error.message); }
  };
  window.createCommunity = async function() {
    const name=prompt('Название сообщества:'); if(!name?.trim())return;
    const isPrivate=confirm('Сделать сообщество закрытым? ОК — закрытое, Отмена — публичное.');
    let memberIds=[];
    try {
      const users=(await api('/api/users')).filter(user=>user.id!==ME);
      const answer=prompt('ID участников через запятую (необязательно):\n'+users.map(user=>`${user.id}: ${user.display_name || user.username} (${user.username})`).join('\n'));
      if(answer?.trim()) memberIds=answer.split(',').map(value=>Number(value.trim())).filter(Number.isInteger);
    } catch (_) {}
    try { await api('/api/communities',{method:'POST',body:JSON.stringify({name,is_private:isPrivate,member_ids:memberIds})}); await loadRooms(); }
    catch(error){alert('Не удалось создать сообщество: '+error.message);}
  };
  window.createCommunityRoom = async function(communityId) {
    const name=prompt('Название чата в сообществе:'); if(!name?.trim())return;
    try { const room=await api(`/api/communities/${communityId}/rooms`,{method:'POST',body:JSON.stringify({name})}); await loadRooms(); await openRoom(room.id); }
    catch(error){alert('Не удалось создать чат: '+error.message);}
  };
  window.deleteCommunity = async function(communityId) {
    if(!confirm('Удалить сообщество вместе со всеми его чатами и сообщениями? Это действие необратимо.'))return;
    try { await api(`/api/communities/${communityId}`,{method:'DELETE'}); if(currentRoom && rooms.find(room=>room.id===currentRoom)?.community_id===communityId)showRoom(null); await loadRooms(); }
    catch(error){alert('Не удалось удалить сообщество: '+error.message);}
  };
  window.joinCommunity = async function(communityId) {
    try { await api(`/api/communities/${communityId}/join`,{method:'POST',body:JSON.stringify({})}); await loadRooms(); }
    catch(error){alert('Не удалось вступить в сообщество: '+error.message);}
  };
  window.leaveCommunity = async function(communityId) {
    if (communitiesCache.find(community=>community.id===communityId)?.creator_id===ME) { alert('Владелец сообщества не может выйти. Удалите сообщество или передайте владение.'); return; }
    if(!confirm('Выйти из сообщества? Доступ к его чатам будет закрыт.'))return;
    try { await api(`/api/communities/${communityId}/leave`,{method:'POST',body:JSON.stringify({})}); await loadRooms(); if(currentRoom && !rooms.some(room=>room.id===currentRoom))showRoom(null); }
    catch(error){alert('Не удалось выйти из сообщества: '+error.message);}
  };
  window.addEventListener('error', event => console.error('[chat] client error', event.error || event.message));

  // Plaintext exists only in this tab's memory; cross-device draft storage is encrypted.
  const drafts=new Map(), editSessions=new Map();
  let sendingDraftRoom=null;
  const composerInput=document.getElementById('msg-input');
  const editBar=document.getElementById('edit-bar');
  const editPreview=document.getElementById('edit-preview');
  const editCancel=document.getElementById('edit-cancel');
  const sendMessageButton=document.getElementById('send-message');
  const emojiPicker=document.getElementById('emoji-picker');
  const draftState=document.getElementById('draft-sync-state');
  const draftStatusText=document.getElementById('draft-sync-text');
  const draftConflictActions=document.getElementById('draft-conflict-actions');
  const draftKeepLocal=document.getElementById('draft-keep-local');
  const draftUseRemote=document.getElementById('draft-use-remote');
  const draftSync=window.createChatDraftSync({
    S,me:ME,api,encode:b64encode,decode:b64decode,privateKey:()=>myPriv,
    canApply:rid=>sendingDraftRoom!==rid,
    apply:(rid,draft)=>{
      if(draft)drafts.set(rid,draft);else drafts.delete(rid);
      if(currentRoom===rid&&!activeEdit()&&sendingDraftRoom!==rid){
        composerInput.value=draft?.text||'';
        setReply(draft?.reply||null);
        updateComposer();
      }
    },
    onStatus:rid=>{if(rid===currentRoom)renderDraftStatus();}
  });
  function renderDraftStatus(){
    const state=currentRoom&&identity?draftSync.report(currentRoom):{kind:'idle',text:''};
    draftState.hidden=!state.text;draftState.dataset.state=state.kind;
    draftStatusText.textContent=state.text;draftConflictActions.hidden=state.kind!=='conflict';
    draftUseRemote.disabled=state.remoteReadable===false;
  }
  draftKeepLocal.onclick=()=>{
    if(currentRoom&&sendingDraftRoom!==currentRoom&&confirm('Заменить черновик с другого устройства этой версией?'))draftSync.resolve(currentRoom,true);
  };
  draftUseRemote.onclick=()=>{
    if(currentRoom&&sendingDraftRoom!==currentRoom&&confirm('Отказаться от локальных изменений и открыть черновик с другого устройства?'))draftSync.resolve(currentRoom,false);
  };
  window.addEventListener('pagehide',()=>{
    if(!activeEdit())saveNormalDraft(currentRoom);
    draftSync.pagehide();
  });
  let toastTimer=0;
  function showActionToast(text){
    const toast=document.getElementById('chat-action-toast');
    toast.textContent=text;toast.hidden=false;clearTimeout(toastTimer);
    toastTimer=setTimeout(()=>{toast.hidden=true;},2200);
  }
  function activeEdit(){return editSessions.get(currentRoom)||null;}
  function saveNormalDraft(roomId){
    if(!roomId||activeEdit())return;
    if(composerInput.value||reply)drafts.set(roomId,{text:composerInput.value,reply});
    else drafts.delete(roomId);
    draftSync.stage(roomId,drafts.get(roomId)||null);
  }
  function restoreNormalDraft(roomId){
    const draft=drafts.get(roomId);
    composerInput.value=draft?.text||'';
    setReply(draft?.reply||null);
    updateComposer();
    composerInput.focus();
  }
  function renderComposerMode(){
    const edit=activeEdit();
    const available=Boolean(currentRoom&&identity);
    const hasText=Boolean(composerInput.value.trim());
    editBar.hidden=!edit;
    editPreview.textContent=edit?.original||'';
    editCancel.disabled=Boolean(edit?.saving);
    composerInput.readOnly=Boolean(edit?.saving);
    sendMessageButton.hidden=!hasText&&!edit;
    sendMessageButton.textContent=edit?'✓':'➤';
    sendMessageButton.title=edit?'Сохранить изменения':'Отправить';
    sendMessageButton.setAttribute('aria-label',sendMessageButton.title);
    document.getElementById('composer-shortcuts').textContent=edit?'Enter — сохранить · Esc — отменить':'Enter — отправить · Shift+Enter — перенос';
    sendMessageButton.disabled=!available||!hasText||Boolean(edit?.saving);
    document.getElementById('voice-record').hidden=hasText||Boolean(edit);
    document.getElementById('attach-button').disabled=!available||Boolean(edit);
    document.getElementById('file-input').disabled=!available||Boolean(edit);
    emojiPicker.setAttribute('aria-disabled',String(!available||Boolean(edit?.saving)));
    if(!available||edit?.saving)emojiPicker.open=false;
  }
  window.editOwn=function(id){
    const message=currentMessages.find(item=>item.id===id);
    const plain=message&&(message.plaintext||tryDecrypt(message,legacy));
    if(!identity||!currentRoom||message?.sender_id!==ME||message.room_id!==currentRoom||plain?.type!=='text'){
      showActionToast('Редактировать можно только свои текстовые сообщения.');return;
    }
    const previous=activeEdit();
    if(previous?.saving)return;
    if(previous?.id===id){composerInput.focus();return;}
    if(previous && composerInput.value!==previous.original &&
      !confirm('Отменить текущее редактирование и изменить другое сообщение?'))return;
    if(!previous)saveNormalDraft(currentRoom);
    if(voiceSession?.roomId===currentRoom)stopVoiceForSwitch();
    setReply(null);
    const original=String(plain.text||'');
    editSessions.set(currentRoom,{id,roomId:currentRoom,plain,original,text:original,saving:false});
    composerInput.value=original;
    updateComposer();
    composerInput.focus();
    composerInput.setSelectionRange(original.length,original.length);
  };
  function cancelEdit(){
    const edit=activeEdit();
    if(!edit||edit.saving)return;
    editSessions.delete(edit.roomId);
    restoreNormalDraft(edit.roomId);
  }
  editCancel.onclick=cancelEdit;
  async function saveEdit(){
    const edit=activeEdit(),text=composerInput.value.trim();
    if(!edit||edit.saving||!text||!identity)return;
    if(text===edit.original.trim()){cancelEdit();return;}
    edit.saving=true;edit.text=composerInput.value;
    updateComposer();
    try{
      await api(`/api/messages/${edit.id}`,{method:'PATCH',body:JSON.stringify(await encryptForRoom(edit.roomId,{...edit.plain,text}))});
      if(editSessions.get(edit.roomId)===edit)editSessions.delete(edit.roomId);
      if(currentRoom===edit.roomId){restoreNormalDraft(edit.roomId);await refresh();}
      else await loadRooms();
      showActionToast('Сообщение изменено');
    }catch(error){showActionToast('Не удалось изменить сообщение: '+error.message);}
    finally{edit.saving=false;if(currentRoom===edit.roomId)updateComposer();}
  }
  async function copyMessage(id){
    const message=currentMessages.find(item=>item.id===id);
    const plain=message&&(message.plaintext||tryDecrypt(message,legacy));
    if(plain?.type!=='text')return;
    const text=String(plain.text||'');
    try{
      if(!navigator.clipboard?.writeText)throw Error('clipboard unavailable');
      await navigator.clipboard.writeText(text);
      showActionToast('Сообщение скопировано');
    }catch(_){
      const temp=document.createElement('textarea'),active=document.activeElement;
      temp.value=text;temp.style.position='fixed';temp.style.left='-9999px';document.body.append(temp);
      temp.select();let copied=false;
      try{copied=document.execCommand('copy');}catch(_){}
      temp.remove();if(active?.isConnected)active.focus({preventScroll:true});
      showActionToast(copied?'Сообщение скопировано':'Не удалось скопировать сообщение');
    }
  }
  const emojiCategories={
    'Недавние':[],
    'Лица':['😀','😃','😄','😁','😆','😅','😂','🤣','🙂','🙃','😉','😊','🥰','😍','🤩','😘','😋','😎','🤔','🤭','🤫','😴','😮','😢','😭','😡','🥺','🙄'],
    'Жесты':['👍','👎','👏','🙌','🙏','🤝','💪','👋','👌','✌️','🤞','🤟','☝️','✋','🫶'],
    'Сердца':['❤️','🧡','💛','💚','💙','💜','🖤','🤍','💔','💕','💖','💯','✨','🔥'],
    'Работа':['✅','❌','⚠️','❗','❓','📌','📝','📎','💻','📱','🔧','🛠️','🗓️','⏰','📊','🔒','🔔','🚀'],
    'Праздник':['🎉','🎊','🎂','🎁','🏆','🎈','⭐','🌟','☀️','🌈','☕','🍕','🍰','🥳']
  };
  let emojiCategory='Лица';
  function renderEmojis(){
    const categories=document.getElementById('emoji-categories'),grid=document.getElementById('emoji-grid');
    categories.replaceChildren();grid.replaceChildren();
    for(const category of Object.keys(emojiCategories)){
      if(category==='Недавние'&&!emojiCategories[category].length)continue;
      const button=document.createElement('button');button.type='button';button.textContent=category;
      button.setAttribute('aria-pressed',String(category===emojiCategory));
      button.onclick=()=>{emojiCategory=category;renderEmojis();};categories.append(button);
    }
    for(const value of emojiCategories[emojiCategory]){
      const button=document.createElement('button');button.type='button';button.textContent=value;
      button.setAttribute('aria-label','Вставить '+value);
      button.onclick=()=>{
        if(!currentRoom||!identity||activeEdit()?.saving)return;
        const start=composerInput.selectionStart??composerInput.value.length,end=composerInput.selectionEnd??start;
        if(composerInput.value.length-(end-start)+value.length>composerInput.maxLength)return;
        composerInput.setRangeText(value,start,end,'end');
        const recent=emojiCategories['Недавние'];
        emojiCategories['Недавние']=[value,...recent.filter(item=>item!==value)].slice(0,16);
        composerInput.dispatchEvent(new Event('input',{bubbles:true}));
        renderEmojis();composerInput.focus();
      };grid.append(button);
    }
  }
  renderEmojis();
  emojiPicker.addEventListener('toggle',()=>{if(emojiPicker.open&&emojiPicker.getAttribute('aria-disabled')==='true')emojiPicker.open=false;});
  document.addEventListener('click',event=>{if(!event.target.closest('.emoji-picker')&&!event.target.closest('#msg-input'))emojiPicker.open=false;});
  document.addEventListener('keydown',event=>{
    if(event.key!=='Escape')return;
    if(emojiPicker.open){emojiPicker.open=false;event.preventDefault();}
    else if(activeEdit() && !document.querySelector('dialog[open]')){cancelEdit();event.preventDefault();}
  });
  const messageCounter=document.getElementById('message-counter');
  function updateComposerTextState(){
    const length=[...composerInput.value].length;
    const limit=Number(composerInput.maxLength)||8000;
    messageCounter.textContent=`${length} / ${limit}`;
    messageCounter.classList.toggle('near-limit', length>=limit-500);
    composerInput.style.height='auto';
    composerInput.style.height=`${Math.min(composerInput.scrollHeight, 180)}px`;
    composerInput.classList.toggle('has-text', Boolean(composerInput.value.trim()));
    if(activeEdit())activeEdit().text=composerInput.value;
    renderComposerMode();
  }
  composerInput.addEventListener('input',()=>{updateComposerTextState();if(!activeEdit())saveNormalDraft(currentRoom);});
  composerInput.addEventListener('keydown', event=>{
    if(event.key!=='ArrowUp'||event.shiftKey||event.ctrlKey||event.altKey||event.metaKey||
       event.isComposing||composerInput.value||reply||activeEdit()||!currentRoom||!identity)return;
    const message=[...currentMessages].reverse().find(item=>item.sender_id===ME && !item.pending &&
      item.room_id===currentRoom && (item.plaintext||tryDecrypt(item,legacy))?.type==='text');
    if(message){event.preventDefault();window.editOwn(message.id);}
  });
  updateComposerTextState();
  function updateComposer(){
    const hint=document.getElementById('composer-hint');
    hint.textContent=!currentRoom?'Откройте чат, чтобы написать сообщение.':
      !identity?'Для отправки сообщений сгенерируйте ключ кнопкой «Сгенерировать ключ».':'';
    hint.hidden=!hint.textContent;
    document.querySelectorAll('#input-bar button').forEach(b=>b.disabled=!currentRoom || !identity);
    renderVoiceComposer();
    renderAttachmentQueue();
    updateComposerTextState();renderDraftStatus();
  }
  function switchComposer(nextRoom){
    clearQuoteNavigation();
    cancelBottomScroll();openingUnreadRoom=null;latestTransitionRoom=null;displayedRoom=null;displayedBeforeId=null;
    document.body.classList.remove('global-search-open');
    if(selecting)resetSelection();
    if(nextRoom!==currentRoom){stopVoiceForSwitch();clearMediaCache();switchAttachmentQueue(nextRoom);}
    const input=document.getElementById('msg-input');
    const previousEdit=activeEdit();
    if(previousEdit)previousEdit.text=input.value;
    else saveNormalDraft(currentRoom);
    emojiPicker.open=false;
    resetTools();
    const draft=drafts.get(nextRoom),edit=editSessions.get(nextRoom);
    input.value=edit?.text ?? draft?.text ?? '';
    setReply(edit?null:(draft?.reply||null));
    // currentRoom is assigned by openRoom/showRoom after this call.
    composerInput.style.height='auto';
    composerInput.style.height=`${Math.min(composerInput.scrollHeight,180)}px`;
  }
  async function openRoom(roomId) {
    const room = rooms.find(r => r.id === roomId);
      if (room?.is_favorites) {
      sessionStorage.setItem('chat.room.'+ME, String(roomId));
      switchComposer(roomId); beforeId=null; currentRoom=roomId;
      activePinnedMessageId = null;
      keepMessagesAtBottom = true; updateComposer();
      document.getElementById('chat-title').textContent='Отмеченные сообщения';
      currentMessages=[]; document.body.classList.add('in-room');
      document.getElementById('members-panel').style.display='none'; membersPanelVisible=false;
      document.getElementById('input-bar').hidden=true;
      updateRoomHeader(null); renderMessages(); await refresh(); await loadPinnedMessages(); await loadRooms(); return;
    }
    if(room && !room.joined){
      if(!confirm(`Вступить в публичную комнату «${room.name}»?`))return;
      try{await api(`/api/rooms/${roomId}/join`,{method:'POST',body:JSON.stringify({})});room.joined=true;}catch(e){alert(e.message);return;}
    }
    sessionStorage.setItem('chat.room.'+ME, String(roomId));
    switchComposer(roomId); beforeId=null; currentRoom = roomId;
    openingUnreadRoom=roomId;
    activePinnedMessageId = null;
    keepMessagesAtBottom = true;
    updateComposer();
    document.getElementById('input-bar').hidden=false;
    document.getElementById('chat-title').textContent = room ? room.name : '';
    updateRoomHeader(room);
    currentMessages = [];
    document.body.classList.add('in-room');
    document.getElementById('members-panel').style.display = 'none'; membersPanelVisible = false;
    renderMessages(); await refresh(); await loadPinnedMessages();
    scheduleReadCursor();
    await loadRooms();
  }
  window.openRoomPinned = async function(roomId) {
    if(currentRoom!==roomId) await openRoom(roomId);
    if(currentRoom===roomId) showPinnedMessages();
  };
  function showRoom(id) {
    if(!id) sessionStorage.removeItem('chat.room.'+ME);
    switchComposer(id); beforeId=null; currentRoom = id; ++sequence; currentMessages = []; legacy = []; document.body.classList.remove('in-room');
    activePinnedMessageId = null;
    document.getElementById('pinned-banner').hidden = true;
    updateComposer();
    document.getElementById('chat-title').textContent = ''; renderMessages(); loadRooms();
    updateRoomHeader(null);
  }
  document.getElementById('room-history-search').addEventListener('keydown', event=>{
    if(event.key==='Enter')document.getElementById('room-history-search').click();
  });
  document.getElementById('room-menu-members').onclick=()=>{
    document.getElementById('room-header-menu').open=false;
    toggleMembersPanel();
  };
  document.getElementById('room-info').onclick=()=>{
    if(currentRoom && currentRoom!==0)toggleMembersPanel();
  };
  document.getElementById('room-menu-search').onclick=()=>{
    document.getElementById('room-header-menu').open=false;
    document.getElementById('chat-tools').open=true;
    document.getElementById('message-search').focus();
  };
  document.getElementById('room-menu-pinned').onclick=()=>{
    document.getElementById('room-header-menu').open=false;
    showPinnedMessages();
  };
  document.addEventListener('click', event=>{
    const menu=document.getElementById('room-header-menu');
    if(menu.open && !menu.contains(event.target))menu.open=false;
  });
  function updateRoomHeader(room) {
    if (!room) room=rooms.find(item=>item.id===currentRoom);
    if (room && room.creator_id===ME && room.can_manage_room===undefined) room.can_manage_room=true;
    const header=document.getElementById('chat-header');
    header.style.backgroundImage=room?.cover_url ? `linear-gradient(#0005,#0005),url("${room.cover_url}")` : '';
    header.classList.toggle('has-room-cover', Boolean(room?.cover_url));
    const transfer=document.getElementById('transfer-room'), cover=document.getElementById('room-cover-control');
    const removeCover=document.getElementById('remove-room-cover');
    transfer.hidden=!(room && !room.is_saved && room.creator_id===ME && room.is_private && !room.community_id);
    cover.hidden=!(room && !room.is_saved && room.can_manage_room && room.is_private && !room.community_id);
    removeCover.hidden=cover.hidden || !room?.cover_url;
    document.getElementById('room-header-menu').hidden=!room || room.is_favorites;
    document.getElementById('room-info').disabled=!room || room.is_favorites || room.is_saved;
    document.getElementById('room-menu-members').hidden=Boolean(room?.is_saved);
    document.body.classList.toggle('chat-direct',Boolean(room && !room.is_group && room.is_private));
    document.getElementById('room-avatar').innerHTML=room ? (room.is_saved?savedRoomIcon():avatarMarkup(room.avatar_url || room.cover_url,room.avatar_id || room.id,room.name)) : '';
    document.getElementById('room-member-count').textContent=room?.is_saved?'Личные заметки и файлы':room && !room.is_group && room.is_private ? 'Личный чат' :
      (room?.member_count ? `${room.member_count} участников` : (room?.is_group ? 'Группа' : room ? 'Чат' : ''));
    if(room?.is_saved)document.getElementById('typing-label').textContent='';
    paintSavedRoom();
    transfer.onclick=async()=>{
      try {
        const members=await api(`/api/rooms/${room.id}/members`);
        const eligible=members.filter(member=>member.user_id!==ME);
        if(!eligible.length)throw Error('В чате нет других участников.');
        const id=prompt('Номер участника для передачи прав:\n'+eligible.map((member,index)=>`${index+1}: ${member.display_name||member.username} (ID ${member.user_id})`).join('\n'));
        if(id===null)return;
        const selected=eligible[Number(id)-1]; if(!selected)throw Error('Выберите номер участника из списка.');
        await api(`/api/rooms/${room.id}/transfer`,{method:'POST',body:JSON.stringify({user_id:selected.user_id})});
        await loadRooms(); await openRoom(room.id);
      } catch(error){alert('Не удалось передать права: '+error.message);}
    };
  }
  document.getElementById('room-cover-input').onchange=async event=>{
    const file=event.target.files?.[0]; if(!file)return;
    try {
      if(file.size>1_500_000)throw Error('Размер изображения не должен превышать 1,5 МБ');
      const data=await new Promise((resolve,reject)=>{const reader=new FileReader();reader.onload=()=>resolve(reader.result);reader.onerror=reject;reader.readAsDataURL(file);});
      await api(`/api/rooms/${currentRoom}/cover`,{method:'PUT',body:JSON.stringify({data})});
      await loadRooms(); const room=rooms.find(item=>item.id===currentRoom); updateRoomHeader(room);
    } catch(error){alert('Не удалось установить обложку: '+error.message);}
    finally{event.target.value='';}
  };
  document.getElementById('remove-room-cover').onclick=async()=>{
    if(!currentRoom || !confirm('Убрать обложку этого чата?'))return;
    try {
      await api(`/api/rooms/${currentRoom}/cover`,{method:'PUT',body:JSON.stringify({data:null})});
      await loadRooms(); updateRoomHeader(rooms.find(item=>item.id===currentRoom));
    } catch(error){alert('Не удалось убрать обложку: '+error.message);}
  };
  window.deleteOwn = deleteOwn;
  // ---------- создание ----------
  let pendingCreate = null, creatingRoom = false, preparingRoom = false;
  const createRoomStatus = document.getElementById('create-room-status');
  function setCreatingRoom(value) {
    creatingRoom = value;
    document.getElementById('create-overlay').setAttribute('aria-busy', String(value));
    document.querySelectorAll('#create-overlay button, #create-users-list input').forEach(control => control.disabled = value);
  }
  async function openCreateRoomDialog() {
    if(pendingCreate || creatingRoom || preparingRoom)return;
    const name = prompt('Название чата:');
    if (!name) return;
    const isPrivate = confirm('Сделать чат приватным?\nОК — приватный, Отмена — публичный');
    preparingRoom = true;
    let users;
    try { users = await api('/api/users'); }
    catch (e) { preparingRoom=false; alert('Не удалось загрузить пользователей: ' + e.message); return; }
    users = users.filter(u => u.id !== ME);
    let contactIds = new Set();
    try { contactIds = new Set((await api('/api/contacts')).map(c => c.user_id)); }
    catch (e) {}
    pendingCreate = { name, isPrivate };
    preparingRoom = false;
    createRoomStatus.textContent = '';
    renderCreateDialog(users, contactIds);
  }

  function renderCreateDialog(users, contactIds) {
    const overlay = document.getElementById('create-overlay');
    const list = document.getElementById('create-users-list');
    if (!overlay || !list) return;
    const sorted = [...users].sort((a, b) => {
      const ac = contactIds.has(a.id) ? 0 : 1;
      const bc = contactIds.has(b.id) ? 0 : 1;
      if (ac !== bc) return ac - bc;
      return (a.display_name || a.username).localeCompare(b.display_name || b.username);
    });
    list.innerHTML = sorted.length ? sorted.map(u => `
      <label class="create-user">
        <input type="checkbox" value="${u.id}">
        ${avatarMarkup(u.avatar, u.id, u.display_name || u.username)}
        <span>${esc(u.display_name || u.username)} · ${esc(u.organization_name || 'Без организации')} <span class="muted">(${esc(u.username)})</span></span>
        ${u.has_identity ? '<span class="badge ok">🔑</span>' : '<span class="badge warn">⚠</span>'}
        ${contactIds.has(u.id) ? '<span class="muted">(контакт)</span>' : ''}
      </label>`).join('') : '<div class="muted">Пользователей нет</div>';
    overlay.style.display = 'flex';
  }
  function closeCreateDialog() {
    if(creatingRoom)return;
    const overlay = document.getElementById('create-overlay');
    if (overlay) overlay.style.display = 'none';
    pendingCreate = null;
  }
  async function submitCreateRoom() {
    if (!pendingCreate || creatingRoom) return;
    const memberIds = [...document.querySelectorAll(
      '#create-users-list input[type=checkbox]:checked'
    )].map(cb => parseInt(cb.value, 10));
    const draft = pendingCreate;
    setCreatingRoom(true);
    createRoomStatus.textContent = 'Создаём чат…';
    let created;
    try {
      created = await api('/api/rooms', {
        method: 'POST',
        body: JSON.stringify({
          name: draft.name, is_group: true,
          is_private: draft.isPrivate,
          member_ids: memberIds,
        }),
      });
    } catch (e) {
      createRoomStatus.textContent = 'Не удалось создать чат: ' + e.message;
      setCreatingRoom(false);
      return;
    }
    setCreatingRoom(false);
    closeCreateDialog();
    try {
      await loadRooms();
      if (!rooms.some(room => room.id === created.id)) throw new Error('Список пока не обновился');
      await openRoom(created.id);
    } catch (_) {
      status('Чат создан. Обновите список чатов, чтобы открыть его.');
    }
  }

  // ---------- DM ----------
  async function openDM(userId) {
    try {
      const r = await api(`/api/dm/${userId}`, { method: 'POST' });
      await loadRooms();
      await openRoom(r.id);
    } catch (e) { alert('Не удалось открыть личный чат: ' + e.message); }
  }

  // ---------- удаление/выход ----------
  async function deleteRoom(roomId) {
    const room = rooms.find(r => r.id === roomId);
    if (!confirm(`Удалить чат «${room ? room.name : roomId}»?\n` +
                 'Сообщения и ключи будут удалены безвозвратно.')) return;
    try {
      await api(`/api/rooms/${roomId}`, { method: 'DELETE' });
      if (currentRoom === roomId) showRoom(null);
      loadRooms();
    } catch (e) { alert('Не удалось удалить чат: ' + e.message); }
  }
  async function leaveRoom(roomId) {
    if (!confirm('Выйти из этого чата?')) return;
    try {
      await api(`/api/rooms/${roomId}/leave`, { method: 'POST' });
      if (currentRoom === roomId) showRoom(null);
      loadRooms();
    } catch (e) { alert('Не удалось выйти из чата: ' + e.message); }
  }

  // ---------- участники ----------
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
      const room=rooms.find(r=>r.id===currentRoom);
      const amOwner = room?.can_manage_members;
      el.innerHTML = `
        <b>Участники (${explicit.length})</b>
        ${explicit.map(m => `
          <div class="member-item">
            ${avatarMarkup(m.avatar, m.user_id, m.display_name || m.username)}
            <span>${esc(m.display_name || m.username)}${m.role === 'owner' ? ' <b class="badge ok">владелец</b>' : ''}</span>
            ${room?.creator_id===ME && m.role !== 'owner' ? `<button class="btn-transfer" data-uid="${m.user_id}">Передать права</button>` : ''}
            ${amOwner && m.role !== 'owner' ? `<button class="btn-kick" data-uid="${m.user_id}">✕</button>` : ''}
          </div>`).join('')}
        ${virtual.length ? `<div class="muted" data-ui="margin-top-8px">Доступ через организацию:</div>
          ${virtual.map(m => `
            <div class="member-item">
              <span>${esc(m.display_name || m.username)}</span>
              ${amOwner ? `<button class="btn-add-here" data-uid="${m.user_id}">＋ в чат</button>` : ''}
            </div>`).join('')}` : ''}
        ${amOwner ? `<button class="btn-add" onclick="addMemberPrompt()">＋ добавить участника</button>` : ''}
      `;
    } catch (e) {
      el.innerHTML = `<div class="muted">Ошибка: ${esc(e.message)}</div>`;
    }
  }

  async function addMemberPrompt() {
    try {
      const users = await api(`/api/users?room_id=${currentRoom}`);
      const overlay=document.getElementById('add-member-overlay'), list=document.getElementById('add-member-list');
      list.replaceChildren();
      if (!users.length) list.textContent='Нет доступных пользователей';
      for(const u of users){const row=document.createElement('label');row.className='user-row';const cb=document.createElement('input');cb.type='checkbox';cb.value=u.id;
        row.append(cb,document.createTextNode(` ${u.display_name||u.username} (${u.username}) · ${u.organization_name||'Без организации'}${u.has_identity?'':' — нет ключа'}`));list.append(row);}
      overlay.style.display='flex';
    } catch (e) { alert('Не удалось добавить: ' + e.message); }
  }
  document.getElementById('add-member-close').onclick=async()=>{
    const overlay=document.getElementById('add-member-overlay');
    try{for(const cb of overlay.querySelectorAll('input[type=checkbox]:checked'))await api(`/api/rooms/${currentRoom}/members`,{method:'POST',body:JSON.stringify({user_id:Number(cb.value)})});await renderMembersPanel();}
    catch(e){alert('Не удалось добавить участника: '+e.message);}finally{overlay.style.display='none';}
  };
  document.getElementById('add-member-search').oninput=e=>{const q=e.target.value.toLocaleLowerCase();for(const row of document.querySelectorAll('#add-member-list label'))row.hidden=!row.textContent.toLocaleLowerCase().includes(q);};

  document.addEventListener('click', async e => {
    const transfer=e.target.closest('.btn-transfer');
    if(transfer){e.stopPropagation();if(confirm('Передать этому участнику права владельца комнаты?'))try{await api(`/api/rooms/${currentRoom}/owner`,{method:'POST',body:JSON.stringify({user_id:Number(transfer.dataset.uid)})});await loadRooms();await renderMembersPanel();}catch(err){alert(err.message);}return;}
    const kick = e.target.closest('.btn-kick');
    if (kick) {
      e.stopPropagation();
      try {
        await api(`/api/rooms/${currentRoom}/members/${kick.dataset.uid}`,
                  { method: 'DELETE' });
        await renderMembersPanel();
      } catch (err) { alert('Не удалось удалить: ' + err.message); }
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
      } catch (err) { alert('Не удалось добавить: ' + err.message); }
    }
  });

  // ---------- экспорт в window ----------
  window.loadRooms = loadRooms;
  window.loadContacts = loadContacts;
  window.openRoom = openRoom;
  window.openDM = openDM;
  window.openCreateRoomDialog = openCreateRoomDialog;
  window.closeCreateDialog = closeCreateDialog;
  window.submitCreateRoom = submitCreateRoom;
  window.deleteRoom = deleteRoom;
  window.leaveRoom = leaveRoom;
  window.toggleFavorite = toggleFavorite;
  window.togglePinnedMessage = togglePinnedMessage;
  window.showPinnedMessages = showPinnedMessages;
  window.deleteOwn = deleteOwn;
  window.toggleMembersPanel = toggleMembersPanel;
  window.addMemberPrompt = addMemberPrompt;
  window.doSync = refresh; window.showRoom = showRoom;
  window.addContactPrompt = addContactPrompt;
  let busy = false;
  window.sendFromInput = async () => {
    if(activeEdit()){await saveEdit();return;}
    const input = document.getElementById('msg-input'), text = input.value.trim(), rid = currentRoom;
    if (!text || busy || !rid || !identity) return;
    busy = true;sendingDraftRoom=rid;
    const quoted=reply;
    saveNormalDraft(rid);
    keepMessagesAtBottom = messagesBox.scrollHeight - messagesBox.scrollTop - messagesBox.clientHeight < 80;
    try {
      beforeId=null;await send(rid,{type:'text',text,...(quoted?{reply:quoted}:{})});
      if(currentRoom===rid)stickToBottomSoon();
      if(currentRoom===rid&&!activeEdit()){
        if(reply===quoted)setReply(null);
        if(input.value.trim()===text){input.value='';updateComposerTextState();}
        saveNormalDraft(rid);
      }else if(drafts.get(rid)?.text.trim()===text&&drafts.get(rid)?.reply===quoted){drafts.delete(rid);draftSync.stage(rid,null);}
    }
    catch(e){alert(e.message);} finally {busy=false;sendingDraftRoom=null;}
  };
  async function sendFile(file,options={}){
    const rid=options.roomId || currentRoom;
    const quoted=Object.prototype.hasOwnProperty.call(options,'quoted') ? options.quoted : reply;
    const extra={...(options.voiceNote?{voice_note:options.voiceNote}:{}),...(options.forward?{forward:options.forward}:{})};
    if(!rid)throw Error('Сначала откройте чат.');
    if(file.size>200*1024*1024)throw Error('Максимальный размер файла — 200 МБ');
    // Older/cached templates may not contain the display preference yet.
    // Prefer inline images in that case instead of aborting the upload.
    const inlineImages=document.getElementById('show-images-inline')?.checked ?? true;
    const displayMode=options.voiceNote?'inline':options.displayMode||(inlineImages?'inline':'link');
    if(currentRoom===rid){beforeId=null;keepMessagesAtBottom=true;}
    // Inline JSON/base64 encryption expands files several times and exceeds the
    // API packet limit well before 1 MiB. Use chunked encrypted uploads earlier.
    if(file.size>512*1024 || file.type==='image/gif' || file.name.toLocaleLowerCase().endsWith('.gif'))await sendLargeAttachment(rid,file,quoted,displayMode,extra);
    else await send(rid,{type:'file',name:file.name,mime:file.type||'application/octet-stream',display_mode:displayMode,size:file.size,data_b64:b64encode(new Uint8Array(await file.arrayBuffer())),...extra,...(quoted?{reply:quoted}:{})});
    if (currentRoom===rid && keepMessagesAtBottom) stickToBottomSoon();
    if(currentRoom===rid && reply===quoted){setReply(null);if(!activeEdit())saveNormalDraft(rid);}
  }
  // Microphone permission is requested only by the explicit Record button.
  // Draft audio is kept in this tab, and no bytes are uploaded before Send.
  const voiceDrafts=new Map(), voiceSending=new Set();
  const voiceRecordButton=document.getElementById('voice-record');
  const voicePanel=document.getElementById('voice-panel');
  const voicePreview=document.getElementById('voice-preview');
  const voiceStatus=document.getElementById('voice-status');
  const voiceTimer=document.getElementById('voice-timer');
  const voiceIndicator=document.getElementById('voice-indicator');
  const voiceStopButton=document.getElementById('voice-stop');
  const voiceDiscardButton=document.getElementById('voice-discard');
  const voiceSendButton=document.getElementById('voice-send');
  const voiceMaxMs=5*60*1000, voiceMaxBytes=20*1024*1024;
  let voiceSession=null;
  function canRecordVoice(){
    return Boolean(window.isSecureContext && navigator.mediaDevices?.getUserMedia && window.MediaRecorder);
  }
  function stopMic(session){
    session.stream?.getTracks().forEach(track=>track.stop());
    clearInterval(session.timer);
    clearTimeout(session.deadline);
  }
  function removeVoiceDraft(roomId){
    const draft=voiceDrafts.get(roomId);
    if(!draft)return;
    if(voicePreview.getAttribute('src')===draft.url){voicePreview.pause();voicePreview.removeAttribute('src');voicePreview.load();}
    URL.revokeObjectURL(draft.url);
    voiceDrafts.delete(roomId);
  }
  function renderVoiceComposer(){
    const active=voiceSession?.roomId===currentRoom ? voiceSession : null;
    const draft=voiceDrafts.get(currentRoom),sending=voiceSending.has(currentRoom);
    const supported=canRecordVoice();
    voiceRecordButton.disabled=!currentRoom||!identity||!supported||Boolean(voiceSession)||Boolean(draft)||sending||Boolean(activeEdit());
    voiceRecordButton.title=supported?'Записать голосовое сообщение':'Запись требует HTTPS и поддержку микрофона в браузере';
    voicePanel.hidden=Boolean(activeEdit())||!(active||draft||sending);
    voicePanel.classList.toggle('recording',active?.state==='recording');
    voiceStopButton.hidden=active?.state!=='recording';
    voiceStopButton.disabled=active?.state!=='recording';
    voiceDiscardButton.hidden=sending||!(active||draft);
    voiceDiscardButton.disabled=sending;
    voiceSendButton.hidden=!draft;
    voiceSendButton.disabled=sending||!draft||!identity;
    voiceSendButton.textContent=sending?'Отправка…':'Отправить голосовое';
    voicePreview.hidden=!draft||Boolean(activeEdit());
    if(activeEdit())voicePreview.pause();
    if(draft && voicePreview.getAttribute('src')!==draft.url){
      voicePreview.src=draft.url;
    }else if(!draft && voicePreview.hasAttribute('src')){
      voicePreview.pause();voicePreview.removeAttribute('src');voicePreview.load();
    }
    voiceIndicator.hidden=active?.state!=='recording';
    if(active){
      voiceStatus.textContent=active.state==='requesting'?'Разрешите доступ к микрофону…':
        active.state==='stopping'?'Подготавливаю запись…':'Запись голосового сообщения';
      voiceTimer.textContent=active.startedAt?durationLabel(performance.now()-active.startedAt):'0:00';
    }else if(draft){
      voiceStatus.textContent=sending?'Отправка голосового…':'Прослушайте или отправьте запись';
      voiceTimer.textContent=durationLabel(draft.duration);
    }else{voiceStatus.textContent='';voiceTimer.textContent='';}
  }
  function finishVoiceSession(session){
    stopMic(session);
    if(voiceSession===session)voiceSession=null;
    if(!session.cancelled && session.parts.length){
      const mime=session.recorder?.mimeType || session.parts[0].type || 'audio/webm';
      const duration=Math.min(voiceMaxMs,Math.max(1,Math.round((session.stoppedAt||performance.now())-session.startedAt)));
      const blob=new Blob(session.parts,{type:mime});
      if(blob.size && blob.size<=voiceMaxBytes){
        removeVoiceDraft(session.roomId);
        const ext=mime.includes('mp4')?'m4a':mime.includes('ogg')?'ogg':mime.includes('wav')?'wav':'webm';
        const file=new File([blob],'Голосовое сообщение.'+ext,{type:mime});
        voiceDrafts.set(session.roomId,{file,duration,url:URL.createObjectURL(blob)});
      }else status('Не удалось сохранить запись: превышен лимит или запись пуста.');
    }
    session.parts=[];
    renderVoiceComposer();
  }
  function stopVoiceSession(cancelled=false){
    const session=voiceSession;
    if(!session)return;
    if(cancelled)session.cancelled=true;
    if(session.state==='requesting'){
      voiceSession=null;stopMic(session);renderVoiceComposer();return;
    }
    if(session.state==='stopping'){return;}
    session.state='stopping';session.stoppedAt=performance.now();
    try{
      if(session.recorder?.state!=='inactive')session.recorder.stop();
      else finishVoiceSession(session);
    }catch(error){session.cancelled=true;finishVoiceSession(session);}
    finally{stopMic(session);renderVoiceComposer();}
  }
  function stopVoiceForSwitch(){
    if(voiceSession?.roomId!==currentRoom)return;
    // Keep an already recorded draft in memory for its original chat.
    stopVoiceSession(voiceSession.state==='requesting');
  }
  voiceRecordButton.onclick=async()=>{
    if(!canRecordVoice()||!currentRoom||!identity||voiceSession||voiceDrafts.has(currentRoom)||activeEdit())return;
    const session={roomId:currentRoom,state:'requesting',parts:[],bytes:0,cancelled:false};
    voiceSession=session;renderVoiceComposer();
    try {
      const stream=await navigator.mediaDevices.getUserMedia({audio:true});
      session.stream=stream;
      if(voiceSession!==session||session.cancelled||currentRoom!==session.roomId){stopMic(session);return;}
      const supported=['audio/webm;codecs=opus','audio/ogg;codecs=opus','audio/mp4']
        .find(mime=>MediaRecorder.isTypeSupported?.(mime));
      const recorder=new MediaRecorder(stream,supported?{mimeType:supported}:{});
      session.recorder=recorder;
      recorder.ondataavailable=event=>{
        if(!session.cancelled && event.data.size){
          session.parts.push(event.data);session.bytes+=event.data.size;
          if(session.bytes>voiceMaxBytes){session.cancelled=true;stopVoiceSession(true);status('Запись превышает допустимый размер.');}
        }
      };
      recorder.onstop=()=>finishVoiceSession(session);
      recorder.onerror=()=>{session.cancelled=true;if(voiceSession===session)stopVoiceSession(true);else finishVoiceSession(session);status('Не удалось записать голосовое сообщение.');};
      recorder.start(250);session.startedAt=performance.now();session.state='recording';
      session.timer=setInterval(()=>{if(voiceSession===session)renderVoiceComposer();},250);
      session.deadline=setTimeout(()=>{if(voiceSession===session)stopVoiceSession();},voiceMaxMs);
      renderVoiceComposer();
    }catch(error){
      if(voiceSession===session){session.cancelled=true;voiceSession=null;stopMic(session);renderVoiceComposer();
        alert('Микрофон недоступен. Проверьте разрешение браузера и подключение микрофона.');}
      else stopMic(session);
    }
  };
  voiceStopButton.onclick=()=>stopVoiceSession();
  voiceDiscardButton.onclick=()=>{
    if(voiceSession?.roomId===currentRoom)stopVoiceSession(true);
    removeVoiceDraft(currentRoom);renderVoiceComposer();
  };
  voiceSendButton.onclick=async()=>{
    const rid=currentRoom,draft=voiceDrafts.get(rid);
    if(!draft||voiceSending.has(rid)||!identity||activeEdit())return;
    voiceSending.add(rid);renderVoiceComposer();
    try {
      await sendFile(draft.file,{roomId:rid,quoted:reply,voiceNote:{duration_ms:draft.duration}});
      if(voiceDrafts.get(rid)===draft)removeVoiceDraft(rid);
    }catch(error){alert('Не удалось отправить голосовое: '+error.message);}
    finally{voiceSending.delete(rid);renderVoiceComposer();}
  };
  window.addEventListener('pagehide',()=>{
    if(voiceSession)stopVoiceSession(true);
    for(const id of voiceDrafts.keys())removeVoiceDraft(id);
    clearMediaCache();
  });

  // Pending file selections also belong to a room, never the currently
  // selected room at the time an earlier upload finishes.
  const attachmentQueues=new Map();
  let attachmentQueue=[];
  function switchAttachmentQueue(nextRoom){
    closeAttachmentPreview();
    if(currentRoom && attachmentQueue.length)attachmentQueues.set(currentRoom,attachmentQueue);
    attachmentQueue=attachmentQueues.get(nextRoom)||[];
    if(nextRoom)attachmentQueues.set(nextRoom,attachmentQueue);
  }
  const attachmentQueueEl=document.getElementById('attachment-queue');
  const attachmentList=document.getElementById('attachment-list');
  const sendAttachmentsButton=document.getElementById('send-attachments');
  const previewDialog=document.getElementById('attachment-preview');
  const previewImage=document.getElementById('attachment-preview-image');
  const previewTitle=document.getElementById('attachment-preview-title');
  const previewStatus=document.getElementById('attachment-preview-status');
  const previewUrls=new Map();
  let activePreview=null;
  // Only local, bounded raster files get a Blob preview. SVG, documents and
  // larger images remain normal file attachments; no network or disk storage.
  const pasteImageTypes=new Set(['image/png','image/jpeg','image/webp','image/gif','image/bmp']);
  const maxAttachmentBytes=200*1024*1024,maxPreviewBytes=12*1024*1024;
  function canQueueAttachments(){
    const room=rooms.find(item=>item.id===currentRoom);
    return Boolean(currentRoom&&identity&&room?.joined&&!room.is_favorites&&!activeEdit()&&!attachmentsSending);
  }
  function previewable(file){return file.size>0&&file.size<=maxPreviewBytes&&pasteImageTypes.has(file.type);}
  function localPreviewUrl(file){
    if(!previewUrls.has(file))previewUrls.set(file,URL.createObjectURL(file));
    return previewUrls.get(file);
  }
  function resetAttachmentPreview(){
    activePreview=null;
    if(previewImage){previewImage.removeAttribute('src');previewImage.hidden=true;}
    if(previewTitle)previewTitle.textContent='Предпросмотр вложения';
  }
  function closeAttachmentPreview(){
    if(previewDialog?.open)previewDialog.close();
    resetAttachmentPreview();
  }
  function showAttachmentPreview(file){
    if(!previewDialog||!attachmentQueue.includes(file)||!canQueueAttachments()||!previewable(file))return;
    activePreview={file,roomId:currentRoom};
    previewTitle.textContent=file.name;
    previewStatus.textContent='Изображение ещё не отправлено.';
    previewImage.hidden=false;
    previewImage.src=localPreviewUrl(file);
    if(!previewDialog.open)previewDialog.showModal();
  }
  if(previewDialog){
    document.getElementById('attachment-preview-close').onclick=closeAttachmentPreview;
    previewDialog.addEventListener('close',()=>{if(!previewDialog.open)resetAttachmentPreview();});
    previewImage.onerror=()=>{
      if(!activePreview)return;
      previewImage.hidden=true;
      previewStatus.textContent='Не удалось показать это изображение. Оно остаётся в очереди как файл.';
    };
  }
  function syncAttachmentPreviews(files){
    if(activePreview&&(activePreview.roomId!==currentRoom||!files.includes(activePreview.file)||!canQueueAttachments()))closeAttachmentPreview();
    for(const [file,url] of previewUrls){
      if(!files.includes(file)){URL.revokeObjectURL(url);previewUrls.delete(file);}
    }
  }
  window.addEventListener('pagehide',()=>{
    closeAttachmentPreview();
    for(const url of previewUrls.values())URL.revokeObjectURL(url);
    previewUrls.clear();
  });
  window.addEventListener('pageshow',event=>{if(event.persisted)renderAttachmentQueue();});
  function formatFileSize(bytes){
    if(bytes<1024)return `${bytes} Б`;
    if(bytes<1024*1024)return `${(bytes/1024).toFixed(0)} КБ`;
    return `${(bytes/1024/1024).toFixed(1)} МБ`;
  }
  function renderAttachmentQueue(){
    attachmentQueueEl.hidden=attachmentQueue.length===0||Boolean(activeEdit());
    const queuedFiles=attachmentQueueEl.hidden?[]:[...attachmentQueue];
    syncAttachmentPreviews(queuedFiles);
    attachmentList.replaceChildren();
    for(const file of queuedFiles){
      const item=document.createElement('div');item.className='attachment-queue-item';
      const info=document.createElement('div');info.className='attachment-queue-info';
      const name=document.createElement('span');name.className='attachment-queue-name';name.textContent=file.name;
      name.title=file.name;
      const size=document.createElement('span');size.className='attachment-queue-size';size.textContent=formatFileSize(file.size);
      info.append(name,size);
      if(previewable(file)&&previewDialog){
        const thumb=document.createElement('button');thumb.type='button';thumb.className='attachment-thumb';
        thumb.setAttribute('aria-label',`Предпросмотр ${file.name}`);thumb.title='Открыть предпросмотр';
        thumb.disabled=!canQueueAttachments();thumb.onclick=()=>showAttachmentPreview(file);
        const image=document.createElement('img');image.alt='';image.loading='lazy';image.decoding='async';
        image.onerror=()=>{image.hidden=true;thumb.textContent='Фото';};
        image.src=localPreviewUrl(file);thumb.append(image);item.append(thumb);
      }else{
        const icon=document.createElement('span');icon.className='attachment-file-icon';icon.textContent='Файл';icon.setAttribute('aria-hidden','true');item.append(icon);
      }
      const remove=document.createElement('button');remove.type='button';remove.className='attachment-remove';
      remove.textContent='×';remove.setAttribute('aria-label',`Убрать файл ${file.name}`);
      remove.disabled=attachmentsSending;remove.onclick=()=>{const currentIndex=attachmentQueue.indexOf(file);if(currentIndex>=0)attachmentQueue.splice(currentIndex,1);renderAttachmentQueue();};
      item.append(info,remove);attachmentList.append(item);
    }
    sendAttachmentsButton.disabled=attachmentQueue.length===0||!canQueueAttachments();
    sendAttachmentsButton.textContent=attachmentsSending?'Отправка…':`Отправить файлы (${attachmentQueue.length})`;
  }
  let attachmentsSending=false;
  // All entry points share one room-bound queue, size checks and explicit send.
  function enqueueAttachments(files, imageOnly=false){
    if(!canQueueAttachments()){
      showActionToast('Откройте чат и завершите редактирование или отправку.');return;
    }
    let added=0,invalid=0;
    for(const file of files){
      if(!file.size||file.size>maxAttachmentBytes){invalid++;continue;}
      if(!attachmentQueue.some(item=>item.name===file.name&&item.size===file.size&&item.lastModified===file.lastModified)){
        attachmentQueue.push(file);added++;
      }
    }
    renderAttachmentQueue();
    showActionToast(added?(imageOnly?'Изображение добавлено.':'Вложения добавлены.')+
      ' Нажмите «Отправить файлы».'+(invalid?' Часть файлов пропущена.':''):
      invalid?'Пустой файл или размер превышает 200 МБ.':'Файл уже в очереди.');
  }
  // A screenshot pasted into the composer is only a local attachment draft.
  // Ordinary text and mixed clipboard data keep the browser's normal behavior.
  composerInput.addEventListener('paste',event=>{
    const data=event.clipboardData;
    if(!data||data.getData('text/plain'))return;
    const isImage=file=>file&&pasteImageTypes.has(file.type);
    const items=Array.from(data.items||[]).filter(item=>item.kind==='file'&&pasteImageTypes.has(item.type)).map(item=>item.getAsFile()).filter(isImage);
    const files=items.length?items:Array.from(data.files||[]).filter(isImage);
    if(!files.length)return;
    event.preventDefault();
    enqueueAttachments(files,true);
  });
  document.getElementById('file-input').onchange=e=>{
    const files=Array.from(e.target.files||[]);e.target.value='';
    if(files.length)enqueueAttachments(files);
  };
  sendAttachmentsButton.onclick=async()=>{
    if(!canQueueAttachments()||!attachmentQueue.length)return;
    const rid=currentRoom,queue=attachmentQueue;
    let quoted=reply;
    attachmentsSending=true;renderAttachmentQueue();
    try{
      while(queue.length){
        const file=queue[0];
        try{await sendFile(file,{roomId:rid,quoted});queue.shift();quoted=null;renderAttachmentQueue();}
        catch(error){alert(`${file.name}: ${error.message}`);break;}
      }
    }finally{attachmentsSending=false;renderAttachmentQueue();}
  };
  const dropTarget=document.getElementById('main');let dragDepth=0;
  dropTarget.addEventListener('dragenter',e=>{if(!e.dataTransfer?.types.includes('Files'))return;e.preventDefault();if(!canQueueAttachments())return;dragDepth++;dropTarget.classList.add('chat-drop-active');});
  dropTarget.addEventListener('dragover',e=>{if(e.dataTransfer?.types.includes('Files')){e.preventDefault();e.dataTransfer.dropEffect=canQueueAttachments()?'copy':'none';}});
  dropTarget.addEventListener('dragleave',e=>{if(!e.dataTransfer?.types.includes('Files'))return;e.preventDefault();if(--dragDepth<=0){dragDepth=0;dropTarget.classList.remove('chat-drop-active');}});
  dropTarget.addEventListener('drop',e=>{if(!e.dataTransfer?.files?.length)return;e.preventDefault();dragDepth=0;dropTarget.classList.remove('chat-drop-active');enqueueAttachments(Array.from(e.dataTransfer.files));});
  window.setupBroadcast({api,send,refresh,ready:()=>Boolean(identity)});
  try {await initIdentity();} catch(e) {offerNewDeviceKey('Не удалось загрузить ключ: '+e.message+' Нажмите «Сгенерировать ключ», чтобы создать ключ на этом устройстве.');}
  await draftSync.start();
  updateComposer();
  await Promise.all([loadRooms(),loadContacts(),loadFavorites()]);
  const query=new URLSearchParams(location.search);
  const target=Number(query.get('account'))===ME?Number(query.get('room')):null;
  const previous=Number(sessionStorage.getItem('chat.room.'+ME));
  const initial=rooms.some(r=>r.id===target)?target:previous;
  if(rooms.some(r=>r.id===initial)) await openRoom(initial);
  if(query.has('room')||query.has('account'))history.replaceState(null,'','/chat/');
  if('serviceWorker' in navigator)navigator.serviceWorker.addEventListener('message',async event=>{
    if(event.data?.type!=='chat-push-open'||event.data.account_id!==ME)return;
    await loadRooms();
    if(rooms.some(r=>r.id===event.data.room_id))await openRoom(event.data.room_id);
  });
  window.setupChatPush?.(api,showActionToast);
  if(socket){
    socket.on('chat_refresh',async(data={})=>{
      if (!data.room_id) await draftSync.pull();
      await loadRooms();
      if(Number(data.room_id)===currentRoom&&(data.sender_id!==ME||rooms.some(room=>room.id===currentRoom&&room.is_saved)))await refresh();
      const newUnread=rooms.some(r=>r.id!==currentRoom&&Number(r.unread_count||0)>0);
      if(newUnread)document.title='🟢 Новое сообщение · Чаты';
    });
    socket.on('chat_read_cursor',data=>{
      if(!document.hidden && Number(data?.room_id)===currentRoom)refresh();
      else loadRooms();
    });
    socket.on('connect',()=>{refresh();draftSync.pull().then(loadRooms);});
  }
  document.addEventListener('visibilitychange',()=>{
    if(!document.hidden){document.title='Чаты · IT Inventory';refresh();draftSync.pull().then(loadRooms);}
  });
  setInterval(()=>{if(!document.hidden){refresh();draftSync.pull().then(loadRooms);}},15000);
})().catch(e=>{document.getElementById('sync-label').textContent='Чат: '+e.message;});
