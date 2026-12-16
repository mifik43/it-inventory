// Every recipient gets a separately encrypted message in a two-person room.
window.setupBroadcast = ({api, send, refresh, ready}) => {
  const get = id => document.getElementById(id), dialog=get('broadcast-dialog');
  if (!dialog) return;
  const scope=get('broadcast-scope'), org=get('broadcast-org'), list=get('broadcast-list');
  const text=get('broadcast-text'), submit=get('broadcast-send'), feedback=get('broadcast-result');
  let rows=[], revision=0, busy=false;
  const visible=()=>rows.filter(r=>!org.value || (org.value==='none' ? r.organization_id===null : r.organization_id===Number(org.value)));
  function count(){ submit.disabled=busy || !ready() || !text.value.trim() || !list.querySelector('input:checked'); }
  function render(){
    list.replaceChildren();
    for(const r of visible()){
      const label=document.createElement('label'), cb=document.createElement('input');
      cb.type='checkbox'; cb.value=r.id; cb.checked=r.ready; cb.disabled=!r.ready;
      label.append(cb,document.createTextNode(` ${r.username} · ${r.organization || 'Без организации'}${r.ready?'':' — нет ключа'}`));
      list.append(label);
    }
    feedback.textContent=`В списке: ${visible().length}. Без ключа: ${visible().filter(r=>!r.ready).length}.`+(!ready()?' Чтобы отправить, подключите этот браузер в разделе ключа чата.':'');count();
  }
  async function load(){
    const rev=++revision;rows=[]; list.replaceChildren(); org.replaceChildren(new Option('Все организации','')); count();
    try{
      const [data,orgs]=await Promise.all([api(`/api/broadcast/audience?scope=${scope.value}`),api('/api/broadcast/organizations')]);if(rev!==revision)return;
      rows=data; for(const o of orgs) org.add(new Option(o.name,o.id));org.add(new Option('Без организации','none'));render();
    }catch(e){if(rev===revision)feedback.textContent=e.message;}
  }
  get('broadcast-open').onclick=()=>{dialog.showModal();load();};
  get('broadcast-close').onclick=()=>dialog.close(); dialog.oncancel=e=>{if(busy)e.preventDefault();};
  scope.onchange=load;org.onchange=render;list.onchange=count;text.oninput=count;
  get('broadcast-toggle').onclick=()=>{const boxes=[...list.querySelectorAll('input:not(:disabled)')], active=boxes.some(b=>!b.checked);boxes.forEach(b=>b.checked=active);count();};
  submit.onclick=async()=>{
    const boxes=[...list.querySelectorAll('input:checked')], message=text.value.trim();
    if(busy || !boxes.length || !message || !confirm(`Отправить отдельное личное сообщение получателям: ${boxes.length}?`))return;
    busy=true;const controls=[...dialog.querySelectorAll('input,button,select,textarea')].filter(el=>!el.disabled); controls.forEach(el=>el.disabled=true);
    let delivered=0;const failed=[];
    try{
      for(const box of boxes){
        const uid=Number(box.value), person=rows.find(r=>r.id===uid);
        try{
          const dm=await api(`/api/dm/${uid}`,{method:'POST'});
          await send(dm.id,{type:'text',text:message},{scope:scope.value,organization_id:org.value||null,peer_id:uid});
          box.checked=false; delivered++;
        }catch(e){failed.push(`${person.username}: ${e.message}`);}
        feedback.textContent=`Отправлено: ${delivered}/${boxes.length}. Ошибок: ${failed.length}.`;
      }
      if(failed.length)feedback.textContent+=' Не подтверждена доставка: '+failed.join('; ');
      if(delivered===boxes.length)text.value='';
    }finally{busy=false;controls.forEach(el=>el.disabled=false);count();refresh();}
  };
};
