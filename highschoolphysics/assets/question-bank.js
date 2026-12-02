(() => {
  const root = document.querySelector('[data-question-bank]');
  if (!root) return;
  const base = document.body.dataset.basePath || '';
  const jobStorageKey='hsp-bank-tag-jobs:'+root.dataset.actorId;
  const requestKey = () => {
    const cryptoApi = globalThis.crypto;
    if (typeof cryptoApi?.randomUUID === 'function') return cryptoApi.randomUUID();
    if (typeof cryptoApi?.getRandomValues === 'function') {
      return Array.from(cryptoApi.getRandomValues(new Uint8Array(24)), value => value.toString(16).padStart(2, '0')).join('');
    }
    // This key deduplicates requests; it is not an authentication credential.
    return 'bank-' + Date.now() + '-' + Math.random().toString(36).slice(2);
  };
  const $ = (name) => root.querySelector(`[data-bank-${name}]`);
  const node = (tag, text, className) => { const n = document.createElement(tag); if (text !== undefined) n.textContent = text; if (className) n.className = className; return n; };
  const status = (text) => $('status').textContent = text;
  const api = async (route, payload) => {
    const r = await fetch(base + '/api/question-bank/' + route, payload === undefined ? {cache:'no-store'} : {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)});
    const d = await r.json(); if (!r.ok) throw Error(d.message || d.error?.message || '操作失败'); return d.result;
  };
  const button = (text, fn) => { const b=node('button',text); b.type='button'; b.addEventListener('click',async()=>{b.disabled=true;try {await fn();}catch(e){status(e.message);}finally{b.disabled=false;}}); return b; };
  const math = (n) => window.renderMathInElement?.(n,{delimiters:[{left:'$$',right:'$$',display:true},{left:'$',right:'$',display:false},{left:'\\[',right:'\\]',display:true},{left:'\\(',right:'\\)',display:false}],throwOnError:false,trust:false,ignoredTags:['script','noscript','style','textarea','pre','code']});
  const selected = new Set(), suggestions = new Map(), editors = new Map();
  let listing, catalog, offset=0, jobIds=[], polling=false, submitting=false;
  const generationButtons = () => {
    for (const name of ['ai','ai-missing']) $(name).disabled=submitting||jobIds.length>0;
  };
  const renderProgress = (jobs, total) => {
    const queued=jobs.filter(j=>j.status==='queued').length;
    const running=jobs.filter(j=>j.status==='running');
    const completed=jobs.filter(j=>j.status==='completed').length;
    const failed=jobs.filter(j=>j.status==='failed').length;
    const stale=jobs.filter(j=>j.result?.status==='stale').length;
    const processed=completed+failed, active=queued+running.length>0;
    const percent=Math.round(processed/total*100);
    $('ai-progress').hidden=false;
    $('ai-bar').max=total;$('ai-bar').value=processed;
    $('ai-summary').textContent=`${active?(running.length?'正在生成 AI 标签':'等待后台生成'):'AI 标签任务已结束'} · 已处理 ${processed}/${total} 道（${percent}%）`;
    $('ai-counts').textContent=`等待 ${queued} · 生成中 ${running.length} · 完成 ${completed-stale} · 失败 ${failed} · 需重新生成 ${stale}`;
    const current=running.map(j=>j.question_number?'原题号 '+j.question_number:'所选题目').join('、');
    const next=stale?'部分题目内容或标签已变化，需重新选择这些题目生成。':'';
    $('ai-detail').textContent=(active?(current?`当前正在生成：${current}。`:'任务已排队，等待后台处理。'):'')+
      (completed>stale?' 已完成的 AI 建议可展开查看，调整后采用。':(!active&&!failed&&!stale?'暂无可采用的 AI 建议。':''))+next;
    $('ai-updated').textContent=`最近更新 ${new Date().toLocaleTimeString('zh-CN',{hour12:false})}`+(active?' · 每 2.5 秒自动更新；刷新页面可继续查看进度。':'');
    return active;
  };
  const params=new URLSearchParams(location.search);
  let batch=params.get('batch_id') || '', paper=params.get('paper_id') || '';
  const initialSearch=params.get('search') || '';
  const initialType=params.get('question_type') || '';
  const initialPageSize=Number(params.get('page_size'));
  let pageSize=[10,20,50].includes(initialPageSize)?initialPageSize:20;
  const initialOffset=Number(params.get('offset'));
  offset=Number.isFinite(initialOffset)&&initialOffset>0?Math.floor(initialOffset):0;
  let tagFamily=params.get('tag_family') || '', tagId=params.get('tag_id') || '';
  if(!tagId){
    for(const family of ['knowledge','ability','literacy']){
      const val=params.get(family);
      if(val){tagFamily=family;tagId=val;break;}
    }
  }
  const familyLabels={knowledge:'知识点',ability:'能力',literacy:'素养'};
  const familyOrder={knowledge:0,ability:1,literacy:2};
  const syncUrl=()=>{
    if(typeof history==='undefined'||typeof history.replaceState!=='function')return;
    const next=new URLSearchParams();
    if(batch)next.set('batch_id',batch);
    if(paper)next.set('paper_id',paper);
    const searchVal=$('search').value?.trim();
    if(searchVal)next.set('search',searchVal);
    if($('type').value)next.set('question_type',$('type').value);
    if(tagFamily&&tagId){next.set('tag_family',tagFamily);next.set('tag_id',tagId);}
    if(pageSize!==20)next.set('page_size',String(pageSize));
    if(offset>0)next.set('offset',String(offset));
    const qs=next.toString();
    history.replaceState(null,'',location.pathname+(qs?'?'+qs:''));
  };
  const syncTagTreeSelection=()=>{
    const tree=$('tag-tree');
    const active=(tagFamily&&tagId&&catalog?.[tagFamily]?.find(t=>t.id===tagId))||null;
    $('tag-current').textContent=active?(active.path_text||active.name):'未限定标签';
    tree.querySelectorAll('[data-tag-id]').forEach(b=>{
      const matched=Boolean(active&&b.dataset.tagFamily===tagFamily&&b.dataset.tagId===tagId);
      b.setAttribute('aria-pressed',String(matched));
      if(matched){
        let el=b.parentElement;
        while(el&&el!==tree){if(el.tagName==='DETAILS')el.open=true;el=el.parentElement;}
      }
    });
  };
  const applyTagFilter=async(family,id,resetScope=false)=>{
    const found=catalog?.[family]?.find(t=>t.id===id);
    if(!found){status('该标签未在当前启用目录中');return;}
    tagFamily=family;tagId=id;offset=0;selected.clear();
    if(resetScope){batch='';paper='';$('search').value='';$('type').value='';}
    syncTagTreeSelection();syncUrl();await load();
    root.querySelector('.bank-main')?.scrollIntoView?.({block:'start'});
  };
  const renderTagTree=()=>{
    const tree=$('tag-tree');tree.replaceChildren();
    for(const [family,title] of [['knowledge','知识点'],['ability','能力'],['literacy','核心素养']]){
      const category=node('details',undefined,'bank-tag-category');category.open=family==='knowledge';category.append(node('summary',title));
      const tags=catalog[family],ids=new Set(tags.map(t=>t.id));
      const branch=parent=>{const list=node('ul');for(const t of tags.filter(t=>(ids.has(t.parent_id)?t.parent_id:null)===parent)){
        const item=node('li'),children=tags.some(c=>c.parent_id===t.id);
        const pick=button(t.name,()=>applyTagFilter(family,t.id,false));
        pick.dataset.tagId=t.id;pick.dataset.tagFamily=family;pick.setAttribute('aria-pressed','false');pick.title=t.path_text||t.name;
        if(children){const folder=node('details'),summary=node('summary');summary.append(pick);pick.addEventListener('click',e=>{e.preventDefault();e.stopPropagation();});folder.append(summary,branch(t.id));item.append(folder);}else item.append(pick);
        list.append(item);
      }return list;};
      category.append(branch(null));tree.append(category);
    }
  };
  const refreshSelection = () => {
    $('selected').textContent=`已选 ${selected.size} 道小题`;
    root.querySelectorAll('[data-group-ids]').forEach(box=>{const ids=JSON.parse(box.dataset.groupIds); box.checked=ids.every(id=>selected.has(id)); box.indeterminate=!box.checked&&ids.some(id=>selected.has(id));});
    $('save-ai').hidden=![...selected].some(id=>suggestions.has(id));
  };
  const setOptions=(select,rows,empty,value)=>{select.replaceChildren(new Option(empty,''),...rows.map(r=>new Option(r.title+' · '+r.question_count+' 道小题',r.id)));select.value=value;};
  const tagEntry=(unit,inputs)=>({question_id:unit.id,question_version:unit.question_version,expected_revision:unit.tag_revision,...Object.fromEntries(Object.entries(inputs).map(([kind,input])=>[kind,[...input.selectedOptions].map(o=>o.value)]))});
  const adopt=(unit,inputs,candidate)=>{
    for(const [kind,input] of Object.entries(inputs)) {const ids=new Set((candidate[kind+'_tags']||[]).map(t=>t.id)); [...input.options].forEach(o=>o.selected=ids.has(o.value));}
  };
  const tagForm = (unit) => {
    const section=node('section',undefined,'bank-tag-unit');
    section.append(node('h3',unit.label+' · 标签'));
    const difficulty=node('p');difficulty.innerHTML=unit.difficulty_html || '';section.append(difficulty);
    const note=node('p',unit.tags.length?'当前正式标签：'+unit.tags.map(t=>t.name).join('、'):'尚未标注'); section.append(note);
    const inputs={};
    for (const [kind,title] of [['knowledge','知识点'],['ability','能力'],['literacy','核心素养']]) {
      const label=node('label',title+'（最多 3 个）'), select=node('select');select.multiple=true;select.size=5; select.setAttribute('aria-label',title);select.dataset.tagFamily=kind;
      const chosen=new Set(unit.tags.filter(t=>t.tag_type===kind).map(t=>t.tag_id));
      for (const t of catalog[kind]) select.append(new Option(t.path_text||t.name,t.id,false,chosen.has(t.id)));
      const search=node('input');search.type='search';search.placeholder='搜索'+title;
      search.addEventListener('input',()=>{[...select.options].forEach(o=>o.hidden=!o.text.toLowerCase().includes(search.value.toLowerCase())&&!o.selected);});
      label.append(search,select);section.append(label);inputs[kind]=select;
    }
    const save=button('保存本题标签',async()=>{
      const result=await api('tags',{entries:[tagEntry(unit,inputs)]});unit.tag_revision=result.items[0].revision;unit.tags=result.items[0].tags;
      note.textContent='已保存：'+unit.tags.map(t=>t.name).join('、');suggestions.delete(unit.id);refreshSelection();status(result.message);
    });
    section.append(save);
    const suggestionBox=node('div',undefined,'bank-suggestion');section.append(suggestionBox);
    const showSuggestion=()=>{
      suggestionBox.replaceChildren();const s=suggestions.get(unit.id);if(!s)return;
      suggestionBox.append(node('p','AI 建议（尚未保存）：'+['knowledge_tags','ability_tags','literacy_tags'].flatMap(kind=>(s.candidate[kind]||[]).map(t=>{const label=Object.values(catalog).flat().find(x=>x.id===t.id)?.name||t.id;return label+'：'+t.rationale;})).join('；')));
      suggestionBox.append(button('填入 AI 建议，再手动调整',async()=>adopt(unit,inputs,s.candidate)));
    };
    editors.set(unit.id,{unit,inputs,note,showSuggestion});showSuggestion();
    return section;
  };
  const textField=(form,title,value,onChange,rows=3)=>{const label=node('label',title),input=node('textarea');input.rows=rows;input.value=value||'';input.addEventListener('input',()=>onChange(input.value));label.append(input);form.append(label);return input;};
  const contentEditor = (data,container) => {
    const panel=node('details',undefined,'bank-content-editor');panel.append(node('summary','编辑题干、选项、答案与解析'));
    const form=node('form'), doc=data.document?structuredClone(data.document):null;
    const answer=data.question.answer;
    const reference=answer && !Array.isArray(answer) && typeof answer==='object' ? (answer.answer ?? JSON.stringify(answer)) : answer;
    const fields={stem:data.question.stem,options:{...data.question.options},answer:Array.isArray(reference)?reference.join(','):String(reference??''),analysis:data.question.analysis};
    if(doc){
      textField(form,'完整题干（支持 Markdown / 公式）',doc.stem_md,v=>doc.stem_md=v,6);
      for(const o of doc.options)textField(form,'选项 '+o.key,o.markdown,v=>o.markdown=v);
      textField(form,'整题答案',doc.answer_md,v=>doc.answer_md=v);textField(form,'整题解析',doc.analysis_md,v=>doc.analysis_md=v,5);
      for(const c of doc.children){const title=c.label||c.key;form.append(node('h3',title));textField(form,title+'题干',c.stem_md,v=>c.stem_md=v);for(const o of c.options||[])textField(form,title+'选项 '+o.key,o.markdown,v=>o.markdown=v);textField(form,title+'答案',c.answer_md,v=>c.answer_md=v);textField(form,title+'解析',c.analysis_md,v=>c.analysis_md=v,4);}
    }else{
      textField(form,'题干',fields.stem,v=>fields.stem=v,6);for(const [key,value] of Object.entries(fields.options))textField(form,'选项 '+key,value,v=>fields.options[key]=v);
      textField(form,'答案',fields.answer,v=>fields.answer=v);textField(form,'解析',fields.analysis,v=>fields.analysis=v,5);
    }
    const submit=node('button','保存题目修改');submit.type='submit';form.append(submit);
    form.addEventListener('submit',async e=>{e.preventDefault();submit.disabled=true;try{
      await api('content',{question_id:data.question.id,question_version:data.question.version,expected_content_revision:data.content_revision_id,document:doc,fields});status('题目已保存；已有考试保留原题版本。');data.units.forEach(u=>{editors.delete(u.id);suggestions.delete(u.id);});await load();
    }catch(err){status(err.message);}finally{submit.disabled=false;}});
    panel.append(form);return panel;
  };
  const openGroup=async(qid,container)=>{
    const data=await api('question?id='+encodeURIComponent(qid));container.replaceChildren();
    const answerSource=node('div');answerSource.innerHTML=data.html;const solution=answerSource.querySelector('.question-solution');if(solution){const answers=node('details',undefined,'bank-reference');answers.append(node('summary','参考答案与解析'),solution);container.append(answers);math(solution);}
    const typeLabel=node('label','整题类型'),typeSelect=node('select');for(const [value,text] of [['single_choice','单选题'],['multiple_choice','多选题'],['experiment','实验题'],['solution','解答题'],['fill','填空题']])typeSelect.append(new Option(text,value));typeSelect.value=data.question.bank_type;typeSelect.setAttribute('aria-label','整题类型');typeLabel.append(typeSelect);container.append(typeLabel,button('保存整题类型',async()=>{await api('type',{question_id:qid,question_version:data.question.version,bank_type:typeSelect.value});await load();status('整题类型已保存，全部小问一起归类。');}));
    container.append(contentEditor(data,container));
    data.units.forEach(unit=>{
      if(unit.suggestion)suggestions.set(unit.id,unit.suggestion);
      container.append(tagForm(unit));
    });refreshSelection();
  };
  const load=async()=>{
    const query=new URLSearchParams({batch_id:batch,paper_id:paper,search:$('search').value,offset:String(offset),page_size:String(pageSize),question_type:$('type').value,tag_family:tagFamily,tag_id:tagId});
    listing=await api('library?'+query);editors.clear();
    setOptions($('batch'),listing.batches.map(b=>({...b,title:b.title+' · '+(b.import_mode==='paper'?'整卷':'零散')})),'全部批次与手工录题',batch);
    setOptions($('paper'),listing.papers,'全部题目',paper);
    $('results').replaceChildren();
    for(const g of listing.groups){
      const card=node('article',undefined,'bank-question-card'),header=node('div',undefined,'bank-card-heading');
      const label=node('label'),box=node('input');box.type='checkbox';box.dataset.groupIds=JSON.stringify(g.question_ids);box.addEventListener('change',()=>{g.question_ids.forEach(id=>box.checked?selected.add(id):selected.delete(id));refreshSelection();});
      label.append(box,node('span',`原题号 ${g.number||'—'} · ${g.type_label} · ${g.question_ids.length} 道小题 · ${g.tagged_count} 道已有标签`));header.append(label);card.append(header);
      const preview=node('div',undefined,'bank-question-preview');preview.innerHTML=g.html;card.append(preview);math(preview);
      const chips=node('div',undefined,'bank-tag-chips'),seen=new Set();
      const sortedTags=[...g.tags].sort((a,b)=>(familyOrder[a.tag_type]??9)-(familyOrder[b.tag_type]??9));
      for(const t of sortedTags){
        const key=t.tag_type+':'+t.tag_id;
        if(seen.has(key))continue;
        seen.add(key);
        const chipLabel=(familyLabels[t.tag_type]?familyLabels[t.tag_type]+' · ':'')+t.name;
        const chip=button(chipLabel,()=>applyTagFilter(t.tag_type,t.tag_id,true));
        chip.className='bank-tag-chip bank-tag-chip-'+t.tag_type;
        chip.dataset.tagFamily=t.tag_type;chip.dataset.tagId=t.tag_id;
        chip.setAttribute('aria-pressed',String(t.tag_type===tagFamily&&t.tag_id===tagId));
        chip.title='点击筛选该标签的相关题目';
        chips.append(chip);
      }
      card.append(chips);
      const reference=node('details',undefined,'bank-reference');reference.append(node('summary','展开答案与解析'));const solution=node('div');solution.innerHTML=g.solution_html;reference.append(solution);card.append(reference);reference.addEventListener('toggle',()=>{if(reference.open)math(solution);});
      const details=node('details');details.append(node('summary','编辑题目、题型与标签管理'));const content=node('div');details.append(content);
      details.addEventListener('toggle',async()=>{if(!details.open||details.dataset.loaded)return;details.dataset.loaded='1';content.textContent='正在加载…';try{await openGroup(g.question_ids[0],content);}catch(e){delete details.dataset.loaded;content.textContent=e.message;}});
      card.append(details);$('results').append(card);
    }
    if(!listing.groups.length)$('results').append(node('p','当前范围没有题目。可先导入并确认入库。'));
    $('page').textContent=`第 ${Math.floor(offset/pageSize)+1} / ${Math.max(1,Math.ceil(listing.total/pageSize))} 页 · ${listing.total} 道大题`;
    $('prev').disabled=offset===0;$('next').disabled=offset+pageSize>=listing.total;refreshSelection();
  };
  const run=fn=>async()=>{try{await fn();}catch(e){status(e.message);}};
  $('filter').addEventListener('click',run(async()=>{offset=0;selected.clear();syncUrl();await load();}));
  $('batch').addEventListener('change',run(async()=>{batch=$('batch').value;paper='';offset=0;selected.clear();syncUrl();await load();}));
  $('paper').addEventListener('change',run(async()=>{paper=$('paper').value;batch='';offset=0;selected.clear();syncUrl();await load();}));
  $('type').addEventListener('change',run(async()=>{offset=0;selected.clear();syncUrl();await load();}));
  $('size').addEventListener('change',run(async()=>{pageSize=Number($('size').value);offset=0;syncUrl();await load();}));
  $('tag-clear').addEventListener('click',run(async()=>{tagFamily='';tagId='';offset=0;selected.clear();syncTagTreeSelection();syncUrl();await load();}));
  $('select-all').addEventListener('click',()=>{selected.clear();listing.scope_question_ids.forEach(id=>selected.add(id));refreshSelection();});
  $('clear').addEventListener('click',()=>{selected.clear();refreshSelection();});
  $('prev').addEventListener('click',run(async()=>{offset=Math.max(0,offset-pageSize);syncUrl();await load();root.querySelector('.bank-main')?.scrollIntoView?.({block:'start'});}));
  $('next').addEventListener('click',run(async()=>{offset+=pageSize;syncUrl();await load();root.querySelector('.bank-main')?.scrollIntoView?.({block:'start'});}));
  const poll=async()=>{
    if(polling||!jobIds.length)return;polling=true;
    try{
      const result=await api('jobs?'+jobIds.map(id=>'id='+encodeURIComponent(id)).join('&'));
      for(const job of result.jobs){
        if(job.result.status==='suggested'&&job.candidate){
          const expected=job.result.expected;
          suggestions.set(job.question_id,{candidate:job.candidate,expected});editors.get(job.question_id)?.showSuggestion();
        }
      }
      const reasons={budget_blocked:'调用预算或每日限额已用完',missing_secret:'未配置模型密钥',missing_model:'未配置模型名称',invalid_model_output:'模型返回的标签无效',llm_provider_not_configured:'大模型配置已停用',secret_unavailable:'模型密钥无法读取'};
      const failures=result.jobs.filter(j=>j.status==='failed').map(j=>reasons[j.error_code]||j.error_code||'生成失败，请重试');
      const active=renderProgress(result.jobs,jobIds.length);
      status(failures.length?'失败原因：'+[...new Set(failures)].join('；'):'');refreshSelection();
      if(active)setTimeout(poll,2500);
      else {sessionStorage.removeItem(jobStorageKey); jobIds=[];generationButtons();}
    }catch(e){status('进度查询暂时失败：'+e.message+'；5 秒后自动重试。后台任务可能仍在继续。');setTimeout(poll,5000);}finally{polling=false;}
  };
  const generate=async(onlyMissing)=>{
    if(!selected.size)throw Error('请先选择题目或选中当前批次全部题目');
    if(jobIds.length)throw Error('当前 AI 任务仍在进行，请等待完成后再发起');
    if(submitting)return;
    submitting=true;generationButtons();
    try{
      status('正在提交 AI 标签任务…');
      const result=await api('generate',{question_ids:[...selected],only_missing:onlyMissing,request_key:requestKey()});
      jobIds=[...new Set([...jobIds,...result.job_ids])];sessionStorage.setItem(jobStorageKey,JSON.stringify(jobIds));
      if(jobIds.length){renderProgress(jobIds.map(id=>({id,status:'queued',result:{}})),jobIds.length);await poll();}
      else {$('ai-progress').hidden=true;status(`没有需要生成的题目；已跳过 ${result.skipped.length} 道已有标签题。`);sessionStorage.removeItem(jobStorageKey);}
    }finally{submitting=false;generationButtons();}
  };
  $('ai-missing').addEventListener('click',run(()=>generate(true)));$('ai').addEventListener('click',run(()=>generate(false)));
  $('save-ai').addEventListener('click',run(async()=>{
    const entries=[...selected].filter(id=>suggestions.has(id)).map(id=>{const s=suggestions.get(id);return {question_id:id,question_version:s.expected.question_version,expected_revision:s.expected.tag_revision,...Object.fromEntries(['knowledge','ability','literacy'].map(kind=>[kind,(s.candidate[kind+'_tags']||[]).map(t=>t.id)]))};});
    if(!entries.length)throw Error('没有可保存的 AI 建议');
    const result=await api('tags',{entries});entries.forEach(e=>suggestions.delete(e.question_id));status(result.message);refreshSelection();await load();
  }));
  $('save-paper').addEventListener('submit',async e=>{e.preventDefault();try{const title=new FormData(e.currentTarget).get('title');const result=await api('paper',{title,question_ids:[...selected]});paper=result.paper.id;batch='';offset=0;await load();status('试卷已保存，可以前往教师工作台新建考试。');}catch(err){status(err.message);}});
  const loadTokens=async()=>{const result=await api('tokens');$('tokens').replaceChildren();for(const t of result.tokens){const row=node('p',t.name+' · '+t.expires_at+' · '+(t.revoked_at?'已撤销':'有效'));if(!t.revoked_at)row.append(button('撤销',async()=>{await api('tokens/revoke',{id:t.id});await loadTokens();}));$('tokens').append(row);}};
  $('token').addEventListener('submit',async e=>{e.preventDefault();try{const form=new FormData(e.currentTarget);const result=await api('tokens',{name:form.get('name'),days:Number(form.get('days'))});const output=$('token-result');output.replaceChildren(node('p','接入凭证（仅显示一次）：'));const input=node('input');input.value=result.token;input.readOnly=true;input.setAttribute('aria-label','Agent 接入凭证');output.append(input,button('复制凭证',async()=>navigator.clipboard.writeText(result.token)),button('隐藏凭证',async()=>output.replaceChildren()));await loadTokens();}catch(err){status(err.message);}});
  (async()=>{try{catalog=await api('taxonomy');renderTagTree();if(initialSearch)$('search').value=initialSearch;if(initialType)$('type').value=initialType;$('size').value=String(pageSize);if(tagFamily&&tagId){if(catalog?.[tagFamily]?.some(t=>t.id===tagId))syncTagTreeSelection();else{tagFamily='';tagId='';syncUrl();status('该标签未在当前启用目录中，已显示全部题目。');}}await load();await loadTokens();try{jobIds=JSON.parse(sessionStorage.getItem(jobStorageKey)||'[]');}catch{}generationButtons();if(jobIds.length)await poll();}catch(e){status(e.message);}})();
})();
