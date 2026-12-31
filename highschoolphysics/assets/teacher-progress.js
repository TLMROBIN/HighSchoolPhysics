(()=>{
 const root=document.querySelector('[data-review-workspace]');if(!root)return;
 const q=(sel,ctx=root)=>ctx.querySelector(sel);
 const esc=s=>String(s??'').replace(/[&<>"']/g,m=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));
 const ratePct=(c,t)=>t?Math.round((c*100)/t)+'%':'—';
 const rateDetail=(c,t)=>t?`${Math.round((c*100)/t)}% (${c}/${t})`:'暂无数据';

 if(!root.hasAttribute('data-review-v2')){
  const node=q('[data-review-data]');if(!node)return;
  const data=JSON.parse(node.textContent||'[]');
  const classEl=q('[data-review-class]'),searchEl=q('[data-review-search]'),stateEl=q('[data-review-state]'),sortEl=q('[data-review-sort]'),sizeEl=q('[data-review-size]');
  const resetEl=q('[data-review-reset]'),overviewEl=q('[data-review-overview]'),countEl=q('[data-review-count]'),listEl=q('[data-review-list]'),pageEl=q('[data-review-page-label]');
  const prevBtn=q('[data-review-page=prev]'),nextBtn=q('[data-review-page=next]'),views=[...root.querySelectorAll('[data-review-view]')];
  let view='students',page=1;
  const labels=['未完成有效验证','验证 1 次','验证 2 次以上','已掌握巩固'];
  const el=(tag,cls,text)=>{const n=document.createElement(tag);if(cls)n.className=cls;if(text!=null)n.textContent=text;return n;};
  const fillSelect=(sel,opts)=>{const v=sel.value;sel.replaceChildren();opts.forEach(([k,t])=>sel.add(new Option(t,k)));sel.value=opts.some(o=>o[0]===v)?v:opts[0][0];};
  const setControls=()=>{
   const studentView=view==='students';
   searchEl.placeholder=studentView?'输入学生姓名或学号':'按知识点或章节筛选';
   fillSelect(stateEl,studentView?[['','全部学生'],['due','有到期题'],['pending','重做待确认'],['started','已开始有效验证'],['unstarted','尚无有效验证'],['consolidated','有已巩固题']]:[['','全部知识点'],['pending','仍有待巩固记录'],['verified','已有独立验证']]);
   fillSelect(sortEl,studentView?[['due','到期题优先'],['pending','待确认优先'],['name','班级 / 姓名'],['consolidated','已巩固题优先']]:[['pending','待巩固优先'],['rate','验证正确率优先'],['chapter','按章节查看']]);
  };
  const inClass=r=>!classEl.value||r.class_name===classEl.value;
  const aggregateTopics=rows=>{
   const map=new Map();
   rows.forEach(s=>s.topics.forEach(t=>{
    let a=map.get(t.id);
    if(!a)a={id:t.id,tag:t.tag,chapter:t.chapter,students:0,initial:0,correct:0,verify:0,verified:0,pending:0};
    a.students+=1;a.initial+=t.initial;a.correct+=t.correct;a.verify+=t.verify;a.verified+=t.verified;a.pending+=t.pending;map.set(t.id,a);
   }));
   return [...map.values()];
  };
  const renderOverview=rows=>{
   if(!rows.length)return;
   const totals=[0,0,0,0];let due=0,pending=0,active=0;
   rows.forEach(r=>{r.stages.forEach((n,i)=>totals[i]+=n);due+=r.due;pending+=r.pending;if(r.due||r.pending||r.stages[0]||r.stages[1]||r.stages[2])active+=1;});
   const sum=totals.reduce((a,b)=>a+b,0);
   const items=[
    ['学生人数',rows.length+' 人',active+' 人仍有错题跟进'],
    ['当前到期题',due+' 题','已到或超出复习间隔'],
    ['待教师确认',pending+' 条','重做等待教师核对'],
    ['已巩固题次',totals[3]+' 题',sum?Math.round(totals[3]*100/sum)+'% 已连续 3 次间隔验证':'暂无错题记录']
   ];
   const box=el('div','review-kpis');
   items.forEach(([k,v,s])=>{const card=el('article','review-kpi');card.append(el('span','',k),el('strong','',v),el('small','',s));box.append(card);});
   overviewEl.replaceChildren(box);
  };
  const renderBar=stages=>{
   const sum=stages.reduce((a,b)=>a+b,0);
   const bar=el('div','review-bar');
   stages.forEach((n,i)=>{if(!n||!sum)return;const seg=el('span','stage-'+i);seg.style.width=(n*100/sum)+'%';seg.title=labels[i]+'：'+n+' 题';bar.append(seg);});
   return bar;
  };
  const renderStudent=r=>{
   const card=el('article','review-card');
   const head=el('div','review-card-head');
   const left=el('div');left.append(el('strong','',r.name),el('span','review-meta',(r.student_no?r.student_no+' · ':'')+r.class_name));
   const badges=el('div','review-badges');
   badges.append(el('span','review-badge'+(r.due?' is-due':''),'到期 '+r.due),el('span','review-badge'+(r.pending?' is-pending':''),'待确认 '+r.pending),el('span','review-badge','已巩固 '+r.consolidated+'/'+r.wrong));
   head.append(left,badges);
   const counts=el('div','review-stages');
   r.stages.forEach((n,i)=>counts.append(el('span','stage-pill-'+i,labels[i]+' '+n)));
   card.append(head,renderBar(r.stages),counts);
   if(r.topics.length){
    const d=el('details','review-topics');d.append(el('summary','','知识点分布 · '+r.topics.length+' 项'));
    const list=el('div','review-topic-list');
    r.topics.forEach(t=>{
     const row=el('div','review-topic-row');
     const vRate=t.verify?Math.round(t.verified*100/t.verify)+'%（'+t.verified+'/'+t.verify+'）':'尚无独立验证';
     const iRate=t.initial?Math.round(t.correct*100/t.initial)+'%（'+t.correct+'/'+t.initial+'）':'暂无首答';
     row.append(el('span','review-topic-name',t.chapter+' · '+t.tag),el('span','review-topic-stat','首次 '+iRate+' / 独立验证 '+vRate+' / 待巩固 '+t.pending));
     list.append(row);
    });
    d.append(list);card.append(d);
   }
   return card;
  };
  const renderTopic=t=>{
   const card=el('article','review-card');
   const head=el('div','review-card-head');
   const left=el('div');left.append(el('strong','',t.tag),el('span','review-meta',t.chapter+' · '+t.students+' 位学生有错题记录'));
   const vRate=t.verify?Math.round(t.verified*100/t.verify)+'%（'+t.verified+'/'+t.verify+'）':'尚无';
   const iRate=t.initial?Math.round(t.correct*100/t.initial)+'%（'+t.correct+'/'+t.initial+'）':'暂无';
   const badges=el('div','review-badges');
   badges.append(el('span','review-badge','首次 '+iRate),el('span','review-badge','独立验证 '+vRate),el('span','review-badge'+(t.pending?' is-pending':''),'待巩固 '+t.pending));
   head.append(left,badges);card.append(head);return card;
  };
  const filterStudents=rows=>{
   const qText=searchEl.value.trim().toLocaleLowerCase(),st=stateEl.value,by=sortEl.value;
   const out=rows.filter(r=>{
    if(qText&&!(r.name+' '+(r.student_no||'')).toLocaleLowerCase().includes(qText))return false;
    if(st==='due')return r.due>0;if(st==='pending')return r.pending>0;
    if(st==='started')return r.stages[1]+r.stages[2]+r.stages[3]>0;
    if(st==='unstarted')return r.wrong>0&&r.stages[1]+r.stages[2]+r.stages[3]===0;
    if(st==='consolidated')return r.consolidated>0;return true;
   });
   const cmp={due:(a,b)=>b.due-a.due||b.pending-a.pending||a.name.localeCompare(b.name,'zh-CN'),pending:(a,b)=>b.pending-a.pending||b.due-a.due||a.name.localeCompare(b.name,'zh-CN'),consolidated:(a,b)=>b.consolidated-a.consolidated||a.name.localeCompare(b.name,'zh-CN'),name:(a,b)=>a.class_name.localeCompare(b.class_name,'zh-CN')||a.name.localeCompare(b.name,'zh-CN')};
   return out.sort(cmp[by]||cmp.due);
  };
  const filterTopics=rows=>{
   const qText=searchEl.value.trim().toLocaleLowerCase(),st=stateEl.value,by=sortEl.value;
   const out=aggregateTopics(rows).filter(t=>{
    if(qText&&!(t.tag+' '+t.chapter).toLocaleLowerCase().includes(qText))return false;
    if(st==='pending')return t.pending>0;if(st==='verified')return t.verify>0;return true;
   });
   const rate=t=>t.verify?t.verified/t.verify:-1;
   const cmp={pending:(a,b)=>b.pending-a.pending||a.tag.localeCompare(b.tag,'zh-CN'),rate:(a,b)=>rate(b)-rate(a)||b.verify-a.verify,chapter:(a,b)=>a.chapter.localeCompare(b.chapter,'zh-CN')||a.tag.localeCompare(b.tag,'zh-CN')};
   return out.sort(cmp[by]||cmp.pending);
  };
  const render=()=>{
   const scoped=data.filter(inClass);renderOverview(scoped);
   const list=view==='students'?filterStudents(scoped):filterTopics(scoped);
   const size=Number(sizeEl.value||12),pages=Math.max(1,Math.ceil(list.length/size));
   page=Math.min(Math.max(1,page),pages);const slice=list.slice((page-1)*size,page*size);
   countEl.textContent='共 '+list.length+' 项，当前第 '+((page-1)*size+1)+'–'+((page-1)*size+slice.length)+' 项';
   if(!list.length)countEl.textContent='没有符合筛选条件的记录';
   listEl.replaceChildren(...(slice.length?slice.map(r=>view==='students'?renderStudent(r):renderTopic(r)):[el('p','review-empty','没有匹配记录，请清空搜索或切换筛选条件。')]));
   pageEl.textContent=page+' / '+pages+' 页';prevBtn.disabled=page<=1;nextBtn.disabled=page>=pages;
  };
  views.forEach(b=>b.addEventListener('click',()=>{view=b.dataset.reviewView;views.forEach(x=>x.setAttribute('aria-pressed',String(x===b)));page=1;setControls();render();}));
  [classEl,stateEl,sortEl,sizeEl].forEach(el=>el.addEventListener('change',()=>{page=1;render();}));
  searchEl.addEventListener('input',()=>{page=1;render();});
  resetEl.addEventListener('click',()=>{classEl.value='';searchEl.value='';setControls();stateEl.value='';page=1;render();});
  prevBtn.addEventListener('click',()=>{if(page>1){page--;render();}});nextBtn.addEventListener('click',()=>{page++;render();});
  setControls();render();
  return;
 }

 // V2: Teacher Supervision Dashboard (daily/weekly/overall, choice vs major, StarMap links, class policy)
 const dataNode=q('[data-review-data]');if(!dataNode)return;
 let data=JSON.parse(dataNode.textContent||'{}');
 let classPolicies={};
 try{classPolicies=JSON.parse(q('[data-class-policies]')?.textContent||'{}');}catch{}
 const classEl=q('[data-review-class-id]');
 const periodBtns=[...root.querySelectorAll('[data-review-period]')];
 const dateNav=q('[data-review-date-nav]');
 const dateEl=q('[data-review-date]');
 const stepBtns=[...root.querySelectorAll('[data-review-step]')];
 const todayBtn=q('[data-review-today]');
 const overviewEl=q('[data-review-overview]');
 const classWeakEl=q('[data-review-class-weak]');
 const viewBtns=[...root.querySelectorAll('[data-review-view]')];
 const searchEl=q('[data-review-search]');
 const stateEl=q('[data-review-state]');
 const sortEl=q('[data-review-sort]');
 const resetEl=q('[data-review-reset]');
 const countEl=q('[data-review-count]');
 const listEl=q('[data-review-list]');
 const sizeEl=q('[data-review-size]');
 const pageLabelEl=q('[data-review-page-label]');
 const prevBtn=q('[data-review-page=prev]');
 const nextBtn=q('[data-review-page=next]');
 const policyClass=q('[data-policy-class]');
 const policyIntervals=q('[data-policy-intervals]');
 const policyPreview=q('[data-policy-preview]');
 const policyForm=policyClass?.closest('form');
 let view='students',page=1,loading=false;
 const stageLabels=['待重练','巩固中','临近掌握','已掌握'];

 const fillSelect=(sel,opts)=>{if(!sel)return;const v=sel.value;sel.replaceChildren();opts.forEach(([k,t])=>sel.add(new Option(t,k)));sel.value=opts.some(o=>o[0]===v)?v:opts[0][0];};
 const setControls=()=>{
  const sv=view==='students';
  if(searchEl)searchEl.placeholder=sv?'输入学生姓名或学号':'按章节或知识点筛选';
  fillSelect(stateEl,sv?[
   ['','全部学生'],
   ['incomplete','今日/本周未达标'],
   ['met','已达每日目标'],
   ['low_acc','重做正确率 < 60%'],
   ['due','有到期错题'],
   ['alerts','删除/手动标已掌握偏多'],
   ['zero_redo','有错题但本周期零重做']
  ]:[
   ['','全部知识点'],
   ['weak','有待重点关注学生'],
   ['manual','含仅手动标记掌握']
  ]);
  fillSelect(sortEl,sv?[
   ['todo','未达标优先'],
   ['accuracy_asc','正确率由低到高'],
   ['due','到期错题优先'],
   ['mastered','已掌握数优先'],
   ['name','班级 / 姓名']
  ]:[
   ['weak','待关注学生优先'],
   ['rate_asc','综合掌握率由低到高'],
   ['chapter','按章节顺序']
  ]);
 };

 const parseIntervals=text=>String(text||'').split(/[,\s，、]+/).map(x=>parseInt(x,10)).filter(n=>Number.isInteger(n)&&n>=0&&n<=365);
 const updatePolicyPreview=()=>{
  if(!policyPreview||!policyForm)return;
  const ivs=parseIntervals(policyIntervals?.value||'');
  const resetChecked=Boolean(policyForm.elements.reset_on_wrong?.checked);
  if(!ivs.length){policyPreview.textContent='请输入至少一个有效的间隔天数（例如 1,3,7,14,30）';return;}
  policyPreview.textContent=`当前规则：累计做对 ${ivs.length} 次自动掌握（间隔 ${ivs.join('→')} 天）；`+(resetChecked?'做错一次会清空已累计的正确次数':'做错不清空累计次数，仅次日优先重练');
 };
 const syncPolicyForm=cid=>{
  const pol=classPolicies[cid];if(!pol||!policyForm)return;
  if(policyForm.elements.daily_choice_limit)policyForm.elements.daily_choice_limit.value=pol.daily_choice_limit??5;
  if(policyForm.elements.daily_major_limit)policyForm.elements.daily_major_limit.value=pol.daily_major_limit??1;
  if(policyIntervals)policyIntervals.value=(pol.intervals||[1,3,7,14,30]).join(',');
  if(policyForm.elements.reset_on_wrong)policyForm.elements.reset_on_wrong.checked=Boolean(pol.reset_on_wrong);
  updatePolicyPreview();
 };
 if(policyClass){
  policyClass.addEventListener('change',()=>syncPolicyForm(policyClass.value));
  policyIntervals?.addEventListener('input',updatePolicyPreview);
  policyForm?.elements?.reset_on_wrong?.addEventListener('change',updatePolicyPreview);
  const statusEl=policyForm?.querySelector('.status');
  if(statusEl&&typeof MutationObserver!=='undefined'){
   new MutationObserver(()=>{
    if(statusEl.querySelector('a'))reloadData();
   }).observe(statusEl,{childList:true});
  }
 }

 const currentPeriod=()=>periodBtns.find(b=>b.getAttribute('aria-pressed')==='true')?.dataset.reviewPeriod||data.period||'day';
 const shiftDate=(ymd,deltaDays)=>{
  const parts=String(ymd||data.today).split('-').map(Number);
  if(parts.length!==3||parts.some(Number.isNaN))return ymd;
  const dt=new Date(Date.UTC(parts[0],parts[1]-1,parts[2]+deltaDays));
  const next=dt.toISOString().slice(0,10);
  if(data.today&&next>data.today)return data.today;
  return next;
 };
 const updateUrlQuery=(cid,period,dateStr)=>{
  try{
   const sp=new URLSearchParams(location.search);
   if(!sp.has('module'))sp.set('module','progress');
   if(cid)sp.set('class_id',cid);else sp.delete('class_id');
   sp.set('period',period);
   if(dateStr&&period!=='all')sp.set('date',dateStr);else sp.delete('date');
   history.replaceState(null,'','?'+sp.toString()+location.hash);
  }catch{}
 };
 const reloadData=async()=>{
  if(loading)return;
  loading=true;
  if(countEl)countEl.textContent='正在加载班级督学数据…';
  const cid=classEl?.value||'',period=currentPeriod(),dVal=dateEl?.value||data.date||data.today||'';
  if(dateNav)dateNav.hidden=(period==='all');
  const qs=new URLSearchParams({period});
  if(cid)qs.set('class_id',cid);
  if(dVal&&period!=='all')qs.set('date',dVal);
  updateUrlQuery(cid,period,dVal);
  try{
   const r=await fetch('api/teacher/review-progress?'+qs.toString());
   const payload=await r.json();
   if(!r.ok||payload.ok===false)throw new Error(payload.message||'加载失败');
   data=payload.result||data;
   (data.classes||[]).forEach(c=>{if(c.policy)classPolicies[c.id]=c.policy;});
   if(policyClass&&cid&&classPolicies[cid]){policyClass.value=cid;syncPolicyForm(cid);}
   else if(policyClass&&policyClass.value&&classPolicies[policyClass.value]){syncPolicyForm(policyClass.value);}
   page=1;
   renderAll();
  }catch(err){
   if(countEl)countEl.textContent='加载失败：'+(err?.message||'请刷新重试');
  }finally{loading=false;}
 };

 const periodTitle=p=>p==='week'?`本周统计（${data.week_start} ~ ${data.week_end}）`:(p==='all'?'全学期累计进度':`按日统计（${data.date}）`);
 const renderOverview=()=>{
  if(!overviewEl)return;
  const s=data.summary||{};
  const p=data.period||'day';
  const total=s.total_students||0;
  const metVal=p==='day'?`${s.met_students||0} / ${total} 人`:`${s.met_students||0} / ${total} 人`;
  const metSub=p==='day'
   ?`达标率 ${s.met_rate||0}% · 进行中 ${s.partial_students||0} · 未开始 ${s.none_students||0} · 无待练 ${s.no_due_students||0}`
   :(p==='week'?`本周已达标过日标 ${s.met_students||0} 人 · ${data.week_start} ~ ${data.week_end}`:`累计有过日达标记录 ${s.met_students||0} 人`);
  const accVal=ratePct(s.period_correct||0,s.period_attempts||0);
  const accSub=`共重做 ${s.period_attempts||0} 题 · 系统批改 ${rateDetail(s.auto_correct||0,s.auto_attempts||0)} · 大题自评 ${rateDetail(s.self_correct||0,s.self_attempts||0)}`;
  const masteredSum=(s.auto_mastered_total||0)+(s.manual_mastered_total||0);
  const stockSub=`自动巩固 ${s.auto_mastered_total||0} · 手动标记 ${s.manual_mastered_total||0} · 待掌握 ${s.unmastered_total||0} · 已删除 ${s.deleted_total||0}`;
  const alerts=(data.students||[]).filter(st=>st.alert_deleted||st.alert_manual_heavy).length;
  const topWeak=(s.weak_topics||[])[0];
  const weakVal=topWeak?topWeak.tag:'暂无集中薄弱点';
  const weakSub=topWeak?`${topWeak.weak_students} 人待关注 · 综合掌握 ${Math.round((topWeak.current_rate||0)*100)}% · 异常标记预警 ${alerts} 人`:`异常删除/手动标记预警 ${alerts} 人`;
  overviewEl.innerHTML=`
   <div class="review-kpis">
    <article class="review-kpi"><span>${esc(periodTitle(p))} · 目标完成</span><strong>${esc(metVal)}</strong><small>${esc(metSub)}</small></article>
    <article class="review-kpi"><span>${p==='day'?'当日':p==='week'?'本周':'累计'}重做正确率</span><strong>${esc(accVal)}</strong><small>${esc(accSub)}</small></article>
    <article class="review-kpi"><span>错题掌握总分布</span><strong>${esc(masteredSum+' 题已掌握')}</strong><small>${esc(stockSub)}</small></article>
    <article class="review-kpi"><span>班级集中薄弱点</span><strong>${esc(weakVal)}</strong><small>${esc(weakSub)}</small></article>
   </div>`;
 };

 const renderClassWeak=()=>{
  if(!classWeakEl)return;
  const weak=(data.summary?.weak_topics)||[];
  if(!weak.length){classWeakEl.replaceChildren();return;}
  classWeakEl.innerHTML=`
   <div class="review-weak-strip">
    <span class="review-weak-title">高频薄弱知识点：</span>
    ${weak.map(t=>`<button type="button" class="review-weak-chip" data-jump-topic="${esc(t.tag)}">${esc(t.tag)} · ${t.weak_students}人薄弱 (${Math.round((t.current_rate||0)*100)}%)</button>`).join('')}
   </div>`;
  classWeakEl.querySelectorAll('[data-jump-topic]').forEach(btn=>btn.addEventListener('click',()=>{
   view='topics';
   viewBtns.forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.reviewView==='topics')));
   setControls();
   if(searchEl)searchEl.value=btn.dataset.jumpTopic||'';
   page=1;
   renderList();
  }));
 };

 const statusBadgeHtml=status=>{
  const map={met:['is-met','已达标'],partial:['is-partial','进行中'],none:['is-none','未开始'],no_due:['is-nodue','暂无待练']};
  const [cls,txt]=map[status]||['','—'];
  return `<span class="review-status-pill ${cls}">${txt}</span>`;
 };

 const renderBarHtml=stages=>{
  const sum=stages.reduce((a,b)=>a+b,0);
  if(!sum)return '<div class="review-bar"></div>';
  return '<div class="review-bar">'+stages.map((n,i)=>n?`<span class="stage-${i}" style="width:${(n*100/sum).toFixed(2)}%" title="${stageLabels[i]}：${n} 题"></span>`:'').join('')+'</div>';
 };

 const renderWeekDotsHtml=grid=>(grid||[]).map(d=>{
  const cls={met:'dot-met',partial:'dot-partial',none:'dot-none',no_due:'dot-nodue'}[d.status]||'dot-none';
  const lbl={met:'已达标',partial:'做了一半',none:'未重做',no_due:'当日无待练'}[d.status]||'';
  return `<span class="review-week-dot ${cls}" title="${esc(d.date)} · ${lbl}（选择${d.choice}/大题${d.major}）">${esc(d.label)}</span>`;
 }).join('');

 const renderStudentCard=st=>{
  const pol=st.policy||{daily_choice_limit:5,daily_major_limit:1};
  const quotaText=data.period==='day'
   ?`选择 ${st.period_choice_done}/${pol.daily_choice_limit} 题 · 大题 ${st.period_major_done}/${pol.daily_major_limit} 题`
   :`累计选择 ${st.period_choice_done} 题 · 大题 ${st.period_major_done} 题 · 本周达标 ${st.days_met} 天`;
  const alerts=[];
  if(st.alert_deleted)alerts.push(`<span class="review-alert-pill">删除偏多 ${st.deleted} 题</span>`);
  if(st.alert_manual_heavy)alerts.push(`<span class="review-alert-pill is-warn">手动标掌握 ${st.manual_mastered} 题</span>`);
  const streakHtml=st.streak?`<span class="review-streak-pill" title="周末及假期不中断">连续练习 ${st.streak} 天</span>`:'';
  const weakHtml=(st.weak_topics||[]).length
   ?st.weak_topics.map(t=>`<span class="review-topic-chip">${esc(t.tag)} · 综合 ${Math.round((t.current_rate||0)*100)}%</span>`).join('')
   :'<span class="review-meta">暂未检出明显薄弱知识点</span>';
  const redoRows=(st.recent_redos||[]).length
   ?st.recent_redos.map(r=>{
     const oTxt={correct:'✓ 正确',wrong:'✗ 错误',pending:'待确认',blank:'空白'}[r.outcome]||r.outcome;
     const oCls=r.outcome==='correct'?'is-ok':(r.outcome==='wrong'?'is-bad':'');
     return `<div class="review-detail-row"><span class="review-detail-main">${esc(r.stem||'题目')}</span><span class="review-detail-meta ${oCls}">${esc(oTxt)} · ${esc(r.source)} · ${esc(r.submitted_date||'')}</span></div>`;
    }).join('')
   :'<p class="review-meta">该生暂无错题重做记录。</p>';
  const manualList=(st.manual_items||[]).map(m=>`<div class="review-detail-row"><span class="review-detail-main">[手动掌握] ${esc(m.stem||'题目')}</span><span class="review-detail-meta">${esc(m.marked_at||'')}</span></div>`).join('');
  const deletedList=(st.deleted_items||[]).map(d=>`<div class="review-detail-row"><span class="review-detail-main">[已删除] ${esc(d.stem||'题目')}</span><span class="review-detail-meta">${esc(d.deleted_at||'')}</span></div>`).join('');
  const topicRows=(st.topics||[]).length
   ?st.topics.map(t=>`<div class="review-topic-row"><span class="review-topic-name">${esc(t.chapter)} · ${esc(t.tag)}</span><span class="review-topic-stat">首考 ${ratePct(t.correct,t.initial)}（${t.correct}/${t.initial}）→ 综合 ${Math.round((t.current_rate||0)*100)}% · 待练 ${t.pending}${t.manual_only?` · 手动仅标 ${t.manual_only}`:''}</span></div>`).join('')
   :'<p class="review-meta">暂无已标注知识点的作答记录。</p>';
  return `<article class="review-card review-student-card">
   <div class="review-card-head">
    <div class="review-student-id">
     <strong>${esc(st.name)}</strong>
     <span class="review-meta">${esc((st.student_no?st.student_no+' · ':'')+st.class_name)}</span>
     ${statusBadgeHtml(st.day_status)}${streakHtml}${alerts.join('')}
    </div>
    <div class="review-card-actions">
     <a class="button secondary review-starmap-link" href="${esc(st.starmap_url)}">查看知识星图</a>
    </div>
   </div>
   <div class="review-metrics-grid">
    <div class="review-metric-cell"><span>复习量进度</span><strong>${esc(quotaText)}</strong><small>目标：${pol.daily_choice_limit}道选择 或 ${pol.daily_major_limit}道大题</small></div>
    <div class="review-metric-cell"><span>重做正确率</span><strong>${esc(rateDetail(st.period_correct,st.period_attempts))}</strong><small>机批 ${rateDetail(st.auto_correct,st.auto_attempts)} · 自评 ${rateDetail(st.self_correct,st.self_attempts)}</small></div>
    <div class="review-metric-cell"><span>错题掌握状态</span><strong>待掌握 ${st.unmastered}（到期 ${st.due}）</strong><small>自动掌握 ${st.auto_mastered} · 手动 ${st.manual_mastered} · 已删除 ${st.deleted}</small></div>
    <div class="review-metric-cell"><span>近 7 天打卡轨迹</span><div class="review-week-dots">${renderWeekDotsHtml(st.week_grid)}</div></div>
   </div>
   <div class="review-weak-inline"><span class="review-meta">薄弱知识点：</span>${weakHtml}</div>
   ${renderBarHtml(st.stages||[0,0,0,0])}
   <div class="review-stages">${(st.stages||[0,0,0,0]).map((n,i)=>`<span class="stage-pill-${i}">${stageLabels[i]} ${n}</span>`).join('')}</div>
   <details class="review-topics">
    <summary>展开学习明细（近期重做 ${(st.recent_redos||[]).length} · 知识点 ${(st.topics||[]).length} · 手动/删除 ${(st.manual_items||[]).length+(st.deleted_items||[]).length}）</summary>
    <div class="review-detail-blocks">
     <div><h4>近期重做记录</h4>${redoRows}</div>
     ${(manualList||deletedList)?`<div><h4>手动标记与删除记录（供核查）</h4>${manualList}${deletedList}</div>`:''}
     <div><h4>各知识点掌握明细</h4><div class="review-topic-list">${topicRows}</div></div>
    </div>
   </details>
  </article>`;
 };

 const renderTopicCard=t=>{
  const firstPct=Math.round((t.first_rate||0)*100);
  const currPct=Math.round((t.current_rate||0)*100);
  const lift=currPct-firstPct;
  return `<article class="review-card">
   <div class="review-card-head">
    <div><strong>${esc(t.tag)}</strong><span class="review-meta">${esc(t.chapter)} · 涉及 ${t.students} 位学生 · ${t.weak_students} 位待重点关注</span></div>
    <div class="review-badges">
     <span class="review-badge">首考 ${firstPct}%（${t.correct}/${t.initial}）</span>
     <span class="review-badge">当前综合 ${currPct}%${lift>0?` (+${lift}%)`:''}</span>
     <span class="review-badge${t.pending?' is-pending':''}">待巩固 ${t.pending}</span>
     ${t.manual_only?`<span class="review-badge">仅手动标记 ${t.manual_only}</span>`:''}
    </div>
   </div>
  </article>`;
 };

 const filterStudents=rows=>{
  const qText=(searchEl?.value||'').trim().toLocaleLowerCase(),st=stateEl?.value||'',by=sortEl?.value||'todo';
  const out=rows.filter(r=>{
   if(qText&&!(r.name+' '+(r.student_no||'')+' '+r.class_name).toLocaleLowerCase().includes(qText))return false;
   if(st==='incomplete')return r.day_status==='none'||r.day_status==='partial';
   if(st==='met')return r.day_status==='met';
   if(st==='low_acc')return r.period_accuracy!=null&&r.period_accuracy<0.6;
   if(st==='due')return r.due>0;
   if(st==='alerts')return r.alert_deleted||r.alert_manual_heavy;
   if(st==='zero_redo')return r.unmastered>0&&r.period_attempts===0;
   return true;
  });
  const statusRank={none:0,partial:1,met:2,no_due:3};
  const accVal=r=>r.period_accuracy==null?2:r.period_accuracy;
  const cmp={
   todo:(a,b)=>(statusRank[a.day_status]-statusRank[b.day_status])||(b.due-a.due)||a.name.localeCompare(b.name,'zh-CN'),
   accuracy_asc:(a,b)=>(accVal(a)-accVal(b))||(b.period_attempts-a.period_attempts)||a.name.localeCompare(b.name,'zh-CN'),
   due:(a,b)=>(b.due-a.due)||(b.unmastered-a.unmastered)||a.name.localeCompare(b.name,'zh-CN'),
   mastered:(a,b)=>(b.mastered-a.mastered)||a.name.localeCompare(b.name,'zh-CN'),
   name:(a,b)=>a.class_name.localeCompare(b.class_name,'zh-CN')||a.name.localeCompare(b.name,'zh-CN')
  };
  return out.sort(cmp[by]||cmp.todo);
 };

 const filterTopics=rows=>{
  const qText=(searchEl?.value||'').trim().toLocaleLowerCase(),st=stateEl?.value||'',by=sortEl?.value||'weak';
  const out=rows.filter(t=>{
   if(qText&&!(t.tag+' '+t.chapter).toLocaleLowerCase().includes(qText))return false;
   if(st==='weak')return t.weak_students>0;
   if(st==='manual')return t.manual_only>0;
   return true;
  });
  const cmp={
   weak:(a,b)=>(b.weak_students-a.weak_students)||(a.current_rate-b.current_rate)||a.tag.localeCompare(b.tag,'zh-CN'),
   rate_asc:(a,b)=>(a.current_rate-b.current_rate)||(b.weak_students-a.weak_students),
   chapter:(a,b)=>a.chapter.localeCompare(b.chapter,'zh-CN')||a.tag.localeCompare(b.tag,'zh-CN')
  };
  return out.sort(cmp[by]||cmp.weak);
 };

 const renderList=()=>{
  if(!listEl)return;
  const src=view==='students'?(data.students||[]):(data.topics_summary||[]);
  const list=view==='students'?filterStudents([...src]):filterTopics([...src]);
  const size=Number(sizeEl?.value||12),pages=Math.max(1,Math.ceil(list.length/size));
  page=Math.min(Math.max(1,page),pages);
  const start=(page-1)*size,slice=list.slice(start,start+size);
  if(countEl)countEl.textContent=list.length?`共 ${list.length} 项，当前显示第 ${start+1}–${start+slice.length} 项`:'没有符合筛选条件的记录';
  listEl.innerHTML=slice.length
   ?slice.map(item=>view==='students'?renderStudentCard(item):renderTopicCard(item)).join('')
   :'<p class="review-empty">没有匹配记录，请调整筛选条件。</p>';
  if(pageLabelEl)pageLabelEl.textContent=`${page} / ${pages} 页`;
  if(prevBtn)prevBtn.disabled=page<=1;
  if(nextBtn)nextBtn.disabled=page>=pages;
 };

 const renderAll=()=>{
  if(dateNav)dateNav.hidden=(data.period==='all');
  renderOverview();
  renderClassWeak();
  renderList();
 };

 periodBtns.forEach(btn=>btn.addEventListener('click',()=>{
  periodBtns.forEach(b=>b.setAttribute('aria-pressed',String(b===btn)));
  reloadData();
 }));
 classEl?.addEventListener('change',reloadData);
 dateEl?.addEventListener('change',reloadData);
 stepBtns.forEach(btn=>btn.addEventListener('click',()=>{
  if(!dateEl)return;
  const p=currentPeriod();
  const step=Number(btn.dataset.reviewStep||0)*(p==='week'?7:1);
  dateEl.value=shiftDate(dateEl.value||data.today,step);
  reloadData();
 }));
 todayBtn?.addEventListener('click',()=>{if(dateEl&&data.today){dateEl.value=data.today;reloadData();}});
 viewBtns.forEach(b=>b.addEventListener('click',()=>{
  view=b.dataset.reviewView;
  viewBtns.forEach(x=>x.setAttribute('aria-pressed',String(x===b)));
  page=1;setControls();renderList();
 }));
 [stateEl,sortEl,sizeEl].forEach(el=>el?.addEventListener('change',()=>{page=1;renderList();}));
 searchEl?.addEventListener('input',()=>{page=1;renderList();});
 resetEl?.addEventListener('click',()=>{if(searchEl)searchEl.value='';setControls();if(stateEl)stateEl.value='';page=1;renderList();});
 prevBtn?.addEventListener('click',()=>{if(page>1){page--;renderList();}});
 nextBtn?.addEventListener('click',()=>{page++;renderList();});

 setControls();
 updatePolicyPreview();
 renderAll();
})();
