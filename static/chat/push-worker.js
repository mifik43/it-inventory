/* Dedicated chat scope. Never cache or intercept authenticated requests. */
self.addEventListener('install',()=>self.skipWaiting());
self.addEventListener('activate',event=>event.waitUntil(self.clients.claim()));

// Confirm actual successful live playback rather than assuming an open or
// suspended page can play. An absent response preserves normal OS alerts.
async function playedLive(windows, notice, mid) {
  const replies = windows.map(client => new Promise(resolve => {
    const channel = new MessageChannel();
    const finish = played => { clearTimeout(timer); channel.port1.close(); resolve(played); };
    const timer = setTimeout(() => finish(false), 750);
    channel.port1.onmessage = event => finish(event.data === true);
    try { client.postMessage({type:'chat-live-audio-status', account_id:notice.account_id, message_id:mid}, [channel.port2]); }
    catch (_) { finish(false); }
  }));
  return (await Promise.all(replies)).some(Boolean);
}
self.addEventListener('push',event=>event.waitUntil((async()=>{
  try {
    const mid=event.data?.json()?.message_id;
    if(!Number.isSafeInteger(mid)||mid<=0)return;
    const response=await fetch('/chat/api/push/notice/'+mid,{credentials:'same-origin',cache:'no-store'});
    if(!response.ok)return;
    const notice=await response.json();
    if(!notice.show||!Number.isSafeInteger(notice.room_id)||!Number.isSafeInteger(notice.account_id))return;
    const windows=await self.clients.matchAll({type:'window',includeUncontrolled:true});
    await self.registration.showNotification('IT Inventory · Чат',{
      body:'Новое сообщение',icon:'/static/chat/icon.svg',
      tag:'chat-room-'+notice.room_id, renotify:false,
      silent:await playedLive(windows, notice, mid),
      data:{room_id:notice.room_id,account_id:notice.account_id}
    });
  }catch(_){/* No content is displayed for stale sessions or offline checks. */}
})()));

self.addEventListener('notificationclick',event=>event.waitUntil((async()=>{
  event.notification.close();
  const data=event.notification.data||{};
  if(!Number.isSafeInteger(data.room_id)||!Number.isSafeInteger(data.account_id))return;
  const url='/chat/?room='+data.room_id+'&account='+data.account_id;
  for(const client of await self.clients.matchAll({type:'window',includeUncontrolled:true})){
    if(new URL(client.url).pathname==='/chat/'){
      client.postMessage({type:'chat-push-open',...data});
      await client.focus();return;
    }
  }
  await self.clients.openWindow(url);
})()));
