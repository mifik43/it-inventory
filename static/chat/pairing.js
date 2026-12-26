// Nothing private is sent to the mailbox. The code is derived independently on both screens.
window.setupChatPairing = function ({S, me, api, encode, decode, status}) {
  const panel = document.getElementById('pairing');
  if (!panel) return {request: async () => { throw Error('Ключ чата недоступен. Обновите страницу и попробуйте снова.'); }, trusted: () => {}};
  const byId = id => document.getElementById(id);
  const slot = 'chat.pairing.' + me;
  const post = (path, body) => api(path, {method:'POST', body:JSON.stringify(body)});
  let expected, pending, timer, busy = false, starting = false;
  async function code(pub) {
    const bytes = new Uint8Array(await crypto.subtle.digest('SHA-256', decode(pub)));
    return Array.from(bytes.slice(0,6), b=>b.toString(16).padStart(2,'0')).join('').toUpperCase();
  }
  function clear(){ clearInterval(timer); sessionStorage.removeItem(slot); pending=null; byId('pair-code').textContent=''; }
  function stopped(message){ clear(); byId('pair-retry').hidden=false; byId('pair-cancel').hidden=true; status(message); }
  async function poll(){
    if(busy || !pending || document.hidden)return;
    const p=pending;
    if(Date.now()>=p.expires*1000){stopped('Время подключения истекло. Можно запросить новый код.');return;}
    busy=true;
    try {
      const {envelope}=await post(`/api/pairing/${p.id}/receive`,{claim:p.claim});
      if(!envelope || pending!==p)return;
      const priv=S.crypto_box_seal_open(decode(envelope),decode(p.pub),decode(p.priv));
      const pub=encode(S.crypto_scalarmult_base(priv));
      if(pub!==expected)throw Error('Получен ключ другого аккаунта');
      localStorage.setItem('chat.identity.'+me,JSON.stringify({pub,priv:encode(priv)}));
      clear(); try { await api(`/api/pairing/${p.id}`,{method:'DELETE'}); } finally { location.reload(); }
    }catch(e){if(pending===p){if(e.status===404 || e.status===403)stopped('Запрос отменён или больше недоступен.');else status('Не удалось завершить подключение: '+e.message);}}
    finally{busy=false;}
  }
  async function start(){
    if(starting)return; starting=true;
    try{
      if(!pending || pending.expires*1000<=Date.now()){
        clear(); const kp=S.crypto_box_keypair(); const pub=encode(kp.publicKey);
        const row=await post('/api/pairing',{public_key:pub});
        pending={...row,pub,priv:encode(kp.privateKey)};sessionStorage.setItem(slot,JSON.stringify(pending));
      }
      byId('pair-code').textContent=(await code(pending.pub)).match(/.{4}/g).join(' ');
      byId('pair-retry').hidden=true;byId('pair-cancel').hidden=false;
      status('Введите этот код на уже подключённом устройстве. Он действует пять минут.');
      clearInterval(timer);timer=setInterval(poll,2000);await poll();
    }catch(e){status(e.message);byId('pair-retry').hidden=false;}finally{starting=false;}
  }
  return {
    async request(publicKey){expected=publicKey;panel.hidden=false;byId('pair-new').hidden=false;
      try{pending=JSON.parse(sessionStorage.getItem(slot));}catch{clear();}
      byId('pair-retry').onclick=start;byId('pair-cancel').onclick=async()=>{
        const p=pending;if(!p)return;try{await api(`/api/pairing/${p.id}`,{method:'DELETE'});stopped('Подключение отменено.');}catch(e){status(e.message);}
      };await start();},
    trusted(identity){clear(); panel.hidden=false;byId('pair-trusted').hidden=false;
      byId('pair-approve').onclick=async()=>{
        const input=byId('pair-input'), value=input.value.replace(/\s/g,'').toUpperCase();
        if(!/^[0-9A-F]{12}$/.test(value)){status('Введите все 12 символов с вашего нового устройства.');return;}
        try{
          const rows=await api('/api/pairing');const matches=[];
          for(const row of rows)if(await code(row.public_key)===value)matches.push(row);
          if(matches.length!==1)throw Error('Код не найден или истёк');
          const r=matches[0], envelope=encode(S.crypto_box_seal(decode(identity.priv),decode(r.public_key)));
          await post(`/api/pairing/${r.id}/approve`,{envelope});input.value='';status('Запрос подтверждён. Чат откроется на новом устройстве автоматически.');
        }catch(e){status(e.message);}
      };
    }
  };
};
