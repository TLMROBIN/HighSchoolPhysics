'use strict';
(() => {
  const $ = s => document.querySelector(s);
  const {items, staff, exam, selected} = JSON.parse($('#data').textContent);
  const video = $('video'), status = $('[role=status]');
  let current, part = -1, rate = 1, active = -1;
  function button(parent, text, action) {
    const b = document.createElement('button');
    b.textContent = text;
    b.onclick = action;
    $(parent).appendChild(b);
    return b;
  }
  function url(item, op) {
    return 'videos?' + new URLSearchParams({exam, q:item.id, op, version:item.version});
  }
  function mark(parent, index) {
    Array.from($(parent).children).forEach((b,i) => b.setAttribute('aria-pressed',String(i===index)));
  }
  [0.75,1,1.25,1.5,1.75,2].forEach((r,i) => button('#speed', r+'×', () => {
    video.defaultPlaybackRate = video.playbackRate = rate = r;
    mark('#speed',i);
  }));
  mark('#speed',1);
  video.ontimeupdate = () => {
    if(!current)return;
    const i = part >= 0 ? part : current.chapters.filter(c=>c[0]<=video.currentTime).length-1;
    if (i!==active) {mark('#chapters',i); active=i;}
  };
  video.onerror = () => status.textContent='暂时无法播放，请检查网络或刷新页面。';
  async function send(item,op,file,quality) {
    const suffix=op==='upload'?'&quality='+quality:'';
    const res = await fetch(url(item,op)+suffix,{method:'POST',body:file,headers:{'Content-Type':'video/mp4'}});
    if(!res.ok) throw Error((await res.json()).message || '操作失败，请检查文件或权限');
  }
  function playSection(i) {
    if (current.parts) {
      part=i;
      video.src=url(current,'play')+(i<0?'':'&part='+i);
      video.defaultPlaybackRate=video.playbackRate=rate;
    } else {
      video.currentTime=current.chapters[i][0];
    }
    mark('#chapters',i);
    active=i;
    video.play().catch(e=>{if(e.name!=='AbortError')status.textContent='请点播放键继续';});
  }
  video.onended=()=>{if(part>=0 && part+1<current.chapters.length)playSection(part+1);};
  video.onwaiting=()=>status.textContent='正在缓冲…';
  video.onplaying=()=>status.textContent=part>=0?'正在分节播放，结束后自动进入下一节。':'';
  function show(item) {
    part=-1;
    history.replaceState(null,'','videos?'+new URLSearchParams({exam,q:item.id}));
    current=item;
    active=-1;
    mark('nav',items.indexOf(item));
    status.textContent='';
    video.pause();
    video.removeAttribute('src');
    video.load();
    if(item.chapters.length) video.src=url(item,'play');
    video.defaultPlaybackRate=video.playbackRate=rate;
    $('#title').textContent='第 '+item.number+' 题 · '+(item.chapters.length?'讲解小节':'待上传');
    $('#chapters').textContent='';
    $('#manage').textContent='';
    if(item.parts)button('#manage','从头播放完整视频',()=>playSection(-1));
    item.chapters.forEach(([t,title],i) => button('#chapters', Math.floor(t/60)+':'+String(Math.floor(t%60)).padStart(2,'0')+'　'+title,()=>{
      playSection(i);
    }));
    if(!staff) return;
    const panel=$('#manage');

    const stem=document.createElement('p');
    stem.textContent='第 '+item.number+' 题　'+item.stem;
    panel.appendChild(stem);
    if(item.chapters.length) button('#manage',item.published?'撤下讲解':'核对后向本次参考学生开放',async()=>{
      if(!confirm('确认'+(item.published?'撤下':'开放')+'第 '+item.number+' 题讲解？'))return;
      try{await send(item,item.published?'hide':'publish');location.reload();}
      catch(e){alert(e.message);}
    });
    const input=document.createElement('input');
    input.type='file';input.multiple=true;input.accept='video/mp4';
    const quality=document.createElement('select');
    quality.setAttribute('aria-label','播放清晰度');
    quality.add(new Option('默认 720p（低分辨率保持原样）','720'));
    quality.add(new Option('保留源文件分辨率','source'));
    panel.appendChild(quality);
    panel.appendChild(input);
    button('#manage','上传草稿（多选按题号匹配）',async function(){
      const files=Array.from(input.files);
      if(!files.length)return alert('请选择 MP4 文件');
      const plan=files.map(f=>{
        if(files.length===1)return item;
        const m=f.name.match(/^(?:第|Q)0*(\d+)(?:题|[. _-])/i);
        const matches=items.filter(x=>m && Number(x.number)===Number(m[1]));
        return matches.length===1?matches[0]:null;
      });
      if(plan.includes(null)||new Set(plan).size!==plan.length)return alert('题号缺失或重复，请按第01题或Q01命名，或逐题上传');
      if(!confirm('已存在的视频会被替换并撤回为草稿。请核对：\n'+plan.map((x,i)=>files[i].name+' → 第'+x.number+'题').join('\n')))return;
      const mode=quality.value;
      this.disabled=quality.disabled=true;
      for(let i=0;i<plan.length;i++){
        this.textContent='上传 '+(i+1)+' / '+plan.length;
        try{await send(plan[i],'upload',files[i],mode);}
        catch(e){alert(files[i].name+'：'+e.message+'。此前成功的草稿已保留。');break;}
      }
      location.reload();
    });
  }
  items.forEach(item=>button('nav',(item.chapters.length?'▶ ':'')+item.number+(staff&&item.chapters.length&&!item.published?' 草稿':''),()=>show(item)));
  const first=selected?items.find(x=>x.id===selected):items[0];
  if(first)show(first);
  else status.textContent='暂无开放的讲解';
})();
