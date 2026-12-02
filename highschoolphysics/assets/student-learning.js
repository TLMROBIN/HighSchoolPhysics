(()=>{
 'use strict';
 const request=async(action,p)=>{const r=await fetch('api/learning/'+action,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(p)});const d=await r.json();if(!r.ok||d.ok===false)throw Error(d.error?.message||d.message||'保存失败，请重试');return d.result||d;};
 const key=()=>globalThis.crypto?.randomUUID?.()||'request-'+Date.now()+'-'+Math.random().toString(36).slice(2);
 const payload=f=>{const p={};for(const[k,v]of new FormData(f)){if(k in p)p[k]=[].concat(p[k],v);else p[k]=v;}return p;};
 const wrongFilters=document.querySelector('[data-remember-wrong-filters]');
 if(wrongFilters){
  const storageKey='hsp-wrong-filters:'+location.pathname+':'+wrongFilters.dataset.rememberWrongFilters;
  const url=new URL(location.href);
  const fields=['search','knowledge','ability','literacy','cause','weak_knowledge','type','level'];
  const selected=new URLSearchParams();
  for(const field of fields){
   const value=url.searchParams.get(field);
   if(value)selected.set(field,value);
  }
  try{
   if(url.searchParams.has('filters')||fields.some(field=>url.searchParams.has(field))){
    const encoded=selected.toString();
    if(encoded)localStorage.setItem(storageKey,encoded);
    else localStorage.removeItem(storageKey);
   }else{
    const saved=new URLSearchParams(localStorage.getItem(storageKey));
    for(const field of fields){
     const value=saved.get(field);
     if(value)url.searchParams.set(field,value);
    }
    if(url.href!==location.href)location.replace(url.href);
   }
  }catch{}
 }
 const labels={correct:'本次正确',wrong:'本次做错了',blank:'空白',pending:'答案尚待确认'};
 document.querySelectorAll('[data-wrong-causes]').forEach(panel=>{
  const buttons=[...panel.querySelectorAll('[data-cause]')],status=panel.querySelector('[role=status]');let busy=false;
  panel.addEventListener('click',async e=>{
   const button=e.target.closest('[data-cause]');if(!button||busy)return;
   const code=button.dataset.cause,selected=buttons.filter(b=>b.getAttribute('aria-pressed')==='true').map(b=>b.dataset.cause);
   let causes=selected.includes(code)?selected.filter(x=>x!==code):[...selected,code];
   if(!selected.includes(code))causes=code==='unsure'?['unsure']:causes.filter(x=>x!=='unsure');
   busy=true;buttons.forEach(b=>b.disabled=true);status.textContent='正在保存…';
   try{
    const d=await request('wrong-causes',{wrong_id:panel.dataset.wrongCauses,scope_key:panel.dataset.scopeKey,revision:Number(panel.dataset.revision),causes,request_key:key()});
    panel.dataset.revision=d.revision;buttons.forEach(b=>b.setAttribute('aria-pressed',String(d.causes.includes(b.dataset.cause))));
    status.textContent=d.causes.length?'已保存：'+buttons.filter(b=>d.causes.includes(b.dataset.cause)).map(b=>b.textContent).join('、'):'已取消所有标记';
   }catch(err){status.textContent='保存未确认：'+err.message+'。请刷新后核对。';}
   finally{busy=false;buttons.forEach(b=>b.disabled=false);}
  });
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
  try{const saved=localStorage.getItem(storageKey);drawer.open=!compactFilters.matches&&(saved===null||saved==='open');}catch{drawer.open=!compactFilters.matches;}
  const sync=()=>{backdrop.hidden=!(drawer.open&&compactFilters.matches);summary.setAttribute('aria-expanded',String(drawer.open));try{localStorage.setItem(storageKey,drawer.open?'open':'closed');}catch{}};
  const close=()=>{drawer.open=false;sync();summary.focus();};
  drawer.addEventListener('toggle',sync);backdrop.addEventListener('click',close);
  drawer.addEventListener('keydown',e=>{if(e.key==='Escape'&&drawer.open){e.preventDefault();close();}if(e.key==='Tab'&&drawer.open&&compactFilters.matches){const nodes=[summary,...drawer.querySelectorAll('input,select,button,a,details>summary')].filter(n=>n.getClientRects().length&&!n.disabled);const first=nodes[0],last=nodes.at(-1);if(e.shiftKey&&document.activeElement===first){e.preventDefault();last.focus();}else if(!e.shiftKey&&document.activeElement===last){e.preventDefault();first.focus();}}});
  compactFilters.addEventListener('change',()=>{if(compactFilters.matches)close();else sync();});sync();
 });
 const bindLearningForms=scope=>{
  scope.querySelectorAll('.learning-form').forEach(f=>{
   if(f.dataset.studentBound==='1')return;
   const action=f.dataset.action;if(!['bank-start','bank-add-wrong','student-preferences','wrong-mastered','daily-similar','daily-more'].includes(action))return;
   f.dataset.studentBound='1';
   const requestKey=key();f.addEventListener('submit',async e=>{
    e.preventDefault();e.stopImmediatePropagation();if(action==='wrong-mastered'&&!confirm('确认已掌握这道题？确认后整道题将移出错题本，不再提示复习。首次作答和重做记录会保留。'))return;const status=f.querySelector('[role=status]'),button=f.querySelector('button[type=submit],button:not([type])');button.disabled=true;status.textContent='正在保存…';
    try{
     const d=await request(action,{...payload(f),request_key:requestKey,...(action==='wrong-mastered'?{confirmed:true}:{})});
     if(action==='wrong-mastered'&&wrongFilters){
      const url=new URL(location.href);
      url.searchParams.set('mastered','1');
      if(url.href===location.href)location.reload();
      else location.replace(url.href);
     }else location.assign(d.url||'app');
    }
    catch(err){status.textContent=err.message;button.disabled=false;}
   });
  });
 };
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
    const d=await request(f.dataset.action,p);sessionStorage.removeItem(draft);status.textContent=labels[d.outcome]||'已保存';if(d.parts)status.textContent+=' · '+d.parts.map(part=>part.label+'：'+labels[part.outcome]).join('；');
    if(p.self_outcome)status.textContent+=' · 学生自评';
    f.querySelectorAll('input,select,button').forEach(input=>input.disabled=true);
    const article=f.closest('.student-practice'),next=article.querySelector('.practice-next');next.hidden=false;next.textContent=f.dataset.next.includes('module=today')?(f.dataset.next.includes('completed=1')||f.dataset.action==='bank-submit'?'返回今日任务':'下一题'):f.dataset.action==='bank-submit'?'返回题库':(f.dataset.next.includes('completed=1')?'完成本轮复习':'下一题');
    if(f.dataset.action==='bank-submit'&&['wrong','blank'].includes(d.outcome)){
     const box=document.createElement('div'),text=document.createElement('p'),add=document.createElement('button'),skip=document.createElement('a'),feedback=document.createElement('p');
     box.className='student-add-wrong';text.textContent='是否将这道题加入错题本？';add.textContent='加入错题本';add.type='button';skip.href='app?module=bank';skip.textContent='暂不加入';feedback.setAttribute('role','status');box.append(text,add,skip,feedback);status.after(box);
     add.addEventListener('click',async()=>{add.disabled=true;try{await request('bank-add-wrong',{trial_id:d.trial_id});feedback.textContent='已加入错题本';}catch(err){feedback.textContent=err.message;add.disabled=false;}});
    }
    next.focus();
   }catch(err){status.textContent=err.message;buttons.forEach(b=>b.disabled=false);}
  });
 });
 document.querySelectorAll('[data-student-solution]').forEach(button=>button.addEventListener('click',async()=>{
  const article=button.closest('.student-practice'),out=article.querySelector('.solution-output');button.disabled=true;out.textContent='正在加载答案…';
  try{const action=button.dataset.studentSolution,p=action==='bank-solution'?{trial_id:button.dataset.id}:{wrong_id:button.dataset.id};const d=await request(action,p);
   if(d.solution_html){out.innerHTML=d.solution_html;window.HSPRenderQuestionMath?.(out);}else out.textContent='参考答案：'+(Array.isArray(d.answer)?d.answer.join('、'):String(d.answer||'尚未导入'))+'；解析：'+(d.analysis||'尚未导入');
   const self=article.querySelector('[data-self-controls],[data-group-controls]');if(self){self.hidden=!(d.can_self_report??d.solution_available??Boolean(d.solution_html||d.answer));}
   button.textContent='答案与解析已显示';
  }catch(err){out.textContent=err.message;button.disabled=false;}
 }));
})();
