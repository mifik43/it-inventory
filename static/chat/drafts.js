/* Private text/reply draft synchronization. No plaintext goes to the API or
   sessionStorage. Each write uses a server revision; conflicts require a choice. */
'use strict';
window.createChatDraftSync = function ({S, me, api, encode, decode, privateKey, apply, onStatus, canApply}) {
  const entries = new Map(), storageKey = 'chat.draft.pending.v1.' + me;
  const emptyToken = 'null';
  let key = null, keyId = null, pulling = null;
  const validRoom = value => Number.isSafeInteger(value) && value > 0;
  const validRevision = value => Number.isSafeInteger(value) && value >= 0;
  const clean = value => {
    if (!value) return null;
    const text = typeof value.text === 'string' ? value.text.slice(0,8000) : '';
    const raw = value.reply;
    const reply = raw && Number.isSafeInteger(raw.id) && raw.id > 0
      ? {id:raw.id,author:String(raw.author||'').slice(0,256),quote:String(raw.quote||'').slice(0,160)} : null;
    return text || reply ? {text,reply} : null;
  };
  const entryFor = roomId => {
    if (!entries.has(roomId)) entries.set(roomId,{
      revision:0, token:emptyToken, pending:null, inFlight:null, timer:null,
      conflict:null, unreadable:null, error:null,
    });
    return entries.get(roomId);
  };
  function encrypt(roomId, value) {
    if (!value) return null;
    const nonce=S.randombytes_buf(24);
    const encrypted=S.crypto_secretbox_easy(S.from_string(JSON.stringify({v:1,user:me,room:roomId,...value})),nonce,key);
    const result=new Uint8Array(24+encrypted.length);
    result.set(nonce);result.set(encrypted,24);
    return encode(result);
  }
  function decrypt(roomId, ciphertext) {
    if (ciphertext===null) return null;
    const raw=decode(ciphertext);
    if(raw.length<41||raw.length>50000)throw Error('Некорректный черновик');
    const value=JSON.parse(S.to_string(S.crypto_secretbox_open_easy(raw.slice(24),raw.slice(0,24),key)));
    if(value.v!==1||value.user!==me||value.room!==roomId)throw Error('Черновик не относится к этому аккаунту или чату');
    return clean(value);
  }
  function persist() {
    try {
      const pending=[];
      for(const [roomId,state] of entries) if(state.pending) {
        pending.push({room_id:roomId,revision:state.revision,ciphertext:state.pending.ciphertext});
      }
      if(pending.length)sessionStorage.setItem(storageKey,JSON.stringify(pending));
      else sessionStorage.removeItem(storageKey);
    } catch(_) {
      // Encryption is still enforced even if browser storage is disabled/full.
      // Keep the draft in memory and continue trying to sync it.
    }
  }
  function report(roomId) {
    const state=entries.get(roomId);
    if(!state)return {kind:'idle',text:''};
    if(state.conflict){
      let remoteReadable=true;try{decrypt(roomId,state.conflict.ciphertext);}catch(_){remoteReadable=false;}
      return {kind:'conflict',remoteReadable,text:remoteReadable?'Черновик изменился на другом устройстве. Выберите версию.':'Черновик с другим ключом. Вы можете явно заменить его этой версией.'};
    }
    if(state.unreadable)return {kind:'unreadable',text:'Черновик с другого устройства не расшифровывается текущим ключом.'};
    if(state.error)return {kind:'error',text:'Черновик пока не синхронизирован. Повторим при подключении.'};
    if(state.pending||state.inFlight)return {kind:'pending',text:'Сохраняем зашифрованный черновик…'};
    return state.token!==emptyToken?{kind:'saved',text:'Черновик синхронизирован'}:{kind:'idle',text:''};
  }
  function adopt(roomId, state, remote) {
    clearTimeout(state.timer);state.timer=null;
    state.pending=null;state.error=null;state.conflict=null;
    state.revision=remote.revision;
    try {
      const value=decrypt(roomId,remote.ciphertext);
      state.unreadable=null;state.token=JSON.stringify(value);
      apply(roomId,value);
    } catch(_) {
      state.unreadable=remote;
      // Do not replace existing content with unreadable remote data.
    }
    persist();onStatus(roomId);
  }
  function merge(remote) {
    const roomId=remote?.room_id;
    if(!key||!validRoom(roomId)||!validRevision(remote.revision)||
       !(remote.ciphertext===null||typeof remote.ciphertext==='string')||!canApply(roomId))return;
    const state=entryFor(roomId);
    if(state.inFlight||remote.revision<state.revision)return;
    if(state.pending){
      if(remote.revision>state.revision){
        let equal=remote.ciphertext===state.pending.ciphertext;
        if(!equal)try{equal=JSON.stringify(decrypt(roomId,remote.ciphertext))===state.token;}catch(_){}
        if(equal){
          state.revision=remote.revision;state.pending=null;state.conflict=null;state.unreadable=null;state.error=null;
          clearTimeout(state.timer);state.timer=null;persist();onStatus(roomId);
        }else{
          state.conflict=remote;clearTimeout(state.timer);state.timer=null;onStatus(roomId);
        }
      } else if(!state.conflict&&state.timer===null) schedule(roomId,0);
      return;
    }
    if(remote.revision>state.revision)adopt(roomId,state,remote);
  }
  async function pull() {
    if(!key)return;
    if(pulling)return pulling;
    pulling=(async()=>{
      try{
        const rows=await api('/api/drafts');
        if(!Array.isArray(rows))throw Error('Некорректный ответ черновиков');
        for(const row of rows)merge(row);
        for(const [rid,state] of entries)if(state.pending&&!state.conflict&&!state.inFlight&&state.timer===null&&canApply(rid))schedule(rid,0);
      }catch(_){
        // A temporary read error must not overwrite an existing local draft.
      }
    })();
    try{await pulling;}finally{pulling=null;}
  }
  async function start() {
    const secret=privateKey();
    if(!secret)return;
    const id=encode(secret);
    if(keyId===id)return pull();
    for(const state of entries.values())clearTimeout(state.timer);
    entries.clear();keyId=id;
    key=S.crypto_generichash(32,S.from_string('IT Inventory chat drafts v1'),secret);
    try {
      const rows=JSON.parse(sessionStorage.getItem(storageKey)||'[]');
      if(Array.isArray(rows))for(const row of rows){
        if(!validRoom(row.room_id)||!validRevision(row.revision))continue;
        try{
          const value=decrypt(row.room_id,row.ciphertext);
          const state=entryFor(row.room_id);
          state.revision=row.revision;state.token=JSON.stringify(value);
          state.pending={ciphertext:row.ciphertext};apply(row.room_id,value);
        }catch(_){}
      }
    }catch(_){}
    await pull();
    for(const [rid,state] of entries)if(state.pending&&!state.conflict)schedule(rid,0);
  }
  function stage(roomId, value) {
    if(!key||!validRoom(roomId))return;
    const state=entryFor(roomId), cleaned=clean(value), token=JSON.stringify(cleaned);
    if(token===state.token)return;
    try{
      const ciphertext=encrypt(roomId,cleaned);
      if(ciphertext!==null&&ciphertext.length>66668)throw Error('Слишком большой черновик');
      state.token=token;state.pending={ciphertext};state.error=null;
      if(state.unreadable)state.conflict=state.unreadable;
      persist();onStatus(roomId);
      if(!state.conflict)schedule(roomId,600);
    }catch(_){state.error=true;onStatus(roomId);}
  }
  function schedule(roomId, delay) {
    const state=entryFor(roomId);
    if(!state.pending||state.conflict)return;
    clearTimeout(state.timer);
    state.timer=setTimeout(()=>{state.timer=null;void flush(roomId);},delay);
  }
  async function flush(roomId, keepalive=false) {
    const state=entries.get(roomId);
    if(!key||!state?.pending||state.conflict||state.inFlight)return;
    clearTimeout(state.timer);state.timer=null;
    const pending=state.pending, revision=state.revision;
    state.inFlight=pending;state.error=null;onStatus(roomId);
    try{
      const response=await api('/api/rooms/'+roomId+'/draft',{method:'PUT',keepalive,body:JSON.stringify({revision,ciphertext:pending.ciphertext})});
      if(response.room_id!==roomId||response.revision!==revision+1||response.ciphertext!==pending.ciphertext)throw Error('Некорректный ответ черновика');
      state.revision=response.revision;
      if(state.pending===pending)state.pending=null;
      state.unreadable=null;state.conflict=null;state.error=null;
    }catch(error){
      if(error.status===409){
        // Ignore no newer local input: the exact pending ciphertext remains
        // intact until the conflict is explicitly resolved.
        try{
          const remote=await api('/api/rooms/'+roomId+'/draft');
          state.inFlight=null;merge(remote);
          if(state.pending&&!state.conflict)state.error=true;
        }catch(_){state.error=true;}
      }else state.error=true;
    }finally{
      state.inFlight=null;persist();onStatus(roomId);
      if(state.pending&&!state.conflict&&!state.error)schedule(roomId,100);
    }
  }
  function resolve(roomId, keepLocal) {
    const state=entries.get(roomId);
    if(!state?.conflict||state.inFlight)return;
    const remote=state.conflict;
    if(keepLocal){
      state.revision=remote.revision;state.conflict=null;state.unreadable=null;state.error=null;
      persist();onStatus(roomId);schedule(roomId,0);
    }else {try{decrypt(roomId,remote.ciphertext);}catch(_){return;}adopt(roomId,state,remote);}
  }
  function pagehide() {
    persist();
    // A best-effort last write; sessionStorage also protects reloads when the
    // browser cancels the request. Limit keepalive traffic to one latest draft.
    const pending=[...entries].filter(([,state])=>state.pending&&!state.conflict&&!state.inFlight);
    if(pending.length)void flush(pending[pending.length-1][0],true);
  }
  return {start,pull,stage,report,resolve,pagehide};
};
