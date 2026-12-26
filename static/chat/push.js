/* Web Push is opt-in. The page never asks permission on load. */
window.setupChatPush=async function(api,showToast){
  const button=document.getElementById('chat-push-toggle');
  const label=document.getElementById('chat-push-status');
  const supported=window.isSecureContext && 'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window;
  let state=null,reg=null,subscription=null,busy=false;
  function paint(){
    const enabled=!!(state?.enabled&&subscription&&supported&&Notification.permission==='granted');
    button.textContent=state?.enabled?'Выключить уведомления':'Включить уведомления';
    button.disabled=busy||!state||(!state.enabled&&(!supported||!state.public_key||Notification.permission==='denied'));
    button.setAttribute('aria-pressed',String(enabled));
    label.textContent=enabled?'Включены на этом устройстве'
      :state?.enabled?'Подписка требует повторного включения'
      :!supported?'Требуется HTTPS и поддержка браузера'
      :!state?.public_key?'Web Push не настроен'
      :Notification.permission==='denied'?'Разрешите уведомления в настройках браузера'
      :'Уведомления даже при закрытой вкладке';
  }
  async function refresh(){
    state=await api('/api/push');
    if(supported){
      reg=await navigator.serviceWorker.getRegistration('/chat/');
      subscription=reg?await reg.pushManager.getSubscription():null;
    }
    paint();
  }
  button.onclick=async()=>{
    if(busy||!state)return;
    busy=true;paint();
    try{
      if(state.enabled){
        await api('/api/push',{method:'DELETE'});
        if(subscription)await subscription.unsubscribe();
        showToast('Фоновые уведомления выключены');
      }else{
        const permission=await Notification.requestPermission();
        if(permission!=='granted')return;
        reg=await navigator.serviceWorker.register('/chat/push-worker.js',{scope:'/chat/'});
        await navigator.serviceWorker.ready;
        reg=await navigator.serviceWorker.getRegistration('/chat/');
        const existing=await reg.pushManager.getSubscription();
        // An existing endpoint may be from a previous login/account.
        if(existing)await existing.unsubscribe();
        const raw=atob(state.public_key.replace(/-/g,'+').replace(/_/g,'/').padEnd(Math.ceil(state.public_key.length/4)*4,'='));
        const key=Uint8Array.from(raw,c=>c.charCodeAt(0));
        subscription=await reg.pushManager.subscribe({userVisibleOnly:true,applicationServerKey:key});
        try{
          await api('/api/push',{method:'POST',body:JSON.stringify(subscription.toJSON())});
        }catch(error){await subscription.unsubscribe().catch(()=>{});throw error;}
        showToast('Фоновые уведомления включены');
      }
    }catch(error){showToast('Уведомления: '+error.message);}
    finally{
      busy=false;
      try{await refresh();}catch(_){state=null;paint();label.textContent='Не удалось проверить уведомления';}
    }
  };
  try{await refresh();}catch(_){state=null;paint();label.textContent='Не удалось проверить уведомления';}
};
