const json = (body,status=200) => Response.json(body,{status,headers:{'Cache-Control':'no-store'}});
const fail = (status,message) => json({error:message},status);
const field = (value,limit) => typeof value==='string' ? value.trim().replace(/\s+/g,' ').slice(0,limit) : '';

function equal(left,right) {
  if (typeof left!=='string' || typeof right!=='string') return false;
  let difference=left.length ^ right.length;
  for (let i=0;i<Math.max(left.length,right.length);i++) difference|=(left.charCodeAt(i)||0)^(right.charCodeAt(i)||0);
  return difference===0;
}

async function body(request,max=8192) {
  if (!request.headers.get('Content-Type')?.toLowerCase().startsWith('application/json')) return null;
  if (Number(request.headers.get('Content-Length'))>max || !request.body) return null;
  const reader=request.body.getReader();
  const chunks=[];
  let size=0;
  try {
    while (true) {
      const {done,value}=await reader.read();
      if (done) break;
      size+=value.byteLength;
      if (size>max) return null;
      chunks.push(value);
    }
    const bytes=new Uint8Array(size);
    let offset=0;
    for (const chunk of chunks) {bytes.set(chunk,offset);offset+=chunk.byteLength;}
    return JSON.parse(new TextDecoder().decode(bytes));
  } catch {return null;}
  finally {reader.releaseLock();}
}

async function telegram(env,method,data) {
  if (!env.TELEGRAM_BOT_TOKEN) throw new Error('Bot token missing');
  const response=await fetch(`https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/${method}`,{
    method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data),signal:AbortSignal.timeout(10000),
  });
  const result=await response.json().catch(()=>null);
  if (!response.ok || !result?.ok) throw new Error(`Telegram ${method} failed`);
  return result;
}

async function notify(request,env) {
  if (!env.SITE_NOTIFY_SECRET || !equal(request.headers.get('Authorization'),'Bearer '+env.SITE_NOTIFY_SECRET)) {
    return fail(401,'Unauthorized');
  }
  if (!env.TELEGRAM_ADMIN_CHAT_ID) return fail(503,'Destination is not configured');
  const data=await body(request);
  if (!data || typeof data!=='object' || Array.isArray(data)) return fail(400,'Invalid JSON');
  const id=field(data.id,40);
  const customer=field(data.customer,90);
  const phone=field(data.phone,30);
  const vehicle=field(data.vehicle,100);
  const category=field(data.category,60);
  if (!/^[0-9a-f-]{36}$/i.test(id) || !customer || !phone || !vehicle || !category) return fail(400,'Incomplete lead');
  const lines=['🛢 Новая заявка AutoOil Premium',`Номер: ${id}`,`Клиент: ${customer}`,
    `Телефон: ${phone}`,`Автомобиль: ${vehicle}`,`Категория: ${category}`];
  for (const [label,key,limit] of [['Год','year',4],['Двигатель','engine',65]]) {
    const value=field(data[key],limit);
    if (value) lines.push(`${label}: ${value}`);
  }
  await telegram(env,'sendMessage',{chat_id:env.TELEGRAM_ADMIN_CHAT_ID,text:lines.join('\n'),disable_web_page_preview:true});
  return json({ok:true});
}

async function webhook(request,env) {
  if (!env.TELEGRAM_WEBHOOK_SECRET || !equal(request.headers.get('X-Telegram-Bot-Api-Secret-Token'),env.TELEGRAM_WEBHOOK_SECRET)) {
    return fail(401,'Unauthorized');
  }
  const update=await body(request,16384);
  if (!update || typeof update!=='object') return fail(400,'Invalid update');
  const message=update.message;
  if (message?.chat?.type==='private' && /^\/start(?:\s|$)/.test(message.text||'')) {
    await telegram(env,'sendMessage',{
      chat_id:message.chat.id,
      text:'Здравствуйте! Для подбора масла оставьте заявку на сайте AutoOil Premium. Бот уведомляет магазин о новых заявках.',
      reply_markup:{inline_keyboard:[[{text:'Открыть магазин',url:env.STORE_URL||'https://autooil-premium-60d60e.mythicberet5.chatgpt.site/'}]]},
    });
  }
  return json({ok:true});
}

async function activate(request,env) {
  if (!env.SITE_NOTIFY_SECRET || !equal(request.headers.get('Authorization'),'Bearer '+env.SITE_NOTIFY_SECRET)) {
    return fail(401,'Unauthorized');
  }
  if (!env.TELEGRAM_WEBHOOK_SECRET) return fail(503,'Webhook secret is not configured');
  const origin=new URL(request.url).origin;
  await telegram(env,'setWebhook',{
    url:origin+'/telegram',secret_token:env.TELEGRAM_WEBHOOK_SECRET,allowed_updates:['message'],
  });
  return json({ok:true,webhook:origin+'/telegram'});
}

export default {
  async fetch(request,env) {
    const path=new URL(request.url).pathname;
    if (request.method==='GET' && path==='/healthz') return json({status:'ok',configured:Boolean(env.TELEGRAM_BOT_TOKEN && env.TELEGRAM_ADMIN_CHAT_ID)});
    if (request.method==='GET' && path==='/') return json({service:'AutoOil Premium Telegram inbox',status:'ok'});
    try {
      if (request.method==='POST' && path==='/notify') return await notify(request,env);
      if (request.method==='POST' && path==='/telegram') return await webhook(request,env);
      if (request.method==='POST' && path==='/activate') return await activate(request,env);
    } catch {return fail(502,'Telegram is temporarily unavailable');}
    return fail(404,'Not found');
  },
};
