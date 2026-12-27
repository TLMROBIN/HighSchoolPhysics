window.HSPUUID = function () {
  const b=crypto.getRandomValues(new Uint8Array(16));
  b[6]=(b[6]&15)|64;
  b[8]=(b[8]&63)|128;
  return Array.from(b,(v,i)=>([4,6,8,10].includes(i)?'-':'')+v.toString(16).padStart(2,'0')).join('');
};
(()=>{
 'use strict';
 const request=async(action,p)=>{const r=await fetch('api/learning/'+action,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(p)});const d=await r.json();if(!r.ok||d.ok===false){window.recoverCampusSession?.(d);throw Error(d.error?.message||d.message||'保存失败，请重试');}return d.result||d;};
 const key=window.HSPUUID;
 const payload=f=>{const p={};for(const[k,v]of new FormData(f)){if(k in p)p[k]=[].concat(p[k],v);else p[k]=v;}return p;};
 const wrongFilters=document.querySelector('[data-remember-wrong-filters]');
 const wrongResults=document.querySelector('[data-wrong-results]');
 const labels={correct:'本次正确',wrong:'本次做错了',blank:'空白',pending:'答案尚待确认'};
 document.addEventListener('click',async e=>{
  const button=e.target.closest('[data-wrong-causes] [data-cause]');if(!button)return;
  const panel=button.closest('[data-wrong-causes]');if(!panel||panel.dataset.busy==='1')return;
  const buttons=[...panel.querySelectorAll('[data-cause]')],status=panel.querySelector('[role=status]');
  const code=button.dataset.cause,selected=buttons.filter(b=>b.getAttribute('aria-pressed')==='true').map(b=>b.dataset.cause);
  let causes=selected.includes(code)?selected.filter(x=>x!==code):[...selected,code];
  if(!selected.includes(code))causes=code==='unsure'?['unsure']:causes.filter(x=>x!=='unsure');
  panel.dataset.busy='1';buttons.forEach(b=>b.disabled=true);status.textContent='正在保存…';
  try{
   const d=await request('wrong-causes',{wrong_id:panel.dataset.wrongCauses,scope_key:panel.dataset.scopeKey,revision:Number(panel.dataset.revision),causes,request_key:key()});
   panel.dataset.revision=d.revision;buttons.forEach(b=>b.setAttribute('aria-pressed',String(d.causes.includes(b.dataset.cause))));
   status.textContent=d.causes.length?'已保存：'+buttons.filter(b=>d.causes.includes(b.dataset.cause)).map(b=>b.textContent).join('、'):'已取消所有标记';
  }catch(err){status.textContent='保存未确认：'+err.message+'。请刷新后核对。';}
  finally{delete panel.dataset.busy;buttons.forEach(b=>b.disabled=false);}
 });
 const weakCatalog=(()=>{const el=document.querySelector('[data-weak-knowledge-catalog]');if(!el)return[];try{return JSON.parse(el.textContent||'[]');}catch{return[];}})();
 const escHtml=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
 const parseJsonList=raw=>{try{const v=JSON.parse(raw||'[]');return Array.isArray(v)?v:[];}catch{return[];}};
 const renderWeakList=panel=>{
  const list=panel.querySelector('[data-weak-knowledge-list]');if(!list)return;
  const search=panel.querySelector('[data-weak-knowledge-search]');
  const term=(search?.value||'').trim().toLowerCase();
  const selected=new Set(parseJsonList(panel.dataset.selectedIds));
  const matched=weakCatalog.filter(t=>!term||t.name.toLowerCase().includes(term)||t.path.toLowerCase().includes(term)||(t.aliases||'').toLowerCase().includes(term));
  if(!matched.length){list.innerHTML='<p class="weak-knowledge-list-empty">没有找到匹配的知识点标签。</p>';return;}
  const shown=matched.slice(0,80);
  const groups=[];const byBook=new Map();
  for(const t of shown){if(!byBook.has(t.book)){const g={book:t.book,items:[]};byBook.set(t.book,g);groups.push(g);}byBook.get(t.book).items.push(t);}
  let html=`<p class="weak-knowledge-list-count">共匹配 ${matched.length} 个知识点${matched.length>shown.length?'（仅显示前 '+shown.length+' 个，可继续输入关键词缩小范围）':''}</p>`;
  for(const g of groups){
   html+=`<div class="weak-knowledge-group"><p class="weak-knowledge-group-title">${escHtml(g.book)}</p><div class="weak-knowledge-group-items">`+g.items.map(t=>{
    const pressed=selected.has(t.id)?'true':'false';
    const sub=t.chapter&&t.chapter!==t.name?`<small>${escHtml(t.chapter)}</small>`:'';
    return `<button type="button" class="weak-knowledge-chip weak-knowledge-item" data-tag-id="${escHtml(t.id)}" aria-pressed="${pressed}" title="${escHtml(t.path)}"><span class="weak-knowledge-check" aria-hidden="true">✓</span><span>${escHtml(t.name)}${sub}</span></button>`;
   }).join('')+'</div></div>';
  }
  list.innerHTML=html;
 };
 const syncWeakChips=(panel,tags,selectedIds)=>{
  const box=panel.querySelector('[data-weak-knowledge-chips]');if(!box)return;
  const selected=new Set(selectedIds);
  for(const tag of tags){
   if(box.querySelector(`[data-tag-id="${CSS.escape(tag.id)}"]`))continue;
   const btn=document.createElement('button');
   btn.type='button';btn.className='weak-knowledge-chip';btn.dataset.tagId=tag.id;
   btn.setAttribute('aria-pressed','true');btn.title=tag.path_text||tag.name;
   btn.innerHTML=`<span class="weak-knowledge-check" aria-hidden="true">✓</span><span>${escHtml(tag.name)}</span>`;
   box.append(btn);
  }
  if(box.querySelector('[data-tag-id]')){const empty=box.querySelector('[data-weak-knowledge-empty]');if(empty)empty.remove();}
  panel.querySelectorAll('[data-tag-id]').forEach(btn=>btn.setAttribute('aria-pressed',String(selected.has(btn.dataset.tagId))));
 };
 document.addEventListener('toggle',e=>{
  const picker=e.target.closest('[data-weak-knowledge-picker]');if(!picker||!picker.open)return;
  const panel=picker.closest('[data-weak-knowledge]');if(panel)renderWeakList(panel);
 },true);
 document.addEventListener('input',e=>{
  const search=e.target.closest('[data-weak-knowledge-search]');if(!search)return;
  const panel=search.closest('[data-weak-knowledge]');if(panel)renderWeakList(panel);
 });
 document.addEventListener('keydown',e=>{
  const search=e.target.closest('[data-weak-knowledge-search]');
  if(search&&e.key==='Enter'&&!e.isComposing)e.preventDefault();
 });
 document.addEventListener('click',async e=>{
  const button=e.target.closest('[data-weak-knowledge] [data-tag-id]');if(!button)return;
  const panel=button.closest('[data-weak-knowledge]');if(!panel||panel.dataset.busy==='1')return;
  const status=panel.querySelector('[role=status]'),tagId=button.dataset.tagId;
  const selected=parseJsonList(panel.dataset.selectedIds);
  let nextIds=selected.includes(tagId)?selected.filter(x=>x!==tagId):[...selected,tagId];
  if(nextIds.length>20){status.textContent='每道题最多标记 20 个薄弱知识点。';return;}
  panel.dataset.busy='1';
  panel.querySelectorAll('[data-tag-id]').forEach(b=>b.disabled=true);
  status.textContent='正在保存…';
  try{
   const d=await request('weak-knowledge',{wrong_id:panel.dataset.weakKnowledge,scope_key:panel.dataset.scopeKey,revision:Number(panel.dataset.revision),tag_ids:nextIds,request_key:key()});
   panel.dataset.revision=d.revision;
   panel.dataset.selectedIds=JSON.stringify(d.tag_ids||[]);
   syncWeakChips(panel,d.tags||[],d.tag_ids||[]);
   status.textContent=(d.tags&&d.tags.length)?'已标记薄弱知识点：'+d.tags.map(t=>t.name).join('、'):'已取消所有薄弱知识点标记';
  }catch(err){status.textContent='保存未确认：'+err.message+'。请刷新后核对。';}
  finally{delete panel.dataset.busy;panel.querySelectorAll('[data-tag-id]').forEach(b=>b.disabled=false);}
 });
 const compactFilters=matchMedia('(max-width:1100px)');
 const viewportHeight=()=>document.documentElement.style.setProperty('--student-viewport-height',Math.min(innerHeight,globalThis.visualViewport?.height||innerHeight)+'px');
 viewportHeight();addEventListener('resize',viewportHeight);globalThis.visualViewport?.addEventListener('resize',viewportHeight);
 document.querySelectorAll('.student-filter-drawer').forEach(drawer=>{
  const storageKey='hsp-filter-sidebar-'+drawer.dataset.filterScope;
  const layout=drawer.closest('.student-library-layout'),backdrop=layout.querySelector('.student-filter-backdrop'),summary=drawer.querySelector(':scope>summary');
  const restore=()=>{
   let expanded=true;
   try{expanded=localStorage.getItem(storageKey)!=='closed';}catch{}
   drawer.open=!compactFilters.matches&&expanded;
  };
  restore();
  const sync=()=>{backdrop.hidden=!(drawer.open&&compactFilters.matches);summary.setAttribute('aria-expanded',String(drawer.open));try{if(!compactFilters.matches)localStorage.setItem(storageKey,drawer.open?'open':'closed');}catch{}};
  const close=()=>{drawer.open=false;sync();summary.focus();};
  drawer.addEventListener('toggle',sync);backdrop.addEventListener('click',close);
  drawer.addEventListener('keydown',e=>{if(e.key==='Escape'&&drawer.open){e.preventDefault();close();}if(e.key==='Tab'&&drawer.open&&compactFilters.matches){const nodes=[summary,...drawer.querySelectorAll('input,select,button,a,details>summary')].filter(n=>n.getClientRects().length&&!n.disabled);const first=nodes[0],last=nodes[nodes.length-1];if(e.shiftKey&&document.activeElement===first){e.preventDefault();last.focus();}else if(!e.shiftKey&&document.activeElement===last){e.preventDefault();first.focus();}}});
  compactFilters.addEventListener('change',()=>{restore();sync();});sync();
 });
 const showConfirmDialog=({title,body,confirmText='确认',cancelText='取消',danger=false})=>new Promise(resolve=>{
  if(typeof HTMLDialogElement==='undefined'||!HTMLDialogElement.prototype.showModal){
   resolve(confirm(`${title}\n\n${body}`));return;
  }
  const dlg=document.createElement('dialog');
  const titleId='hsp-confirm-title-'+key().slice(0,8);
  dlg.className='student-confirm-dialog';
  dlg.setAttribute('aria-labelledby',titleId);
  dlg.innerHTML=`<form method="dialog" class="student-confirm-body"><h3 id="${titleId}">${escHtml(title)}</h3><p>${escHtml(body)}</p><div class="student-confirm-actions"><button type="button" class="secondary" data-confirm-cancel${danger?' autofocus':''}>${escHtml(cancelText)}</button><button type="submit" class="${danger?'wrong-action-delete':'wrong-action-mastered-confirm'}"${danger?'':' autofocus'}>${escHtml(confirmText)}</button></div></form>`;
  let settled=false;
  const done=ok=>{if(settled)return;settled=true;dlg.returnValue='';if(dlg.open)dlg.close();dlg.remove();resolve(ok);};
  dlg.querySelector('[data-confirm-cancel]').addEventListener('click',()=>done(false));
  dlg.querySelector('form').addEventListener('submit',e=>{e.preventDefault();done(true);});
  dlg.addEventListener('cancel',e=>{e.preventDefault();done(false);});
  dlg.addEventListener('click',e=>{
   const r=dlg.getBoundingClientRect();
   if(e.clientX<r.left||e.clientX>r.right||e.clientY<r.top||e.clientY>r.bottom)done(false);
  });
  document.body.append(dlg);
  dlg.showModal();
 });
 window.HSPConfirmDialog=showConfirmDialog;
 const bindLearningForms=scope=>{
  scope.querySelectorAll('.learning-form').forEach(f=>{
   if(f.dataset.studentBound==='1')return;
   const action=f.dataset.action;if(!['bank-start','bank-add-wrong','student-preferences','wrong-mastered','wrong-unmaster','wrong-delete','wrong-restore','daily-similar','daily-more'].includes(action))return;
   f.dataset.studentBound='1';
   const requestKey=key();f.addEventListener('submit',async e=>{
    e.preventDefault();e.stopImmediatePropagation();
    if(action==='wrong-mastered'){
     const ok=await showConfirmDialog({
      title:'确认标记为已掌握？',
      body:'确认后本题将不再进入每日复习计划，并移入「已掌握」分类统计（可在「已掌握」列表中查看或恢复）。原考试与重做记录会保留。',
      confirmText:'确认已掌握',
      danger:false,
     });
     if(!ok)return;
    }else if(action==='wrong-delete'){
     const ok=await showConfirmDialog({
      title:'确认删除这道错题？',
      body:'删除后本题将不再出现在错题本与每日复习任务中，也不计入已掌握/待掌握统计（原考试记录会保留，可在「已删除错题」中恢复）。',
      confirmText:'确认删除',
      danger:true,
     });
     if(!ok)return;
    }
    const status=f.querySelector('[role=status]'),button=f.querySelector('button[type=submit],button:not([type])');button.disabled=true;status.textContent='正在保存…';
    try{
     const confirmed=(action==='wrong-mastered'||action==='wrong-delete')?{confirmed:true}:{};
     const d=await request(action,{...payload(f),request_key:requestKey,...confirmed});
     const isWrongAction=['wrong-mastered','wrong-unmaster','wrong-delete','wrong-restore'].includes(action);
     if(isWrongAction&&wrongResults&&typeof reloadWrongAfterAction==='function'){
      await reloadWrongAfterAction(action);
     }else if(isWrongAction&&wrongFilters){
      const url=new URL(location.href);
      const flag={ 'wrong-mastered':'mastered','wrong-unmaster':'unmastered','wrong-delete':'deleted','wrong-restore':'restored' }[action];
      if(flag)url.searchParams.set(flag,'1');
      if(url.href===location.href)location.reload();
      else location.replace(url.href);
     }else if(action==='bank-start'){
      const dest=new URL(d.url,location.href);
      new URLSearchParams(location.search).forEach((value,k)=>{
       if(['search','knowledge','ability','literacy','type','level','paper','page','page_size'].includes(k))dest.searchParams.set(k,value);
      });
      location.assign(dest);
     }else location.assign(d.url||'app');
    }
    catch(err){status.textContent=err.message;button.disabled=false;}
   });
  });
 };
 let reloadWrongAfterAction=null;
 if(wrongFilters){
  const storageKey='hsp-wrong-filters:'+location.pathname+':'+wrongFilters.dataset.rememberWrongFilters;
  const fields=['search','knowledge','ability','literacy','cause','weak_knowledge','type','level'];
  const syncFormFromUrl=u=>{
   for(const field of fields){
    const val=u.searchParams.get(field)||'';
    if(field==='knowledge'){
     wrongFilters.querySelectorAll('input[name="knowledge"]').forEach(radio=>{
      radio.checked=radio.value===val;
      if(radio.checked&&val){
       let parent=radio.closest('details.student-knowledge-branch');
       while(parent){parent.open=true;parent=parent.parentElement?.closest('details.student-knowledge-branch');}
      }
     });
    }else if(wrongFilters.elements[field]){
     wrongFilters.elements[field].value=val;
    }
   }
   if(wrongFilters.elements.view){
    wrongFilters.elements.view.value=u.searchParams.get('view')||'unmastered';
   }
  };
  const saveWrongFilters=()=>{
   const selected=new URLSearchParams();
   const formData=new FormData(wrongFilters);
   for(const field of fields){
    const val=String(formData.get(field)||'').trim();
    if(val)selected.set(field,val);
   }
   const viewVal=String(formData.get('view')||'unmastered').trim();
   if(viewVal==='mastered'||viewVal==='all'||viewVal==='collected')selected.set('view',viewVal);
   try{
    const encoded=selected.toString();
    if(encoded)localStorage.setItem(storageKey,encoded);
    else localStorage.removeItem(storageKey);
   }catch{}
  };
  if(wrongResults){
   let currentPage=Number(wrongResults.dataset.page)||1;
   let currentPageSize=Number(wrongResults.dataset.pageSize)||10;
   let currentView=wrongResults.dataset.view||wrongFilters.elements.view?.value||'unmastered';
   let wrongController=null;
   let wrongRequestSeq=0;
   let searchTimer=null;
   const loadWrongPage=async(targetPage,{pushHistory=true,scrollTop=false,statusFlag='',pageSize=currentPageSize,view=currentView,save=false,reset=false}={})=>{
    if(wrongController)wrongController.abort();
    const controller=new AbortController();
    wrongController=controller;
    const seq=++wrongRequestSeq;
    const q=new URLSearchParams();
    q.set('module','wrong');
    q.set('filters','1');
    if(save)q.set('save','1');
    if(reset)q.set('reset','1');
    const formData=new FormData(wrongFilters);
    if(!reset){
     for(const field of fields){
      const val=String(formData.get(field)||'').trim();
      if(val)q.set(field,val);
     }
    }
    if(view&&view!=='unmastered')q.set('view',view);
    if(targetPage>1)q.set('page',String(targetPage));
    if(pageSize!==10)q.set('page_size',String(pageSize));
    if(statusFlag)q.set(statusFlag,'1');
    if(!reset && view!=='collected')saveWrongFilters();
    wrongResults.setAttribute('aria-busy','true');
    wrongResults.classList.add('is-loading');
    try{
     const r=await fetch('api/student/wrongs?'+q.toString(),{signal:controller.signal,cache:'no-store'});
     const d=await r.json();
     window.recoverCampusSession?.(d);
     if(!r.ok||d.ok===false)throw Error(d.error?.message||d.message||'加载失败，请重试');
     if(seq!==wrongRequestSeq)return;
     const res=d.result;
     wrongResults.innerHTML=res.html;
     currentPage=res.page;
     currentPageSize=res.page_size;
     currentView=res.view||'unmastered';
     wrongResults.dataset.page=String(res.page);
     wrongResults.dataset.pageSize=String(res.page_size);
     wrongResults.dataset.totalPages=String(res.total_pages);
     wrongResults.dataset.view=currentView;
     if(wrongFilters.elements.view)wrongFilters.elements.view.value=currentView;
     const trashCount=document.querySelector('[data-wrong-deleted-count]');
     if(trashCount&&res.deleted_total!==undefined)trashCount.textContent=String(res.deleted_total);
     const trashLink=document.querySelector('.student-wrong-trash-link');
     if(trashLink)trashLink.classList.toggle('is-active',currentView==='deleted');
     const badgeEl=document.querySelector('.student-review-count');
     if(badgeEl&&res.today_badge_html){
      const tmp=document.createElement('div');
      tmp.innerHTML=res.today_badge_html;
      if(tmp.firstElementChild)badgeEl.replaceWith(tmp.firstElementChild);
     }
     bindLearningForms(wrongResults);
     window.HSPRenderQuestionMath?.(wrongResults);
     window.HSPChallenge?.enhanceWrongBook?.({wrongResults,wrongFilters,view:currentView,payload:res,loadWrongPage});
     const nextUrl=new URL(location.href);
     nextUrl.searchParams.set('module','wrong');
     nextUrl.searchParams.set('filters','1');
     for(const field of fields){
      const val=q.get(field);
      if(val)nextUrl.searchParams.set(field,val);
      else nextUrl.searchParams.delete(field);
     }
     if(currentView&&currentView!=='unmastered')nextUrl.searchParams.set('view',currentView);
     else nextUrl.searchParams.delete('view');
     if(res.page>1)nextUrl.searchParams.set('page',String(res.page));
     else nextUrl.searchParams.delete('page');
     if(res.page_size!==10)nextUrl.searchParams.set('page_size',String(res.page_size));
     else nextUrl.searchParams.delete('page_size');
     ['mastered','unmastered','deleted','restored','save','reset'].forEach(k=>nextUrl.searchParams.delete(k));
     if(pushHistory&&nextUrl.href!==location.href)history.pushState({wrongPage:res.page,wrongView:currentView},'',nextUrl.toString());
     else if(!pushHistory&&nextUrl.href!==location.href)history.replaceState({wrongPage:res.page,wrongView:currentView},'',nextUrl.toString());
     if(scrollTop){
      wrongResults.scrollIntoView({block:'start'});
      wrongResults.querySelector('[aria-selected=true]')?.focus({preventScroll:true});
     }
    }catch(err){
     if(err.name==='AbortError'||seq!==wrongRequestSeq)return;
     if(view==='collected'&&window.HSPChallenge?.isEnabled()&&window.HSPChallenge?.renderCollectedWrongBookFallback){
      currentView='collected';
      wrongResults.dataset.view='collected';
      if(wrongFilters.elements.view)wrongFilters.elements.view.value='collected';
      await window.HSPChallenge.renderCollectedWrongBookFallback({wrongResults,wrongFilters,loadWrongPage,pushHistory,scrollTop});
      return;
     }
     let errEl=wrongResults.querySelector('.student-wrong-error');
     if(!errEl){errEl=document.createElement('p');errEl.className='student-wrong-error';errEl.setAttribute('role','alert');wrongResults.prepend(errEl);}
     errEl.textContent='错题加载失败：'+(err.message||'请重试');
    }finally{
     if(seq===wrongRequestSeq){wrongResults.removeAttribute('aria-busy');wrongResults.classList.remove('is-loading');}
     if(wrongController===controller)wrongController=null;
    }
   };
   reloadWrongAfterAction=action=>{
    const statusFlag={'wrong-mastered':'mastered','wrong-unmaster':'unmastered','wrong-delete':'deleted','wrong-restore':'restored'}[action]||'';
    return loadWrongPage(currentPage,{pushHistory:false,statusFlag,view:currentView});
   };
   window.HSPWrongBookBridge={wrongResults,wrongFilters,loadWrongPage,getView:()=>currentView};
   saveWrongFilters();
   wrongFilters.addEventListener('submit',e=>{
    e.preventDefault();
    clearTimeout(searchTimer);
    if(compactFilters.matches){const d=wrongFilters.closest('.student-filter-drawer');if(d)d.open=false;}
    loadWrongPage(1,{scrollTop:true,save:true});
   });
   wrongFilters.addEventListener('change',e=>{
    if(!e.target.matches('select,input[type="radio"]'))return;
    clearTimeout(searchTimer);
    loadWrongPage(1,{scrollTop:false,save:true});
   });
   wrongFilters.addEventListener('input',e=>{
    if(!e.target.matches('input[type="search"]'))return;
    clearTimeout(searchTimer);
    searchTimer=setTimeout(()=>loadWrongPage(1,{scrollTop:false,save:true}),300);
   });
   document.addEventListener('click',e=>{
    const viewLink=e.target.closest('[data-wrong-view]');
    if(viewLink&&!e.metaKey&&!e.ctrlKey&&!e.shiftKey&&!e.altKey){
     e.preventDefault();
     clearTimeout(searchTimer);
     const nextView=viewLink.dataset.wrongView||'unmastered';
     if(wrongFilters.elements.view)wrongFilters.elements.view.value=nextView;
     if(compactFilters.matches){const d=wrongFilters.closest('.student-filter-drawer');if(d)d.open=false;}
     loadWrongPage(1,{scrollTop:true,view:nextView,save:nextView!=='deleted'});
     return;
    }
    const reset=e.target.closest('[data-wrong-reset]');
    if(!reset||e.metaKey||e.ctrlKey||e.shiftKey||e.altKey)return;
    e.preventDefault();
    clearTimeout(searchTimer);
    for(const field of fields){
     if(field==='knowledge'){
      wrongFilters.querySelectorAll('input[name="knowledge"]').forEach(r=>{r.checked=r.value==='';});
     }else if(wrongFilters.elements[field]){
      wrongFilters.elements[field].value='';
     }
    }
    currentView='unmastered';
    if(wrongFilters.elements.view)wrongFilters.elements.view.value='unmastered';
    try{localStorage.removeItem(storageKey);}catch{}
    if(compactFilters.matches){const d=wrongFilters.closest('.student-filter-drawer');if(d)d.open=false;}
    loadWrongPage(1,{scrollTop:true,view:'unmastered',save:true,reset:true});
   });
   wrongResults.addEventListener('keydown',e=>{
    if(!e.target.matches('[data-wrong-view]'))return;
    const tabs=[...wrongResults.querySelectorAll('[data-wrong-view]')];
    const i=tabs.indexOf(e.target),n=tabs.length;
    const to={ArrowLeft:(i+n-1)%n,ArrowRight:(i+1)%n,Home:0,End:n-1}[e.key];
    if(to!==undefined){e.preventDefault();tabs[to].click();}
   });
   wrongResults.addEventListener('click',e=>{
    const link=e.target.closest('a[data-wrong-page]');
    if(!link||e.metaKey||e.ctrlKey||e.shiftKey||e.altKey)return;
    e.preventDefault();
    const targetPage=Number(link.dataset.wrongPage);
    if(targetPage>=1)loadWrongPage(targetPage,{scrollTop:true});
   });
   wrongResults.addEventListener('change',e=>{
    const sel=e.target.closest('[data-wrong-page-size]');
    if(!sel)return;
    const nextSize=Number(sel.value)||10;
    loadWrongPage(1,{pageSize:nextSize,scrollTop:true,save:true});
   });
   window.addEventListener('popstate',()=>{
    const u=new URL(location.href);
    if((u.searchParams.get('module')||'today')!=='wrong')return;
    syncFormFromUrl(u);
    const targetPage=Math.max(1,Number(u.searchParams.get('page')||'1'));
    const targetSize=Number(u.searchParams.get('page_size')||'10')||10;
    const targetView=u.searchParams.get('view')||'unmastered';
    loadWrongPage(targetPage,{pushHistory:false,pageSize:targetSize,view:targetView});
   });
  }else{
   saveWrongFilters();
  }
 }
 bindLearningForms(document.querySelector('.student-workspace')||document);
 const bankList=document.querySelector('[data-student-bank-list]');
 if(bankList){
  const summaryEl=document.querySelector('[data-bank-summary]');
  const loadMoreBtn=document.querySelector('[data-bank-load-more]');
  const loadStatusEl=document.querySelector('[data-bank-load-status]');
  const paginationEl=document.querySelector('[data-student-bank-pagination]');
  const toolbarEl=document.querySelector('.student-bank-toolbar');
  let loadedStart=Number(bankList.dataset.page)||1;
  let loadedEnd=Number(bankList.dataset.loadedEnd)||loadedStart;
  let pageSize=Number(bankList.dataset.pageSize)||10;
  let totalGroups=Number(bankList.dataset.totalGroups)||0;
  let totalUnits=Number(bankList.dataset.totalUnits)||0;
  let totalPages=Number(bankList.dataset.totalPages)||1;
  let activeController=null;

  const buildPageNumbers=(current,total)=>{
   if(total<=7)return Array.from({length:total},(_,i)=>i+1);
   const pages=[1];
   const left=Math.max(2,current-1),right=Math.min(total-1,current+1);
   if(left>2)pages.push(null);
   for(let i=left;i<=right;i++)pages.push(i);
   if(right<total-1)pages.push(null);
   pages.push(total);
   return pages;
  };

  const pageHref=p=>{
   const u=new URL(location.href);
   u.searchParams.set('module','bank');
   u.searchParams.set('page_size',String(pageSize));
   u.searchParams.set('page',String(p));
   return 'app?'+u.searchParams.toString();
  };

  const updateControls=()=>{
   if(summaryEl){
    if(totalGroups===0){
     summaryEl.textContent='匹配 0 道题（0 个作答单元）';
    }else if(loadedStart===loadedEnd){
     const startIdx=(loadedStart-1)*pageSize+1;
     const endIdx=Math.min(totalGroups,loadedEnd*pageSize);
     summaryEl.textContent=`匹配 ${totalGroups} 道题（${totalUnits} 个作答单元）· 当前第 ${loadedStart} / ${totalPages} 页（第 ${startIdx}–${endIdx} 题）`;
    }else{
     const startIdx=(loadedStart-1)*pageSize+1;
     const endIdx=Math.min(totalGroups,loadedEnd*pageSize);
     summaryEl.textContent=`匹配 ${totalGroups} 道题（${totalUnits} 个作答单元）· 已加载第 ${loadedStart}–${loadedEnd} / ${totalPages} 页（第 ${startIdx}–${endIdx} 题）`;
    }
   }
   if(loadMoreBtn){
    const hasNext=loadedEnd<totalPages&&totalGroups>0;
    loadMoreBtn.hidden=!hasNext;
    loadMoreBtn.disabled=false;
    if(hasNext)loadMoreBtn.textContent=`加载下一批（第 ${loadedEnd+1} / ${totalPages} 页）`;
   }
   if(paginationEl){
    const parts=[];
    if(loadedStart>1)parts.push(`<a href="${pageHref(loadedStart-1)}" data-bank-page="${loadedStart-1}">上一页</a>`);
    if(totalGroups>0){
     for(const num of buildPageNumbers(loadedEnd,totalPages)){
      if(num===null)parts.push('<span class="student-pagination-ellipsis" aria-hidden="true">…</span>');
      else if(num===loadedEnd)parts.push(`<a href="${pageHref(num)}" data-bank-page="${num}" aria-current="page">${num}</a>`);
      else parts.push(`<a href="${pageHref(num)}" data-bank-page="${num}">${num}</a>`);
     }
    }
    if(loadedEnd<totalPages)parts.push(`<a href="${pageHref(loadedEnd+1)}" data-bank-page="${loadedEnd+1}">下一页</a>`);
    parts.push(`<span class="student-pagination-info" data-bank-page-info>第 ${loadedEnd} / ${totalPages} 页</span>`);
    paginationEl.innerHTML=parts.join('');
   }
  };

  const fetchBankPage=async(targetPage,mode)=>{
   if(activeController)activeController.abort();
   const controller=new AbortController();
   activeController=controller;
   if(loadMoreBtn)loadMoreBtn.disabled=true;
   if(loadStatusEl)loadStatusEl.textContent=mode==='append'?`正在加载第 ${targetPage} 页…`:`正在切换到第 ${targetPage} 页…`;
   const q=new URLSearchParams(location.search);
   q.set('module','bank');
   q.set('page',String(targetPage));
   q.set('page_size',String(pageSize));
   try{
    const r=await fetch('api/learning/bank?'+q.toString(),{signal:controller.signal,cache:'no-store'});
    const d=await r.json();
    window.recoverCampusSession?.(d);
    if(!r.ok||d.ok===false)throw Error(d.error?.message||d.message||'加载失败，请重试');
    if(controller!==activeController)return;
    const res=d.result;
    pageSize=res.page_size;
    totalGroups=res.total_groups;
    totalUnits=res.total_units;
    totalPages=res.total_pages;
    if(mode==='append'){
     if(res.items_html){
      const batch=document.createElement('div');
      batch.className='student-bank-batch';
      batch.innerHTML=res.items_html;
      bankList.append(batch);
      bindLearningForms(batch);
      window.HSPRenderQuestionMath?.(batch);
     }
     loadedEnd=res.page;
    }else{
     bankList.innerHTML=res.items_html||'<p class="student-bank-empty">没有匹配的题目，请调整筛选条件。</p>';
     bindLearningForms(bankList);
     window.HSPRenderQuestionMath?.(bankList);
     loadedStart=res.page;
     loadedEnd=res.page;
     if(mode==='navigate'){
      const nextUrl=new URL(location.href);
      nextUrl.searchParams.set('module','bank');
      nextUrl.searchParams.set('page_size',String(pageSize));
      nextUrl.searchParams.set('page',String(res.page));
      history.pushState({bankPage:res.page},'',nextUrl.toString());
      toolbarEl?.scrollIntoView({block:'start'});
     }
    }
    bankList.dataset.page=String(loadedStart);
    bankList.dataset.loadedEnd=String(loadedEnd);
    if(loadStatusEl)loadStatusEl.textContent='';
    updateControls();
   }catch(err){
    if(err.name==='AbortError')return;
    if(loadStatusEl)loadStatusEl.textContent=err.message||'加载失败，请重试';
    if(loadMoreBtn)loadMoreBtn.disabled=false;
   }finally{
    if(activeController===controller)activeController=null;
   }
  };

  loadMoreBtn?.addEventListener('click',()=>{
   if(loadedEnd<totalPages)fetchBankPage(loadedEnd+1,'append');
  });
  paginationEl?.addEventListener('click',e=>{
   const link=e.target.closest('a[data-bank-page]');
   if(!link||e.metaKey||e.ctrlKey||e.shiftKey||e.altKey)return;
   e.preventDefault();
   const targetPage=Number(link.dataset.bankPage);
   if(targetPage>=1&&targetPage<=totalPages)fetchBankPage(targetPage,'navigate');
  });
  window.addEventListener('popstate',()=>{
   const u=new URL(location.href);
   if((u.searchParams.get('module')||'today')!=='bank')return;
   const targetPage=Math.max(1,Number(u.searchParams.get('page')||'1'));
   fetchBankPage(targetPage,'popstate');
  });
 }
 const renderSolutionOutput=(article,d,{autoOpened=false}={})=>{
  const out=article.querySelector('.solution-output');
  const button=article.querySelector('[data-student-solution]');
  const hasOnline=Boolean(d.can_self_report??d.solution_available??(d.solution_html||d.answer));
  if(out){
   if(d.solution_html){out.innerHTML=d.solution_html;window.HSPRenderQuestionMath?.(out);}
   else if(d.answer||d.analysis){out.textContent='参考答案：'+(Array.isArray(d.answer)?d.answer.join('、'):String(d.answer||'尚未导入'))+'；解析：'+(d.analysis||'尚未导入');}
   else{out.textContent='本题暂未导入线上参考答案与解析，请对照纸质答案或课堂讲评，在下方如实选择本次结果。';}
  }
  if(button){
   button.disabled=true;
   button.textContent=autoOpened?'答案与解析已自动展开':'答案与解析已显示';
  }
  return hasOnline;
 };
 const applyChoiceHighlight=(f,fieldName,cf)=>{
  if(!cf)return;
  const correctSet=new Set(cf.correct||[]),selectedSet=new Set(cf.selected||[]),wrongSet=new Set(cf.wrong_selected||[]),missedSet=new Set(cf.missed||[]);
  f.querySelectorAll(`input[name="${CSS.escape(fieldName)}"]`).forEach(input=>{
   const option=input.closest('.student-option');if(!option)return;
   option.classList.remove('is-answer-correct','is-answer-wrong','is-answer-missed','is-answer-unselected');
   option.removeAttribute('data-answer-state');
   input.removeAttribute('aria-invalid');
   option.querySelector('.option-result-badge')?.remove();
   const keyVal=String(input.value||'').toUpperCase();
   let cls='',text='',stateName='';
   if(correctSet.has(keyVal)){
    if(selectedSet.has(keyVal)){cls='is-answer-correct';text='✓ 选对了';stateName='correct';}
    else if(missedSet.has(keyVal)&&cf.question_type==='multiple_choice'){cls='is-answer-missed';text='漏选 · 正确答案';stateName='missed';}
    else{cls='is-answer-correct';text='✓ 正确答案';stateName='correct';}
   }else if(wrongSet.has(keyVal)){cls='is-answer-wrong';text='✗ 选错了';stateName='wrong';input.setAttribute('aria-invalid','true');}
   else{cls='is-answer-unselected';text='未选';stateName='unselected';}
   if(cls){
    option.classList.add(cls);
    option.dataset.answerState=stateName;
    const badge=document.createElement('span');
    badge.className='option-result-badge';
    badge.textContent=text;
    option.append(badge);
   }
  });
 };
 const formatKeyList=keys=>(keys&&keys.length)?keys.join('、'):'未作答';
 const renderKnowledgeLinks=tags=>{
  if(!tags||!tags.length)return '';
  return `<div class="practice-feedback-tags"><span class="practice-feedback-tags-label">考查知识点：</span>${tags.map(t=>`<a class="pill tag-link tag-link-knowledge" href="app?module=bank&amp;knowledge=${encodeURIComponent(t.id)}" title="前往题库查看该知识点相关题目">${escHtml(t.name)}</a>`).join('')}</div>`;
 };
 const renderWrongGuides=article=>{
  const diag=article.querySelector('.diagnosis-panel');
  if(!diag)return '';
  const hasWeak=Boolean(diag.querySelector('[data-weak-knowledge]'));
  return `<div class="practice-feedback-actions"><button type="button" class="secondary" data-open-diagnosis>排查这道题的卡点（错题诊断）</button>${hasWeak?'<button type="button" class="secondary" data-open-weak-knowledge>标记薄弱知识点</button>':''}</div>`;
 };
 const renderPracticeFeedback=(article,f,status,d,p)=>{
  const hasSingleChoice=Boolean(d.choice_feedback);
  const hasGroupChoice=Boolean(d.parts&&d.parts.some(part=>part.choice_feedback));
  if(!hasSingleChoice&&!hasGroupChoice){
   status.textContent=labels[d.outcome]||'已保存';
   if(d.parts)status.textContent+=' · '+d.parts.map(part=>part.label+'：'+labels[part.outcome]).join('；');
   if(p.self_outcome)status.textContent+=' · 学生自评';
   if(d.progress_message)status.textContent+=' · '+d.progress_message;
   return false;
  }
  if(hasSingleChoice)applyChoiceHighlight(f,'answer',d.choice_feedback);
  if(hasGroupChoice){
   d.parts.forEach(part=>{if(part.choice_feedback&&part.field_index!==undefined)applyChoiceHighlight(f,'answer_'+part.field_index,part.choice_feedback);});
  }
  const outcome=d.outcome;
  const cls=outcome==='correct'?'is-correct':outcome==='pending'?'is-pending':'is-wrong';
  let title=outcome==='correct'?'✓ 回答正确':outcome==='pending'?'答案尚待确认':'✗ 本次答错了';
  let detailHtml='';
  if(hasSingleChoice){
   const cf=d.choice_feedback;
   if(outcome==='wrong'&&cf.question_type==='multiple_choice'&&cf.missed.length&&!cf.wrong_selected.length)title='✗ 漏选了正确选项';
   if(cf.correct.length){
    let extra='';
    if(cf.wrong_selected.length&&cf.missed.length)extra=`（误选 ${escHtml(formatKeyList(cf.wrong_selected))}，漏选 ${escHtml(formatKeyList(cf.missed))}）`;
    else if(cf.missed.length)extra=`（漏选 ${escHtml(formatKeyList(cf.missed))}）`;
    detailHtml=`<p class="practice-feedback-compare"><span>你的选择：<strong>${escHtml(formatKeyList(cf.selected))}</strong></span><span>正确答案：<strong>${escHtml(formatKeyList(cf.correct))}</strong>${extra}</span></p>`;
   }
  }else if(hasGroupChoice){
   detailHtml='<ul class="practice-feedback-parts">'+d.parts.map(part=>{
    const cf=part.choice_feedback;
    const tag=part.outcome==='correct'?'✓ 正确':part.outcome==='pending'?'待确认':'✗ 有误';
    const cmp=cf&&cf.correct.length?` · 你的选择：${escHtml(formatKeyList(cf.selected))} · 正确答案：${escHtml(formatKeyList(cf.correct))}`:'';
    return `<li><strong>${escHtml(part.label)}</strong>：${tag}${cmp}</li>`;
   }).join('')+'</ul>';
  }
  const progressHtml=d.progress_message?`<p class="practice-feedback-progress">${escHtml(d.progress_message)}</p>`:'';
  const tagsHtml=renderKnowledgeLinks(d.knowledge_tags);
  const wrongGuides=(outcome==='wrong'||outcome==='blank')?renderWrongGuides(article):'';
  const correctNote=outcome==='correct'?'<p class="practice-feedback-note">如需核对思路，可点击下方「查看答案与解析」。</p>':'';
  status.innerHTML=`<div class="practice-feedback ${cls}" tabindex="-1"><p class="practice-feedback-title">${escHtml(title)}</p>${detailHtml}${progressHtml}${tagsHtml}${correctNote}${wrongGuides}</div>`;
  if(d.auto_show_solution&&d.solution){
   renderSolutionOutput(article,d.solution,{autoOpened:true});
  }
  return Boolean(d.auto_show_solution);
 };
 document.addEventListener('click',e=>{
  const openDiag=e.target.closest('[data-open-diagnosis]');
  if(openDiag){
   const article=openDiag.closest('.student-practice');
   const panel=article?.querySelector('.diagnosis-panel');
   if(panel){panel.open=true;panel.scrollIntoView({behavior:'smooth',block:'start'});}
   return;
  }
  const openWeak=e.target.closest('[data-open-weak-knowledge]');
  if(openWeak){
   const article=openWeak.closest('.student-practice');
   const panel=article?.querySelector('.diagnosis-panel');
   const weak=panel?.querySelector('[data-weak-knowledge]');
   if(panel){panel.open=true;(weak||panel).scrollIntoView({behavior:'smooth',block:'start'});}
  }
 });
 document.querySelectorAll('.student-practice-form').forEach(f=>{
  const status=f.querySelector('[role=status]'),id=f.elements.wrong_id?.value||f.elements.trial_id?.value;
  const draft='hsp-student-practice-'+id;let requestKey=key();
  try{const saved=JSON.parse(sessionStorage.getItem(draft)||'null');if(saved){requestKey=saved.request_key;f.querySelectorAll('input[name],select[name]').forEach(input=>{if(input.type==='hidden')return;const value=saved[input.name];if(value===undefined)return;if(input.type==='checkbox'||input.type==='radio')input.checked=[].concat(value||[]).includes(input.value);else input.value=value;});}}catch{}
  const save=()=>{try{sessionStorage.setItem(draft,JSON.stringify({...payload(f),request_key:requestKey}));}catch{}};
  f.addEventListener('input',save);
  f.addEventListener('submit',async e=>{
   e.preventDefault();save();const buttons=[...f.querySelectorAll('button')];buttons.forEach(b=>b.disabled=true);status.textContent='正在保存…';
   const p={...payload(f),request_key:requestKey};if(e.submitter?.name==='self_outcome')p.self_outcome=e.submitter.value;
   try{
    const d=await request(f.dataset.action,p);sessionStorage.removeItem(draft);
    const article=f.closest('.student-practice');
    const autoExpanded=renderPracticeFeedback(article,f,status,d,p);
    f.querySelectorAll('input,select,button').forEach(input=>input.disabled=true);
    const next=article.querySelector('.practice-next');next.hidden=false;next.textContent=f.dataset.next.includes('module=today')?(f.dataset.next.includes('completed=1')||f.dataset.action==='bank-submit'?'返回今日任务':'下一题'):f.dataset.action==='bank-submit'?'返回题库':(f.dataset.next.includes('completed=1')?'完成本轮复习':'下一题');
    if(['submit','personal-submit','group-submit'].includes(f.dataset.action)){
     window.HSPChallenge?.attachCorrectionEntry?.(article,f,d,next);
    }
    if(f.dataset.action==='bank-submit'&&['wrong','blank'].includes(d.outcome)){
     const box=document.createElement('div'),text=document.createElement('p'),add=document.createElement('button'),skip=document.createElement('a'),feedback=document.createElement('p');
     box.className='student-add-wrong';text.textContent='是否将这道题加入错题本？';add.textContent='加入错题本';add.type='button';skip.href='app?module=bank';skip.textContent='暂不加入';feedback.setAttribute('role','status');box.append(text,add,skip,feedback);status.after(box);
     add.addEventListener('click',async()=>{add.disabled=true;try{await request('bank-add-wrong',{trial_id:d.trial_id});feedback.textContent='已加入错题本';}catch(err){feedback.textContent=err.message;add.disabled=false;}});
    }
    const feedbackCard=status.querySelector('.practice-feedback');
    if(autoExpanded&&feedbackCard)feedbackCard.focus({preventScroll:false});
    else next.focus();
   }catch(err){status.textContent=err.message;buttons.forEach(b=>b.disabled=false);}
  });
 });
 const unlockSelfControls=(article,markPaperChecked=false)=>{
  const self=article.querySelector('[data-self-controls],[data-group-controls]');
  if(self)self.hidden=false;
  const paperInput=article.querySelector('input[name="paper_checked"]');
  if(paperInput&&markPaperChecked)paperInput.value='1';
 };
 document.querySelectorAll('[data-paper-checked]').forEach(button=>button.addEventListener('click',()=>{
  const article=button.closest('.student-practice');
  if(!article)return;
  unlockSelfControls(article,true);
  button.disabled=true;
  button.textContent='已确认对照纸质答案/讲评';
  const status=article.querySelector('.student-practice-form [role=status]');
  if(status&&!status.textContent)status.textContent='请在下方如实标注本次做对了还是做错了。';
 }));
 document.querySelectorAll('[data-student-solution]').forEach(button=>button.addEventListener('click',async()=>{
  const article=button.closest('.student-practice'),out=article.querySelector('.solution-output');button.disabled=true;out.textContent='正在加载答案…';
  try{const action=button.dataset.studentSolution,p=action==='bank-solution'?{trial_id:button.dataset.id}:{wrong_id:button.dataset.id};const d=await request(action,p);
   const hasOnline=renderSolutionOutput(article,d,{autoOpened:false});
   unlockSelfControls(article,!hasOnline);
   const paperBtn=article.querySelector('[data-paper-checked]');if(paperBtn)paperBtn.hidden=true;
  }catch(err){out.textContent=err.message;button.disabled=false;}
 }));
})();

