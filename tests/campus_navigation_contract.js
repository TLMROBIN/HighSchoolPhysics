'use strict';
// Run the shipping navigation script with a small DOM and deterministic peers.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const script = new vm.Script(fs.readFileSync(path.join(__dirname, '../highschoolphysics/assets/campus-navigation.js'), 'utf8'));
const appScript = new vm.Script(fs.readFileSync(path.join(__dirname, '../highschoolphysics/assets/app.js'), 'utf8'));
const ownerScript = new vm.Script(fs.readFileSync(path.join(__dirname, '../highschoolphysics/assets/campus-owner.js'), 'utf8'));
const origin = 'https://campus.test';
const name = 'campus_learning_nav_stack';
const owner = 'hsp-nav-owner';
const es = '/edusimu/animations/9';
const sa = '/studyagent/student?c=1#msg-3';
const trial = '/physics/app?trial=new-trial';
const uid = n => '00000000-0000-4000-8000-' + String(n).padStart(12,'0');
const titles = {edusimu:'返回动画', studyagent:'返回答疑', hsp:'返回练习'};
const frame = (n, app, path, anchor='') => ({
  nav_id:uid(n), source_app:app, path, title:titles[app], anchor,
  filters:{}, scroll_y:21, created_at:Date.now()
});
const animation = frame(1,'edusimu',es);
const chat = frame(3,'studyagent',sa,'msg-3');
const oldTrial = frame(2,'hsp','/physics/app?trial=older&back=today','q-q1');
const storage = () => {
  const values = new Map();
  return {getItem:k=>values.get(k)||null, setItem:(k,v)=>values.set(k,String(v)), removeItem:k=>values.delete(k)};
};
const sessionStorage = storage(), localStorage = storage();
const save = frames => sessionStorage.setItem(name,JSON.stringify({v:1,frames}));
const read = () => JSON.parse(sessionStorage.getItem(name)).frames;
const tick = () => new Promise(resolve=>setImmediate(resolve));

function ordinaryPage(campusOwner, ts, tabStorage=storage()) {
  const events = {};
  const calls = [];
  const location = {origin, replace: target=>location.target=target};
  const document = {
    body:{dataset:{basePath:'/physics', hspCampusOwner:campusOwner, hspCampusOwnerTs:ts}},
    documentElement:{style:{}}, querySelector:()=>null, getElementById:()=>null,
    addEventListener:()=>{}, baseURI:origin+'/physics/exams',
  };
  const window = {
    addEventListener:(name, fn)=>events[name]=fn,
    dispatchEvent:event=>events[event.type]?.(event),
    fetch:async (url, options)=>{calls.push({url, options}); return {status:200};},
  };
  const context = vm.createContext({
    window, document, location, sessionStorage:tabStorage, localStorage, URL, Headers, Event,
  });
  ownerScript.runInContext(context);
  appScript.runInContext(context);
  return {events, calls, location, window, tabStorage};
}

async function open({incoming, login, campusOnly=false, recovery=false, account='alice', switched=false,
                     ownerTs=null, route=trial, source, nav=uid(2)}={}) {
  const result = {links:[], buttons:[], events:{}, errors:[]};
  const launch = incoming && {dataset:{campusLaunch:origin, campusOnly:campusOnly?'1':''},
    querySelector:()=>result, append:link=>result.links.push(link)};
  const from = incoming && incoming.path;
  const start = '/physics/app?start_question=q1';
  const address = incoming ? start+'&handoff_id=ticket&nav_id='+incoming.nav_id+'&return_to='+encodeURIComponent(from) : route;
  const location = {href:origin+address,origin,assign:v=>result.assigned=v,replace:v=>result.replaced=v,reload:()=>result.reload=true};
  const session = {dataset:{campusOwner:account,campusParent:new URL(location.href).searchParams.get('nav_id')||'',origin}};
  const element = {dataset:source,append:b=>result.buttons.push(b)};
  const document = {
    body:{dataset:{basePath:'/physics'},prepend:el=>result.links.push(el)},
    documentElement:{style:{}},addEventListener:()=>{},createElement:()=>({}),
    querySelector:s=>s==='[data-campus-launch]'?launch:s==='[data-campus-parent]'?(recovery?null:session):{},
    querySelectorAll:()=>source?[element]:[],open:()=>{},write:()=>result.rendered=true,close:()=>{}
  };
  const fetch = async (endpoint,opts) => {
    const headers = {get:k=>({'Content-Type':'text/html','X-HSP-Nav-Owner':account,
      'X-HSP-Nav-Owner-Ts':ownerTs,'X-HSP-Nav-Switched':switched?'1':''})[k]};
    let body;
    if (endpoint.endsWith('/consume')) {
      if (login) return {ok:false,status:401,json:async()=>({error:'login_required',resume:'opaque'})};
      body={path:trial,nav_id:incoming.nav_id,return_to:from};
    } else if (endpoint.endsWith('/config')) body={ask:true};
    else if (endpoint.endsWith('/open')) {
      const sent=JSON.parse(opts.body);
      body={nav_id:nav,url:origin+'/studyagent/student?handoff_id=ticket&nav_id='+nav+'&return_to='+encodeURIComponent(sent.return_to)};
    } else if (endpoint.includes('/navigation/')) body={return_to:es};
    else if (endpoint.startsWith(trial)) return {ok:true,headers,text:async()=>'<html></html>'};
    else throw Error('unhandled endpoint '+endpoint);
    return {ok:true,headers,json:async()=>body};
  };
  const context = {
    URL, AbortController, sessionStorage, localStorage, document, location, fetch, scrollY:32,
    navigator:{onLine:true}, history:{replaceState:(_,__,v)=>result.clean=v},
    window:{addEventListener:(k,fn)=>result.events[k]=fn,HSPUUID:()=>uid(9)},
    IntersectionObserver:class {constructor(cb){this.cb=cb;} observe(target){this.cb([{isIntersecting:true,target}]);} unobserve(){}},
    MutationObserver:class {observe(){}}
  };
  vm.createContext(context);
  ownerScript.runInContext(context);
  script.runInContext(context);
  await tick();
  if (!campusOnly) assert.equal(result.textContent,undefined);
  return result;
}

