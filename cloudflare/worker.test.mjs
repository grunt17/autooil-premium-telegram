import assert from 'node:assert/strict';
import {test} from 'node:test';
import worker from './worker.js';

const origin='https://inbox.test';
const env={TELEGRAM_BOT_TOKEN:'test-token',TELEGRAM_ADMIN_CHAT_ID:'123',SITE_NOTIFY_SECRET:'test-secret',
  TELEGRAM_WEBHOOK_SECRET:'webhook-secret',STORE_URL:'https://shop.test/'};
const call=(path,body,headers={})=>worker.fetch(new Request(origin+path,{method:'POST',
  headers:{'Content-Type':'application/json',...headers},body:JSON.stringify(body)}),env);

test('notification requires a secret and forwards one validated lead',async()=>{
  const lead={id:'af28f8dc-a1bb-4a84-aef7-b2a3430b577c',customer:'Тест',phone:'+79991234567',
    vehicle:'Kia Rio',category:'Моторное масло'};
  assert.equal((await call('/notify',lead)).status,401);
  const original=globalThis.fetch;
  let delivered;
  try {
    globalThis.fetch=async (url,options)=>{
      assert.match(url,/api\.telegram\.org/);
      delivered=JSON.parse(options.body);
      return Response.json({ok:true});
    };
    assert.equal((await call('/notify',lead,{Authorization:'Bearer test-secret'})).status,200);
    assert.equal(delivered.chat_id,'123');
    assert.match(delivered.text,/Kia Rio/);
  } finally {globalThis.fetch=original;}
});

test('webhook rejects unsigned updates and activation points to this Worker',async()=>{
  assert.equal((await call('/telegram',{})).status,401);
  const original=globalThis.fetch;
  try {
    let operation;
    globalThis.fetch=async (url,options)=>{operation={url,body:JSON.parse(options.body)};return Response.json({ok:true});};
    assert.equal((await call('/activate',{}, {Authorization:'Bearer test-secret'})).status,200);
    assert.equal(operation.body.url,origin+'/telegram');
  } finally {globalThis.fetch=original;}
});
