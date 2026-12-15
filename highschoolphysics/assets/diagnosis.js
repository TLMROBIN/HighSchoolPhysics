(() => {
  const key=()=>globalThis.crypto?.randomUUID?.()||'diagnosis-'+Date.now()+'-'+Math.random().toString(36).slice(2);
  const reports={knowledge_gap:'相关知识不记得或一直没弄懂',knowledge_retrieval:'知识记得，但当时没想到用它',condition:'题意或关键条件没理解清楚',model:'不知道对应哪种物理模型',plan:'知道规律，但步骤接不起来',execution:'列式、计算或检查结果出了问题',time:'没做到、时间不够或漏答',unsure:'说不清最先卡在哪里'};
  const legacy={condition:'题意与条件',model:'模型与规律',plan:'思路与步骤',execution:'列式、计算或检验',unsure:'说不清卡在哪里'};
  const corrections={forgot:'这一步的知识当时不记得了',never_understood:'这一步的概念一直没理解清楚',not_recalled:'知识记得，但没想到用在这里',missed:'漏看或忽略了关键条件',untranslated:'读到了条件，但不懂它的物理含义',model_unrecognized:'条件理解了，但没认出物理模型',chain_broken:'相关规律都知道，但步骤接不起来',formula_misused:'公式适用、对象或列式不对',arithmetic:'计算、符号或单位出错',unchecked:'结果检查没有发现问题',ran_out:'当时时间不够',not_reached:'当时没做到',omitted:'会做，但漏答了',unsure:'还无法确定'};
  const esc=x=>String(x??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  document.querySelectorAll('[data-diagnosis-wrong]').forEach(panel=>{
    const body=panel.querySelector('[data-diagnosis-body]'),target=panel.querySelector('[data-diagnosis-target]');let state=null,busy=false,generation=0,pollTimer=null,pollAttempts=0;
    function clearPoll(){if(pollTimer){clearTimeout(pollTimer);pollTimer=null;}}
    const requestedTarget=new URLSearchParams(location.search).get('diagnosis_question');
    if(requestedTarget&&[...target.options].some(option=>option.value===requestedTarget))target.value=requestedTarget;
    async function call(action,p={}){const r=await fetch('api/learning/diagnosis-'+action,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({protocol_version:3,wrong_id:panel.dataset.diagnosisWrong,question_id:target.value,...p})}),d=await r.json();if(!r.ok||!d.ok)throw new Error(d.error?.message||d.message||'操作失败，请重试');return d.result;}
    function event(name,p={}){return perform('event',{session_id:state.session_id,cursor:state.cursor,event:name,request_key:key(),...p});}
    function renderUnavailable(result){
      clearPoll();
      body.innerHTML=`<p>${esc(result.message)}</p><button type="button" class="secondary" data-diagnosis-refresh>重新检查</button>`;
      if((result.job_status==='queued'||result.job_status==='running')&&panel.open&&pollAttempts<12){
        const gen=generation;
        pollTimer=setTimeout(()=>{pollTimer=null;if(panel.open&&gen===generation){pollAttempts++;load(true);}},5000);
      }
    }
    function choose(result){
      clearPoll();
      state=result.state;
      if(!result.available){renderUnavailable(result);return;}
      pollAttempts=0;
      const report=state?.self_report||'unsure',checked=state?.checked_count||0;
      body.innerHTML=`<form data-diagnosis-start><p>选择这次怎样找卡点。全程只需点选，不影响正常重做。</p><label>回想最初做这道题时，最接近你的情况<select name="self_report" ${checked?'disabled':''}>${Object.entries(reports).map(([k,v])=>`<option value="${k}" ${k===report?'selected':''}>${v}</option>`).join('')}</select></label><div class="diagnosis-actions"><button name="mode" value="quick">粗略诊断</button><button name="mode" value="deep" class="secondary">精细诊断</button></div><p class="diagnosis-note">粗略：围绕一处困难做少量检查，保留待排查原因；精细：发现受阻动作后，追问前置理解与新应用，找到线索即可停止。</p></form>${state?`<p class="diagnosis-note">已有${state.mode==='quick'?'粗略':'精细'}诊断记录${checked?'，已检查 '+checked+' 个环节；选择另一方式会保留已有选择':''}。</p><button class="secondary" data-diagnosis-resume>${state.status==='active'?'继续已有诊断':'查看已有结果'}</button>`:''}`;
    }
    function adaptiveForm(kind,q,title){
      const btnText=kind==='practice'?'提交小练习':kind==='verify'?'提交再检查':'提交并检查';
      return `<form data-adaptive-answer="${kind}"><fieldset><legend>${esc(title)}</legend><p>${esc(q.prompt)}</p>${q.options.map((o,i)=>`<label class="diagnosis-option"><input type="radio" name="answer" value="${i}" required><span>${esc(o)}</span></label>`).join('')}<label class="diagnosis-option"><input type="radio" name="answer" value="-1" required><span>还说不清 / 不知道怎么选</span></label></fieldset><button>${btnText}</button>${q.report_button||''}</form>`;
    }
    function renderFeedbackCard(fb,{prefix='刚完成的检查',allowReveal=true}={}){
      if(!fb)return '';
      const cls=fb.passed===true?'is-pass':fb.passed===false?'is-fail':'is-unsure';
      const badge=fb.passed===true?'✓ 回答正确':fb.passed===false?'✗ 未选对':'？ 暂未确定';
      const head=`<div class="diagnosis-fb-head"><span class="diagnosis-badge ${cls}">${badge}</span><strong>${esc(prefix)}${fb.stage?' · '+esc(fb.stage):''}</strong></div>`;
      const prompt=fb.prompt?`<p class="diagnosis-fb-prompt">${esc(fb.prompt)}</p>`:'';
      const chosen=fb.selected_text?`<p class="diagnosis-fb-meta">你的选择：<strong>${esc(fb.selected_text)}</strong></p>`:'';
      let detail='';
      if(fb.revealed){
        if(fb.passed!==true&&fb.reference_text)detail+=`<p class="diagnosis-fb-meta">参考答案：<strong>${esc(fb.reference_text)}</strong></p>`;
        if(fb.explanation)detail+=`<p class="diagnosis-fb-exp">科学依据：${esc(fb.explanation)}</p>`;
        if(allowReveal&&fb.passed!==true)detail+='<p class="diagnosis-note">已展开本步解析；可继续完成下方排查，后续结果将记为参考学习。</p>';
      }else if(allowReveal&&fb.can_reveal){
        detail+='<p class="diagnosis-note">为了准确找出卡点，先不直接剧透答案——下面会顺着这个卡点继续排查，定位完成后立即展示完整解析。</p>';
        detail+=`<button type="button" class="secondary" data-diagnosis-reveal="${esc(fb.node)}">我想先看这一步的答案与解析</button>`;
      }
      return `<div class="diagnosis-feedback ${cls}">${head}${prompt}${chosen}${detail}${fb.report_button||''}</div>`;
    }
    function renderExerciseResult(title,item,{hideDetail=false}={}){
      const cls=item.passed===true?'is-pass':item.passed===false?'is-fail':'is-unsure';
      const badge=item.passed===true?'✓ 通过':item.passed===false?'✗ 仍需练习':'？ 尚不能判断';
      let bodyHtml=`<div class="diagnosis-fb-head"><span class="diagnosis-badge ${cls}">${badge}</span><strong>${esc(title)}</strong></div>`;
      if(item.prompt)bodyHtml+=`<p class="diagnosis-fb-prompt">${esc(item.prompt)}</p>`;
      if(item.selected_text)bodyHtml+=`<p class="diagnosis-fb-meta">你的选择：<strong>${esc(item.selected_text)}</strong></p>`;
      if(hideDetail){
        bodyHtml+='<p class="diagnosis-note">先完成下方的独立再检查，再查看之前的参考答案与讲解。</p>';
      }else{
        if(item.passed!==true&&item.reference_text)bodyHtml+=`<p class="diagnosis-fb-meta">参考答案：<strong>${esc(item.reference_text)}</strong></p>`;
        if(item.feedback)bodyHtml+=`<p class="diagnosis-fb-exp">科学依据：${esc(item.feedback)}</p>`;
      }
      return `<div class="diagnosis-feedback ${cls}">${bodyHtml}${item.report_button||''}</div>`;
    }
    function renderAdaptive(){
      let html=`<p class="diagnosis-progress">${state.mode==='quick'?'粗略诊断':'精细诊断'} · 已完成 ${state.checked_count} 个检查</p>`;
      if((state.reflection||state.step)&&state.last_feedback){
        html+=renderFeedbackCard(state.last_feedback,{prefix:'刚完成的检查',allowReveal:true});
      }
      if(state.reflection){html+=`<form data-diagnosis-locate><fieldset><legend>${esc(state.reflection.prompt)}</legend>${state.reflection.options.map(o=>`<label class="diagnosis-option"><input type="radio" name="reason" value="${esc(o.value)}" required><span>${esc(o.label)}</span></label>`).join('')}</fieldset><button>继续定位</button></form><p class="diagnosis-note">回顾单独记录；不会仅凭这一项认定错因。</p>`;}
      else if(state.step){const q=state.step;html+=`<h4>${esc(q.stage)}</h4>${q.hint?`<p class="diagnosis-hint">最小线索：${esc(q.hint)}</p>`:''}`+adaptiveForm('probe',q,'选择符合物理关系的一项');}
      else{
        const q=state.summary;
        const hideForVerify=Boolean(state.verification?.ready&&!state.verification?.answered);
        html+=`<h4>${q.category==='insufficient'?'本次暂未明确归因':'待验证的原因：'+esc(q.label)}</h4>${q.location?`<p>卡住的动作：${esc(q.location)}</p>`:''}<p class="diagnosis-note">${esc(q.strength)}</p><ul>${q.evidence.map(x=>'<li>'+esc(x)+'</li>').join('')}</ul>${q.alternatives.length?'<p>还需排查：'+q.alternatives.map(esc).join('、')+'</p>':''}${q.cautions.map(x=>'<p class="diagnosis-note">'+esc(x)+'</p>').join('')}<h4>下一步练什么</h4><p>${esc(q.next_action)}</p>`;
        if(state.reviews&&state.reviews.length){
          html+='<section class="diagnosis-review-section"><h4>每步检查对错与解析复盘</h4>';
          if(hideForVerify){
            html+='<p class="diagnosis-note">独立再检查已到期，先完成下方无提示再检查，完成后即可回看全部步骤解析。</p>';
          }else{
            html+='<div class="diagnosis-review-list">'+state.reviews.map((item,idx)=>renderFeedbackCard(item,{prefix:`第 ${idx+1} 步`,allowReveal:false})).join('')+'</div>';
          }
          html+='</section>';
        }
        if(state.self_report!=='time'){
          const practice=state.exercise,verify=state.verification;
          html+=practice.answered?renderExerciseResult('针对性小练习',practice,{hideDetail:hideForVerify}):adaptiveForm('practice',practice,'做一个应用小练习（可选）');
          html+=verify.answered?renderExerciseResult('隔天独立再检查',verify,{hideDetail:false}):verify.ready?adaptiveForm('verify',verify,'独立再检查：不同题面，不提供提示'): `<p class="diagnosis-note">${verify.available_at?'完成练习满24小时后，可回到这里做不同题面的无提示检查。':'先完成小练习，满24小时后再做不同题面的检查。'}通过小检查不会直接记为整题掌握。</p>`;
        }
        html+=`<details><summary>查看思维动作检查进度</summary><ol>${q.trace.map(t=>`<li>${esc(t.stage)}：${esc(t.label)}</li>`).join('')}</ol>${hideForVerify?'<p>先完成独立再检查，再查看之前的科学依据。</p>':state.findings.map(f=>`<p>${esc(f.stage)}：${esc(f.explanation)}</p>`).join('')}</details><p>这个候选符合你当时的情况吗？</p><div class="diagnosis-actions"><button class="secondary" data-diagnosis-confirm="agree">比较符合</button><button class="secondary" data-diagnosis-confirm="different">不符合，我要更正</button><button class="secondary" data-diagnosis-confirm="unsure">还说不清</button></div>`;
        if(state.confirmation)html+='<p role="status">已记录：'+esc({agree:'比较符合',different:'暂不采用候选',unsure:'尚不能确认'}[state.confirmation])+'</p>';
        if(state.confirmation==='different')html+=`<form data-diagnosis-revise><label>我的判断<select name="reason">${Object.entries(corrections).map(([k,v])=>`<option value="${k}">${esc(v)}</option>`).join('')}</select></label><button>保存更正</button></form>`;
      }
      if(state.status==='active')html+='<button class="secondary" data-diagnosis-event="finish">先结束，查看已有线索</button>';
      if(state.mode==='quick')html+='<button class="secondary" data-diagnosis-event="deepen">继续精细诊断</button>';
      if(state.assisted)html+='<p class="diagnosis-note">本次已有线索或讲解，今天继续重做记为学习练习；之后独立复习再验证掌握。</p>';
      body.innerHTML=html;
    }
    function render(result){
      clearPoll();
      state=result.state;
      if(!result.available){renderUnavailable(result);return;}
      pollAttempts=0;
      if(!state){choose(result);return;}
      if(state.protocol_version===3){renderAdaptive();return;}
      const modern=state.protocol_version===2;
      const prior=state.prior_checks||0,total=state.total-prior;
      const progress=state.status==='active'?`本次 ${Math.min(state.cursor-prior+1,total)}/${total}${prior?'（保留之前 '+prior+' 个检查）':''}`:'已检查 '+(state.checked_count??state.findings.length)+' 个环节';
      let html=`<p class="diagnosis-progress">${state.mode==='quick'?'粗略诊断':'精细诊断'} · ${progress} · 最初情况：${esc((modern?reports:legacy)[state.self_report]||'待排查')}</p>`;
      if(!modern)html+='<p class="diagnosis-note">这是此前保存的检查记录，继续完成不会改写原记录。</p>';
      if(state.reflection){
        if(state.step)html+=`<p>刚才检查：${esc(state.step.prompt)}</p>${state.step.report_button||''}`;
        html+=`<form data-diagnosis-locate><fieldset><legend>${esc(state.reflection.prompt)}</legend>${state.reflection.options.map(o=>`<label class="diagnosis-option"><input type="radio" name="reason" value="${esc(o.value)}" required><span>${esc(o.label)}</span></label>`).join('')}</fieldset><button>记录并继续定位</button></form><p class="diagnosis-note">你的回顾是一条线索，系统还会结合刚才的检查与提示反应。</p><button class="secondary" data-diagnosis-event="finish">结束诊断，继续重做</button>`;
      }else if(state.step){
        const s=state.step;html+=`<h4>${esc(s.stage)}</h4><p>${esc(s.prompt)}</p>${s.report_button||''}`;
        const canAnswer=modern?s.can_answer:!s.answered;
        if(s.hint)html+=`<p class="diagnosis-hint">${s.hint_level===1?'线索提醒':'进一步说明'}：${esc(s.hint)}</p>`;
        if(canAnswer)html+=`<form data-diagnosis-answer><fieldset><legend>${s.answered?'收到提醒后，再试着选一次':'先不看提示，选择你认为合适的一项'}</legend>${s.options.map((o,i)=>`<label class="diagnosis-option"><input type="radio" name="answer" value="${i}" required><span>${esc(o)}</span></label>`).join('')}${modern?'<label class="diagnosis-option"><input type="radio" name="answer" value="-1" required><span>还说不清 / 不知道怎么选</span></label>':''}</fieldset><button>${s.answered?'再检查一次':'检查这一步'}</button></form>`;
        if(state.feedback){const f=state.feedback;html+=`<p class="diagnosis-feedback">${esc(f.message||(f.passed?'这一步已通过。':'这一步仍需检查。'))}${f.assisted?'（借助提示）':''}${f.explanation?esc(f.explanation):''}</p>`;}
        if(modern?s.can_hint:!s.answered&&s.can_hint)html+='<button class="secondary" data-diagnosis-event="hint">给我一点提醒</button>';
        if(modern?s.can_next:state.feedback)html+=`<button data-diagnosis-event="next">${state.cursor+1===state.total?'查看卡点分类':'检查下一环'}</button>`;
        html+='<button class="secondary" data-diagnosis-event="finish">结束诊断，查看已有线索</button>';
      }else if(modern){
        const s=state.summary;
        html+=`<h4>${s.category==='insufficient'?'本次尚未明确定位':'本次更接近：'+esc(s.label)}</h4><p class="diagnosis-note">${esc(s.strength)}</p><h4>为什么这样归类</h4>${s.evidence.length?'<ul>'+s.evidence.map(x=>'<li>'+esc(x)+'</li>').join('')+'</ul>':'<p>已完成的检查尚不足以区分具体错因，不强行归类。</p>'}${s.cautions.map(x=>'<p class="diagnosis-note">'+esc(x)+'</p>').join('')}<h4>下一步怎么做</h4><p>${esc(s.next_action)}</p><details><summary>查看本题思维链的检查情况</summary><ol class="diagnosis-chain">${s.trace.map(t=>`<li><strong>${esc(t.stage)}</strong>：${esc(t.label)}</li>`).join('')}</ol></details><p class="diagnosis-note">${esc(s.message)}</p>`;
        html+='<p>这个分类符合你当时的情况吗？</p><div class="diagnosis-actions"><button class="secondary" data-diagnosis-confirm="agree">比较符合</button><button class="secondary" data-diagnosis-confirm="different">不符合，我要更正</button><button class="secondary" data-diagnosis-confirm="unsure">还说不清</button></div>';
        if(state.confirmation)html+='<p role="status">已记录：'+esc({agree:'比较符合',different:'暂不采用这项定位',unsure:'尚不能确认'}[state.confirmation])+'</p>';
        if(state.confirmation==='different')html+=`<form data-diagnosis-revise><label>更接近你的情况<select name="reason">${Object.entries(corrections).map(([k,v])=>`<option value="${k}">${esc(v)}</option>`).join('')}</select></label><button>保存我的更正</button></form>`;
      }else{
        html+='<h4>此前检查小结</h4><p>'+esc(state.message)+'</p><details><summary>查看各步依据</summary>'+state.findings.map(f=>`<p><strong>${esc(f.stage)}：${f.passed?'通过':'待检查'}</strong> ${esc(f.explanation)}</p>`).join('')+'</details>';
      }
      if(state.mode==='quick'&&!state.reflection)html+='<button class="secondary" data-diagnosis-event="deepen">继续精细诊断</button>';
      if(state.assisted)html+='<p class="diagnosis-note">本次已有提示或讲解，今天接着重做会记为学习练习；之后独立复习再验证掌握。</p>';
      body.innerHTML=html;
    }
    async function perform(action,p){clearPoll();if(busy)return;busy=true;target.disabled=true;body.querySelectorAll('button').forEach(b=>b.disabled=true);try{render(await call(action,p));}catch(error){let out=body.querySelector('[data-diagnosis-error]');if(!out){out=document.createElement('p');out.dataset.diagnosisError='';out.setAttribute('role','alert');body.append(out);}out.textContent=error.message;body.querySelectorAll('button').forEach(b=>b.disabled=false);}finally{busy=false;target.disabled=false;}}
    body.addEventListener('submit',e=>{e.preventDefault();const f=e.target;if(f.matches('[data-adaptive-answer]')){event(f.dataset.adaptiveAnswer,{answer:Number(f.elements.answer.value)});}else if(f.matches('[data-diagnosis-start]')){const p={mode:e.submitter.value,self_report:f.elements.self_report.value};if(state?.protocol_version>=2)event('select-mode',p);else if(state){if(p.mode==='deep'&&state.mode==='quick')event('deepen');else render({available:true,state});}else perform('start',p);}else if(f.matches('[data-diagnosis-answer]'))event('answer',{answer:Number(f.elements.answer.value)});else if(f.matches('[data-diagnosis-locate]'))event('locate',{reason:f.elements.reason.value});else if(f.matches('[data-diagnosis-revise]'))event('revise',{reason:f.elements.reason.value});});
    body.addEventListener('click',e=>{if(e.target.closest('[data-diagnosis-refresh]')){pollAttempts=0;load();return;}if(e.target.closest('[data-diagnosis-resume]')){render({available:true,state});return;}const reveal=e.target.closest('[data-diagnosis-reveal]');if(reveal){event('reveal',{node:reveal.dataset.diagnosisReveal});return;}const b=e.target.closest('[data-diagnosis-event],[data-diagnosis-confirm]');if(b)event(b.dataset.diagnosisEvent||'finish',{confirmation:b.dataset.diagnosisConfirm||''});});
    async function load(silent=false){clearPoll();const current=++generation;if(!silent){pollAttempts=0;body.textContent='正在读取诊断…';}try{const r=await call('state');if(current===generation){if(location.hash==='#diagnosis'&&r.state)render(r);else choose(r);}}catch(error){if(current===generation)body.textContent=error.message;}}
    target.addEventListener('change',()=>{clearPoll();pollAttempts=0;if(panel.open)load();});
    panel.addEventListener('toggle',()=>{clearPoll();pollAttempts=0;if(!panel.open)return;});
    panel.addEventListener('toggle',()=>{if(panel.open)load();});
    // Following a learning-map suggestion explicitly opens this read-only view.
    if(location.hash==='#diagnosis' && panel===document.querySelector('[data-diagnosis-wrong]')){
      panel.id='diagnosis';panel.open=true;panel.scrollIntoView({block:'start'});
    }
  });
})();