(function () {
  'use strict';
  const drill = document.querySelector('[data-drill]');
  if (!drill) return;
  const base = document.body.dataset.basePath || '';
  const api = base + '/api/learning/practice/';
  const bands = {basic:'基础',consolidate:'巩固',easy:'送分',advanced:'拔高',challenge:'挑战'};
  const params = new URLSearchParams(location.search);
  let current = null, selection = null, busy = false, retry = null;
  const make = (name, value, parent) => {
    const node = document.createElement(name);
    if (value) node.textContent = value;
    (parent || drill).append(node);
    return node;
  };
  const trialNotice = () => {
    const note = make('p');
    note.className = 'trial-notice trial-notice-drill';
    note.setAttribute('data-trial-notice', 'drill');
    const badge = make('span', '试行版', note);
    badge.className = 'trial-badge';
    const sep = make('span', '：', note);
    sep.className = 'trial-notice-sep';
    const text = make('span', '新功能刚上线，可能还不稳定，如遇异常欢迎反馈。', note);
    text.className = 'trial-notice-text';
    return note;
  };
  const button = (label, action, secondary) => {
    const b = make('button',label);
    b.type = 'button';
    if (secondary) b.className = 'secondary';
    b.onclick = action;
    return b;
  };
  const message = value => {
    let line = drill.querySelector('[role=status]');
    if (!line) line = make('p');
    line.setAttribute('role','status');
    line.textContent = value;
  };
  const formula = html => {
    const body = make('div');
    body.className = 'question-content';
    body.innerHTML = html;
    if (window.HSPRenderQuestionMath) window.HSPRenderQuestionMath(body);
  };
  const send = async (endpoint, payload, ready) => {
    if (busy) return;
    busy = true;
    const buttons = Array.from(drill.querySelectorAll('button'));
    buttons.forEach(b => b.disabled = true);
    const signature = endpoint + JSON.stringify(payload);
    if (!retry || retry.signature !== signature) retry = {signature,id:window.HSPUUID()};
    try {
      const r = await fetch(api + endpoint, {cache:'no-store', method:payload?'POST':'GET',
        headers:{'Content-Type':'application/json','X-Campus-Request':'1'},
        body:payload?JSON.stringify(Object.assign({request_id:retry.id},payload)):undefined});
      const result = await r.json();
      if (!r.ok) {
        window.recoverCampusSession?.(result);
        if (r.status<500 && r.status!==429) retry=null;
        throw Error(result.message);
      }
      retry=null;
      busy=false;
      ready(result);
    } catch (e) {
      message(e.message || '请检查网络后重试。');
      if (retry && !buttons.length) button('重试',()=>send(endpoint,payload,ready));
    } finally {busy=false;buttons.forEach(b=>b.disabled=false);}
  };
  function choose() {
    current=null;
    selection=null;
    history.replaceState(null,'',base+'/app?module=drill');
    send('filters',null,data=>{
      drill.textContent='';
      make('h2','按知识点和难度练习');
      trialNotice();
      const code=make('select',null,make('label','知识点'));
      code.add(new Option('请选择知识范围',''));
      data.nodes.forEach(n=>code.add(new Option('　'.repeat(n.level-1)+n.name,n.code)));
      const level=make('select',null,make('label','难度'));
      level.add(new Option('不限难度',''));
      data.bands.forEach(b=>level.add(new Option(bands[b],b)));
      if (params.get('knowledge')) code.value=params.get('knowledge');
      if (params.get('level')) level.value=params.get('level');
      button('开始练习',()=>{
        if (!code.value) return message('请先选一个知识点。');
        selection={code:code.value,band:level.value||null};
        draw(false);
      });
    });
  }
  function draw(skip) {
    if (!selection) return choose();
    const p=Object.assign({},selection);
    if (skip) p.skip_trial_id=current.trial_id;
    send('next',p,show);
  }
  function explain(s) {
    make('h3','参考答案');
    formula(s.answer_html);
    if (s.selected_wrong.length) make('p','错选了 '+s.selected_wrong.join('、'));
    if (s.missed.length) make('p','漏选了 '+s.missed.join('、'));
    if (s.analysis_html) {make('h3','解析');formula(s.analysis_html);}
    if (s.rubric_html) {make('h3','评分标准');formula(s.rubric_html);}
    s.diagnostics.forEach(d=>make('p',d.key+'　'+d.option_explanation));
  }
  function finished(s,due) {
    make('h3',current.outcome==='correct'?'本题已完成':'已加入错题本');
    if (due) make('p','复习日期为 '+due+'。');
    explain(s);
    button(selection?'下一题':'选择知识点',()=>draw(false));
    button('再做一次',()=>send('next',{question_id:current.question_id,version:current.version,again:true},d=>{selection=null;show(d);}),true);
  }
  function show(d) {
    drill.textContent='';
    if (!d.trial) {
      history.replaceState(null,'',base+'/app?module=drill');
      trialNotice();
      message('这组题已练完，换个难度或扩大知识范围');
      button('重新选择',choose);
      return;
    }
    current=d.trial;
    const t=current, endpoint='trials/'+t.trial_id;
    // Keep only the parent resolved by the server for this landing.
    const session=document.querySelector('[data-campus-parent]');
    const nav=session && session.dataset.campusParent && new URLSearchParams(location.search).get('nav_id')===session.dataset.campusParent
      ? session.dataset.campusParent : null;
    history.replaceState(null,'',base+'/app?trial='+t.trial_id+(nav?'&nav_id='+nav:''));
    make('h2',bands[t.band]+(t.estimated?'（预估）':''));
    trialNotice();
    formula(t.stem_html);
    if (d.state==='skipped') {message('本题已跳过。');button('选择知识点',choose);return;}
    const links=make('div');
    links.className='campus-actions';
    Object.assign(links.dataset,{ref:'trial',question:t.question_id,record:t.trial_id});
    if (d.state==='submitted' || t.outcome) {
      if (t.answer) make('p','我的作答　'+t.answer);
      if (d.solution) finished(d.solution,d.due);
      else send(endpoint+'/reveal',{},s=>finished(s,null));
      return;
    }
    const submit=p=>send(endpoint+'/submit',p,show);
    if (['single_choice','multiple_choice'].includes(t.question_type)) {
      const group=make('fieldset');
      make('legend',t.question_type==='multiple_choice'?'多选题，请选出全部正确选项':'单选题',group);
      t.options.forEach(o=>{
        const label=make('label',null,group);
        const input=make('input',null,label);
        input.type=t.question_type==='multiple_choice'?'checkbox':'radio';
        input.name='choice';input.value=o.key;
        label.append(o.key);
      });
      button('提交答案',()=>{
        const options=Array.from(group.querySelectorAll(':checked')).map(el=>el.value);
        if (!options.length) return message('请先选择选项。');
        submit({options});
      });
    } else {
      const input=make('textarea');
      input.placeholder='可以写下你的思路，也可以在纸上作答。';
      input.maxLength=4000;
      const reveal=button('查看参考答案和评分标准',()=>send(endpoint+'/reveal',{},s=>{
        reveal.remove();
        explain(s);
        button('加入错题本',()=>submit({decision:'add_wrong',answer:input.value}));
        button('已掌握，下一题',()=>send(endpoint+'/submit',{decision:'mastered',answer:input.value},()=>draw(false)),true);
      }));
      if (t.viewed) reveal.click();
    }
    if (selection) button('跳过，换一道',()=>draw(true),true);
    else button('选择知识点',choose,true);
  }
  if (drill.dataset.drill) send('trials/'+drill.dataset.drill,null,show);
  else choose();
})();

