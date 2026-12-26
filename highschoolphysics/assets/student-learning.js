window.HSPUUID = function () {
  const b=crypto.getRandomValues(new Uint8Array(16));
  b[6]=(b[6]&15)|64;
  b[8]=(b[8]&63)|128;
  return Array.from(b,(v,i)=>([4,6,8,10].includes(i)?'-':'')+v.toString(16).padStart(2,'0')).join('');
};
(()=>{
 'use strict';
 const request=async(action,p)=>{const r=await fetch('api/learning/'+action,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(p)});const d=await r.json();if(!r.ok||d.ok===false)throw Error(d.error?.message||d.message||'保存失败，请重试');return d.result||d;};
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
 const showConfirmDialog=({title,body,confirmText='确认',danger=false})=>new Promise(resolve=>{
  if(typeof HTMLDialogElement==='undefined'||!HTMLDialogElement.prototype.showModal){
   resolve(confirm(`${title}\n\n${body}`));return;
  }
  const dlg=document.createElement('dialog');
  dlg.className='student-confirm-dialog';
  dlg.innerHTML=`<form method="dialog" class="student-confirm-body"><h3>${escHtml(title)}</h3><p>${escHtml(body)}</p><div class="student-confirm-actions"><button type="button" class="secondary" data-confirm-cancel>取消</button><button type="submit" class="${danger?'wrong-action-delete':'wrong-action-mastered-confirm'}">${escHtml(confirmText)}</button></div></form>`;
  const done=ok=>{dlg.close();dlg.remove();resolve(ok);};
  dlg.querySelector('[data-confirm-cancel]').addEventListener('click',()=>done(false));
  dlg.querySelector('form').addEventListener('submit',e=>{e.preventDefault();done(true);});
  dlg.addEventListener('cancel',e=>{e.preventDefault();done(false);});
  dlg.addEventListener('click',e=>{if(e.target===dlg)done(false);});
  document.body.append(dlg);
  dlg.showModal();
 });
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
   if(viewVal==='mastered'||viewVal==='all')selected.set('view',viewVal);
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
    if(!reset)saveWrongFilters();
    wrongResults.setAttribute('aria-busy','true');
    wrongResults.classList.add('is-loading');
    try{
     const r=await fetch('api/student/wrongs?'+q.toString(),{signal:controller.signal,cache:'no-store'});
     const d=await r.json();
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
   option.classList.remove('is-answer-correct','is-answer-wrong','is-answer-missed');
   option.querySelector('.option-result-badge')?.remove();
   const keyVal=String(input.value||'').toUpperCase();
   let cls='',text='';
   if(correctSet.has(keyVal)){
    if(selectedSet.has(keyVal)){cls='is-answer-correct';text='✓ 选对了';}
    else if(missedSet.has(keyVal)&&cf.question_type==='multiple_choice'){cls='is-answer-missed';text='漏选 · 正确答案';}
    else{cls='is-answer-correct';text='✓ 正确答案';}
   }else if(wrongSet.has(keyVal)){cls='is-answer-wrong';text='✗ 选错了';}
   if(cls){
    option.classList.add(cls);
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
