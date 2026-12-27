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

function ordinaryPage(campusOwner, ts, tabStorage=storage(), sharedStorage=localStorage) {
  const events = {};
  const docEvents = {};
  const addListener = map => (name, fn) => {
    const list = map[name] ? map[name].list : [];
    list.push(fn);
    const dispatch = event => list.forEach(cb => cb(event));
    dispatch.list = list;
    map[name] = dispatch;
  };
  const calls = [];
  const location = {origin, replace: target=>location.target=target};
  const document = {
    body:{dataset:{basePath:'/physics', hspCampusOwner:campusOwner, hspCampusOwnerTs:ts}},
    documentElement:{style:{}}, querySelector:()=>null, getElementById:()=>null,
    addEventListener:addListener(docEvents), baseURI:origin+'/physics/exams',
  };
  const window = {
    addEventListener:addListener(events),
    dispatchEvent:event=>events[event.type]?.(event),
    fetch:async (url, options)=>{calls.push({url, options}); return {status:200};},
  };
  const context = vm.createContext({
    window, document, location, sessionStorage:tabStorage, localStorage:sharedStorage, URL, Headers, Event,
  });
  ownerScript.runInContext(context);
  appScript.runInContext(context);
  return {events, docEvents, calls, location, document, window, tabStorage};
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
    URL, AbortController, Event, sessionStorage, localStorage, document, location, fetch, scrollY:32,
    navigator:{onLine:true}, history:{replaceState:(_,__,v)=>result.clean=v},
    window:{addEventListener:(k,fn)=>result.events[k]=fn,dispatchEvent:e=>result.events[e.type]?.(e),HSPUUID:()=>uid(9)},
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
  assert.equal(localStorage.getItem(ownerKey),null);

  // Strict interleaved Stage 2E TOCTOU race: A(100) reads empty and pauses,
  // B(200) initializes and writes {B, 200}, then A resumes and writes {A, 100}.
  const c = 'c'.repeat(64);
  const backing = new Map();
  const queue = [];
  const tabs = [];
  const makeBusStorage = (peer, hooks={}) => {
    const area = {
      getItem(k) {
        const value = backing.has(k) ? backing.get(k) : null;
        if (hooks.onGet) return hooks.onGet(k, value);
        return value;
      },
      setItem(k, v) {
        const next = String(v);
        const prev = backing.has(k) ? backing.get(k) : null;
        backing.set(k, next);
        if (hooks.onSet) hooks.onSet(k, next);
        if (prev !== next) queue.push({from: peer, key: k, newValue: next});
      },
      removeItem(k) {
        const had = backing.has(k);
        backing.delete(k);
        if (had) queue.push({from: peer, key: k, newValue: null});
      },
    };
    peer.area = area;
    return area;
  };
  const drainStorageEvents = () => {
    let delivered = 0;
    while (queue.length) {
      assert.ok(++delivered < 20, 'storage event loop should terminate quickly');
      const item = queue.shift();
      for (const peer of tabs) {
        if (peer !== item.from && peer.page) {
          peer.page.events.storage({key: item.key, newValue: item.newValue, storageArea: peer.area});
        }
      }
    }
  };

  const peerA = {name: 'A'}, peerB = {name: 'B'};
  const tabStorageA = storage(), tabStorageB = storage();
  tabStorageA.setItem(name, JSON.stringify({v:1, frames:[oldTrial]}));
  tabStorageB.setItem(name, JSON.stringify({v:1, frames:[oldTrial]}));
  let pausedA = false;
  const areaA = makeBusStorage(peerA, {
    onGet(k, value) {
      if (k === ownerKey && !pausedA) {
        pausedA = true;
        // Pause A after reading empty; B runs full initialization and writes {B, 200}.
        peerB.page = ordinaryPage(b, 200, tabStorageB, makeBusStorage(peerB));
        tabs.push(peerB);
        assert.deepEqual(JSON.parse(backing.get(ownerKey)), {owner: b, ts: 200});
      }
      return value;
    },
  });
  peerA.page = ordinaryPage(a, 100, tabStorageA, areaA);
  tabs.push(peerA);
  // A's stale setItem({A, 100}) overwrote B before storage events drained.
  assert.deepEqual(JSON.parse(backing.get(ownerKey)), {owner: a, ts: 100});
  assert.equal(queue[queue.length - 1].from, peerA);
  assert.deepEqual(JSON.parse(queue[queue.length - 1].newValue), {owner: a, ts: 100});
  // Drain cross-tab storage events: B heals to {B, 200}, then {B, 200} freezes A.
  drainStorageEvents();
  assert.deepEqual(JSON.parse(backing.get(ownerKey)), {owner: b, ts: 200});
  assert.equal(peerB.page.location.target, undefined);
  assert.equal(peerB.page.document.body.dataset.hspCampusFrozen, undefined);
  assert.ok(tabStorageB.getItem(name));
  await peerB.page.window.fetch('api/learning/bank');
  assert.equal(peerB.page.calls.length, 1);
  assert.equal(peerB.page.calls[0].options.headers.get('X-HSP-Document-Owner'), b);
  assert.equal(peerA.page.location.target, '/physics/app?campus_reopen=1');
  assert.equal(peerA.page.document.body.dataset.hspCampusFrozen, '1');
  assert.equal(tabStorageA.getItem(name), null);
  await assert.rejects(peerA.page.window.fetch('api/learning/bank'), /请从学校中控重新打开/);

  // Same-user re-login (B, ts=250) keeps B alive and advances B's local ts to 250.
  const peerB2 = {name: 'B2'};
  peerB2.page = ordinaryPage(b, 250, storage(), makeBusStorage(peerB2));
  tabs.push(peerB2);
  drainStorageEvents();
  assert.equal(peerB.page.location.target, undefined);
  assert.deepEqual(JSON.parse(backing.get(ownerKey)), {owner: b, ts: 250});
  // Stale foreign write at ts=220 (< 250) must self-heal back to {B, 250}, not freeze B.
  backing.set(ownerKey, JSON.stringify({owner: a, ts: 220}));
  peerB.page.events.storage({key: ownerKey, newValue: backing.get(ownerKey), storageArea: peerB.area});
  assert.equal(peerB.page.location.target, undefined);
  assert.deepEqual(JSON.parse(backing.get(ownerKey)), {owner: b, ts: 250});
  drainStorageEvents();

  // Empty-owner pages must never overwrite or clear {B, 250}.
  ordinaryPage('', undefined, storage(), makeBusStorage({name: 'empty1'}));
  ordinaryPage(undefined, undefined, storage(), makeBusStorage({name: 'empty2'}));
  assert.deepEqual(JSON.parse(backing.get(ownerKey)), {owner: b, ts: 250});

  // True account switch C (ts=300) freezes B and clears B's nav stack.
  const peerC = {name: 'C'};
  peerC.page = ordinaryPage(c, 300, storage(), makeBusStorage(peerC));
  tabs.push(peerC);
  drainStorageEvents();
  assert.deepEqual(JSON.parse(backing.get(ownerKey)), {owner: c, ts: 300});
  assert.equal(peerB.page.location.target, '/physics/app?campus_reopen=1');
  assert.equal(peerB.page.document.body.dataset.hspCampusFrozen, '1');
  assert.equal(tabStorageB.getItem(name), null);
  await assert.rejects(peerB.page.window.fetch('api/learning/bank'), /请从学校中控重新打开/);

  // Explicit logout removeItem freezes active C and never resurrects on stale events.
  const peerC2 = {name: 'C2'};
  peerC2.page = ordinaryPage(c, 300, storage(), makeBusStorage(peerC2));
  tabs.push(peerC2);
  peerC2.page.docEvents.click({defaultPrevented: false, target: {closest: sel => sel === 'a[href$="/logout"]'}});
  drainStorageEvents();
  assert.equal(backing.has(ownerKey), false);
  assert.equal(peerC.page.location.target, '/physics/app?campus_reopen=1');
  await assert.rejects(peerC.page.window.fetch('api/learning/bank'), /请从学校中控重新打开/);
  await assert.rejects(peerC2.page.window.fetch('api/learning/bank'), /请从学校中控重新打开/);
  // Stale storage event after logout must never cause either C tab to resurrect ownerKey.
  peerC.page.events.storage({key: ownerKey, newValue: JSON.stringify({owner: a, ts: 100}), storageArea: peerC.area});
  peerC2.page.events.storage({key: ownerKey, newValue: JSON.stringify({owner: a, ts: 100}), storageArea: peerC2.area});
  assert.equal(backing.has(ownerKey), false);

  // Immediate post-write getItem verification: newer concurrent write self-freezes,
  // while repeated stale overwrites stop after the bounded retry cap (3).
  const readbackStore = new Map();
  let clobberCount = 0;
  const clobberingStorage = {
    getItem: k => readbackStore.has(k) ? readbackStore.get(k) : null,
    setItem(k, v) {
      readbackStore.set(k, String(v));
      if (k === ownerKey) {
        clobberCount += 1;
        readbackStore.set(k, JSON.stringify({owner: c, ts: 500}));
      }
    },
    removeItem: k => readbackStore.delete(k),
  };
  const selfFrozen = ordinaryPage(b, 200, storage(), clobberingStorage);
  assert.equal(clobberCount, 1);
  assert.equal(selfFrozen.location.target, '/physics/app?campus_reopen=1');

  const retryStore = new Map();
  let healWrites = 0;
  const noisyStorage = {
    getItem: k => retryStore.has(k) ? retryStore.get(k) : null,
    setItem(k, v) {
      retryStore.set(k, String(v));
      if (k === ownerKey) {
        healWrites += 1;
        retryStore.set(k, JSON.stringify({owner: a, ts: 100}));
      }
    },
    removeItem: k => retryStore.delete(k),
  };
  const bounded = ordinaryPage(b, 200, storage(), noisyStorage);
  assert.equal(bounded.location.target, undefined);
  assert.equal(healWrites, 3);
  bounded.events.storage({key: ownerKey, newValue: JSON.stringify({owner: a, ts: 100}), storageArea: noisyStorage});
  assert.equal(bounded.location.target, undefined);
  assert.equal(healWrites, 4);
  bounded.events.storage({key: ownerKey, newValue: JSON.stringify({owner: a, ts: 100}), storageArea: noisyStorage});
  assert.equal(healWrites, 4);

  // Verify trial-edition notice rendering in return bar & recommendation/jump zones.
  const campusCopy = '试行版：新功能刚上线，可能还不稳定，如遇异常可返回原入口或反馈。';
  function makeNode(tag) {
    return {
      tagName: String(tag || 'div').toUpperCase(),
      className: '',
      children: [],
      attributes: {},
      dataset: {},
      _text: '',
      get textContent() {
        return this.children.length ? this.children.map(c => c.textContent).join('') : this._text;
      },
      set textContent(v) {
        this.children = [];
        this._text = String(v == null ? '' : v);
      },
      setAttribute(k, v) {
        this.attributes[k] = String(v);
        if (k.startsWith('data-')) {
          const camel = k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
          this.dataset[camel] = String(v);
        }
      },
      getAttribute(k) { return k in this.attributes ? this.attributes[k] : null; },
      append(...items) { this.children.push(...items); },
      insertBefore(item, ref) {
        const idx = this.children.indexOf(ref);
        if (idx >= 0) this.children.splice(idx, 0, item);
        else this.children.push(item);
      },
      querySelector(sel) {
        if (sel === '[data-trial-notice="campus"]') {
          return this.children.find(c => c.getAttribute && c.getAttribute('data-trial-notice') === 'campus') || null;
        }
        return null;
      },
    };
  }
  async function openRich({route=trial, parentNav='', cfg={ask:true, recommendations:true, auto_expand:false},
                           animations=[{animation_id:9, version:1, title:'牛顿定律动画'}], source={ref:'trial', question:'q1', record:'new-trial'}}={}) {
    const prepended = [];
    const actionEl = makeNode('div');
    actionEl.className = 'campus-actions';
    Object.assign(actionEl.dataset, source || {});
    const location = {href: origin + route, origin, assign(){}, replace(){}, reload(){}};
    const session = {dataset:{campusOwner:'alice', campusParent:parentNav, origin}};
    const document = {
      body: {dataset:{basePath:'/physics'}, prepend: el => prepended.push(el)},
      documentElement: {style:{}},
      addEventListener() {},
      createElement: tag => makeNode(tag),
      querySelector: s => s === '[data-campus-launch]' ? null : s === '[data-campus-parent]' ? session : makeNode('main'),
      querySelectorAll: () => source ? [actionEl] : [],
    };
    const fetch = async endpoint => {
      if (endpoint.endsWith('/config')) return {ok:true, headers:{get(){}}, json:async()=>cfg};
      if (endpoint.endsWith('/recommendations')) return {ok:true, headers:{get(){}}, json:async()=>({animations})};
      if (endpoint.includes('/navigation/')) return {ok:true, headers:{get(){}}, json:async()=>({return_to:es})};
      throw Error('unhandled endpoint ' + endpoint);
    };
    const context = {
      URL, AbortController, Event, sessionStorage:storage(), localStorage:storage(), document, location, fetch, scrollY:0,
      navigator:{onLine:true}, history:{replaceState(){}},
      window:{addEventListener(){}, dispatchEvent(){}, HSPUUID:()=>uid(9)},
      IntersectionObserver: class { constructor(cb){this.cb=cb;} observe(target){this.cb([{isIntersecting:true, target}]);} unobserve(){} },
      MutationObserver: class { observe(){} },
    };
    vm.createContext(context);
    ownerScript.runInContext(context);
    script.runInContext(context);
    await tick();
    await tick();
    return {prepended, actionEl};
  }

  // 1) Return bar + ask + recommendations: notice in return bar, and exactly one notice at end of campus-actions.
  const richBoth = await openRich({route: trial + '&nav_id=' + uid(1), parentNav: uid(1)});
  assert.equal(richBoth.prepended.length, 1);
  assert.equal(richBoth.prepended[0].className, 'campus-return-bar');
  assert.equal(richBoth.prepended[0].children[0].className, 'campus-return');
  assert.equal(richBoth.prepended[0].children[0].href, es + '?back_id=' + uid(1));
  assert.equal(richBoth.prepended[0].children[1].getAttribute('data-trial-notice'), 'campus');
  assert.equal(richBoth.prepended[0].children[1].textContent, campusCopy);
  const actionChildren = richBoth.actionEl.children;
  assert.equal(actionChildren.map(c => c.tagName).join(','), 'BUTTON,DETAILS,P');
  assert.equal(actionChildren[2].getAttribute('data-trial-notice'), 'campus');
  assert.equal(actionChildren[2].textContent, campusCopy);

  // 2) Recommendations-only (non-empty): shows details + one trial notice.
  const richRecOnly = await openRich({cfg:{ask:false, recommendations:true, auto_expand:false}});
  assert.equal(richRecOnly.prepended.length, 0);
  assert.equal(richRecOnly.actionEl.children.map(c => c.tagName).join(','), 'DETAILS,P');
  assert.equal(richRecOnly.actionEl.children[1].textContent, campusCopy);

  // 3) Recommendations-only with empty animations: no trial notice rendered (keeps empty zone clean).
  const richEmptyRec = await openRich({cfg:{ask:false, recommendations:true, auto_expand:false}, animations:[]});
  assert.equal(richEmptyRec.actionEl.children.length, 0);

  // 4) Both ask and recommendations disabled: no return bar, no trial notice.
  const richOff = await openRich({cfg:{ask:false, recommendations:false}});
  assert.equal(richOff.prepended.length, 0);
  assert.equal(richOff.actionEl.children.length, 0);
})().catch(err=>{console.error(err);process.exitCode=1;});