(function () {
  'use strict';
  const workspace = document.querySelector('.student-workspace');
  const serverMount = document.querySelector('[data-challenge]');
  if (!workspace && !serverMount) return;

  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const uuid = () => (typeof window.HSPUUID === 'function' ? window.HSPUUID() : ('req-' + Date.now() + '-' + Math.random().toString(16).slice(2)));
  const resolveBasePath = () => {
    const fromBody = (document.body?.dataset?.basePath || '').replace(/\/+$/, '');
    if (fromBody) return fromBody;
    const m = location.pathname.match(/^(.*)\/(?:app|exams|teacher|login)(?:\/|$)/);
    return m ? m[1] : '';
  };
  const basePath = resolveBasePath();
  const apiBase = basePath + '/api/learning/challenge/';
  const draftPrefix = 'hsp-challenge-draft:';
  const ownerKey = 'hsp-challenge-draft-owner';
  const getOwner = () => document.querySelector('[data-campus-parent]')?.dataset.campusOwner || '';

  const clearAllDrafts = () => {
    try {
      const toRemove = [];
      for (let i = 0; i < sessionStorage.length; i++) {
        const k = sessionStorage.key(i);
        if (k && k.startsWith(draftPrefix)) toRemove.push(k);
      }
      toRemove.forEach(k => sessionStorage.removeItem(k));
    } catch {}
  };
  const syncDraftOwner = () => {
    try {
      const owner = getOwner();
      const prev = sessionStorage.getItem(ownerKey);
      if (prev && prev !== owner) clearAllDrafts();
      sessionStorage.setItem(ownerKey, owner);
    } catch {}
  };
  syncDraftOwner();
  window.addEventListener('storage', e => {
    if (e.key === 'hsp-logout' || e.key === 'hsp-login-change') clearAllDrafts();
  });

  const draftKey = attemptId => `${draftPrefix}${getOwner()}:${attemptId}`;
  const loadDraft = attemptId => {
    if (!attemptId || !getOwner()) return null;
    try {
      const raw = sessionStorage.getItem(draftKey(attemptId));
      return raw ? JSON.parse(raw) : null;
    } catch { return null; }
  };
  const saveDraft = (attemptId, data) => {
    if (!attemptId || !getOwner()) return;
    try { sessionStorage.setItem(draftKey(attemptId), JSON.stringify(data)); } catch {}
  };
  const removeDraft = attemptId => {
    if (!attemptId) return;
    try { sessionStorage.removeItem(draftKey(attemptId)); } catch {}
  };

  const MATCH_INFO = {
    A: { label: '同一判断 · 不同情境', note: '与原题考查同一关键判断，换了新情境', cls: 'is-match-a' },
    B: { label: '核心知识相同', note: '重点考查同一知识点', cls: 'is-match-b' },
    C: { label: '同知识点练习', note: '只作同知识点练习，不代表已经掌握，也不代表换个情境一定能做对', cls: 'is-match-c' },
  };
  const NOVELTY_INFO = {
    fresh: { label: '首次新题', cls: 'is-fresh' },
    shown_before: { label: '以前打开过（未作答）', cls: 'is-shown' },
    replay: { label: '错题本重练', cls: 'is-replay' },
  };
  const DIFF_LABELS = {
    same: '与原题相近',
    any: '难度不限',
    easy: '送分',
    basic: '基础',
    consolidate: '巩固',
    advanced: '拔高',
    challenge: '挑战',
    unrated: '未分级',
  };
  const TYPE_LABELS = {
    single_choice: '单选题',
    multiple_choice: '多选题',
  };
  const EVIDENCE_INFO = {
    independent: { label: '独立作答', cls: 'is-independent' },
    assisted: { label: '有帮助 · 本次只作练习', cls: 'is-assisted' },
    self_checked: { label: '本人核对', cls: 'is-self' },
    unknown: { label: '独立性未确认', cls: 'is-unknown' },
  };
  const BOOK_LABELS = {
    added: '已主动加入错题本',
    declined: '暂不加入',
    unset: '未决定',
    removed: '已撤销主动收录',
    already_present: '已在错题本',
  };
  const CHOICE_COPY = {
    adjacent: {
      group: 'difficulty',
      label: '扩大到相邻难度继续',
      desc: '放宽到相邻一档难度，仍按当前考法要求挑题',
    },
    any: {
      group: 'difficulty',
      label: '不限难度继续',
      desc: '放宽到全部已分级的难度档位',
    },
    unrated: {
      group: 'difficulty',
      label: '要试一道未分级的题吗？允许未分级',
      desc: '难度未定的题不一定与原题同难度，由你主动选择后才会纳入',
    },
    same_node: {
      group: 'match',
      label: '考法可能不同，仍练同知识点的题',
      desc: '暂时没有考法更接近的新题；继续只作同知识点练习，不代表换情境后已经掌握',
    },
    shown_before: {
      group: 'novelty',
      label: '允许以前打开过但未作答的题',
      desc: '仅纳入 7 天前打开过、从未看过答案且未作答的题，会标明「以前打开过」，不计为首次新题',
    },
    change_node: {
      group: 'other',
      label: '改选知识点',
      desc: '换一个可选知识点继续练习',
    },
  };

  const formatDifficulty = d => DIFF_LABELS[d] || String(d || '未分级');
  const formatType = t => TYPE_LABELS[t] || String(t || '选择题');
  const formatTime = raw => {
    if (!raw) return '';
    try {
      const dt = new Date(raw);
      if (Number.isNaN(dt.getTime())) return String(raw).slice(0, 16).replace('T', ' ');
      const pad = n => String(n).padStart(2, '0');
      return `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())} ${pad(dt.getHours())}:${pad(dt.getMinutes())}`;
    } catch { return String(raw); }
  };
  const normalizeAnswerKeys = ans => {
    if (!ans) return [];
    if (Array.isArray(ans)) return ans.map(x => String(x || '').trim().toUpperCase()).filter(Boolean);
    const s = String(ans).trim().toUpperCase();
    if (!s) return [];
    if (/^[A-Z]+$/.test(s)) return s.split('');
    return s.split(/[\s,、;]+/).filter(Boolean);
  };
  const normalizeAssetHtml = html => {
    if (!html) return '';
    if (!basePath) return String(html);
    return String(html).replace(/(src=["'])\/api\/learning\/challenge\//g, `$1${basePath}/api/learning/challenge/`);
  };
  const unwrapAttempt = res => {
    if (!res || typeof res !== 'object') return null;
    if (res.attempt && typeof res.attempt === 'object') {
      return Object.assign({}, res, res.attempt);
    }
    return res;
  };
  const confirmModal = opts => {
    if (typeof window.HSPConfirmDialog === 'function') return window.HSPConfirmDialog(opts);
    return Promise.resolve(confirm(`${opts.title}\n\n${opts.body}`));
  };
  const safeReturnUrl = raw => {
    if (!raw || typeof raw !== 'string') return '';
    try {
      const u = new URL(raw, location.href);
      if (u.origin !== location.origin || u.pathname !== basePath + '/app') return '';
      return u.pathname + u.search + (u.hash && !u.hash.startsWith('#challenge') ? u.hash : '');
    } catch { return ''; }
  };

  const state = {
    probed: false,
    enabled: false,
    readOnly: false,
    disabledCode: '',
    options: null,
    active: false,
    tab: 'setup', // setup | attempt | exhausted | history | book
    entry: 'node', // node | correction
    from: null, // { kind, id, label? }
    sourceNodes: null,
    sourceNotice: '',
    nodeCode: '',
    difficulty: 'any',
    allow: [],
    returnUrl: '',
    returnLabel: '',
    attempt: null,
    exhausted: null,
    history: { items: [], nextCursor: null, loading: false, loaded: false, nodeCode: '', outcome: '', error: null },
    book: { items: [], total: null, nextCursor: null, loading: false, loaded: false, error: null },
    busy: false,
    error: null, // { status, code, message, retryable, retryFn, attemptId }
    statusText: '',
    brokenImageCount: 0,
    pendingRequests: new Map(), // channel -> { sig, id }
    hiddenSiblings: [],
    hostEl: null,
    wrongBookCtx: null,
    collectedFilters: { node: '', type: '', difficulty: '', outcome: '' },
  };

  const getOrMintRequestId = (channel, sig) => {
    const existing = state.pendingRequests.get(channel);
    if (existing && existing.sig === sig) return existing.id;
    const id = uuid();
    state.pendingRequests.set(channel, { sig, id });
    return id;
  };
  const clearRequestId = channel => state.pendingRequests.delete(channel);

  const apiCall = async (method, path, body, channel) => {
    let payload = body;
    if (method === 'POST') {
      const cleanBody = Object.assign({}, body || {});
      delete cleanBody.request_id;
      const sig = path + '|' + JSON.stringify(cleanBody);
      const reqId = getOrMintRequestId(channel || path, sig);
      payload = Object.assign({ request_id: reqId }, cleanBody);
    }
    let response, data;
    try {
      response = await fetch(apiBase + path, {
        method,
        cache: 'no-store',
        headers: method === 'POST'
          ? { 'Content-Type': 'application/json', 'X-Campus-Request': '1' }
          : { 'X-Campus-Request': '1' },
        body: method === 'POST' ? JSON.stringify(payload) : undefined,
      });
      const text = await response.text();
      data = text ? JSON.parse(text) : {};
    } catch (err) {
      const e = new Error('网络异常，还没确认保存成功，请重试。');
      e.status = 0;
      e.code = 'network_error';
      e.retryable = true;
      throw e;
    }
    if (!response.ok || data.ok === false) {
      window.recoverCampusSession?.(data);
      const info = data.error || {};
      const code = info.code || data.error_code || (typeof data.error === 'string' ? data.error : 'request_failed');
      const retryable = Boolean(info.retryable || response.status === 503 || response.status === 429 || response.status >= 500);
      if (method === 'POST' && !retryable) clearRequestId(channel || path);
      const e = new Error(info.message || data.message || (response.status === 401 ? '登录状态已失效，请重新登录。' : response.status === 403 ? '当前暂不可使用新题挑战功能。' : response.status === 413 ? '请求内容过大，请精简后重试。' : '请求失败，请重试。'));
      e.status = response.status;
      e.code = code;
      e.retryable = retryable;
      e.attemptId = info.attempt_id || data.attempt_id || data.result?.attempt_id || null;
      e.raw = data;
      if (code === 'open_attempt' && !e.attemptId) {
        const options = await probeOptions().catch(() => null);
        if (options) {
          state.options = options;
          e.attemptId = options.current_attempt_id;
        }
      }
      if (response.status === 401 || response.status === 403) {
        clearAllDrafts();
        if (response.status === 401 || code === 'forbidden') {
          disableChallengeUI(code);
        } else if (code === 'disabled') {
          const options = method === 'POST' ? await probeOptions().catch(() => null) : null;
          if (options && options.read_only) {
            state.options = options;
            state.readOnly = true;
          } else disableChallengeUI(code);
        }
      }
      throw e;
    }
    if (method === 'POST') clearRequestId(channel || path);
    return data.result !== undefined ? data.result : data;
  };

  function disableChallengeUI(code) {
    state.enabled = false;
    state.disabledCode = code || 'disabled';
    state.attempt = null;
    state.exhausted = null;
    state.tab = 'setup';
    state.history.items = [];
    state.book.items = [];
    if (state.hostEl) state.hostEl.innerHTML = '';
    if (state.wrongBookCtx) {
      const {wrongResults, wrongFilters} = state.wrongBookCtx;
      wrongResults.closest('.student-library-layout')?.classList.remove('has-challenge-collection');
      const oldFilters = wrongFilters?.closest('.student-filter-sidebar');
      if (oldFilters) oldFilters.hidden = false;
    }
    document.querySelectorAll('[data-challenge-entry],[data-challenge-nav],[data-wrong-view="collected"],.challenge-book-drawer,.challenge-wrong-section,.challenge-history-embed,.starmap-challenge-btn,.starmap-challenge-hint').forEach(el => el.remove());
    window.dispatchEvent(new CustomEvent('hsp-challenge-ready', { detail: { enabled: false, readOnly: false, nodes: [] } }));
  }

  async function probeOptions(fromObj) {
    const q = new URLSearchParams();
    if (fromObj && fromObj.kind && fromObj.id) {
      q.set('kind', fromObj.kind);
      q.set('id', fromObj.id);
    }
    const qs = q.toString();
    const res = await apiCall('GET', 'options' + (qs ? '?' + qs : ''));
    return res;
  }

  function ensureHost() {
    if (serverMount) {
      serverMount.classList.add('student-challenge');
      state.hostEl = serverMount;
      return serverMount;
    }
    if (state.hostEl && state.hostEl.isConnected) return state.hostEl;
    const host = document.createElement('section');
    host.className = 'student-challenge';
    host.dataset.challengeHost = '1';
    host.setAttribute('aria-label', '新题挑战');
    const nav = workspace.querySelector('.student-module-nav');
    if (nav) nav.after(host);
    else workspace.append(host);
    state.hostEl = host;
    return host;
  }

  function showChallengeSurface(pushHash) {
    state.active = true;
    const host = ensureHost();
    host.hidden = false;
    if (!serverMount && workspace) {
      for (const ch of Array.from(workspace.children)) {
        if (ch === host || ch.matches('header.student-workspace-heading, nav.student-module-nav, link, script')) continue;
        if (!ch.hidden) {
          ch.hidden = true;
          state.hiddenSiblings.push(ch);
        }
      }
      workspace.querySelectorAll('.student-module-nav a').forEach(a => {
        if (a.hasAttribute('data-challenge-nav')) a.setAttribute('aria-current', 'page');
        else if (a.getAttribute('aria-current') === 'page') {
          a.dataset.prevAriaCurrent = 'page';
          a.removeAttribute('aria-current');
        }
      });
    }
    if (pushHash !== false) syncHash(pushHash === 'replace');
    renderChallenge();
  }

  function hideChallengeSurface() {
    if (!state.active) return;
    state.active = false;
    if (state.hostEl && !serverMount) state.hostEl.hidden = true;
    state.hiddenSiblings.forEach(el => { el.hidden = false; });
    state.hiddenSiblings = [];
    if (workspace) {
      workspace.querySelectorAll('.student-module-nav a').forEach(a => {
        if (a.hasAttribute('data-challenge-nav')) a.removeAttribute('aria-current');
        else if (a.dataset.prevAriaCurrent) {
          a.setAttribute('aria-current', a.dataset.prevAriaCurrent);
          delete a.dataset.prevAriaCurrent;
        }
      });
    }
    if (location.hash.startsWith('#challenge')) {
      history.replaceState(null, '', location.pathname + location.search);
    }
  }

  function syncHash(replace) {
    if (serverMount) return;
    const q = new URLSearchParams();
    if (state.tab && state.tab !== 'setup') q.set('tab', state.tab);
    if (state.tab === 'attempt' && state.attempt?.attempt_id) q.set('attempt', state.attempt.attempt_id);
    if (state.returnUrl) q.set('back', state.returnUrl);
    if (state.entry === 'correction' && state.from?.kind && state.from?.id) {
      q.set('entry', 'correction');
      q.set('kind', state.from.kind);
      q.set('id', state.from.id);
    } else if (state.nodeCode) {
      q.set('node', state.nodeCode);
    }
    const nextHash = '#challenge' + (q.toString() ? '?' + q.toString() : '');
    if (location.hash === nextHash) return;
    const url = location.pathname + location.search + nextHash;
    if (replace) history.replaceState({ challenge: true }, '', url);
    else history.pushState({ challenge: true }, '', url);
  }

  function leaveChallenge() {
    if (state.returnUrl) {
      location.assign(state.returnUrl);
      return;
    }
    if (serverMount) {
      location.assign(basePath + '/app?module=bank');
      return;
    }
    hideChallengeSurface();
  }

  function computeChoiceFeedback(attempt) {
    if (attempt.choice_feedback) return attempt.choice_feedback;
    const correct = normalizeAnswerKeys(attempt.answer);
    if (!correct.length) return null;
    const selected = normalizeAnswerKeys(attempt.selected_options || attempt.selected || []);
    const cSet = new Set(correct);
    const sSet = new Set(selected);
    const wrong_selected = selected.filter(k => !cSet.has(k));
    const missed = correct.filter(k => !sSet.has(k));
    return {
      question_type: attempt.question_type,
      correct,
      selected,
      wrong_selected,
      missed,
    };
  }

  function setError(err, retryFn) {
    if (err.code === 'resource_withdrawn' && state.attempt) {
      removeDraft(state.attempt.attempt_id);
      state.attempt = {state: 'withdrawn', actions: []};
    }
    state.error = {
      status: err.status || 0,
      code: err.code || 'error',
      message: err.message || '操作失败，请重试。',
      retryable: Boolean(err.retryable),
      retryFn: err.retryable ? retryFn : null,
      attemptId: err.attemptId || null,
    };
    renderChallenge();
  }

  async function openAutonomous({ nodeCode = '', difficulty = 'any', returnUrl = '', returnLabel = '' } = {}) {
    state.error = null;
    state.statusText = '';
    state.entry = 'node';
    state.from = null;
    state.sourceNodes = null;
    state.sourceNotice = '';
    state.allow = [];
    state.exhausted = null;
    state.nodeCode = nodeCode || state.nodeCode || (state.options?.nodes?.[0]?.code || '');
    state.difficulty = difficulty || 'any';
    state.returnUrl = safeReturnUrl(returnUrl);
    state.returnLabel = returnLabel || (state.returnUrl ? '返回原页' : '');
    state.tab = 'setup';
    showChallengeSurface(true);
  }

  async function openFromCorrection(fromObj, { returnUrl = '', returnLabel = '继续刚才的复习' } = {}) {
    state.error = null;
    state.statusText = '正在读取原题关联知识点…';
    state.entry = 'correction';
    state.from = fromObj ? { kind: fromObj.kind, id: fromObj.id, label: fromObj.label || '' } : null;
    state.sourceNodes = null;
    state.sourceNotice = '';
    state.allow = [];
    state.exhausted = null;
    state.difficulty = 'same';
    state.returnUrl = safeReturnUrl(returnUrl);
    state.returnLabel = returnLabel || '继续刚才的复习';
    state.tab = 'setup';
    showChallengeSurface(true);
    if (!state.from || !state.from.kind || !state.from.id) {
      state.entry = 'node';
      state.difficulty = 'any';
      state.sourceNotice = '原题订正尚未保存或不可作为来源，请自己选择知识点练习。';
      state.statusText = '';
      renderChallenge();
      return;
    }
    state.busy = true;
    renderChallenge();
    try {
      const res = await probeOptions(state.from);
      const srcNodes = Array.isArray(res.source_nodes) ? res.source_nodes
        : (Array.isArray(res.nodes) ? res.nodes : []);
      if (res.source_valid === false || !srcNodes.length) {
        state.entry = 'node';
        state.from = null;
        state.difficulty = 'any';
        state.sourceNodes = null;
        state.sourceNotice = '原题没有可用的知识点，请自己选一个。';
        state.nodeCode = state.options?.nodes?.[0]?.code || '';
      } else {
        state.sourceNodes = srcNodes;
        state.nodeCode = srcNodes[0].code;
        if (res.source_difficulty === 'unrated' || res.source_difficulty_unrated) {
          state.sourceNotice = '原题难度未定，将按「难度不限」为你挑题（未分级不等于同难度）。';
          state.difficulty = 'any';
        }
      }
      state.statusText = '';
    } catch (err) {
      state.statusText = '';
      setError(err, () => openFromCorrection(fromObj, { returnUrl, returnLabel }));
      return;
    } finally {
      state.busy = false;
    }
    renderChallenge();
    // Auto-start only if there is exactly 1 valid source node and not read-only and no open attempt blocking.
    if (state.entry === 'correction' && state.sourceNodes && state.sourceNodes.length === 1 && !state.readOnly && !state.options?.current_attempt_id) {
      await startChallenge();
    }
  }

  async function loadAttempt(attemptId, { focusTarget = 'stem' } = {}) {
    if (!attemptId) return;
    state.attempt = null;
    state.busy = true;
    state.error = null;
    state.statusText = '正在加载题目…';
    state.tab = 'attempt';
    showChallengeSurface(false);
    try {
      const res = await apiCall('GET', 'attempts/' + encodeURIComponent(attemptId));
      const attempt = unwrapAttempt(res);
      state.attempt = attempt;
      state.exhausted = null;
      state.statusText = '';
      if (attempt && attempt.state !== 'open') removeDraft(attempt.attempt_id);
      syncHash(true);
    } catch (err) {
      state.busy = false;
      state.statusText = '';
      if (err.status === 404 || err.code === 'resource_withdrawn') {
        removeDraft(attemptId);
      }
      setError(err, () => loadAttempt(attemptId, { focusTarget }));
    } finally {
      state.busy = false;
      renderChallenge(state.error ? null : focusTarget);
    }
  }

  async function startChallenge() {
    if (state.busy || state.readOnly) return;
    if (!state.nodeCode) {
      state.statusText = '请先选择一个具体知识点。';
      renderChallenge();
      return;
    }
    state.busy = true;
    state.error = null;
    state.statusText = '正在挑一道合适的新题…';
    renderChallenge();
    const payload = {
      action: 'start',
      entry: state.entry,
      node_code: state.nodeCode,
      difficulty: state.difficulty || (state.entry === 'correction' ? 'same' : 'any'),
      allow: state.allow.slice(),
    };
    if (state.entry === 'correction' && state.from?.kind && state.from?.id) {
      payload.from = { kind: state.from.kind, id: state.from.id };
    }
    try {
      const res = await apiCall('POST', 'next', payload, 'next');
      handleNextResult(res);
    } catch (err) {
      state.statusText = '';
      setError(err, startChallenge);
    } finally {
      state.busy = false;
      renderChallenge(state.tab === 'attempt' ? 'stem' : null);
    }
  }

  function handleNextResult(res) {
    state.statusText = '';
    state.brokenImageCount = 0;
    if (res && res.state === 'exhausted') {
      state.exhausted = res;
      if (state.options) state.options.current_attempt_id = null;
      state.attempt = null;
      state.tab = 'exhausted';
      syncHash(true);
      return;
    }
    const attempt = unwrapAttempt(res);
    state.attempt = attempt;
    state.exhausted = null;
    state.tab = 'attempt';
    if (state.options && attempt?.attempt_id) {
      state.options.current_attempt_id = attempt.state === 'open' ? attempt.attempt_id : null;
    }
    syncHash(true);
  }

  async function nextAction(action, extraAllow) {
    if (state.busy || state.readOnly) return;
    const prev = state.attempt;
    const prevEx = state.exhausted;
    if ((action === 'skip' || action === 'seen') && prev && prev.state === 'open') {
      const checked = getCheckedOptions();
      if (checked.length > 0) {
        const ok = await confirmModal({
          title: action === 'seen' ? '确认标记「这题见过」并换题？' : '确认跳过本题？',
          body: '换题会放弃这次未提交的选择。确认继续吗？',
          confirmText: action === 'seen' ? '确认换一道' : '确认跳过',
          danger: true,
        });
        if (!ok) return;
      }
    }
    if (action === 'relax') {
      if (extraAllow && !state.allow.includes(extraAllow)) {
        state.allow = state.allow.concat(extraAllow);
      }
      if (!prevEx?.previous_id) {
        await startChallenge();
        return;
      }
    }
    const payload = { action };
    if (action === 'relax') {
      payload.previous_id = prevEx.previous_id;
      payload.revision = prevEx.revision;
      payload.allow = state.allow.slice();
    } else if (prev) {
      payload.previous_id = prev.attempt_id;
      payload.revision = prev.revision;
    }
    state.busy = true;
    state.error = null;
    state.statusText = action === 'seen' ? '正在记录并换一道新题…' : action === 'skip' ? '正在跳过并挑下一题…' : '正在挑下一题…';
    renderChallenge();
    try {
      const res = await apiCall('POST', 'next', payload, 'next');
      if (prev?.attempt_id) removeDraft(prev.attempt_id);
      handleNextResult(res);
    } catch (err) {
      state.statusText = '';
      setError(err, () => nextAction(action, extraAllow));
    } finally {
      state.busy = false;
      renderChallenge(state.tab === 'attempt' ? 'stem' : null);
    }
  }

  function getCheckedOptions() {
    if (!state.hostEl) return [];
    return Array.from(state.hostEl.querySelectorAll('[data-challenge-option]:checked')).map(el => el.value);
  }

  async function submitAttempt() {
    const attempt = state.attempt;
    if (!attempt || attempt.state !== 'open' || state.busy || state.readOnly) return;
    if (state.brokenImageCount > 0) {
      state.statusText = '题图尚未加载完整，请先重试加载题图或换一道。';
      renderChallenge();
      return;
    }
    const validKeys = new Set((attempt.options || []).map(o => String(o.key).toUpperCase()));
    const rawSelected = getCheckedOptions().map(v => String(v).toUpperCase());
    const uniqueSelected = Array.from(new Set(rawSelected)).filter(k => validKeys.has(k));
    if (!uniqueSelected.length) {
      state.statusText = '请先选择你的答案再提交。';
      renderChallenge();
      return;
    }
    if (attempt.question_type === 'single_choice' && uniqueSelected.length !== 1) {
      state.statusText = '单选题只能选择一个选项。';
      renderChallenge();
      return;
    }
    const usedHelp = Boolean(state.hostEl?.querySelector('[data-challenge-used-help]')?.checked);
    saveDraft(attempt.attempt_id, { options: uniqueSelected, used_help: usedHelp });
    state.busy = true;
    state.error = null;
    state.statusText = '正在保存作答并判定…';
    renderChallenge();
    try {
      const res = await apiCall('POST', `attempts/${encodeURIComponent(attempt.attempt_id)}/submit`, {
        revision: attempt.revision,
        options: uniqueSelected,
        used_help: usedHelp,
      }, 'submit');
      removeDraft(attempt.attempt_id);
      state.attempt = Object.assign({}, attempt, unwrapAttempt(res), { selected_options: res.selected_options || uniqueSelected });
      if (state.options) state.options.current_attempt_id = null;
      state.statusText = '';
      // Per plan §4.1 & hsp-api.md: on wrong outcome, auto-reveal existing answer & analysis strictly AFTER submit succeeds.
      const actions = state.attempt.actions || [];
      const needReveal = state.attempt.outcome === 'wrong' && !state.attempt.answer && !state.attempt.analysis_html && actions.includes('reveal');
      state.busy = false;
      renderChallenge('result');
      if (needReveal) {
        await revealAttempt({ auto: true });
      }
    } catch (err) {
      state.busy = false;
      state.statusText = '';
      setError(err, submitAttempt);
    }
  }

  async function revealAttempt({ auto = false } = {}) {
    const attempt = state.attempt;
    if (!attempt || attempt.state !== 'submitted' || state.busy || state.readOnly) return;
    state.busy = true;
    if (!auto) state.error = null;
    state.statusText = '正在获取参考答案与解析…';
    renderChallenge();
    try {
      const res = await apiCall('POST', `attempts/${encodeURIComponent(attempt.attempt_id)}/reveal`, {
        revision: attempt.revision,
      }, 'reveal');
      state.attempt = Object.assign({}, attempt, res, { revealed: true });
      state.statusText = '';
    } catch (err) {
      state.statusText = '';
      if (!auto || err.status === 401 || err.status === 403 || err.status === 404) setError(err, () => revealAttempt({ auto: false }));
      else state.statusText = '答案与解析暂未加载：' + (err.message || '请手动点击查看');
    } finally {
      state.busy = false;
      renderChallenge(auto ? null : 'result');
    }
  }

  async function setConfidence(nextValue) {
    const attempt = state.attempt;
    if (!attempt || attempt.state !== 'submitted' || state.busy || state.readOnly) return;
    const value = attempt.confidence === nextValue ? 'unset' : nextValue;
    state.busy = true;
    state.error = null;
    state.statusText = '正在保存把握程度…';
    renderChallenge();
    try {
      const res = await apiCall('POST', `attempts/${encodeURIComponent(attempt.attempt_id)}/confidence`, {
        confidence_revision: Number(attempt.confidence_revision || 0),
        value,
      }, 'confidence');
      state.attempt = Object.assign({}, attempt, res);
      state.statusText = value === 'unsure' ? '已标记为「没把握」（仅作记录，不影响对错与错题本）。'
        : value === 'sure' ? '已标记为「有把握」。' : '已清除把握程度标记。';
    } catch (err) {
      state.statusText = '';
      setError(err, () => setConfidence(nextValue));
    } finally {
      state.busy = false;
      renderChallenge();
    }
  }

  async function bookActionForAttempt(attemptObj, action, { entryId = null, confirm = false, onUpdated = null } = {}) {
    if (!attemptObj || state.busy || state.readOnly) return;
    if (action === 'remove') {
      const ok = await confirmModal({
        title: '确认移出主动收录？',
        body: '移出后本题将不再显示在「我主动加入」中，但会完整保留你的首次作答、练习历史与原有考试错题记录。',
        confirmText: '确认移出',
        danger: true,
      });
      if (!ok) return;
    }
    const payload = {
      book_revision: Number(attemptObj.book_revision || 0),
      action,
    };
    if (action === 'remove' && (entryId || attemptObj.entry_id)) {
      payload.entry_id = entryId || attemptObj.entry_id;
    }
    if (confirm) payload.confirm = true;
    state.busy = true;
    state.error = null;
    state.statusText = action === 'add' ? '正在加入错题本…' : action === 'remove' ? '正在撤销本次加入…' : '正在保存选择…';
    renderChallenge();
    try {
      const res = await apiCall('POST', `attempts/${encodeURIComponent(attemptObj.attempt_id)}/book`, payload, `book:${attemptObj.attempt_id}`);
      const merged = Object.assign({}, attemptObj, {
        book_decision: res.book_decision,
        book_revision: res.book_revision,
        in_book: Boolean(res.in_book),
        entry_id: res.entry_id || null,
        existing_wrong_id: res.existing_wrong_id || attemptObj.existing_wrong_id || null,
        can_remove: Boolean(res.can_remove),
        created: Boolean(res.created),
        actions: Array.isArray(res.actions) ? res.actions : (
          Array.isArray(attemptObj.actions)
            ? Array.from(new Set(attemptObj.actions.concat(res.can_remove ? ['remove'] : ['add', 'decline'])))
            : attemptObj.actions
        ),
      });
      if (state.attempt && state.attempt.attempt_id === attemptObj.attempt_id) {
        state.attempt = merged;
      }
      state.book.loaded = false;
      if (action === 'add') {
        state.statusText = res.book_decision === 'already_present'
          ? '本题已在错题本中，本次作答事实已保留。'
          : '已主动加入错题本（由你自己安排复习，不改变本次对错与原复习队列）。';
      } else if (action === 'decline') {
        state.statusText = '已选择暂不加入。日后仍可在挑战历史中随时补加。';
      } else if (action === 'remove') {
        state.statusText = '已撤销本次主动收录，历史作答事实保持不变。';
      }
      if (typeof onUpdated === 'function') onUpdated(merged, res);
    } catch (err) {
      state.busy = false;
      state.statusText = '';
      if (err.status === 409 && err.code === 'confirmation_required' && action === 'add' && !confirm) {
        const ok = await confirmModal({
          title: '以前的记录已移出',
          body: err.message || '以前的记录已移出。要单独收录本次练习吗？',
          confirmText: '单独收录本次练习',
          danger: false,
        });
        if (ok) {
          clearRequestId(`book:${attemptObj.attempt_id}`);
          return bookActionForAttempt(attemptObj, 'add', { entryId, confirm: true, onUpdated });
        }
        renderChallenge();
        return;
      }
      setError(err, () => bookActionForAttempt(attemptObj, action, { entryId, confirm, onUpdated }));
      return;
    } finally {
      state.busy = false;
      renderChallenge();
    }
  }

  async function replayEntry(entryId, { returnUrl = location.href, returnLabel = '返回错题本' } = {}) {
    if (!entryId || state.busy || state.readOnly) return;
    state.busy = true;
    state.error = null;
    state.returnUrl = safeReturnUrl(returnUrl);
    state.returnLabel = returnLabel;
    state.statusText = '正在开启错题本重练…';
    state.tab = 'attempt';
    showChallengeSurface(true);
    try {
      const res = await apiCall('POST', `entries/${encodeURIComponent(entryId)}/replay`, {}, `replay:${entryId}`);
      handleNextResult(res);
    } catch (err) {
      state.statusText = '';
      setError(err, () => replayEntry(entryId, { returnUrl, returnLabel }));
    } finally {
      state.busy = false;
      renderChallenge(state.tab === 'attempt' ? 'stem' : null);
    }
  }

  async function fetchHistory({ append = false } = {}) {
    if (state.history.loading) return;
    state.history.loading = true;
    state.history.error = null;
    renderChallenge();
    const q = new URLSearchParams();
    if (append && state.history.nextCursor) q.set('cursor', state.history.nextCursor);
    if (state.history.nodeCode) q.set('node_code', state.history.nodeCode);
    if (state.history.outcome) q.set('outcome', state.history.outcome);
    try {
      const res = await apiCall('GET', 'history' + (q.toString() ? '?' + q.toString() : ''));
      const items = Array.isArray(res.items) ? res.items : [];
      state.history.items = append ? state.history.items.concat(items) : items;
      state.history.nextCursor = res.next_cursor || null;
      state.history.loaded = true;
    } catch (err) {
      state.history.error = err;
    } finally {
      state.history.loading = false;
      renderChallenge();
    }
  }

  async function fetchBook({ append = false } = {}) {
    if (state.book.loading) return state.book;
    state.book.loading = true;
    state.book.error = null;
    if (state.active && state.tab === 'book') renderChallenge();
    const q = new URLSearchParams();
    if (append && state.book.nextCursor) q.set('cursor', state.book.nextCursor);
    try {
      const res = await apiCall('GET', 'book' + (q.toString() ? '?' + q.toString() : ''));
      const items = Array.isArray(res.items) ? res.items : [];
      state.book.items = append ? state.book.items.concat(items) : items;
      state.book.nextCursor = res.next_cursor || null;
      state.book.total = typeof res.total === 'number' ? res.total : state.book.items.length;
      state.book.loaded = true;
    } catch (err) {
      state.book.error = err;
    } finally {
      state.book.loading = false;
      if (state.active && state.tab === 'book') renderChallenge();
    }
    return state.book;
  }

  function renderMatchBadges(item) {
    const m = MATCH_INFO[item.match] || MATCH_INFO.C;
    const nov = NOVELTY_INFO[item.novelty] || NOVELTY_INFO.fresh;
    const parts = [
      `<span class="challenge-pill ${m.cls}">${esc(m.label)}</span>`,
      `<span class="challenge-pill ${nov.cls}">${esc(nov.label)}</span>`,
    ];
    if (item.node || item.node_name) parts.unshift(`<span class="challenge-pill is-node">${esc(item.node || item.node_name)}</span>`);
    if (item.question_type) parts.push(`<span class="challenge-pill">${esc(formatType(item.question_type))}</span>`);
    if (item.difficulty) parts.push(`<span class="challenge-pill">${esc(formatDifficulty(item.difficulty))}</span>`);
    return `<div class="challenge-meta-row">${parts.join('')}</div><p class="challenge-match-note">${esc(m.note)}</p>`;
  }

  function renderErrorBanner() {
    const err = state.error;
    if (!err) return '';
    let extra = '';
    if (err.status === 401) {
      extra = `<a class="button-link" href="${esc(basePath + '/login')}">重新登录</a>`;
    } else if (err.code === 'open_attempt' && (err.attemptId || state.options?.current_attempt_id)) {
      const aid = err.attemptId || state.options.current_attempt_id;
      extra = `<button type="button" data-ch-resume="${esc(aid)}">继续未完成题目</button>`;
    } else if (err.code === 'state_conflict' && state.attempt?.attempt_id) {
      extra = `<button type="button" data-ch-refresh-attempt="${esc(state.attempt.attempt_id)}">刷新最新状态</button>`;
    } else if (err.status === 404 || err.code === 'resource_withdrawn') {
      extra = `<button type="button" class="secondary" data-ch-go-setup>换一道 / 选知识点</button>`;
    } else if (err.retryable && err.retryFn) {
      extra = `<button type="button" data-ch-retry>重试</button>`;
    }
    return `<div class="challenge-alert" role="alert"><p>${esc(err.message)}</p>${extra ? `<div class="challenge-alert-actions">${extra}</div>` : ''}</div>`;
  }

  function renderSetupView() {
    if (!state.enabled) {
      return `<div class="challenge-card"><p>新题挑战功能当前未启用或暂无访问权限。</p><button type="button" class="secondary" data-ch-leave>返回学习工作台</button></div>`;
    }
    const nodes = (state.entry === 'correction' && state.sourceNodes && state.sourceNodes.length)
      ? state.sourceNodes
      : (state.options?.nodes || []);
    const diffs = state.options?.difficulties || ['any', 'easy', 'basic', 'consolidate', 'advanced', 'challenge', 'unrated'];
    const diffList = state.entry === 'correction'
      ? ['same', ...diffs.filter(d => d !== 'same')]
      : diffs.filter(d => d !== 'same');
    const resumeBanner = state.options?.current_attempt_id
      ? `<div class="challenge-resume-banner"><p>你还有一道尚未提交的挑战题，可以继续作答。</p><button type="button" data-ch-resume="${esc(state.options.current_attempt_id)}">继续上次挑战</button></div>`
      : '';
    const sourceBanner = state.entry === 'correction' && state.from
      ? `<div class="challenge-source-banner"><strong>来自本次错题订正</strong><span>原题订正已保存；本次新题挑战独立记录，不会改变原题复习进度。</span></div>`
      : '';
    const noticeHtml = state.sourceNotice ? `<p class="challenge-notice">${esc(state.sourceNotice)}</p>` : '';
    const readOnlyNote = state.readOnly ? `<p class="challenge-notice">当前暂时只支持查看记录，暂不能开启新题或修改收录，可切换到「挑战历史」或「我主动加入」查看。</p>` : '';

    let nodeControl = '';
    if (!nodes.length) {
      nodeControl = `<p class="challenge-empty">当前没有可选的知识点，暂时无法发起挑战。</p>`;
    } else if (state.entry === 'correction' && state.sourceNodes && state.sourceNodes.length > 1) {
      nodeControl = `<fieldset class="challenge-node-radios"><legend>这次想检验哪一点？</legend>${nodes.map(n => `
        <label class="student-option"><input type="radio" name="challenge_node" value="${esc(n.code)}"${n.code === state.nodeCode ? ' checked' : ''}><span class="option-body">${esc(n.name)}</span></label>`).join('')}</fieldset>`;
    } else {
      nodeControl = `<div class="challenge-field"><label for="ch-node-select">${state.entry === 'correction' ? '检验知识点' : '选择知识点（具体教材节）'}</label>
        <select id="ch-node-select" data-ch-node-select>${nodes.map(n => `<option value="${esc(n.code)}"${n.code === state.nodeCode ? ' selected' : ''}>${esc(n.name)}</option>`).join('')}</select></div>`;
    }

    const diffControl = `<div class="challenge-field"><label for="ch-diff-select">难度偏好</label>
      <select id="ch-diff-select" data-ch-diff-select>${diffList.map(d => `<option value="${esc(d)}"${d === state.difficulty ? ' selected' : ''}>${esc(formatDifficulty(d))}</option>`).join('')}</select>
      <p class="challenge-field-hint">「与原题相近」只挑同一难度档位，难度未定的题不会自动混入。</p></div>`;

    return `${resumeBanner}${sourceBanner}${noticeHtml}${readOnlyNote}
      <div class="challenge-card">
        <h3>${state.entry === 'correction' ? '换道新题试试' : '选择知识点开始新题挑战'}</h3>
        <p class="challenge-scope-note">每次从校内题库已开放的单选、多选原题中挑一道，不改编也不编题；已避开系统记录中你做过或看过答案的题。</p>
        <div class="challenge-setup-form">${nodeControl}${diffControl}</div>
        <div class="challenge-actions">
          <button type="button" data-ch-start${state.busy || state.readOnly || !nodes.length ? ' disabled' : ''}>开始挑战</button>
          ${state.entry === 'correction' ? `<button type="button" class="secondary" data-ch-switch-autonomous>改为自己选知识点</button>` : ''}
        </div>
      </div>`;
  }

  function renderAttemptView() {
    const a = state.attempt;
    if (!a) return `<div class="challenge-card"><p role="status">正在加载题目…</p></div>`;
    const isSubmitted = a.state === 'submitted';
    const isClosed = ['skipped', 'seen', 'expired', 'withdrawn'].includes(a.state);
    const draft = !isSubmitted ? loadDraft(a.attempt_id) : null;
    const checkedSet = new Set(isSubmitted
      ? normalizeAnswerKeys(a.selected_options || a.selected || [])
      : normalizeAnswerKeys(draft?.options || []));
    const cf = isSubmitted ? computeChoiceFeedback(a) : null;
    const correctSet = new Set(cf?.correct || []);
    const wrongSet = new Set(cf?.wrong_selected || []);
    const missedSet = new Set(cf?.missed || []);
    const inputType = a.question_type === 'multiple_choice' ? 'checkbox' : 'radio';
    const actions = Array.isArray(a.actions) ? a.actions : [];

    const versionWarning = (a.version_withdrawn || a.version_note || a.state === 'withdrawn')
      ? `<div class="challenge-notice is-warn" role="status">${esc(a.version_note || '旧版答案已更正或版本已撤回，本次不作为验证依据。')}</div>`
      : '';
    const diffNote = (a.difficulty_note || (a.source_difficulty_unrated ? '原题难度未定，已按「难度不限」为你挑题（未分级不等于同难度）。' : ''))
      ? `<p class="challenge-notice">${esc(a.difficulty_note || '原题难度未定，已按「难度不限」为你挑题（未分级不等于同难度）。')}</p>` : '';
    const imgAlert = '<div class="challenge-img-alert-slot" data-ch-img-alert-slot></div>';

    const optionsHtml = (a.options || []).map(o => {
      const k = String(o.key || '').toUpperCase();
      let cls = '';
      let badge = '';
      let stateAttr = '';
      let invalidAttr = '';
      if (isSubmitted && cf) {
        if (correctSet.has(k)) {
          if (checkedSet.has(k)) { cls = ' is-answer-correct'; badge = '✓ 选对了'; stateAttr = ' data-answer-state="correct"'; }
          else if (missedSet.has(k) && a.question_type === 'multiple_choice') { cls = ' is-answer-missed'; badge = '漏选 · 正确答案'; stateAttr = ' data-answer-state="missed"'; }
          else { cls = ' is-answer-correct'; badge = '✓ 正确答案'; stateAttr = ' data-answer-state="correct"'; }
        } else if (wrongSet.has(k)) {
          cls = ' is-answer-wrong'; badge = '✗ 选错了'; stateAttr = ' data-answer-state="wrong"'; invalidAttr = ' aria-invalid="true"';
        } else {
          cls = ' is-answer-unselected'; badge = '未选'; stateAttr = ' data-answer-state="unselected"';
        }
      }
      return `<label class="student-option${cls}"${stateAttr}>
        <input type="${inputType}" name="challenge_choice" value="${esc(k)}" data-challenge-option${checkedSet.has(k) ? ' checked' : ''}${invalidAttr}${isSubmitted || isClosed || state.readOnly ? ' disabled' : ''}>
        <span class="option-key">${esc(k)}.</span>
        <span class="option-body">${normalizeAssetHtml(o.html || '')}</span>
        ${badge ? `<span class="option-result-badge">${esc(badge)}</span>` : ''}
      </label>`;
    }).join('');

    let lowerHtml = '';
    const allowAction = name => !state.readOnly && actions.includes(name);
    if (!isSubmitted && !isClosed) {
      lowerHtml = `
        <label class="challenge-help-toggle">
          <input type="checkbox" data-challenge-used-help${draft?.used_help ? ' checked' : ''}${state.readOnly ? ' disabled' : ''}>
          <span>本次作答前借助了外部帮助或提示（如实记录，不影响系统判对错）</span>
        </label>
        <div class="challenge-actions">
          ${allowAction('submit') ? `<button type="button" data-ch-submit${state.busy || state.readOnly || state.brokenImageCount > 0 ? ' disabled' : ''}>提交作答</button>` : ''}
          ${allowAction('skip') ? `<button type="button" class="secondary" data-ch-next="skip"${state.busy || state.readOnly ? ' disabled' : ''}>跳过</button>` : ''}
          ${allowAction('seen') ? `<button type="button" class="secondary" data-ch-next="seen"${state.busy || state.readOnly ? ' disabled' : ''}>这题见过，换一道</button>` : ''}
        </div>`;
    } else if (isClosed) {
      const closedText = { skipped: '本题已跳过（未计作答结果）。', seen: '本题已标记为「见过」，以后不再作为新题推荐。', expired: '本次挑战已过期，未计入作答结果。', withdrawn: '该题版本暂不可查看。' }[a.state] || '本题已结束。';
      lowerHtml = `<div class="challenge-notice" role="status">${esc(closedText)}</div>
        <div class="challenge-actions"><button type="button" data-ch-go-setup>重新选题</button></div>`;
    } else {
      const outcomeCls = a.outcome === 'correct' ? 'is-correct' : 'is-wrong';
      const outcomeTitle = a.outcome === 'correct' ? '✓ 本次答对' : '✗ 本次答错';
      const ev = EVIDENCE_INFO[a.evidence] || EVIDENCE_INFO.unknown;
      let compareHtml = '';
      if (cf && cf.correct.length) {
        let extra = '';
        if (cf.wrong_selected.length && cf.missed.length) extra = `（误选 ${esc(cf.wrong_selected.join('、'))}，漏选 ${esc(cf.missed.join('、'))}）`;
        else if (cf.wrong_selected.length) extra = `（误选 ${esc(cf.wrong_selected.join('、'))}）`;
        else if (cf.missed.length) extra = `（漏选 ${esc(cf.missed.join('、'))}）`;
        compareHtml = `<p class="practice-feedback-compare"><span>你的选择：<strong>${esc(cf.selected.join('、') || '未作答')}</strong></span><span>正确答案：<strong>${esc(cf.correct.join('、'))}</strong>${extra}</span></p>`;
      } else if (checkedSet.size) {
        compareHtml = `<p class="practice-feedback-compare"><span>你的选择：<strong>${esc(Array.from(checkedSet).join('、'))}</strong></span></p>`;
      }

      let solutionHtml = '';
      const hasAnswer = Boolean(a.answer && (Array.isArray(a.answer) ? a.answer.length : String(a.answer).trim()));
      const hasAnalysis = Boolean(a.analysis_html && String(a.analysis_html).trim());
      if (hasAnswer || hasAnalysis || a.revealed) {
        const ansText = hasAnswer ? normalizeAnswerKeys(a.answer).join('、') : '';
        solutionHtml = `<div class="challenge-solution">
          <h4>参考答案与解析</h4>
          ${ansText ? `<p class="challenge-answer-line">参考答案：<strong>${esc(ansText)}</strong></p>` : ''}
          ${hasAnalysis ? `<div class="question-content">${normalizeAssetHtml(a.analysis_html)}</div>` : '<p class="challenge-empty-note">已有参考答案，暂缺解析。</p>'}
        </div>`;
      } else if (allowAction('reveal')) {
        solutionHtml = `<div class="challenge-solution-trigger">
          <button type="button" class="secondary" data-ch-reveal${state.busy ? ' disabled' : ''}>查看参考答案与解析</button>
        </div>`;
      }

      const conf = a.confidence || 'unset';
      const confHtml = allowAction('confidence') ? `<div class="challenge-decision-block">
        <h4>把握程度 <small>仅作记录，不影响对错与错题本</small></h4>
        <div class="challenge-chip-row" role="group" aria-label="把握程度">
          <button type="button" class="challenge-toggle-chip" data-ch-confidence="unsure" aria-pressed="${conf === 'unsure' ? 'true' : 'false'}"${state.busy || state.readOnly ? ' disabled' : ''}>没把握</button>
          <button type="button" class="challenge-toggle-chip" data-ch-confidence="sure" aria-pressed="${conf === 'sure' ? 'true' : 'false'}"${state.busy || state.readOnly ? ' disabled' : ''}>有把握</button>
        </div>
      </div>` : '';

      const inBook = Boolean(a.in_book);
      const bookDec = a.book_decision || 'unset';
      const canRemove = Boolean(a.can_remove && a.entry_id && allowAction('remove'));
      let bookControls = '';
      if (inBook && (bookDec === 'already_present' || a.existing_wrong_id || !canRemove)) {
        const viewUrl = a.existing_wrong_id
          ? `${basePath}/app?original=wrong&id=${encodeURIComponent(a.existing_wrong_id)}&back=wrong`
          : `${basePath}/app?module=wrong`;
        bookControls = `<div class="challenge-book-state">
          <span class="challenge-pill is-in-book">${a.existing_wrong_id ? '已在原有错题本' : '已在错题本'}</span>
          <a class="button-link secondary" href="${esc(viewUrl)}">去错题本查看</a>
        </div>`;
      } else if (inBook && canRemove) {
        bookControls = `<div class="challenge-book-state">
          <span class="challenge-pill is-in-book">已主动加入错题本 · 由你自己安排复习</span>
          <a class="button-link secondary" href="${esc(basePath + '/app?module=wrong&filters=1&view=collected')}">去错题本查看</a>
          <button type="button" class="wrong-action-delete" data-ch-book="remove"${state.busy || state.readOnly ? ' disabled' : ''}>撤销本次加入</button>
        </div>`;
      } else if (allowAction('add') || allowAction('decline')) {
        bookControls = `<div class="challenge-book-state">
          ${allowAction('add') ? `<button type="button" data-ch-book="add"${state.busy || state.readOnly ? ' disabled' : ''}>加入错题本</button>` : ''}
          ${allowAction('decline') ? `<button type="button" class="secondary" data-ch-book="decline" aria-pressed="${bookDec === 'declined' ? 'true' : 'false'}"${state.busy || state.readOnly ? ' disabled' : ''}>${bookDec === 'declined' ? '已选暂不加入' : '暂不加入'}</button>` : ''}
        </div>`;
      }
      const bookHtml = bookControls ? `<div class="challenge-decision-block">
        <h4>错题本收录 <small>无论答对还是答错均由你自己选择，不改变本次结果与原复习队列</small></h4>
        ${bookControls}
      </div>` : '';

      const canAgain = a.novelty !== 'replay' && allowAction('again');
      lowerHtml = `
        <div class="practice-feedback ${outcomeCls} challenge-result" tabindex="-1" data-challenge-result>
          <div class="challenge-result-head">
            <p class="practice-feedback-title">${esc(outcomeTitle)}</p>
            <span class="challenge-pill ${ev.cls}">${esc(ev.label)}</span>
          </div>
          ${compareHtml}
          <p class="practice-feedback-note">${a.match === 'A' && a.evidence === 'independent' && a.novelty === 'fresh'
            ? '本次作答事实已保存，单次答对不自动点亮知识星图。'
            : '本次作答事实已保存；仅代表本次练习记录，不作为已掌握结论。'}</p>
        </div>
        ${solutionHtml}
        ${confHtml}
        ${bookHtml}
        <div class="challenge-actions">
          ${canAgain ? `<button type="button" data-ch-next="again"${state.busy || state.readOnly ? ' disabled' : ''}>再来一道</button>` : ''}
          <button type="button" class="secondary" data-ch-go-setup>换个知识点</button>
          <button type="button" class="secondary" data-ch-leave>${esc(state.returnLabel || '返回原页')}</button>
        </div>`;
    }

    return `<article class="challenge-card challenge-question-card">
      <header class="challenge-q-header">
        <h3 tabindex="-1" data-challenge-stem-heading>${esc(a.node || '新题挑战')} · ${esc(formatType(a.question_type))}</h3>
        ${renderMatchBadges(a)}
      </header>
      ${versionWarning}${diffNote}${imgAlert}
      <div class="question-content challenge-stem" data-challenge-stem>${normalizeAssetHtml(a.stem_html || '')}</div>
      <fieldset class="student-options">
        <legend>${a.question_type === 'multiple_choice' ? '选择你的答案（多选，须全部选对）' : '选择你的答案（单选）'}</legend>
        ${optionsHtml}
      </fieldset>
      ${lowerHtml}
    </article>`;
  }

  function renderExhaustedView() {
    const ex = state.exhausted || {};
    const choices = Array.isArray(ex.choices) ? ex.choices : [];
    const prevNote = ex.previous_state === 'seen'
      ? '已将该题标记为「见过」，以后不再作为新题推荐。'
      : ex.previous_state === 'skipped' ? '已跳过上一题（未计作答结果）。' : '';
    const diffChoices = choices.filter(c => CHOICE_COPY[c]?.group === 'difficulty');
    const matchChoices = choices.filter(c => CHOICE_COPY[c]?.group === 'match');
    const noveltyChoices = choices.filter(c => CHOICE_COPY[c]?.group === 'novelty');
    const otherChoices = choices.filter(c => CHOICE_COPY[c]?.group === 'other');

    const renderGroup = (title, items) => {
      if (!items.length) return '';
      return `<div class="challenge-relax-group">
        <h4>${esc(title)}</h4>
        <div class="challenge-relax-list">${items.map(code => {
          const info = CHOICE_COPY[code] || { label: code, desc: '' };
          const actionAttr = code === 'change_node' ? 'data-ch-go-setup' : `data-ch-relax="${esc(code)}"`;
          return `<div class="challenge-relax-item">
            <button type="button" class="secondary" ${actionAttr}${state.busy || state.readOnly ? ' disabled' : ''}>${esc(info.label)}</button>
            ${info.desc ? `<p>${esc(info.desc)}</p>` : ''}
          </div>`;
        }).join('')}</div>
      </div>`;
    };

    const emptyCopy = choices.length
      ? (ex.message || '当前条件下暂无更多新题，可按需明确选择放宽条件，或返回原页。')
      : (ex.message || '这个范围暂时没有合适的新题。可以换个知识点，或回到原题。');

    return `<div class="challenge-card challenge-exhausted">
      <h3 tabindex="-1" data-challenge-stem-heading>当前条件下暂无更多新题</h3>
      ${prevNote ? `<p class="challenge-notice">${esc(prevNote)}</p>` : ''}
      <p class="challenge-exhausted-msg">${esc(emptyCopy)}</p>
      <p class="challenge-field-hint">系统不会把你做过的旧题当作新题，也不会自动放宽条件；下面每项由你分别选择。</p>
      ${renderGroup('是否放宽难度范围', diffChoices)}
      ${renderGroup('是否允许同知识点的其他考法', matchChoices)}
      ${renderGroup('以前打开过但未作答的题（仅本轮有效）', noveltyChoices)}
      ${renderGroup('其他选择', otherChoices)}
      <div class="challenge-actions">
        ${!choices.includes('change_node') ? `<button type="button" class="secondary" data-ch-go-setup>改选知识点</button>` : ''}
        <button type="button" data-ch-leave>${esc(state.returnLabel || '返回原页')}</button>
      </div>
    </div>`;
  }

  function renderHistoryView() {
    const h = state.history;
    const nodes = state.options?.nodes || [];
    const available = h.items.filter(it => it.state !== 'withdrawn' && !it.version_withdrawn);
    const strictTransfer = available.filter(it => it.novelty === 'fresh' && it.match === 'A' && it.evidence === 'independent' && it.grading === 'machine');
    const sameNodeCount = available.filter(it => it.novelty === 'fresh' && ['B','C'].includes(it.match) && it.evidence === 'independent').length;
    const assistedOrReplayCount = available.filter(it => it.novelty !== 'fresh' || it.evidence !== 'independent').length;
    const transferLabel = strictTransfer.length
      ? strictTransfer.filter(x => x.outcome === 'correct').length + ' / ' + strictTransfer.length
      : '暂无这类记录';

    const listHtml = h.error
      ? `<div class="challenge-alert" role="alert"><p>历史加载失败：${esc(h.error.message)}</p><button type="button" class="secondary" data-ch-history-reload>重试</button></div>`
      : !h.loaded && h.loading
        ? `<p role="status">正在加载挑战历史…</p>`
        : !h.items.length
          ? `<p class="challenge-empty">暂无新题挑战作答记录。</p>`
          : `<ul class="challenge-item-list">${h.items.map(it => renderHistoryItemCard(it)).join('')}</ul>`;

    return `<div class="challenge-card">
      <h3>新题挑战历史</h3>
      <div class="challenge-evidence-stats" aria-label="记录分类摘要">
        <div><strong>${transferLabel}</strong><span>换情境独立答对</span></div>
        <div><strong>${sameNodeCount}</strong><span>同知识点练习</span></div>
        <div><strong>${assistedOrReplayCount}</strong><span>其他练习（含求助与重练）</span></div>
      </div>
      <p class="challenge-field-hint">统计包含下列已加载、题版仍有效的记录。换情境的题要考查同一关键判断；独立答对一次，仍需要继续练习。</p>
      <div class="challenge-filter-bar">
        <label>知识点<select data-ch-history-node><option value="">全部知识点</option>${nodes.map(n => `<option value="${esc(n.code)}"${n.code === h.nodeCode ? ' selected' : ''}>${esc(n.name)}</option>`).join('')}</select></label>
        <label>结果<select data-ch-history-outcome>
          <option value=""${!h.outcome ? ' selected' : ''}>全部结果</option>
          <option value="correct"${h.outcome === 'correct' ? ' selected' : ''}>本次答对</option>
          <option value="wrong"${h.outcome === 'wrong' ? ' selected' : ''}>本次答错</option>
        </select></label>
      </div>
      ${listHtml}
      ${h.nextCursor ? `<div class="challenge-actions"><button type="button" class="secondary" data-ch-history-more${h.loading ? ' disabled' : ''}>${h.loading ? '正在加载…' : '加载更多记录'}</button></div>` : ''}
    </div>`;
  }

  function renderHistoryItemCard(it) {
    const aid = it.attempt_id || it.id;
    const isWithdrawn = Boolean(it.version_withdrawn || it.state === 'withdrawn');
    const m = MATCH_INFO[it.match] || MATCH_INFO.C;
    const nov = NOVELTY_INFO[it.novelty] || NOVELTY_INFO.fresh;
    const ev = EVIDENCE_INFO[it.evidence] || EVIDENCE_INFO.unknown;
    const outcomeText = it.outcome === 'correct' ? '✓ 本次答对' : it.outcome === 'wrong' ? '✗ 本次答错' : isWithdrawn ? '已撤回' : '未提交';
    const outcomeCls = it.outcome === 'correct' ? 'is-correct' : it.outcome === 'wrong' ? 'is-wrong' : '';
    const confText = it.confidence === 'unsure' ? '没把握' : it.confidence === 'sure' ? '有把握' : '';
    const bookText = BOOK_LABELS[it.book_decision] || (it.in_book ? '已在错题本' : '未决定');
    const canRemove = Boolean(it.in_book && it.can_remove && it.entry_id && !isWithdrawn && !state.readOnly);
    const canAdd = !it.in_book && !isWithdrawn && (it.actions || []).includes('add') && !state.readOnly;
    return `<li class="challenge-list-card">
      <div class="challenge-list-head">
        <span class="challenge-pill ${outcomeCls}">${esc(outcomeText)}</span>
        ${isWithdrawn ? '' : `<span class="challenge-pill ${ev.cls}">${esc(ev.label)}</span>
        <span class="challenge-pill ${m.cls}">${esc(m.label)}</span>
        <span class="challenge-pill ${nov.cls}">${esc(nov.label)}</span>`}
        ${confText ? `<span class="challenge-pill">${esc(confText)}</span>` : ''}
        <span class="challenge-pill">${esc(bookText)}</span>
        ${it.submitted_at ? `<time>${esc(formatTime(it.submitted_at))}</time>` : ''}
      </div>
      <p class="challenge-list-title">${esc(it.node || it.node_name || it.node_code || '新题挑战')} · ${esc(formatType(it.question_type))} · ${esc(formatDifficulty(it.difficulty))}</p>
      ${isWithdrawn ? `<p class="challenge-notice is-warn">该版本暂不可查看（已撤回），仅保留本人作答事实与收录状态。</p>` : ''}
      ${isWithdrawn ? '' : `<div class="challenge-list-actions">
        <button type="button" class="secondary" data-ch-view-attempt="${esc(aid)}">查看原题与解析</button>
        ${canAdd ? `<button type="button" class="secondary" data-ch-history-book-add="${esc(aid)}">补加入错题本</button>` : ''}
        ${canRemove ? `<button type="button" class="wrong-action-delete" data-ch-history-book-remove="${esc(aid)}" data-entry-id="${esc(it.entry_id)}">撤销本次加入</button>` : ''}
        ${it.in_book ? `<a class="button-link secondary" href="${esc(basePath + '/app?module=wrong&filters=1&view=collected')}">去错题本查看</a>` : ''}
      </div>`}
    </li>`;
  }

  function renderCollectedCard(it, { compact = false } = {}) {
    const entryId = it.entry_id || it.id;
    const aid = it.attempt_id || it.source_attempt_id;
    const outcomeText = it.outcome === 'correct' ? '首次答对' : it.outcome === 'wrong' ? '首次答错' : '已作答';
    const outcomeCls = it.outcome === 'correct' ? 'is-correct' : 'is-wrong';
    const confText = it.confidence === 'unsure' ? '没把握' : it.confidence === 'sure' ? '有把握' : '';
    const stemPreview = it.stem_html ? `<div class="question-content challenge-book-stem">${normalizeAssetHtml(it.stem_html)}</div>`
      : it.stem ? `<p class="challenge-book-stem-text">${esc(it.stem)}</p>` : '';
    const withdrawn = it.state === 'withdrawn' || it.version_withdrawn;
    const versionBadge = it.is_historical_version || withdrawn
      ? `<span class="challenge-pill is-warn">${withdrawn ? '该版本暂不可查看' : '历史版本'}</span>` : '';
    return `<article class="student-wrong challenge-book-card${compact ? ' is-compact' : ''}" data-challenge-entry-id="${esc(entryId)}">
      <div class="student-wrong-head">
        <h3>${esc(it.node || it.node_name || '主动收录挑战题')} · ${esc(formatType(it.question_type))}</h3>
        <div class="challenge-meta-row">
          <span class="challenge-pill ${outcomeCls}">${esc(outcomeText)}</span>
          ${confText ? `<span class="challenge-pill">${esc(confText)}</span>` : ''}
          <span class="challenge-pill is-in-book">自己加入</span>
          ${it.difficulty ? `<span class="challenge-pill">${esc(formatDifficulty(it.difficulty))}</span>` : ''}
          ${versionBadge}
        </div>
      </div>
      <p class="challenge-book-note">这道题由你自己安排复习（不计入今日必做队列）${it.added_at || it.submitted_at ? ' · 收录于 ' + esc(formatTime(it.added_at || it.submitted_at)) : ''}</p>
      ${compact ? '' : stemPreview}
      <div class="student-wrong-actions challenge-book-actions">
        ${!withdrawn && !state.readOnly ? `<button type="button" data-ch-replay="${esc(entryId)}">遮答重练</button>` : ''}
        ${aid && !withdrawn ? `<button type="button" class="secondary" data-ch-view-attempt="${esc(aid)}">查看原题与解析</button>` : ''}
        ${aid && !withdrawn && !state.readOnly ? `<button type="button" class="wrong-action-delete" data-ch-book-remove-card="${esc(aid)}" data-entry-id="${esc(entryId)}" data-book-rev="${esc(it.book_revision ?? 0)}">移出主动收录</button>` : ''}
      </div>
    </article>`;
  }

  function renderBookTabView() {
    const b = state.book;
    const body = b.error
      ? `<div class="challenge-alert" role="alert"><p>主动收录加载失败：${esc(b.error.message)}</p><button type="button" class="secondary" data-ch-book-reload>重试</button></div>`
      : !b.loaded && b.loading
        ? `<p role="status">正在加载我主动加入的题目…</p>`
        : !b.items.length
          ? `<p class="challenge-empty">你还没有主动加入的新题挑战题目。完成任意挑战后（无论答对还是答错），都可以自选加入。</p>`
          : `<div class="challenge-book-list">${b.items.map(it => renderCollectedCard(it)).join('')}</div>`;
    return `<div class="challenge-card">
      <h3>我主动加入的挑战题</h3>
      <p class="challenge-field-hint">这里仅显示你在新题挑战中主动收录的题目，由你自己安排复习，不影响原有考试错题与每日必做数量。</p>
      ${body}
      ${b.nextCursor ? `<div class="challenge-actions"><button type="button" class="secondary" data-ch-book-more${b.loading ? ' disabled' : ''}>${b.loading ? '正在加载…' : '加载更多'}</button></div>` : ''}
    </div>`;
  }

  const CHALLENGE_TRIAL_NOTICE_HTML =
    '<p class="trial-notice trial-notice-challenge" data-trial-notice="challenge">' +
    '<span class="trial-badge">试行版</span>' +
    '<span class="trial-notice-sep">：</span>' +
    '<span class="trial-notice-text">新功能刚上线，可能还不稳定，如遇异常欢迎反馈。</span>' +
    '</p>';

  function renderChallenge(focusTarget) {
    if (!state.active || !state.hostEl) return;
    const host = state.hostEl;
    const tabs = [
      { id: 'setup', label: '开始选题' },
      ...(state.attempt ? [{ id: 'attempt', label: '当前题目' }] : []),
      { id: 'history', label: '挑战历史' },
      { id: 'book', label: '我主动加入' },
    ];
    let body = '';
    if (state.tab === 'attempt') body = renderAttemptView();
    else if (state.tab === 'exhausted') body = renderExhaustedView();
    else if (state.tab === 'history') body = renderHistoryView();
    else if (state.tab === 'book') body = renderBookTabView();
    else body = renderSetupView();

    host.innerHTML = `
      <header class="challenge-topbar">
        <div class="challenge-topbar-left">
          <button type="button" class="secondary challenge-back-btn" data-ch-leave>← ${esc(state.returnLabel || '返回')}</button>
          <h2>新题挑战</h2>
        </div>
        <div class="challenge-subtabs" role="tablist" aria-label="新题挑战分区">
          ${tabs.map(t => `<button type="button" role="tab" aria-selected="${state.tab === t.id ? 'true' : 'false'}" data-ch-tab="${esc(t.id)}">${esc(t.label)}</button>`).join('')}
        </div>
      </header>
      ${state.enabled ? CHALLENGE_TRIAL_NOTICE_HTML : ''}
      ${renderErrorBanner()}
      <p class="challenge-status-line" role="status" aria-live="polite">${esc(state.statusText)}</p>
      ${body}`;

    window.HSPRenderQuestionMath?.(host);
    attachImageMonitors(host);

    if (focusTarget === 'stem') {
      host.querySelector('[data-challenge-stem-heading]')?.focus({ preventScroll: false });
    } else if (focusTarget === 'result') {
      host.querySelector('[data-challenge-result]')?.focus({ preventScroll: false });
    }
  }

  function syncImageAlertDom(host) {
    const slot = host?.querySelector('[data-ch-img-alert-slot]');
    if (slot) {
      slot.innerHTML = state.brokenImageCount > 0
        ? `<div class="challenge-alert" role="alert"><p>题图没有加载完整，请重试加载或换一道题。</p><div class="challenge-alert-actions"><button type="button" class="secondary" data-ch-retry-images>重试加载题图</button><button type="button" class="secondary" data-ch-next="skip">跳过换一道</button></div></div>`
        : '';
    }
    const submitBtn = host?.querySelector('[data-ch-submit]');
    if (submitBtn) {
      submitBtn.disabled = Boolean(state.busy || state.readOnly || state.brokenImageCount > 0);
    }
    if (state.brokenImageCount === 0) {
      const statusEl = host?.querySelector('.challenge-status-line');
      if (statusEl && statusEl.textContent === '正在重新加载题图…') statusEl.textContent = '';
    }
  }

  function attachImageMonitors(host) {
    if (state.tab !== 'attempt' || !state.attempt || state.attempt.state !== 'open') return;
    const imgs = Array.from(host.querySelectorAll('[data-challenge-stem] img, .student-options img'));
    if (!imgs.length) return;
    const updateBroken = () => {
      state.brokenImageCount = imgs.filter(img => img.dataset.chBroken === '1' || (img.complete && img.naturalWidth === 0)).length;
      syncImageAlertDom(host);
    };
    imgs.forEach(img => {
      if (img.dataset.chImgBound === '1') return;
      img.dataset.chImgBound = '1';
      img.addEventListener('error', () => { img.dataset.chBroken = '1'; updateBroken(); });
      img.addEventListener('load', () => { delete img.dataset.chBroken; updateBroken(); });
    });
    updateBroken();
  }

  function retryBrokenImages() {
    if (!state.hostEl) return;
    const imgs = Array.from(state.hostEl.querySelectorAll('[data-challenge-stem] img, .student-options img'));
    let retried = 0;
    imgs.forEach(img => {
      if (img.dataset.chBroken === '1' || (img.complete && img.naturalWidth === 0)) {
        delete img.dataset.chBroken;
        const u = new URL(img.getAttribute('src'), location.href);
        u.searchParams.set('_r', String(Date.now()));
        img.src = u.pathname + u.search;
        retried++;
      }
    });
    if (retried > 0) {
      const statusEl = state.hostEl.querySelector('.challenge-status-line');
      if (statusEl) statusEl.textContent = '正在重新加载题图…';
    }
  }

  // Event delegation for Challenge workspace
  document.addEventListener('change', e => {
    if (!state.hostEl || !state.hostEl.contains(e.target)) return;
    if (e.target.matches('[data-ch-node-select]')) {
      state.nodeCode = e.target.value;
      state.allow = [];
      clearRequestId('next');
    } else if (e.target.matches('input[name="challenge_node"]')) {
      state.nodeCode = e.target.value;
      state.allow = [];
      clearRequestId('next');
    } else if (e.target.matches('[data-ch-diff-select]')) {
      state.difficulty = e.target.value;
      state.allow = [];
      clearRequestId('next');
    } else if (e.target.matches('[data-challenge-option],[data-challenge-used-help]') && state.attempt?.attempt_id) {
      saveDraft(state.attempt.attempt_id, {
        options: getCheckedOptions(),
        used_help: Boolean(state.hostEl.querySelector('[data-challenge-used-help]')?.checked),
      });
      clearRequestId('submit');
    } else if (e.target.matches('[data-ch-history-node]')) {
      state.history.nodeCode = e.target.value;
      fetchHistory({ append: false });
    } else if (e.target.matches('[data-ch-history-outcome]')) {
      state.history.outcome = e.target.value;
      fetchHistory({ append: false });
    }
  });

  // Keyboard navigation for challenge subtabs (ARIA tablist)
  document.addEventListener('keydown', e => {
    if (!state.hostEl || !state.hostEl.contains(e.target)) return;
    if (!e.target.matches('[data-ch-tab]')) return;
    const tabs = Array.from(state.hostEl.querySelectorAll('[data-ch-tab]'));
    const i = tabs.indexOf(e.target), n = tabs.length;
    if (i < 0 || n < 2) return;
    const to = { ArrowLeft: (i + n - 1) % n, ArrowRight: (i + 1) % n, Home: 0, End: n - 1 }[e.key];
    if (to !== undefined) {
      e.preventDefault();
      tabs[to].click();
      state.hostEl.querySelectorAll('[data-ch-tab]')[to]?.focus();
    }
  });

  document.addEventListener('click', async e => {
    // Global challenge action buttons (can appear inside challenge host, wrong book, or history embed)
    const replayBtn = e.target.closest('[data-ch-replay]');
    if (replayBtn) {
      e.preventDefault();
      await replayEntry(replayBtn.dataset.chReplay, { returnUrl: location.href, returnLabel: '返回错题本' });
      return;
    }
    const viewBtn = e.target.closest('[data-ch-view-attempt]');
    if (viewBtn) {
      e.preventDefault();
      if (!state.active) {
        state.returnUrl = safeReturnUrl(location.href);
        state.returnLabel = '返回原页';
      }
      await loadAttempt(viewBtn.dataset.chViewAttempt, { focusTarget: 'stem' });
      return;
    }
    const removeCardBtn = e.target.closest('[data-ch-book-remove-card]');
    if (removeCardBtn) {
      e.preventDefault();
      const aid = removeCardBtn.dataset.chBookRemoveCard;
      const eid = removeCardBtn.dataset.entryId;
      const rev = Number(removeCardBtn.dataset.bookRev || 0);
      await bookActionForAttempt({ attempt_id: aid, entry_id: eid, book_revision: rev }, 'remove', {
        entryId: eid,
        onUpdated: () => {
          state.book.items = state.book.items.filter(x => (x.entry_id || x.id) !== eid);
          state.book.total = Math.max(0, (state.book.total || 1) - 1);
          const ctx = state.wrongBookCtx;
          const fromWrongBook = ctx?.wrongResults.contains(removeCardBtn);
          removeCardBtn.closest('.challenge-book-card')?.remove();
          refreshWrongBookCollectedCount();
          if (fromWrongBook && ctx?.collection && ctx.view === 'collected') {
            ctx.collection.initialTotal = state.book.total;
            loadCollectedPage(ctx, null).catch(() => ctx.loadWrongPage?.(1, {view: 'collected', pushHistory: false}));
          }
        },
      });
      return;
    }

    if (!state.hostEl || !state.hostEl.contains(e.target)) return;
    const leave = e.target.closest('[data-ch-leave]');
    if (leave) { e.preventDefault(); leaveChallenge(); return; }
    const tabBtn = e.target.closest('[data-ch-tab]');
    if (tabBtn) {
      e.preventDefault();
      const nextTab = tabBtn.dataset.chTab;
      state.tab = nextTab;
      state.error = null;
      state.statusText = '';
      syncHash(true);
      renderChallenge();
      if (nextTab === 'history' && !state.history.loaded) fetchHistory({ append: false });
      if (nextTab === 'book' && !state.book.loaded) fetchBook({ append: false });
      return;
    }
    const resume = e.target.closest('[data-ch-resume]');
    if (resume) { e.preventDefault(); await loadAttempt(resume.dataset.chResume); return; }
    const refreshAttempt = e.target.closest('[data-ch-refresh-attempt]');
    if (refreshAttempt) { e.preventDefault(); await loadAttempt(refreshAttempt.dataset.chRefreshAttempt); return; }
    const startBtn = e.target.closest('[data-ch-start]');
    if (startBtn) { e.preventDefault(); await startChallenge(); return; }
    const switchAuto = e.target.closest('[data-ch-switch-autonomous]');
    if (switchAuto) {
      e.preventDefault();
      state.entry = 'node';
      state.from = null;
      state.sourceNodes = null;
      state.sourceNotice = '';
      state.difficulty = 'any';
      state.allow = [];
      state.nodeCode = state.options?.nodes?.[0]?.code || '';
      clearRequestId('next');
      renderChallenge();
      return;
    }
    const submitBtn = e.target.closest('[data-ch-submit]');
    if (submitBtn) { e.preventDefault(); await submitAttempt(); return; }
    const nextBtn = e.target.closest('[data-ch-next]');
    if (nextBtn) { e.preventDefault(); await nextAction(nextBtn.dataset.chNext); return; }
    const relaxBtn = e.target.closest('[data-ch-relax]');
    if (relaxBtn) { e.preventDefault(); await nextAction('relax', relaxBtn.dataset.chRelax); return; }
    const revealBtn = e.target.closest('[data-ch-reveal]');
    if (revealBtn) { e.preventDefault(); await revealAttempt({ auto: false }); return; }
    const confBtn = e.target.closest('[data-ch-confidence]');
    if (confBtn) { e.preventDefault(); await setConfidence(confBtn.dataset.chConfidence); return; }
    const bookBtn = e.target.closest('[data-ch-book]');
    if (bookBtn && state.attempt) { e.preventDefault(); await bookActionForAttempt(state.attempt, bookBtn.dataset.chBook); return; }
    const retryBtn = e.target.closest('[data-ch-retry]');
    if (retryBtn && state.error?.retryFn) { e.preventDefault(); const fn = state.error.retryFn; state.error = null; await fn(); return; }
    const retryImg = e.target.closest('[data-ch-retry-images]');
    if (retryImg) { e.preventDefault(); retryBrokenImages(); return; }
    const goSetup = e.target.closest('[data-ch-go-setup]');
    if (goSetup) {
      e.preventDefault();
      state.tab = 'setup';
      state.error = null;
      state.exhausted = null;
      state.allow = [];
      state.statusText = '';
      syncHash(true);
      renderChallenge();
      return;
    }
    const histMore = e.target.closest('[data-ch-history-more]');
    if (histMore) { e.preventDefault(); await fetchHistory({ append: true }); return; }
    const histReload = e.target.closest('[data-ch-history-reload]');
    if (histReload) { e.preventDefault(); await fetchHistory({ append: false }); return; }
    const bookMore = e.target.closest('[data-ch-book-more]');
    if (bookMore) { e.preventDefault(); await fetchBook({ append: true }); return; }
    const bookReload = e.target.closest('[data-ch-book-reload]');
    if (bookReload) { e.preventDefault(); await fetchBook({ append: false }); return; }
    const histAdd = e.target.closest('[data-ch-history-book-add]');
    if (histAdd) {
      e.preventDefault();
      const item = state.history.items.find(x => (x.attempt_id || x.id) === histAdd.dataset.chHistoryBookAdd);
      if (item) {
        await bookActionForAttempt(Object.assign({ attempt_id: item.attempt_id || item.id }, item), 'add', {
          onUpdated: merged => { Object.assign(item, merged); renderChallenge(); },
        });
      }
      return;
    }
    const histRem = e.target.closest('[data-ch-history-book-remove]');
    if (histRem) {
      e.preventDefault();
      const item = state.history.items.find(x => (x.attempt_id || x.id) === histRem.dataset.chHistoryBookRemove);
      if (item) {
        await bookActionForAttempt(Object.assign({ attempt_id: item.attempt_id || item.id }, item), 'remove', {
          entryId: histRem.dataset.entryId,
          onUpdated: merged => { Object.assign(item, merged); renderChallenge(); },
        });
      }
    }
  });

  // --- Integration with existing student workspace pages ---
  function injectNavAndStaticEntries() {
    if (!state.enabled || !workspace) return;
    const nav = workspace.querySelector('.student-module-nav');
    if (nav && !nav.querySelector('[data-challenge-nav]')) {
      const a = document.createElement('a');
      a.href = '#challenge';
      a.dataset.challengeNav = '1';
      a.textContent = '新题挑战';
      a.addEventListener('click', e => {
        if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
        e.preventDefault();
        openAutonomous({ returnUrl: '', returnLabel: '返回' });
      });
      nav.append(a);
    }

    // Bank page entry
    const bankToolbar = workspace.querySelector('.student-bank-toolbar');
    if (bankToolbar && !bankToolbar.querySelector('[data-challenge-entry="bank"]')) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'challenge-entry-btn';
      btn.dataset.challengeEntry = 'bank';
      btn.textContent = '新题挑战';
      btn.addEventListener('click', () => {
        const q = new URLSearchParams(location.search);
        const kParam = q.get('knowledge') || '';
        let matchedCode = '';
        try {
          const codes = JSON.parse(document.querySelector('[data-campus-parent]')?.dataset.codes || '{}');
          const mapped = codes[kParam] || kParam;
          if ((state.options?.nodes || []).some(n => n.code === mapped)) matchedCode = mapped;
        } catch {}
        openAutonomous({ nodeCode: matchedCode, returnUrl: location.href, returnLabel: '返回题库' });
      });
      bankToolbar.append(btn);
    }

    // Today empty state entry
    const dailyEmpty = workspace.querySelector('.daily-empty');
    if (dailyEmpty && !workspace.querySelector('[data-challenge-entry="today-empty"]')) {
      const aside = document.createElement('div');
      aside.className = 'challenge-today-empty';
      aside.dataset.challengeEntry = 'today-empty';
      aside.innerHTML = `<p>今天没有到期错题？可以选一个知识点，直接挑战一道已入库新题（不改变原有复习计划）。</p><button type="button" data-ch-open-today>选个知识点，练一道</button>${CHALLENGE_TRIAL_NOTICE_HTML}`;
      aside.querySelector('[data-ch-open-today]').addEventListener('click', () => {
        openAutonomous({ returnUrl: location.href, returnLabel: '返回今日任务' });
      });
      dailyEmpty.after(aside);
    }

    // History page embedded section
    const historyList = workspace.querySelector('.student-history-list');
    if (historyList && !workspace.querySelector('.challenge-history-embed')) {
      const sec = document.createElement('section');
      sec.className = 'challenge-history-embed';
      sec.innerHTML = `<div class="challenge-embed-head"><h3>新题挑战记录</h3><button type="button" class="secondary" data-ch-open-history>查看全部与补加入</button></div><div data-ch-embed-body><p role="status">正在加载新题挑战记录…</p></div>`;
      sec.querySelector('[data-ch-open-history]').addEventListener('click', () => {
        state.tab = 'history';
        state.returnUrl = safeReturnUrl(location.href);
        state.returnLabel = '返回历史测试';
        showChallengeSurface(true);
        fetchHistory({ append: false });
      });
      historyList.after(sec);
      apiCall('GET', 'history').then(res => {
        const items = (res.items || []).slice(0, 5);
        const box = sec.querySelector('[data-ch-embed-body]');
        if (!box) return;
        box.innerHTML = items.length
          ? `<ul class="challenge-item-list">${items.map(renderHistoryItemCard).join('')}</ul>`
          : `<p class="challenge-empty">暂无新题挑战记录。</p>`;
      }).catch(() => { sec.remove(); });
    }
  }

  function attachCorrectionEntry(article, formEl, submitResp, nextLink) {
    if (!state.probed && readyPromise) {
      readyPromise.then(() => attachCorrectionEntry(article, formEl, submitResp, nextLink));
      return;
    }
    if (!state.enabled || state.readOnly || !article || !submitResp) return;
    article.querySelector('.challenge-correction-box')?.remove();
    const box = document.createElement('div');
    box.className = 'challenge-correction-box';
    box.dataset.challengeEntry = 'correction';
    const nextHref = nextLink?.getAttribute('href') || location.href;
    const isPending = submitResp.outcome === 'pending';

    // Gather saved correction references from backend response
    const refs = [];
    if (!isPending && submitResp.correction && submitResp.correction.kind && submitResp.correction.id) {
      refs.push(submitResp.correction);
    }
    if (Array.isArray(submitResp.parts)) {
      submitResp.parts.forEach(part => {
        if ((part.outcome === 'correct' || part.outcome === 'wrong') && part.correction && part.correction.kind && part.correction.id) {
          refs.push(Object.assign({ label: part.label || '' }, part.correction));
        }
      });
    }
    if (!isPending && !refs.length && Array.isArray(submitResp.corrections)) {
      submitResp.corrections.forEach(c => { if (c && c.kind && c.id) refs.push(c); });
    }

    if (!refs.length) {
      // Unsaved / pending / withdrawn source: only allow autonomous node selection (A02)
      box.innerHTML = `<p>想再练一道巩固吗？这道题的订正记录暂时无法直接匹配新题，可以自己选一个知识点来练。</p><button type="button" class="secondary" data-ch-corr-auto>自己选知识点练一道</button>${CHALLENGE_TRIAL_NOTICE_HTML}`;
      box.querySelector('[data-ch-corr-auto]').addEventListener('click', () => {
        openAutonomous({ returnUrl: nextHref, returnLabel: '继续刚才的复习' });
      });
    } else if (refs.length === 1) {
      box.innerHTML = `<p>原题订正已保存，要不要换一道同知识点的新题检验一下？</p><button type="button" class="secondary" data-ch-corr-start>换道新题试试</button>${CHALLENGE_TRIAL_NOTICE_HTML}`;
      box.querySelector('[data-ch-corr-start]').addEventListener('click', () => {
        openFromCorrection(refs[0], { returnUrl: nextHref, returnLabel: '继续刚才的复习' });
      });
    } else {
      box.innerHTML = `<p>原题订正已保存，选择要检验的小问换道新题试试：</p><div class="challenge-corr-parts">${refs.map((r, idx) => `<button type="button" class="secondary" data-ch-corr-idx="${idx}">换道新题 · ${esc(r.label || ('小问 ' + (idx + 1)))}</button>`).join('')}</div>${CHALLENGE_TRIAL_NOTICE_HTML}`;
      box.querySelectorAll('[data-ch-corr-idx]').forEach(btn => {
        btn.addEventListener('click', () => {
          const ref = refs[Number(btn.dataset.chCorrIdx)];
          openFromCorrection(ref, { returnUrl: nextHref, returnLabel: '继续刚才的复习' });
        });
      });
    }
    if (nextLink && nextLink.parentElement) nextLink.after(box);
    else article.append(box);
  }

  // --- Wrong Book Integration (collected tab, all-view block, default drawer) ---
  function refreshWrongBookCollectedCount() {
    const count = typeof state.book.total === 'number' ? state.book.total : state.book.items.length;
    document.querySelectorAll('[data-challenge-collected-count]').forEach(el => {
      el.textContent = String(count);
    });
  }

  function ensureCollectedTab(wrongResults, view, count) {
    const tablist = wrongResults.querySelector('.student-wrong-view-tabs');
    if (!tablist) return;
    let tab = tablist.querySelector('[data-wrong-view="collected"]');
    if (!tab) {
      tab = document.createElement('a');
      tab.href = 'app?module=wrong&filters=1&view=collected';
      tab.dataset.wrongView = 'collected';
      tab.setAttribute('role', 'tab');
      tab.setAttribute('aria-selected', view === 'collected' ? 'true' : 'false');
      tab.innerHTML = `我主动加入 (<span data-challenge-collected-count>${count}</span>)`;
      tablist.append(tab);
    } else {
      tab.setAttribute('aria-selected', view === 'collected' ? 'true' : 'false');
    }
  }

  function renderCollectedSectionHtml(items, nextCursor, { showFilters = false, total = null } = {}) {
    const nodes = state.options?.nodes || [];
    const f = state.collectedFilters;
    const filterBar = showFilters ? `<div class="challenge-filter-bar" data-ch-collected-filters>
      <label>知识点<select data-ch-cf="node"><option value="">全部</option>${nodes.map(n => `<option value="${esc(n.code)}"${f.node === n.code ? ' selected' : ''}>${esc(n.name)}</option>`).join('')}</select></label>
      <label>题型<select data-ch-cf="type"><option value="">全部</option><option value="single_choice"${f.type === 'single_choice' ? ' selected' : ''}>单选题</option><option value="multiple_choice"${f.type === 'multiple_choice' ? ' selected' : ''}>多选题</option></select></label>
      <label>难度<select data-ch-cf="difficulty"><option value="">全部</option>${['easy','basic','consolidate','advanced','challenge','unrated'].map(d => `<option value="${d}"${f.difficulty === d ? ' selected' : ''}>${esc(formatDifficulty(d))}</option>`).join('')}</select></label>
      <label>首次结果<select data-ch-cf="outcome"><option value="">全部</option><option value="correct"${f.outcome === 'correct' ? ' selected' : ''}>首次答对</option><option value="wrong"${f.outcome === 'wrong' ? ' selected' : ''}>首次答错</option></select></label>
    </div>` : '';
    const countLabel = typeof total === 'number' ? total : items.length;
    const cards = items.length
      ? items.map(it => renderCollectedCard(it)).join('')
      : `<p class="student-wrong-empty">当前筛选下没有我主动加入的挑战题。</p>`;
    const moreBtn = nextCursor
      ? `<div class="challenge-actions"><button type="button" class="secondary" data-ch-wrong-book-more="${esc(nextCursor)}">加载更多主动收录</button></div>`
      : '';
    return `<section class="challenge-wrong-section" aria-label="我主动加入的挑战题">
      <div class="challenge-embed-head"><h3>我主动加入的挑战题（${countLabel} 道）</h3><span class="challenge-field-hint">由你自己安排复习，不计入今日必做</span></div>
      ${filterBar}
      <div class="challenge-book-list">${cards}</div>
      ${moreBtn}
    </section>`;
  }

  async function enhanceWrongBook(ctx) {
    if (!state.enabled || !ctx || !ctx.wrongResults) return;
    state.wrongBookCtx = ctx;
    const { wrongResults, view, payload, wrongFilters } = ctx;
    wrongResults.closest('.student-library-layout')?.classList.toggle('has-challenge-collection', view === 'collected');
    const oldFilters = wrongFilters?.closest('.student-filter-sidebar');
    if (oldFilters) oldFilters.hidden = view === 'collected';
    let items = Array.isArray(payload?.challenge_items) ? payload.challenge_items : null;
    let nextCursor = payload?.challenge_next_cursor || null;
    let total = typeof payload?.challenge_total === 'number' ? payload.challenge_total : null;

    if (items !== null) {
      state.book.items = items;
      state.book.nextCursor = nextCursor;
      state.book.total = total !== null ? total : items.length;
      state.book.loaded = true;
    } else if (!state.book.loaded) {
      await fetchBook({ append: false });
      items = state.book.items;
      nextCursor = state.book.nextCursor;
      total = state.book.total;
    } else {
      items = state.book.items;
      nextCursor = state.book.nextCursor;
      total = state.book.total;
    }

    if (state.wrongBookCtx !== ctx) return;
    ctx.collection = {items, nextCursor, total: total ?? items.length, initialTotal: total ?? items.length};
    state.collectedFilters = {node: '', type: '', difficulty: '', outcome: ''};
    ensureCollectedTab(wrongResults, view, ctx.collection.total);
    wrongResults.querySelector('.challenge-book-drawer')?.remove();
    wrongResults.querySelector('.challenge-wrong-section')?.remove();

    if (view === 'collected') {
      Array.from(wrongResults.children).forEach(ch => {
        if (!ch.matches('.student-wrong-toolbar')) ch.remove();
      });
      wrongResults.querySelector('.student-page-size')?.remove();
      wrongResults.querySelectorAll('[data-wrong-view]').forEach(tab => {
        tab.setAttribute('aria-selected', String(tab.dataset.wrongView === 'collected'));
      });
      syncCollectedSummary(wrongResults, ctx.collection.total, ctx.collection.initialTotal);
      const wrap = document.createElement('div');
      wrap.innerHTML = renderCollectedSectionHtml(items, nextCursor, { showFilters: true, total });
      const toolbar = wrongResults.querySelector('.student-wrong-toolbar');
      if (toolbar) toolbar.after(wrap.firstElementChild);
      else wrongResults.append(wrap.firstElementChild);
      window.HSPRenderQuestionMath?.(wrongResults);
    } else if (view === 'all') {
      if (items.length) {
        const wrap = document.createElement('div');
        wrap.innerHTML = renderCollectedSectionHtml(items, nextCursor, { showFilters: false, total });
        wrongResults.append(wrap.firstElementChild);
        window.HSPRenderQuestionMath?.(wrongResults);
      }
    } else if (view === 'unmastered' && items.length) {
      const drawer = document.createElement('details');
      drawer.className = 'challenge-book-drawer';
      drawer.innerHTML = `<summary>我主动加入的挑战题（<span data-challenge-collected-count>${total ?? items.length}</span> 道）· 由你自己安排复习</summary>
        <div class="challenge-book-drawer-body">
          ${items.slice(0, 5).map(it => renderCollectedCard(it, { compact: true })).join('')}
          <p><a href="app?module=wrong&amp;filters=1&amp;view=collected" data-wrong-view="collected">在「我主动加入」中查看全部与筛选 →</a></p>
        </div>`;
      const toolbar = wrongResults.querySelector('.student-wrong-toolbar');
      if (toolbar) toolbar.after(drawer);
      else wrongResults.prepend(drawer);
    }
  }

  async function renderCollectedWrongBookFallback({ wrongResults, wrongFilters, loadWrongPage, pushHistory, scrollTop }) {
    if (!state.enabled || !wrongResults) return;
    await fetchBook({ append: false });
    if (!state.enabled || state.book.error) return;
    const {items, total, nextCursor} = state.book;
    await enhanceWrongBook({wrongResults, wrongFilters, loadWrongPage, view: 'collected',
      payload: {challenge_items: items, challenge_total: total, challenge_next_cursor: nextCursor}});
    const nextUrl = new URL(location.href);
    nextUrl.searchParams.set('module', 'wrong');
    nextUrl.searchParams.set('filters', '1');
    nextUrl.searchParams.set('view', 'collected');
    if (pushHistory && nextUrl.href !== location.href) history.pushState({ wrongPage: 1, wrongView: 'collected' }, '', nextUrl.toString());
    if (scrollTop) wrongResults.scrollIntoView({ block: 'start' });
  }

  function syncCollectedSummary(wrongResults, total, initialTotal) {
    const summary = wrongResults.querySelector('.student-wrong-summary');
    if (!summary) return;
    const count = Object.values(state.collectedFilters).some(Boolean) ? total + ' / ' + initialTotal : total;
    summary.classList.remove('compact');
    summary.textContent = `我主动加入 ${count} 题（由你自己安排复习，不计入原有待复习队列）`;
  }

  async function loadCollectedPage(ctx, cursor, focusField) {
    const page = ctx.collection;
    const section = ctx.wrongResults.querySelector('.challenge-wrong-section');
    if (!page || !section) return;
    const request = Symbol();
    ctx.request = request;
    const query = new URLSearchParams();
    if (cursor) query.set('cursor', cursor);
    if (ctx.view === 'collected') {
      const fields = { node: 'node_code', type: 'question_type', difficulty: 'difficulty', outcome: 'outcome' };
      Object.entries(state.collectedFilters).forEach(([name, value]) => {
        if (value) query.set(fields[name], value);
      });
    }
    section.setAttribute('aria-busy','true');
    try {
      const result = await apiCall('GET', 'book?' + query.toString());
      if (state.wrongBookCtx !== ctx || ctx.request !== request || !section.isConnected) return;
      page.items = cursor ? page.items.concat(result.items) : result.items;
      page.nextCursor = result.next_cursor;
      page.total = result.total;
      const wrap = document.createElement('div');
      wrap.innerHTML = renderCollectedSectionHtml(page.items, page.nextCursor, {showFilters: ctx.view === 'collected', total: page.total});
      section.replaceWith(wrap.firstElementChild);
      if (ctx.view === 'collected') syncCollectedSummary(ctx.wrongResults,page.total,page.initialTotal);
      window.HSPRenderQuestionMath?.(ctx.wrongResults);
      if (focusField) ctx.wrongResults.querySelector('[data-ch-cf="' + focusField + '"]')?.focus();
    } finally {
      if (ctx.request === request) section.removeAttribute('aria-busy');
    }
  }

  document.addEventListener('change', async e => {
    const select = e.target.closest('[data-ch-cf]');
    const ctx = state.wrongBookCtx;
    if (!select || !ctx) return;
    const field = select.dataset.chCf;
    state.collectedFilters[field] = select.value;
    try {
      await loadCollectedPage(ctx, null, field);
    } catch (error) {
      if (select.isConnected) {
        const summary = ctx.wrongResults.querySelector('.student-wrong-summary');
        if (summary) summary.textContent = error.message || '筛选失败，请重试。';
      }
    }
  });
  // Keyboard navigation for challenge subtabs (ARIA tablist)
  document.addEventListener('keydown', e => {
    if (!state.hostEl || !state.hostEl.contains(e.target)) return;
    if (!e.target.matches('[data-ch-tab]')) return;
    const tabs = Array.from(state.hostEl.querySelectorAll('[data-ch-tab]'));
    const i = tabs.indexOf(e.target), n = tabs.length;
    if (i < 0 || n < 2) return;
    const to = { ArrowLeft: (i + n - 1) % n, ArrowRight: (i + 1) % n, Home: 0, End: n - 1 }[e.key];
    if (to !== undefined) {
      e.preventDefault();
      tabs[to].click();
      state.hostEl.querySelectorAll('[data-ch-tab]')[to]?.focus();
    }
  });

  document.addEventListener('click', async e => {
    const more = e.target.closest('[data-ch-wrong-book-more]');
    if (!more || !state.wrongBookCtx) return;
    e.preventDefault();
    more.disabled = true;
    more.textContent = '正在加载…';
    try {
      await loadCollectedPage(state.wrongBookCtx, more.dataset.chWrongBookMore);
    } catch (err) {
      more.disabled = false;
      more.textContent = '重试加载更多';
    }
  });

  // --- Hash routing & initial boot ---
  async function handleHashRoute() {
    if (serverMount) {
      const preAttempt = serverMount.dataset.challenge || '';
      if (preAttempt) await loadAttempt(preAttempt);
      else showChallengeSurface(false);
      return;
    }
    if (!location.hash.startsWith('#challenge')) {
      if (state.active) hideChallengeSurface();
      return;
    }
    const qs = location.hash.includes('?') ? location.hash.slice(location.hash.indexOf('?') + 1) : '';
    const q = new URLSearchParams(qs);
    const returnUrl = safeReturnUrl(q.get('back'));
    state.returnUrl = returnUrl;
    state.returnLabel = returnUrl && q.get('entry') === 'correction' ? '继续刚才的复习' : '';
    if (!state.enabled) {
      state.tab = 'setup';
      showChallengeSurface(false);
      return;
    }
    if (q.get('attempt')) {
      if (q.get('entry') === 'correction' && q.get('kind') && q.get('id')) {
        state.entry = 'correction';
        state.from = {kind: q.get('kind'),id: q.get('id')};
      }
      await loadAttempt(q.get('attempt'));
    } else if (q.get('entry') === 'correction' && q.get('kind') && q.get('id')) {
      await openFromCorrection({ kind: q.get('kind'), id: q.get('id') }, { returnUrl });
    } else if (q.get('tab') === 'history') {
      state.tab = 'history';
      showChallengeSurface(false);
      await fetchHistory({ append: false });
    } else if (q.get('tab') === 'book') {
      state.tab = 'book';
      showChallengeSurface(false);
      await fetchBook({ append: false });
    } else {
      await openAutonomous({ nodeCode: q.get('node') || '' });
    }
  }
  window.addEventListener('hashchange', handleHashRoute);
  window.addEventListener('pageshow', event => {
    if (event.persisted && (state.active || state.book.loaded)) location.reload();
  });

  async function init() {
    try {
      const res = await probeOptions();
      state.probed = true;
      state.enabled = Boolean(res && res.enabled);
      state.readOnly = Boolean(res && (res.read_only || res.mode === 'read_only'));
      state.options = res || null;
      if (state.enabled && res.nodes?.length && !state.nodeCode) {
        state.nodeCode = res.nodes[0].code;
      }
    } catch (err) {
      state.probed = true;
      state.enabled = false;
      state.disabledCode = err.code || 'disabled';
    }
    window.dispatchEvent(new CustomEvent('hsp-challenge-ready', {
      detail: { enabled: state.enabled, readOnly: state.readOnly, nodes: state.options?.nodes || [] },
    }));
    if (state.enabled) {
      injectNavAndStaticEntries();
      const bridge = window.HSPWrongBookBridge;
      if (bridge && bridge.wrongResults && new URLSearchParams(location.search).get('view') === 'collected') {
        await bridge.loadWrongPage(1, {view: 'collected', pushHistory: false});
      } else if (bridge && bridge.wrongResults) {
        await enhanceWrongBook({ wrongResults: bridge.wrongResults, wrongFilters: bridge.wrongFilters, view: bridge.getView(), payload: null, loadWrongPage: bridge.loadWrongPage });
      }
    }
    if (serverMount || location.hash.startsWith('#challenge')) {
      await handleHashRoute();
    }
  }

  const readyPromise = init();

  window.HSPChallenge = {
    isEnabled: () => state.enabled,
    getOptions: () => state.options ? { enabled: state.enabled, readOnly: state.readOnly, nodes: state.options.nodes || [], current_attempt_id: state.options.current_attempt_id || null } : null,
    openNode: (nodeCode, opts) => openAutonomous(Object.assign({ nodeCode }, opts || {})),
    openFromCorrection,
    loadAttempt,
    replayEntry,
    attachCorrectionEntry,
    enhanceWrongBook,
    renderCollectedWrongBookFallback,
    _ready: readyPromise,
  };
})();
