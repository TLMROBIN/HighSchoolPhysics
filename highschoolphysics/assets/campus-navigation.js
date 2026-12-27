(function () {
  'use strict';
  if (document.body.dataset.hspCampusFrozen === '1') return;
  const launch = document.querySelector('[data-campus-launch]');
  const session = document.querySelector('[data-campus-parent]');
  const base = document.body.dataset.basePath || '';
  const stackName = 'campus_learning_nav_stack';
  const ownerName = 'hsp-nav-owner';
  const activeOwnerName = 'hsp-campus-active-owner';
  const gateway = launch ? launch.dataset.campusLaunch : session && session.dataset.origin;
  const campusOnly = launch && launch.dataset.campusOnly === '1';
  const reopen = '请从学校中控重新打开';
  const api = base + '/api/integration/v1/';
  const uri = new URL(location.href);
  const started = Date.now();
  let active=true;
  let consumedOwner;
  let ownership;
  const controller = new AbortController();
  const lock=()=>{active=false;if(ownership)ownership.stop();controller.abort();document.documentElement.style.visibility='hidden';};
  const guard=()=>{
    if (active && ownership) {
      try {ownership.check();} catch(e) {}
    }
    if(!active)throw Error('页面已切换，请重新打开。');
  };
  const query = uri.searchParams;
  const id = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
  const titles = {studyagent:'返回答疑',edusimu:'返回动画',hsp:'返回练习'};
  const check = value => {if (!value) throw Error('链接已失效，请从原页重新打开。');};
  const safe = p => typeof p==='string' && p.length<=1536 && /^\/(physics\/app|studyagent\/student|edusimu\/animations\/[1-9]\d*)([?#]|$)/.test(p)
    && !/\/\/|\\|\s|%25|%2[ef]|%5c|\.\.|(?:handoff_id|return_to|back_id|nav_id|next|url)=/i.test(p);
  const stack = () => {
    try {
      const data=JSON.parse(sessionStorage.getItem(stackName));
      if (data.v===1) return data.frames.filter(f=>f && id.test(f.nav_id) && safe(f.path) && titles[f.source_app]===f.title
        && Number.isSafeInteger(f.scroll_y) && f.scroll_y>=0 && f.scroll_y<=1e7
        && /^$|^q-[A-Za-z0-9_-]{1,128}$|^msg-[1-9][0-9]{0,15}$/.test(f.anchor)
        && Number.isSafeInteger(f.created_at)
        && f.created_at>Date.now()-7200000 && f.created_at<=Date.now()+60000).slice(-5);
    } catch (e) {}
    return [];
  };
  const save = frames => {try {sessionStorage.setItem(stackName,JSON.stringify({v:1,frames:frames.slice(-5)}));} catch(e) {}};
  if (!launch && !session) {
    if (document.querySelector('[data-campus-recovery]')) clearSession();
    return;
  }
  if (launch && launch.dataset.campusSwitched === '1') clearSession();
  function account(owner, switched) {
    if (!owner) return;
    try {
      const previous=sessionStorage.getItem(ownerName);
      if (switched || (previous && previous!==owner)) save([]);
      sessionStorage.setItem(ownerName,owner);
    } catch(e) {}
  }
  // NavStack has no private record fields. The anchor holds the question or
  // wrong id; the clean path distinguishes the two namespaces.
  function resource(f) {
    const url=new URL(f.path,location.origin);
    const params=url.searchParams;
    const wrong=params.has('practice') || ['today','wrong'].includes(params.get('module'));
    const key=f.anchor ? f.anchor.slice(2) : params.get(wrong?'practice':'start_question');
    return key ? (wrong?'wrong:':'question:')+key : url.pathname+url.search;
  }
  function arrive(frames, question, path, nav, ret) {
    const idx=frames.findIndex(f=>f.source_app==='hsp' &&
      (resource(f)==='question:'+question || f.path.split('#')[0]===path));
    if (idx>=0) return frames.slice(0,idx);
    const top=frames[frames.length-1];
    if (!top || top.nav_id!==nav || top.path!==ret) {
      const app=ret.startsWith('/studyagent/')?'studyagent':'edusimu';
      frames.push({nav_id:nav,source_app:app,title:titles[app],path:ret,filters:{},
        anchor:ret.split('#')[1]||'',scroll_y:0,created_at:Date.now()});
    }
    return frames.slice(-5);
  }
  function depart(frame) {
    const frames=stack();
    const idx=frames.findIndex(f=>f.source_app==='hsp' && resource(f)===resource(frame));
    // Only the destination may detect a loop back to its own resource.
    save((idx<0?frames:frames.slice(0,idx)).concat(frame));
  }
  const decorate = (p,k,v) => {
    const parts=p.split('#');
    return parts[0]+(parts[0].includes('?')?'&':'?')+k+'='+v+(parts.length>1?'#'+parts[1]:'');
  };
  const fetchData = async (endpoint,body,method) => {
    guard();
    const r=await fetch(endpoint,{signal:controller.signal,cache:'no-store',redirect:'error',method:method||(body?'POST':'GET'),
      headers:{'X-Campus-Request':'1','Content-Type':'application/json'},body:body?JSON.stringify(body):undefined});
    const result=await r.json();
    guard();
    if (!r.ok) {
      if (result.error === 'campus_session_invalidated') {
        clearSession();
        if (!launch) {
          lock();
          location.replace(base+'/app?campus_reopen=1');
        }
      }
      if (launch && !campusOnly && result.resume && ['identity_mismatch','login_required'].includes(result.error)) {
        location.replace(base+'/sso/login?resume='+result.resume);
        return new Promise(()=>{});
      }
      throw Object.assign(Error(result.message),{status:r.status,code:result.error});
    }
    if (endpoint.endsWith('/consume')) {
      consumedOwner = r.headers.get('X-HSP-Nav-Owner');
      const rawTs = r.headers.get('X-HSP-Nav-Owner-Ts');
      if (consumedOwner && rawTs && Number.isSafeInteger(Number(rawTs))) {
        ownership = window.hspCampusOwner.track(consumedOwner, Number(rawTs), () => {
          clearSession();lock();location.replace(base+'/app?campus_reopen=1');
        });
        let accepted = true;
        try {accepted = ownership.start();} catch(e) {}
        if (!accepted) throw Object.assign(Error(reopen),{status:401,code:'campus_session_invalidated'});
      }
      account(consumedOwner, r.headers.get('X-HSP-Nav-Switched')==='1');
    }
    return result;
  };
  const mask = lock;
  window.addEventListener('hsp-campus-frozen', mask);
  window.addEventListener('hsp-campus-logout', mask);
  window.addEventListener('pagehide',mask);
  window.addEventListener('pageshow',e=>{
    if(e.persisted && !document.body.dataset.hspCampusFrozen){mask();location.reload();}
  });
  window.addEventListener('storage',e=>{
    if (ownership) {
      try {ownership.onStorage(e);} catch(e) {}
    } else if (e.key==='hsp-logout' && !document.body.dataset.hspCampusOwner && Number(e.newValue)>=started) {
      clearSession();mask();location.reload();
    }
  });
  async function begin() {
    try {if(localStorage.getItem('hsp-logout-pending')==='1'){logout();return;}} catch(e) {}
    check(!gateway || location.origin===gateway);
    const keys=Array.from(query.keys());
    check(new Set(keys).size===keys.length && location.href.length<=4096);
    let nav=query.get('nav_id'), back=query.get('back_id');
    const ticket=query.get('handoff_id'), ret=query.get('return_to');
    let target=uri.pathname+uri.search+uri.hash;
    if (query.has('handoff_id') || query.has('return_to')) {
      check(ticket && !back && id.test(nav) && safe(ret) && /^[A-Za-z0-9_-]{1,128}$/.test(query.get('start_question')||''));
      const start='/physics/app?start_question='+query.get('start_question');
      check(target===start+'&handoff_id='+ticket+'&nav_id='+nav+'&return_to='+encodeURIComponent(ret));
      const data=await fetchData(api+'handoffs/'+ticket+'/consume',{consume_id:nav,nav_id:nav,return_to:ret,target_path:start});
      check(data.nav_id===nav && data.return_to===ret && safe(data.path));
      const frames=arrive(stack(),query.get('start_question'),data.path,nav,ret);
      nav=frames.length?frames[frames.length-1].nav_id:null;
      save(frames);
      target=nav?decorate(data.path,'nav_id',nav):data.path;
      history.replaceState(null,'',target);
    } else {
      check(!(nav && back) && (!query.has('nav_id') || id.test(nav)) && (!query.has('back_id') || id.test(back)));
      if (nav || back) check(keys[keys.length-1]===(back?'back_id':'nav_id'));
      const clean=target.replace(/[?&](?:back_id|nav_id)=[^#]+/,'');
      try {
        if (nav || back) {
          const info=await fetchData(api+'navigation/'+(nav||back));
          if (back) check(info.return_to===clean);
        } else await fetchData(api+'config');
      } catch(e) {
        if (nav && (e.status===404 || e.code==='flow_expired') && clean.indexOf('/physics/app?trial=')===0) {
          save(stack().filter(f=>f.nav_id!==nav));location.replace(clean);return;
        }
        if (e.code==='campus_session_invalidated' || campusOnly || (e.status!==401 && e.code!=='identity_mismatch')) throw e;
        const data=await fetchData(api+'resume',{target_path:clean,back_id:back,nav_id:nav});
        location.replace(base+'/sso/login?resume='+data.resume);
        return;
      }
      if (query.has('start_question')) {
        check(keys.length===1 && /^[A-Za-z0-9_-]{1,128}$/.test(query.get('start_question')));
        const bytes=crypto.getRandomValues(new Uint8Array(16));
        bytes[6]=(bytes[6]&15)|64;bytes[8]=(bytes[8]&63)|128;
        const request_id=Array.from(bytes,(v,i)=>([4,6,8,10].includes(i)?'-':'')+v.toString(16).padStart(2,'0')).join('');
        const next=await fetchData(base+'/api/learning/practice/next',{request_id,question_id:query.get('start_question')});
        target=base+'/app?trial='+next.trial.trial_id;
        history.replaceState(null,'',target);
      }
    }
    const headers = {'X-Campus-Request':'1'};
    if (consumedOwner) headers['X-HSP-Document-Owner'] = consumedOwner;
    const page=await fetch(target,{signal:controller.signal,headers,cache:'no-store',redirect:'error'});
    if (page.status===401 && (await page.text()).includes('data-campus-recovery')) {
      throw Object.assign(Error(reopen),{status:401,code:'campus_session_invalidated'});
    }
    check(page.ok && page.headers.get('Content-Type').startsWith('text/html'));
    const html=await page.text();
    guard();
    check(!html.includes('data-campus-launch='));
    document.open();
    document.write(html);
    document.close();
  }
  if (launch) {
    begin().catch(e=>{
      const needsCampus = e.code==='campus_session_invalidated' ||
        (campusOnly && ['login_required','identity_mismatch','flow_expired','handoff_expired','not_found'].includes(e.code));
      launch.querySelector('p').textContent=needsCampus?reopen:(e.message||'连接失败，请重试。');
      if (needsCampus) {
        clearSession();
        const login=document.createElement('a');
        login.href=base+'/sso/login';login.textContent='使用统一平台登录';launch.append(login);
      } else {
        const nav=query.get('nav_id');
        save(stack().filter(f=>f.nav_id!==nav));
      }
      if (!e.status || e.status===429 || e.status>=500) {
        const retry=document.createElement('button');
        retry.textContent='重试';retry.onclick=()=>location.reload();launch.append(retry);
      }
    });
    return;
  }
  account(session.dataset.campusOwner);
  const back=query.get('back_id');
  let parent=session.dataset.campusParent||null;
  if (back) {
    const frames=stack(), i=frames.findIndex(f=>f.nav_id===back);
    const clean=(uri.pathname+uri.search+uri.hash).replace(/[?&]back_id=[^#]+/,'');
    if (i>=0 && frames[i].path===clean) {
      save(frames.slice(0,i));
      requestAnimationFrame(()=>window.scrollTo(0,Math.min(1e7,frames[i].scroll_y||0)));
    }
    history.replaceState(null,'',parent?decorate(clean,'nav_id',parent):clean);
  }
  const campusTrialText = '新功能刚上线，可能还不稳定，如遇异常可返回原入口或反馈。';
  function createTrialNotice() {
    const note = document.createElement('p');
    note.className = 'trial-notice trial-notice-campus';
    if (note.setAttribute) note.setAttribute('data-trial-notice', 'campus');
    const badge = document.createElement('span');
    badge.className = 'trial-badge';
    badge.textContent = '试行版';
    const sep = document.createElement('span');
    sep.className = 'trial-notice-sep';
    sep.textContent = '：';
    const text = document.createElement('span');
    text.className = 'trial-notice-text';
    text.textContent = campusTrialText;
    if (note.append) note.append(badge, sep, text);
    else note.textContent = '试行版：' + campusTrialText;
    return note;
  }
  if (parent) fetchData(api+'navigation/'+parent).then(info=>{
    if (!safe(info.return_to) || location.origin!==gateway) return;
    const bar=document.createElement('div');
    bar.className='campus-return-bar';
    const link=document.createElement('a');
    link.className='campus-return';
    link.textContent=info.return_to.startsWith('/studyagent/')?titles.studyagent:titles.edusimu;
    link.href=decorate(info.return_to,'back_id',parent);
    link.onclick=e=>{e.preventDefault();if(active)location.replace(link.href);};
    const note=createTrialNotice();
    if (bar.append) {
      bar.append(link,note);
      document.body.prepend(bar);
      document.addEventListener('fullscreenchange',()=>bar.hidden=!!document.fullscreenElement);
    } else {
      document.body.prepend(link);
      document.addEventListener('fullscreenchange',()=>link.hidden=!!document.fullscreenElement);
    }
  }).catch(()=>{});
  function clearSession() {
    save([]);
    try {sessionStorage.removeItem(ownerName);} catch(e) {}
  }
  function logout() {
    clearSession();mask();
    window.dispatchEvent(new Event('hsp-campus-logout'));
    try {
      localStorage.setItem('hsp-logout', String(Date.now()));
      localStorage.removeItem(activeOwnerName);
    } catch(e) {}
    const leave=()=>{
      try {localStorage.removeItem('hsp-logout-pending');} catch(e) {}
      location.replace(base+'/logout');
    };
    if (navigator.onLine) leave();
    else {
      try {localStorage.setItem('hsp-logout-pending','1');} catch(e) {}
      window.addEventListener('online',leave,{once:true});
    }
  }
  window.addEventListener('click',e=>{
    if(!e.defaultPrevented && e.target.closest('a[href$="/logout"]')) {e.preventDefault();logout();}
  });
  try {
    if (localStorage.getItem('hsp-logout-pending')==='1') logout();
  } catch(e) {}
  document.addEventListener('visibilitychange',()=>{
    if (document.hidden) mask();
    else if (!document.body.dataset.hspCampusFrozen && document.documentElement.style.visibility==='hidden') location.reload();
  });
  const button=(container,label,fn)=>{
    const node=document.createElement('button');
    node.type='button';node.textContent=label;node.onclick=fn;container.append(node);
    return node;
  };
  if (!gateway || gateway!==location.origin) return;
  fetchData(api+'config').then(cfg=>{
    if (!cfg.ask && !cfg.recommendations) return;
    const setup=el=>{
      const source={kind:el.dataset.ref,question_id:el.dataset.question};
      if(source.kind!=='bank')source[source.kind+'_id']=el.dataset.record;
      const jump=(target,label,group)=>{
        let rid=null;
        const b=button(group,label,async()=>{
          if(b.disabled)return;
          b.disabled=true;
          rid=rid||window.HSPUUID();
          try {
            const here=new URL(location.href);
            let dest='/physics/app?module=bank';
            if(source.kind==='trial')dest='/physics/app?trial='+source.trial_id;
            if(source.kind==='wrong'){
              if(here.searchParams.has('practice')) {
                dest='/physics/app?practice='+here.searchParams.get('practice');
                const queue=here.searchParams.get('queue');
                if(queue && queue.split(',').length<=30 && queue.length<1000)dest+='&queue='+encodeURIComponent(queue);
              } else dest=(here.searchParams.get('module')||'today')==='today'?'/physics/app?module=today':'/physics/app?module=wrong';
            }
            const filters={};
            const codes=JSON.parse(session.dataset.codes||'{}');
            const levels={'基础':'basic','送分':'easy','挑战':'challenge','巩固':'consolidate','拔高':'advanced'};
            if(dest.includes('module=') && !dest.endsWith('today')) ['knowledge','level','type','batch','paper','view','page','page_size','ability','literacy','cause','weak_knowledge'].forEach(k=>{
              let v=here.searchParams.get(k);
              if(k==='knowledge')v=codes[v]||(/^[K]\./.test(v)?v:null);
              if(k==='level')v=levels[v]||v;
              if(v && /^[A-Za-z0-9_.-]+$/.test(v) && v!=='unknown'){
                filters[k]=k.startsWith('page')?Number(v):v;dest+='&'+k+'='+v;
              }
            });
            if (here.searchParams.get('back')==='today' && !dest.includes('module='))dest+='&back=today';
            if (dest.length>1536)dest=dest.split('&')[0];
            const data=await fetchData(api+'open',{source,target,request_id:rid,return_to:dest,parent_id:parent});
            check(new URL(data.url).origin===gateway);
            const saved=new URL(data.url).searchParams.get('return_to');
            check(safe(saved));
            depart({nav_id:data.nav_id,source_app:'hsp',title:titles.hsp,path:saved,filters,
              anchor:'q-'+(source.wrong_id||source.question_id),scroll_y:Math.min(1e7,Math.max(0,Math.round(scrollY))),created_at:Date.now()});
            location.assign(data.url);
          } catch(e) {
            b.disabled=false;
            if (e.status && e.status<500 && e.status!==429) {rid=null;b.textContent=e.message;}
            else b.textContent='重试 · '+label;
          }
        });
      };
      const ensureTrialNote=()=>{
        if (el.dataset.campusTrialNote) return;
        el.dataset.campusTrialNote='1';
        el.append(createTrialNotice());
      };
      const label=el.dataset.label;
      const suffix=label && label!=='本题'?' · '+label:'';
      if(cfg.ask){jump({app:'studyagent'},'问这道题'+suffix,el);ensureTrialNote();}
      if(cfg.recommendations)fetchData(api+'recommendations',{source}).then(data=>{
        if(!data.animations.length)return;
        const details=document.createElement('details'), summary=document.createElement('summary');
        details.open=cfg.auto_expand;summary.textContent='相关动画（'+data.animations.length+'）'+suffix;
        details.append(summary);
        const existingNote=el.querySelector && el.querySelector('[data-trial-notice="campus"]');
        if (existingNote && el.insertBefore) el.insertBefore(details,existingNote);
        else el.append(details);
        data.animations.forEach(a=>jump({app:'edusimu',animation_id:a.animation_id,version:a.version},a.title,details));
        const pref=button(details,cfg.auto_expand?'取消自动展开':'自动展开',async()=>{
          const data=await fetchData(api+'preference',{auto_expand:!cfg.auto_expand},'PUT');
          cfg.auto_expand=data.auto_expand;pref.textContent=cfg.auto_expand?'取消自动展开':'自动展开';
        });
        ensureTrialNote();
      }).catch(()=>{});
    };
    const observer=new IntersectionObserver(entries=>entries.forEach(entry=>{
      if(entry.isIntersecting){observer.unobserve(entry.target);setup(entry.target);}
    }));
    function bind() {document.querySelectorAll('[data-ref]:not([data-campus-bound])').forEach(el=>{
      el.dataset.campusBound='1';observer.observe(el);
    });}
    bind();
    new MutationObserver(bind).observe(document.querySelector('main'),{childList:true,subtree:true});
  }).catch(()=>{});
})();
