/* chat.js — клиент зашифрованного чата v7.
   Зависимости: window.sodium (libsodium), window.io (socket.io).
   Оба грузятся с локального сервера. */

(async function () {
  'use strict';
  const CHAT_VERSION = 'v9';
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
  let identity, myPriv, legacy = [], sequence = 0;
  const slot = 'chat.identity.' + ME;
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
        const pair = S.crypto_box_keypair();
        const id = {pub:b64encode(pair.publicKey), priv:b64encode(pair.privateKey)};
        await api('/api/me/key', {method:'POST', body:JSON.stringify({public_key:id.pub, private_key:id.priv, replace_existing:replacing})});
        localStorage.setItem(slot, JSON.stringify(id));
        identity=id; myPriv=b64decode(id.priv);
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
  // Password-protected portable backup. Only the public key goes to the server.
  async function backupKey(password,salt) {
    const material=await crypto.subtle.importKey('raw',utf8(password),'PBKDF2',false,['deriveKey']);
    return crypto.subtle.deriveKey({name:'PBKDF2',hash:'SHA-256',salt,iterations:600000},material,
      {name:'AES-GCM',length:256},false,['encrypt','decrypt']);
  }
  document.getElementById('backup').onclick=async()=>{
    try {
      if(!identity) throw Error('На этом устройстве нет ключа');
      const pw=prompt('Пароль резервной копии (не менее 12 символов). Передайте пароль отдельно от файла.');
      if(!pw)return; if(pw.length<12)throw Error('Пароль слишком короткий');
      const salt=S.randombytes_buf(16),iv=S.randombytes_buf(12);
      const data=await crypto.subtle.encrypt({name:'AES-GCM',iv},await backupKey(pw,salt),utf8(JSON.stringify(identity)));
      const a=document.createElement('a'); a.download=`chat-key-${ME}.json`;
      a.href=URL.createObjectURL(new Blob([JSON.stringify({v:1,salt:b64encode(salt),iv:b64encode(iv),data:b64encode(new Uint8Array(data))})],{type:'application/json'}));
      a.click();setTimeout(()=>URL.revokeObjectURL(a.href),30000);
    }catch(e){alert(e.message);}
  };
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
    await api(`/api/rooms/${rid}/messages`,{method:'POST',body:JSON.stringify({keys,envelopes,...(broadcast?{broadcast}:{}),
      ciphertext:b64encode(concat(nonce,S.crypto_secretbox_easy(content,nonce,key))),message_type:plain.type})});
    if(!broadcast)await refresh();
  }
  function unbox(env,pub) {
    const raw=b64decode(env);return S.crypto_box_open_easy(raw.slice(24),raw.slice(0,24),b64decode(pub),myPriv);
  }
  function decodeMessage(m,key){
    const raw=b64decode(m.ciphertext);return JSON.parse(utf8dec(S.crypto_secretbox_open_easy(raw.slice(24),raw.slice(0,24),key)));
  }
  async function sendLargeAttachment(rid,file,quoted,displayMode='link'){
    const members=await api(`/api/rooms/${rid}/members`),keys={};
    for(const member of members)if(member.public_key)keys[member.user_id]=member.public_key;
    if(!keys[ME]||Object.keys(keys).length!==members.length)throw Error('Сначала все участники должны открыть чат и создать ключи.');
    const chunkSize=256*1024,count=Math.ceil(file.size/chunkSize),metadata={type:'file',room_id:rid,sender_id:ME,name:file.name,mime:file.type||'application/octet-stream',size:file.size,chunk_count:count,display_mode:displayMode,...(quoted?{reply:quoted}:{})};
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
  async function decryptLargeAttachment(message){
    const plain=decodeMessage(message,unbox(message.envelope,message.sender_key));
    const key=unbox(message.file_envelope,message.sender_key),parts=[];
    for(let i=0;i<plain.chunk_count;i++){
      const response=await fetch(`/chat/api/attachments/${message.attachment_id}/chunks/${i}`,{credentials:'same-origin',headers:{'X-Chat-User':String(ME)}});
      if(!response.ok)throw Error('Не удалось получить файл.');
      const raw=new Uint8Array(await response.arrayBuffer());
      parts.push(S.crypto_secretbox_open_easy(raw.slice(24),raw.slice(0,24),key));
    }
    const blob=new Blob(parts,{type:plain.mime||'application/octet-stream'}),url=URL.createObjectURL(blob);blobUrls.push(url);
    return {...plain,download_url:url};
  }
  function tryDecrypt(m,oldKeys=legacy){
    if(!identity)return null;
    try{
      if(m.key_version===-2){if(!m.envelope)return null;return decodeMessage(m,unbox(m.envelope,m.sender_key));}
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
  let keepMessagesAtBottom = true;
  let suppressScrollUpdates = false;
  let suppressScrollTimer = 0;
  const messagesBox = document.getElementById('messages');
  messagesBox?.addEventListener('scroll', () => {
    if (suppressScrollUpdates) return;
    keepMessagesAtBottom = messagesBox.scrollHeight - messagesBox.scrollTop - messagesBox.clientHeight < 80;
  }, {passive: true});
  function scrollMessagesToBottom() {
    const box = document.getElementById('messages');
    if (!box) return;
    keepMessagesAtBottom = true;
    suppressScrollUpdates = true;
    clearTimeout(suppressScrollTimer);
    box.scrollTop = box.scrollHeight;
    requestAnimationFrame(() => {
      box.scrollTop = box.scrollHeight;
      requestAnimationFrame(() => {
        box.scrollTop = box.scrollHeight;
        suppressScrollTimer = setTimeout(() => {
          suppressScrollUpdates = false;
        }, 100);
      });
    });
  }
  function stickToBottomSoon() {
    scrollMessagesToBottom();
    [50, 150, 350].forEach(delay => setTimeout(scrollMessagesToBottom, delay));
  }
  document.getElementById('older').onclick=()=>{
    if(currentMessages.length){beforeId=currentMessages[0].id;refresh();}
  };
  document.getElementById('latest').onclick=()=>{beforeId=null;refresh();};
  async function refresh(){
    const rid=currentRoom, seq=++sequence;
    await loadRooms(); if(!rid || sequence!==seq)return;
    if(!rooms.some(r=>r.id===rid)){showRoom(null);return;}
    try{
      const list=await api(`/api/rooms/${rid}/messages?limit=40${beforeId ? `&before_id=${beforeId}` : ''}`);
      const old=list.some(m=>m.key_version!==-1)?await api(`/api/rooms/${rid}/legacy-keys`):[];
      if(currentRoom!==rid||sequence!==seq)return;
      currentMessages=list;legacy=old;renderMessages();
      // Reading advances only while this room is actually open and visible.
      // Merely refreshing the sidebar must never clear another room's unread state.
      if(!document.hidden){
        const newest=list.reduce((max,message)=>Math.max(max,message.id||0),0);
        const readKey='chat.read.'+ME+'.'+rid;
        localStorage.setItem(readKey,String(Math.max(newest,Number(localStorage.getItem(readKey)||0))));
      }
      document.getElementById('older').hidden=list.length<40;
      document.getElementById('latest').hidden=!beforeId;
    }catch(e){if(sequence===seq)status(e.message);}
  }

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
    } catch (e) { alert('Ошибка избранного: ' + e.message); }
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
            <span class="avatar" data-avatar="${avatarColor(c.user_id)}">${esc(firstLetter(c.username))}</span>
            <span class="contact-name">${esc(c.username)}
              ${c.has_identity ? '<span class="badge ok">🔑</span>' : '<span class="badge warn">⚠</span>'}
            </span>
            <button class="btn-del-contact" data-uid="${c.user_id}" title="удалить">✕</button>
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

  // ---------- рендер ----------
  function esc(s) {
    const d = document.createElement('div');
    d.textContent = String(s ?? '');
    return d.innerHTML.replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }
  function firstLetter(s) {
    s = String(s || '?').trim();
    return s ? s[0].toUpperCase() : '?';
  }
  function avatarColor(id) {
    return (Number(id) || 0) % 8;
  }

  const search=document.getElementById('message-search'), starredOnly=document.getElementById('only-favorites');
  let reply=null;
  function setReply(value){reply=value;document.getElementById('reply-bar').hidden=!value;
    document.getElementById('reply-preview').textContent=value?`Ответ ${value.author}: ${value.quote}`:'';}
  const historyResults=document.getElementById('history-results'), historyStatus=document.getElementById('history-status');
  let scanVersion=0;
  function stopScan(){++scanVersion;historyResults.replaceChildren();historyStatus.textContent='';document.getElementById('stop-search').hidden=true;}
  function resetTools(){stopScan();setReply(null);search.value='';starredOnly.checked=false;}
  document.getElementById('stop-search').onclick=stopScan;
  document.getElementById('history-search').onclick=async()=>{
    stopScan();const version=scanVersion, rid=currentRoom, needle=search.value.trim().toLocaleLowerCase(), only=starredOnly.checked;
    if(!rid || (!needle && !only)){historyStatus.textContent='Введите текст или выберите избранное';return;}
    let before=null, checked=0, found=0, old=null;document.getElementById('stop-search').hidden=false;
    try{
      while(version===scanVersion){
        const page=await api(`/api/rooms/${rid}/messages?limit=40${before?'&before_id='+before:''}`);
        if(old===null && page.some(m=>m.key_version!==-1))old=await api(`/api/rooms/${rid}/legacy-keys`);
        if(version!==scanVersion)return;
        for(const m of [...page].reverse()){
          if(only && !favorites.has(m.id))continue;
          const plain=tryDecrypt(m,old||[]), snippet=String(plain?.text || plain?.name || '');
          if(!plain || !snippet.toLocaleLowerCase().includes(needle))continue;
          const btn=document.createElement('button');btn.type='button';btn.textContent=`${m.sender_username}: ${snippet.slice(0,100)}`;
          btn.onclick=async()=>{if(rid!==currentRoom)return;beforeId=m.id+1;stopScan();search.value='';starredOnly.checked=false;
            await refresh();document.getElementById('message-'+m.id)?.scrollIntoView({block:'center'});};
          historyResults.append(btn);found++;
          if(found>=100)break;
        }
        checked+=page.length;historyStatus.textContent=`Проверено: ${checked}. Найдено: ${found}.`;
        if(found>=100){historyStatus.textContent+=' Показаны первые 100 результатов.';break;}
        if(page.length<40)break;before=page[0].id;
      }
    }catch(e){if(version===scanVersion)historyStatus.textContent=e.message;}
    finally{if(version===scanVersion)document.getElementById('stop-search').hidden=true;}
  };
  document.getElementById('reply-cancel').onclick=()=>setReply(null);
  search.oninput=starredOnly.onchange=()=>{stopScan();renderMessages();};
  document.getElementById('messages').addEventListener('click',e=>{
    const btn=e.target.closest('[data-reply]');if(!btn)return;
    const msg=currentMessages.find(m=>m.id===Number(btn.dataset.reply)), plain=msg && tryDecrypt(msg);
    if(!plain)return;setReply({id:msg.id,author:msg.sender_username,quote:String(plain.text || plain.name || '').slice(0,160)});
    document.getElementById('msg-input').focus();
  });
  let blobUrls = [];
  async function decryptLargeAttachment(message){
    const raw=b64decode(message.ciphertext),key=unbox(message.envelope,message.sender_key);
    const plain=JSON.parse(utf8dec(S.crypto_secretbox_open_easy(raw.slice(24),raw.slice(0,24),key)));
    const fileKey=unbox(message.file_envelope,message.sender_key),parts=[];
    for(let i=0;i<plain.chunk_count;i++){
      const response=await fetch(`/chat/api/attachments/${message.attachment_id}/chunks/${i}`,{credentials:'same-origin',headers:{'X-Chat-User':String(ME)}});
      if(!response.ok)throw Error('Не удалось получить файл.');
      const encrypted=new Uint8Array(await response.arrayBuffer());
      parts.push(S.crypto_secretbox_open_easy(encrypted.slice(24),encrypted.slice(0,24),fileKey));
    }
    const url=URL.createObjectURL(new Blob(parts,{type:plain.mime||'application/octet-stream'}));blobUrls.push(url);
    return {...plain,download_url:url};
  }
  function renderMessages() {
    const box = document.getElementById('messages');
    if (!box) return;
    const oldRows = [...box.querySelectorAll('.msg[id]')];
    const anchor = oldRows.find(row => row.getBoundingClientRect().bottom > box.getBoundingClientRect().top);
    const anchorId = anchor?.id;
    const anchorOffset = anchor ? anchor.getBoundingClientRect().top - box.getBoundingClientRect().top : 0;
    blobUrls.forEach(url => URL.revokeObjectURL(url)); blobUrls = [];
    if (!currentRoom){box.textContent='Выберите чат';return;}
    if (!currentMessages.length) {
      box.innerHTML = '<div class="empty-chat">Сообщений пока нет</div>';
      return;
    }
    box.innerHTML = currentMessages.map(m => {
      const plain = m.plaintext || tryDecrypt(m);
      const mine = m.sender_id === ME;
      const starred = favorites.has(m.id);
      if(starredOnly.checked && !starred)return '';
      const needle=search.value.trim().toLocaleLowerCase();
      if(needle && !String(plain?.text||plain?.name||'').toLocaleLowerCase().includes(needle))return '';
      let body;
      if (plain && plain.type === 'file') {
        if(m.key_version===-2 && !m.plaintext && !m.attachmentLoading){
          m.attachmentLoading=true;
          decryptLargeAttachment(m).then(value=>{m.plaintext=value;renderMessages();}).catch(error=>{m.attachmentError=error.message;renderMessages();});
        }
        const blob = plain.download_url || (plain.data_b64 ? new Blob([b64decode(plain.data_b64)], { type: plain.mime || 'application/octet-stream' }) : null);
        if(!blob){body=esc(m.attachmentError||'Загрузка файла…');} else {
        const url = typeof blob==='string'?blob:URL.createObjectURL(blob); if(typeof blob!=='string')blobUrls.push(url);
        const preview=String(plain.mime||'').startsWith('video/')?`<video controls preload="none" playsinline src="${url}" data-ui="max-width-100%-max-height-320px"></video><br>`:'';
        const imagePreview=plain.display_mode==='inline' && String(plain.mime||'').startsWith('image/')
          ? `<img class="chat-image" src="${url}" alt="${esc(plain.name)}" loading="lazy">` : '';
        body = `${imagePreview}${imagePreview?'<br>':''}${preview}<a class="file-link" href="${url}" download="${esc(plain.name)}">📎 ${esc(plain.name)} <span class="muted">(${(plain.size/1024/1024).toFixed(1)} МБ)</span></a>`;
        }
      } else if (plain) {
        body = esc(plain.text);
      } else {
        body = '<i class="muted">🔒 Нет подходящего ключа для этого сообщения</i>';
      }
      return `
        <div id="message-${m.id}" class="msg ${mine ? 'mine' : ''}">
          <span class="avatar" data-avatar="${avatarColor(m.sender_id)}">${esc(firstLetter(mine ? 'Я' : (m.sender_username || m.sender_id)))}</span>
          <div class="msg-body">
            <div class="msg-head">
              <b>${esc(mine ? 'Вы' : (m.sender_username || m.sender_id))}</b>
              <span class="muted">${(m.created_at || '').slice(11, 16)}</span>
              ${m.pending ? '<span class="muted">⏳</span>' : ''}
            </div>
            ${plain?.reply ? `<blockquote class="reply-quote">${esc(plain.reply.author)}: ${esc(plain.reply.quote)}</blockquote>` : ''}
            <div class="msg-text">${body}</div>
            ${!m.pending ? `
              <div class="msg-actions">
                ${plain ? `<button class="msg-btn" data-reply="${m.id}">Ответить</button>` : ''}
                <button class="msg-btn ${starred ? 'on' : ''}" title="избранное"
                  onclick="toggleFavorite(${typeof m.id === 'number' ? m.id : -1})">★</button>
                ${mine ? `<button class="msg-btn del" title="удалить"
                  onclick="deleteOwn(${JSON.stringify(m.id)})">✕</button>` : ''}
              </div>` : ''}
          </div>
        </div>`;
    }).join('') || '<div class="empty-chat">На этой странице совпадений нет</div>';
    if (keepMessagesAtBottom) {
      scrollMessagesToBottom();
    } else if (anchorId) {
      const restored = document.getElementById(anchorId);
      if (restored) {
        box.scrollTop += restored.getBoundingClientRect().top - box.getBoundingClientRect().top - anchorOffset;
      }
    }
  }

  async function deleteOwn(id) {
    if (!confirm('Удалить сообщение?')) return;
    try { await api(`/api/messages/${id}`, {method:'DELETE'}); await refresh(); } catch(e){alert(e.message);}
  }
  // ---------- комнаты ----------
  async function loadRooms() {
    try { rooms = await api('/api/rooms'); }
    catch (e) { if(e.status===401 || e.status===403){location.reload();return;} status('Список чатов: '+e.message);return; }
    const el = document.getElementById('rooms-list');
    if (!el) return;
    rooms.sort((a,b) => Number(b.is_broadcast)-Number(a.is_broadcast) || Number(b.last_message_id||0)-Number(a.last_message_id||0) || b.id-a.id);
    el.innerHTML = rooms.length ? rooms.map(r => `
      <div class="room-item ${r.id === currentRoom ? 'active' : ''} ${r.is_broadcast ? 'broadcast-room' : ''} ${r.last_message_id > Number(localStorage.getItem('chat.read.'+ME+'.'+r.id)||0) && r.id!==currentRoom ? 'has-unread' : ''}">
        <span class="room-name" onclick="openRoom(${r.id})">
          ${r.is_broadcast ? '📣 ' : ''}${r.is_group ? '👥' : '💬'} ${esc(r.name)}${r.is_private ? ' 🔒' : ''}${r.last_message_id > Number(localStorage.getItem('chat.read.'+ME+'.'+r.id)||0) && r.id!==currentRoom ? ' <b class="unread-badge">новое</b>' : ''}
        </span>
        <span class="room-actions">
          <button class="btn-leave" title="выйти" onclick="leaveRoom(${r.id})">⎋</button>
          <button class="btn-delete" title="удалить" onclick="deleteRoom(${r.id})">🗑</button>
        </span>
      </div>`).join('') : '<div class="muted" data-ui="padding-12px">Чатов пока нет</div>';
  }
  window.addEventListener('error', event => console.error('[chat] client error', event.error || event.message));

  // Drafts stay in this tab's memory; no plaintext is written to storage.
  const drafts=new Map();
  function updateComposer(){
    const hint=document.getElementById('composer-hint');
    hint.textContent=!currentRoom?'Откройте чат, чтобы написать сообщение.':
      !identity?'Для отправки сообщений сгенерируйте ключ кнопкой «Сгенерировать ключ».':'';
    hint.hidden=!hint.textContent;
    document.querySelectorAll('#input-bar button').forEach(b=>b.disabled=!currentRoom || !identity);
  }
  function switchComposer(nextRoom){
    const input=document.getElementById('msg-input');
    if(currentRoom && (input.value || reply))drafts.set(currentRoom,{text:input.value,reply});
    else drafts.delete(currentRoom);
    resetTools();const draft=drafts.get(nextRoom);input.value=draft?.text || '';setReply(draft?.reply || null);
  }
  async function openRoom(roomId) {
    const room = rooms.find(r => r.id === roomId);
    if(room && !room.joined){
      if(!confirm(`Вступить в публичную комнату «${room.name}»?`))return;
      try{await api(`/api/rooms/${roomId}/join`,{method:'POST',body:JSON.stringify({})});room.joined=true;}catch(e){alert(e.message);return;}
    }
    sessionStorage.setItem('chat.room.'+ME, String(roomId));
    switchComposer(roomId); beforeId=null; currentRoom = roomId;
    keepMessagesAtBottom = true;
    updateComposer();
    document.getElementById('chat-title').textContent = room ? room.name : '';
    currentMessages = [];
    document.body.classList.add('in-room');
    document.getElementById('members-panel').style.display = 'none'; membersPanelVisible = false;
    renderMessages(); await refresh();
    const newest=currentMessages.reduce((max,m)=>Math.max(max,m.id||0),0);
    const readKey='chat.read.'+ME+'.'+roomId;
    localStorage.setItem(readKey,String(Math.max(newest,Number(localStorage.getItem(readKey)||0))));
    await loadRooms();
  }
  function showRoom(id) {
    if(!id) sessionStorage.removeItem('chat.room.'+ME);
    switchComposer(id); currentRoom = id; ++sequence; currentMessages = []; legacy = []; document.body.classList.remove('in-room');
    updateComposer();
    document.getElementById('chat-title').textContent = ''; renderMessages(); loadRooms();
  }
  // ---------- создание ----------
  let pendingCreate = null;
  async function openCreateRoomDialog() {
    const name = prompt('Название чата:');
    if (!name) return;
    const isPrivate = confirm('Сделать чат приватным?\nОК — приватный, Отмена — публичный');
    let users;
    try { users = await api('/api/users'); }
    catch (e) { alert('Не удалось загрузить пользователей: ' + e.message); return; }
    users = users.filter(u => u.id !== ME);
    let contactIds = new Set();
    try { contactIds = new Set((await api('/api/contacts')).map(c => c.user_id)); }
    catch (e) {}
    pendingCreate = { name, isPrivate };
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
      return a.username.localeCompare(b.username);
    });
    list.innerHTML = sorted.length ? sorted.map(u => `
      <label class="create-user">
        <input type="checkbox" value="${u.id}">
        <span class="avatar" data-avatar="${avatarColor(u.id)}">${esc(firstLetter(u.username))}</span>
        <span>${esc(u.username)} · ${esc(u.organization_name || 'Без организации')}</span>
        ${u.has_identity ? '<span class="badge ok">🔑</span>' : '<span class="badge warn">⚠</span>'}
        ${contactIds.has(u.id) ? '<span class="muted">(контакт)</span>' : ''}
      </label>`).join('') : '<div class="muted">Пользователей нет</div>';
    overlay.style.display = 'flex';
  }
  function closeCreateDialog() {
    const overlay = document.getElementById('create-overlay');
    if (overlay) overlay.style.display = 'none';
    pendingCreate = null;
  }
  async function submitCreateRoom() {
    if (!pendingCreate) return;
    const memberIds = [...document.querySelectorAll(
      '#create-users-list input[type=checkbox]:checked'
    )].map(cb => parseInt(cb.value, 10));
    try {
      const r = await api('/api/rooms', {
        method: 'POST',
        body: JSON.stringify({
          name: pendingCreate.name, is_group: true,
          is_private: pendingCreate.isPrivate,
          member_ids: memberIds,
        }),
      });
      closeCreateDialog();
      await loadRooms();
      await openRoom(r.id);
    } catch (e) {
      alert('Не удалось создать чат: ' + e.message);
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
            <span class="avatar" data-avatar="${avatarColor(m.user_id)}">${esc(firstLetter(m.username))}</span>
            <span>${esc(m.username)}${m.role === 'owner' ? ' <b class="badge ok">владелец</b>' : ''}</span>
            ${room?.creator_id===ME && m.role !== 'owner' ? `<button class="btn-transfer" data-uid="${m.user_id}">Передать права</button>` : ''}
            ${amOwner && m.role !== 'owner' ? `<button class="btn-kick" data-uid="${m.user_id}">✕</button>` : ''}
          </div>`).join('')}
        ${virtual.length ? `<div class="muted" data-ui="margin-top-8px">Доступ через организацию:</div>
          ${virtual.map(m => `
            <div class="member-item">
              <span>${esc(m.username)}</span>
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
        row.append(cb,document.createTextNode(` ${u.username} · ${u.organization_name||'Без организации'}${u.has_identity?'':' — нет ключа'}`));list.append(row);}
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
  window.deleteOwn = deleteOwn;
  window.toggleMembersPanel = toggleMembersPanel;
  window.addMemberPrompt = addMemberPrompt;
  window.doSync = refresh; window.showRoom = showRoom;
  window.addContactPrompt = addContactPrompt;
  let busy = false;
  window.sendFromInput = async () => {
    const input = document.getElementById('msg-input'), text = input.value.trim(), rid = currentRoom;
    if (!text || busy || !rid || !identity) return;
    busy = true;
    const quoted=reply;
    try {beforeId=null;keepMessagesAtBottom=true;await send(rid,{type:'text',text,...(quoted?{reply:quoted}:{})});stickToBottomSoon(); if(currentRoom===rid && reply===quoted)setReply(null); if(currentRoom===rid && input.value.trim()===text) input.value='';
      if(currentRoom!==rid && drafts.get(rid)?.text.trim()===text && drafts.get(rid)?.reply===quoted) drafts.delete(rid);}
    catch(e){alert(e.message);} finally {busy=false;}
  };
  async function sendFile(file){
    const rid=currentRoom, quoted=reply;
    if(!rid)throw Error('Сначала откройте чат.');
    if(file.size>200*1024*1024)throw Error('Максимальный размер файла — 200 МБ');
    // Older/cached templates may not contain the display preference yet.
    // Prefer inline images in that case instead of aborting the upload.
    const inlineImages=document.getElementById('show-images-inline')?.checked ?? true;
    const displayMode=inlineImages?'inline':'link';
    if(file.size>1024*1024)await sendLargeAttachment(rid,file,quoted,displayMode);
    else await send(rid,{type:'file',name:file.name,mime:file.type||'application/octet-stream',display_mode:displayMode,size:file.size,data_b64:b64encode(new Uint8Array(await file.arrayBuffer())),...(quoted?{reply:quoted}:{})});
    stickToBottomSoon();
    if(currentRoom===rid && reply===quoted)setReply(null);
  }
  document.getElementById('file-input').onchange = async e => {
    const files=[...e.target.files];e.target.value='';
    for(const file of files)try{await sendFile(file);}catch(err){alert(`${file.name}: ${err.message}`);}
  };
  const dropTarget=document.getElementById('main');let dragDepth=0;
  dropTarget.addEventListener('dragenter',e=>{if(!e.dataTransfer?.types.includes('Files'))return;e.preventDefault();dragDepth++;dropTarget.classList.add('chat-drop-active');});
  dropTarget.addEventListener('dragover',e=>{if(e.dataTransfer?.types.includes('Files'))e.preventDefault();});
  dropTarget.addEventListener('dragleave',e=>{if(!e.dataTransfer?.types.includes('Files'))return;e.preventDefault();if(--dragDepth<=0){dragDepth=0;dropTarget.classList.remove('chat-drop-active');}});
  dropTarget.addEventListener('drop',async e=>{if(!e.dataTransfer?.files?.length)return;e.preventDefault();dragDepth=0;dropTarget.classList.remove('chat-drop-active');for(const file of [...e.dataTransfer.files])try{await sendFile(file);}catch(err){alert(`${file.name}: ${err.message}`);}});
  window.setupBroadcast({api,send,refresh,ready:()=>Boolean(identity)});
  try {await initIdentity();} catch(e) {offerNewDeviceKey('Не удалось загрузить ключ: '+e.message+' Нажмите «Сгенерировать ключ», чтобы создать ключ на этом устройстве.');}
  updateComposer();
  await Promise.all([loadRooms(),loadContacts(),loadFavorites()]);
  const previous=Number(sessionStorage.getItem('chat.room.'+ME));
  if(rooms.some(r=>r.id===previous)) await openRoom(previous);
  if(window.io){const sock=io();sock.on('chat_refresh',async()=>{const previousUnread=rooms.some(r=>r.id!==currentRoom&&r.last_message_id>Number(localStorage.getItem('chat.read.'+ME+'.'+r.id)||0));await refresh();await loadRooms();const newUnread=rooms.some(r=>r.id!==currentRoom&&r.last_message_id>Number(localStorage.getItem('chat.read.'+ME+'.'+r.id)||0));if(newUnread){document.title='🟢 Новое сообщение · Чаты';if(document.hidden&&!previousUnread)playNotice();}});sock.on('connect',refresh);}
  let audioContext; function playNotice(){try{audioContext ||= new AudioContext();const osc=audioContext.createOscillator(),gain=audioContext.createGain();osc.frequency.value=880;gain.gain.value=.08;osc.connect(gain);gain.connect(audioContext.destination);osc.start();osc.stop(audioContext.currentTime+.12);}catch(_){}}
  document.addEventListener('visibilitychange',()=>{if(!document.hidden){document.title='Чаты · IT Inventory';refresh();}});
  document.addEventListener('visibilitychange',()=>{if(!document.hidden)refresh();});
  setInterval(()=>{if(!document.hidden)refresh();},15000);
})().catch(e=>{document.getElementById('sync-label').textContent='Чат: '+e.message;});