(async()=>{
  for (const cold of [false,true]) {
    // ES9 -> HSP -> SA -> ES9. The two peer steps use contract fixtures.
    sessionStorage.removeItem(owner);
    if (!cold) sessionStorage.setItem(owner,'alice');
    save([animation]);
    if (cold) {
      const pending=await open({incoming:animation,login:true});
      assert.equal(pending.replaced,'/physics/sso/login?resume=opaque');
      assert.deepEqual(read(),[animation]);
    }
    const landing=await open({incoming:animation});
    assert.ok(landing.rendered);
    assert.deepEqual(read(),[animation]);
    assert.equal(landing.clean,trial+'&nav_id='+uid(1));
    const page=await open({route:landing.clean,source:{ref:'trial',question:'q1',record:'new-trial'}});
    assert.equal(page.links[0].href,es+'?back_id='+uid(1));
    await page.buttons[0].onclick();
    assert.ok(page.assigned.startsWith(origin+'/studyagent/student?'));
    assert.deepEqual(read().map(f=>f.source_app),['edusimu','hsp']);
    assert.equal(read()[1].anchor,'q-q1');
    assert.equal(read()[1].path,trial);
    // SA pushes itself. ES consumes and pops to the animation's prior index.
    const beforeES=read().concat(chat);
    assert.equal(beforeES.findIndex(f=>f.path===es),0);
    save(beforeES.slice(0,beforeES.findIndex(f=>f.path===es)));
    assert.deepEqual(read(),[]);
  }

  // The equivalent loop lands at HSP with a different trial for the same qid.
  save([oldTrial,chat]);
  const root=await open({incoming:chat});
  assert.equal(root.clean,trial);
  assert.deepEqual(read(),[]);
  assert.deepEqual((await open({route:root.clean})).links,[]);
  save([animation,oldTrial,chat]);
  const nested=await open({incoming:chat});
  assert.deepEqual(read(),[animation]);
  assert.equal(nested.clean,trial+'&nav_id='+uid(1));
  save([animation,oldTrial]); // missing inbound frame still cannot undo a loop
  await open({incoming:chat});
  assert.deepEqual(read(),[animation]);
  save([animation]);
  await open({incoming:chat});
  assert.deepEqual(read().map(f=>f.nav_id),[uid(1),uid(3)]);

  // The target already exists, but departure must retain it and replace only self.
  save([chat,oldTrial,animation]);
  const next=await open({source:{ref:'trial',record:'new-trial',question:'q1'},nav:uid(4)});
  await next.buttons[0].onclick();
  assert.deepEqual(read().map(f=>f.nav_id),[uid(3),uid(4)]);
  save([1,2,3,4,5].map(i=>frame(i,'edusimu','/edusimu/animations/'+i)));
  const wrong=await open({source:{ref:'wrong',record:'w1',question:'q1'},route:'/physics/app?module=wrong',nav:uid(6)});
  await wrong.buttons[0].onclick();
  assert.deepEqual(read().map(f=>f.nav_id),[2,3,4,5,6].map(uid));
  assert.equal(read()[4].anchor,'q-w1');
  const again=await open({source:{ref:'wrong',record:'w1',question:'q1'},route:'/physics/app?practice=w1',nav:uid(7)});
  await again.buttons[0].onclick();
  assert.deepEqual(read().map(f=>f.nav_id),[2,3,4,5,7].map(uid));

  save([animation,oldTrial]);
  const same=await open({});
  same.events.storage({key:'hsp-login-change',newValue:String(Date.now())});
  assert.deepEqual(read(),[animation,oldTrial]);
  await open({account:'bob'});
  assert.deepEqual(read(),[]);
  save([animation,oldTrial,chat]);
  await open({account:'alice',incoming:chat,switched:true});
  assert.deepEqual(read().map(f=>f.nav_id),[chat.nav_id]);
  const exit=await open({});
  exit.events.click({target:{closest:()=>true},preventDefault:()=>{}});
  assert.equal(exit.replaced,'/physics/logout');
  assert.deepEqual(read(),[]);
  assert.equal(sessionStorage.getItem(owner),null);

  save([animation,chat]);
  sessionStorage.setItem(owner,'alice');
  const expired=await open({incoming:animation,login:true,campusOnly:true});
  assert.equal(expired.textContent,'请从学校中控重新打开');
  assert.equal(expired.replaced,undefined);
  assert.deepEqual(expired.links.map(link=>link.href),['/physics/sso/login']);
  assert.deepEqual(read(),[]);
  assert.equal(sessionStorage.getItem(owner),null);

  save([oldTrial]);
  sessionStorage.setItem(owner,'alice');
  await open({recovery:true});
  assert.deepEqual(read(),[]);
  assert.equal(sessionStorage.getItem(owner),null);

  const ownerKey = 'hsp-campus-active-owner';
  const a = 'a'.repeat(64), b = 'b'.repeat(64);
  localStorage.setItem(ownerKey,a);
  const original = ordinaryPage(a,90);
  assert.deepEqual(JSON.parse(localStorage.getItem(ownerKey)),{owner:a,ts:90});
  original.tabStorage.setItem(name,JSON.stringify({v:1,frames:[oldTrial]}));
  original.tabStorage.setItem(owner,a);
  ordinaryPage(a,100);
  original.events.storage({key:ownerKey,newValue:localStorage.getItem(ownerKey),storageArea:localStorage});
  await original.window.fetch('api/learning/bank');
  assert.equal(original.calls[0].options.headers.get('X-HSP-Document-Owner'),a);
  assert.equal(original.location.target,undefined);
  assert.ok(original.tabStorage.getItem(name));

  const switched = ordinaryPage(b,200);
  const lateStorage = storage();
  lateStorage.setItem(name, JSON.stringify({v:1,frames:[oldTrial]}));
  const late = ordinaryPage(a,100,lateStorage);
  assert.equal(late.location.target,'/physics/app?campus_reopen=1');
  await assert.rejects(late.window.fetch('api/learning/bank'), /请从学校中控重新打开/);
  assert.equal(late.calls.length,0);
  assert.equal(lateStorage.getItem(name),null);
  ordinaryPage('',undefined);
  ordinaryPage(undefined,undefined);
  ordinaryPage(b,150);
  assert.deepEqual(JSON.parse(localStorage.getItem(ownerKey)),{owner:b,ts:200});
  // An old storage event can reach B after B has already initialized.
  switched.events.storage({key:ownerKey,newValue:JSON.stringify({owner:a,ts:100}),storageArea:localStorage});
  await switched.window.fetch('api/learning/bank');
  assert.equal(switched.location.target,undefined);

  const lateHandoff = await open({incoming:chat,campusOnly:true,account:a,ownerTs:'100'});
  assert.equal(lateHandoff.textContent,'请从学校中控重新打开');
  assert.equal(lateHandoff.rendered,undefined);
  assert.deepEqual(JSON.parse(localStorage.getItem(ownerKey)),{owner:b,ts:200});
  const freshHandoff = await open({incoming:chat,account:b,ownerTs:'201'});
  assert.ok(freshHandoff.rendered);
  assert.deepEqual(JSON.parse(localStorage.getItem(ownerKey)),{owner:b,ts:201});

  await assert.rejects(original.window.fetch('/physics/api/student/wrongs'), /请从学校中控重新打开/);
  original.events.storage({key:ownerKey,newValue:localStorage.getItem(ownerKey),storageArea:localStorage});
  assert.equal(original.calls.length,1);
  assert.equal(original.location.target,'/physics/app?campus_reopen=1');
  assert.equal(original.tabStorage.getItem(name),null);
  assert.equal(original.tabStorage.getItem(owner),null);
  assert.deepEqual(JSON.parse(localStorage.getItem(ownerKey)),{owner:b,ts:201});

  localStorage.removeItem(ownerKey);
  switched.events.storage({key:ownerKey,newValue:null,storageArea:localStorage});
  await assert.rejects(switched.window.fetch('api/learning/bank'), /请从学校中控重新打开/);
  assert.equal(switched.calls.length,1);
  assert.equal(switched.location.target,'/physics/app?campus_reopen=1');
})().catch(err=>{console.error(err);process.exitCode=1;});
