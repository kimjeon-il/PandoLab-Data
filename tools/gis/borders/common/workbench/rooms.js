// Workspace membership is independent of the review selection and map journal.
const workrooms=(()=>{
 let rooms=[],room,dates=[],requested=sessionStorage.getItem('workroom'),writing=0;
 const menu=el('rooms-menu'),picker=el('room-picker'),periods=el('periods');
 const scope=el('scope'),tick=el('ticks'),labels=el('tick-labels');
 let whole=false,historySource,historyId,timelineSource,timelineId,timelineRoom,requestedDay,slideFrame;
 const historyRows=new Map();
 let attachment;
 function key(){return pinned?'':room?.preview?.digest||''}
 function replacePeriods(rows,from,to,values){
  const kept=[];
  for(const [a,b,...rest] of rows){
   if(last(b)<from||first(a)>to)kept.push([a,b,...rest]);
   else{
    if(first(a)<from)kept.push([a,shift(from,0,0,-1),...rest]);
    if(last(b)>to)kept.push([shift(to,0,0,1),b,...rest])
   }
  }
  return kept.concat(values).sort((a,b)=>first(a[0]).localeCompare(first(b[0])))
 }
 async function project(base){
  const digest=key();
  if(!digest)return base;
  const id=room.id;
  if(attachment?.digest!==digest||attachment.id!==id){
   const data=await api('rooms',{action:'preview',id,digest});
   if(key()!==digest||room?.id!==id)return base;
   attachment={id,digest,data,index:new Map(),paths:new Map()};
   el('hierarchy').checked=true
  }
  if(cat?.baseCatalog===base&&cat.roomLayer===attachment)return cat;
  const {periods,definitions,exclude,names}=attachment.data;
  const rows=new Map(base.rows.map(f=>[f.id,f]));
  const defs=new Map(definitions.map(f=>[f.id,f]));
  const samples=new Map();
  let start='9999-12-31',end='0001-01-01';
  periods.forEach(([owner,a,b],i)=>{
   const def=defs.get(owner),hash='room:'+digest+':'+i;
   attachment.index.set(hash,i);
   if(def?.sampleGroup){
    if(!samples.has(def.sampleGroup))samples.set(def.sampleGroup,new Map());
    const dates=samples.get(def.sampleGroup);
    for(const day of def.sampleDates??[a]){
     if(day<a||day>b)continue;
     if(!dates.has(day))dates.set(day,[]);
     dates.get(day).push(owner)
    }
   }
   const f=rows.get(owner)||{id:owner,base:def?.name||owner,names:[],life:[],parents:[],geo:[],sources:[],origins:[],occupation:def?.occupation??[]};
   const occupation=def?.occupation?.some(p=>p.regionalOwners?.length)?def.occupation:f.occupation;
   const parents=(def?.parents||[]).map(p=>[p.validFrom,p.validTo,p.parentId]);
   rows.set(owner,{...f,occupation,geo:replacePeriods(f.geo,a,b,[[a,b,hash]]),
    life:replacePeriods(f.life,a,b,[[a,b]]),parents:parents.length?parents:f.parents});
   if(a<start)start=a;
   if(b>end)end=b;
   roomIds.add(owner)
  });
  attachment.samples=samples;
  for(const interval of exclude){
   const [owner,from,to]=Array.isArray(interval)?interval:[interval,start,end];
   const f=rows.get(owner);
   if(f)rows.set(owner,{...f,geo:replacePeriods(f.geo,from,to,[])})
  }
  for(const [owner,change] of Object.entries(names)){
   const f=rows.get(owner);
   if(f)rows.set(owner,{...f,base:change.name,names:f.names.map(([a,b])=>[a,b,change.name])})
  }
  return {...base,rows:[...rows.values()],baseCatalog:base,roomLayer:attachment}
 }
 function guarded(action){
  return async event=>{try{await action(event)}catch(error){fail(error)}};
 }
 function addCountry(id){
  if(room)return change({action:'add',entity:id});
  if(!rooms.length)return manage(null,id);
  txt('add-title',entityName(id)+' 추가');
  const list=el('destinations');list.replaceChildren();
  for(const target of rooms){
   const b=addText(list,'button',target.name);
   b.disabled=target.ids.includes(id);
   if(b.disabled)b.textContent+=' ✓';
   b.onclick=guarded(async()=>{
    await change({id:target.id,version:target.version,action:'add',entity:id});
    picker.close();closeSearch();el('pick').value=''
   })
  }
  el('create-for-country').onclick=()=>{picker.close();manage(null,id)};
  picker.showModal()
 }
 el('cancel-add').onclick=()=>picker.close();
 el('join-room').onclick=guarded(()=>addCountry(picked));
 function bind(row,id){
  if(roomIds.has(id)&&!room?.ids.includes(id))return;
  const included=room?.ids.includes(id),b=addText(row,'button',included?'×':'＋');
  b.title=(included?'작업장에서 빼기 · ':'작업장에 추가 · ')+entityName(id);
  b.setAttribute('aria-label',b.title);
  b.onclick=guarded(async()=>{
   if(included)await change({action:'remove',entity:id});else await addCountry(id);
   closeSearch();el('pick').value=''
  })
 }
 function roster(){
  const box=el('countries');
  box.replaceChildren();
  if(!room)return;
  if(key()&&cat.roomLayer?.digest===key()){
   const notes=cat.roomLayer.data.definitions.filter(d=>d.notes);
   if(notes.length){
    const group=addText(box,'details','');
    addText(group,'summary','정권·관할 기록 · '+notes.length+'건');
    for(const d of notes){
     const item=addText(group,'details','');
     const title=d.name||entityName(d.id);
     addText(item,'summary',d.status==='unmapped-review'?title+' · 영토 미확정':title);
     if(d.start||d.formationMonth){
      const start=d.start||d.formationMonth;
      addText(item,'small',d.end?start+' ~ '+d.end:start+'부터')
     }
     addText(item,'p',d.notes)
    }
   }
   for(const [group,days] of cat.roomLayer.samples){
    const select=document.createElement('select');
    select.setAttribute('aria-label',group+' 비교일');
    select.add(new Option(group+' · 주요 비교일',''));
    for(const day of [...days.keys()].sort())select.add(new Option(day,day));
    if(days.has(date))select.value=date;
    select.onchange=guarded(async()=>{
     const day=select.value;
     if(!day||edit)return;
     menu.hidePopover();
     picked=days.get(day)[0];initialFocus='';
     await go(day);
     if(date!==day||!key())return;
     const ids=new Set(days.get(day));
     const parts=active.filter(o=>ids.has(o.id)).flatMap(o=>o.parts);
     if(parts.length)fitBox(parts.reduce((b,p)=>[Math.min(b[0],p.a),Math.min(b[1],p.b),Math.max(b[2],p.c),Math.max(b[3],p.d)],[Infinity,Infinity,-Infinity,-Infinity]))
    });
    box.append(select)
   }
  }
  if(!room.ids.length)addText(box,'small','담은 국가 없음');
  for(const id of roomIds){
   const row=addText(box,'div','');row.className='room-row';
   const b=addText(row,'button',entityName(id));
   const root=scene(active).roots.get(id);
   b.style.setProperty('--swatch',root?territoryColor(root,picked):'transparent');
   b.setAttribute('aria-pressed',id===picked);
   b.onclick=guarded(async()=>{
    const f=cat.rows.find(r=>r.id===id);
    if(!f)throw Error('이 판본에 없는 객체입니다.');
    menu.hidePopover();await openEntity(f)
   });
   bind(row,id)
  }
 }
 function markHistory(day,ref){
  if(!periods.matches(':popover-open'))return;
  let selected;
  for(const [b,p] of historyRows){
   const here=!!at([p],day),before=ref&&!!at([p],ref);
   b.setAttribute('aria-pressed',String(here));
   b.lastElementChild.textContent=here?'✓':before?'기준':'';
   if(here)selected=b
  }
  if(selected){
   const list=el('history');
   list.scrollTop+=selected.getBoundingClientRect().top-list.getBoundingClientRect().top-(list.clientHeight-selected.offsetHeight)/2
  }
 }
 const calendar=()=>!picked&&!whole;
 function drawTicks(day){
  if(!day)return;
  const years=calendar(),year=Number(day.slice(0,4)),end=years?Math.max(Number(localDay().slice(0,4)),year):dates.length;
  const index=years?year-1:Math.max(0,dates.findLastIndex(a=>a<=day)),max=Math.max(0,end-1);
  tick.max=Math.max(1,max);tick.disabled=!max;tick.value=index;
  tick.setAttribute('aria-label',years?'연도 이동':'변화 시점 이동');
  tick.setAttribute('aria-valuetext',day);
  el('earlier').disabled=years?!index:!dates.some(a=>a<day);
  el('later').disabled=years?index===max:!dates.some(a=>a>day);
  labels.style.setProperty('--done',(max?100*index/max:0)+'%');
  const width=labels.clientWidth,gap=years?72:96;
  const count=Math.max(1,Math.min(max,Math.floor(width/gap)));
  const indices=new Set([index,0,max]);
  if(years){
   const step=[100,200,250,500,1000,2000,5000,10000].find(n=>n>=max/count);
   for(let y=step;y<end;y+=step)indices.add(y-1)
  }else for(let i=1;i<count;i++)indices.add(Math.round(max*i/count));
  labels.replaceChildren();
  if(!end)return;
  const positions=[];
  for(const i of indices){
   const frac=max?i/max:0;
   const x=Math.min(Math.max(0,width-16),Math.max(16,width*frac));
   const show=positions.every(px=>Math.abs(px-x)>gap-5);
   const span=addText(labels,'span','');
   span.style.left=frac*100+'%';
   if(i===index)span.className='current';
   if(show){
    const caption=addText(span,'span',years?String(i+1):dates[i].replaceAll('-','.'));
    caption.style.left=(x-frac*width)+'px';positions.push(x)
   }
  }
 }
 function highlight(d,ref){
  if(!d)return;
  txt('current-day',d);
  if(!periods.matches(':popover-open'))el('review-day').value=d;
  markHistory(d,ref);drawTicks(d)
 }
 function timeline(){
  if(!cat)return;
  scope.hidden=!room;
  scope.options[0].textContent=picked?'선택 국가':'연도';
  scope.selectedIndex=whole?1:0;
  const id=whole?'':picked,collection=whole?room:null;
  if(cat!==timelineSource||id!==timelineId||collection!==timelineRoom){
   timelineSource=cat;timelineId=id;timelineRoom=collection;
   const changes=new Set();
   const rows=whole?cat.rows.filter(f=>roomIds.has(f.id)):cat.rows.filter(f=>f.id===id);
   for(const f of rows){
    for(const p of reviewPeriods(f,cat)){
     const start=contextDay(f,p,first(p[0]));
     if(start)changes.add(start)
    }
    const regions=(f.occupation??[]).flatMap(period=>(period.regionalOwners??[]).map(r=>[r.validFrom,r.validTo]));
    for(const [a,b] of [...f.life,...f.names,...f.parents,...regions]){
     if(a)changes.add(first(a));
     if(b&&last(b)<'9999-12-31')changes.add(shift(last(b),0,0,1))
    }
   }
   dates=[...changes].sort()
  }
  for(const [k,label] of [['earlier','이전'],['later','다음']]){
   const title=label+(calendar()?' 연도':' 변화');
   el(k).title=title;el(k).setAttribute('aria-label',title)
  }
  highlight(date,comparing()&&referenceDate)
 }
 function show(){
  if(!cat)return;
  if(menu.matches(':popover-open'))roster();
  if(!deltaReport)el('restore-controls').hidden=true;
  el('join-room').hidden=!picked||roomIds.has(picked);
  el('focus').hidden=!picked;
  el('date-button').disabled=false;
  el('shape-history').hidden=!picked;
  periods.setAttribute('aria-label',picked?'형상 이력':'날짜 선택');
  if(!picked&&historyId)whole=false;
  if(historySource!==cat||historyId!==picked){
   historySource=cat;historyId=picked;
   const box=el('history');box.replaceChildren();historyRows.clear();
   const f=cat.rows.find(r=>r.id===picked);
   for(const p of f?reviewPeriods(f,cat):[]){
    const day=contextDay(f,p,first(p[0]));if(!day)continue;
    const b=addText(box,'button',(p[0]||'…')+' – '+(p[1]||'현재'));
    addText(b,'small','');
    b.onpointerenter=b.onfocus=()=>prepareDates(day);
    b.onclick=()=>go(day);historyRows.set(b,p)
   }
  }
  timeline()
 }
 function go(day){
  cancelAnimationFrame(slideFrame);requestedDay='';
  if(!day||edit)return timeline();
  periods.hidePopover();
  if(autoCompare&&!comparisonRevision){
   const prior=adjacentPeriodFor(picked,-1,day);
   if(prior){compareControls(true);return refresh(day,false,prior)}
  }
  compareControls(false);comparisonRevision='';previousCompare=null;
  return refresh(day,false,'')
 }
 function activate(id,move){
  room=rooms.find(r=>r.id===id);
  if(!room||room.id!==requested)whole=false;
  requested=room?.id||'';
  sessionStorage.setItem('workroom',requested);
  roomIds=new Set(room?.ids);
  if(key()&&attachment?.digest===key())for(const [owner] of attachment.data.periods)roomIds.add(owner);
  baseMap=lastPaint=null;
  el('roster').hidden=!room;
  el('rooms-button').classList.toggle('active',!!room);
  txt('room-title-button',key()?room.preview.label+' · '+room.name:room?.name||'작업장');
  el('rooms-button').title=room?room.name+' · 작업장 변경':'작업장 목록';
  if(cat&&!edit&&!pinned&&(cat.roomLayer?.digest||'')!==key()){
   picked=room?.ids[0]||'';initialFocus=picked;
   go(room?.date||date).catch(fail)
  }else if(cat&&move&&room&&!pinned&&!roomIds.has(picked)){
   picked=room.ids[0]||'';initialFocus=picked;selectedIssue=null;showAllResults=false;resultFilter='';
   go(room.date)
  }
  show();repaint();
  if(menu.matches(':popover-open'))renderRooms()
 }
 async function load(target){
  if(target)requested=target;
  const token=writing;
  const data=await api('rooms',{action:'list'});
  if(token!==writing||JSON.stringify(data.rooms)===JSON.stringify(rooms))return;
  rooms=data.rooms;
  activate(requested,false)
 }
 async function change(q){
  const id=room?.id;
  ++writing;
  const result=await api('rooms',{id,version:room?.version,...q});
  ++writing;
  rooms=rooms.filter(r=>r.id!==result.deleted);
  if(result.id){
   const idx=rooms.findIndex(r=>r.id===result.id);
   if(idx<0)rooms.push(result);else rooms[idx]=result
  }
  activate(q.action==='create'?result.id:requested,false);
 }
 function renderRooms(){
  roster();
  const list=el('room-list');
  list.replaceChildren();
  if(!rooms.length)addText(list,'p','저장된 작업장이 없습니다.');
  for(const other of rooms){
   const row=addText(list,'div','');
   const open=addText(row,'button',other.name);
   addText(open,'small',other.date+' · '+other.ids.length+'개국');
   open.setAttribute('aria-pressed',other.id===requested);
   open.title=other.date+' · '+other.ids.length+'개';
   open.onclick=()=>{menu.hidePopover();activate(other.id,true)};
   addText(row,'button','수정').onclick=()=>manage(other);
   addText(row,'button','삭제').onclick=guarded(async()=>{
    if(!confirm('“'+other.name+'” 작업장과 메모를 삭제할까요?'))return;
    await change({action:'delete',id:other.id,version:other.version});
   })
  }
 }
 menu.onbeforetoggle=e=>{if(e.newState==='open')renderRooms()};
 function manage(initial,entity){
  menu.hidePopover();
  const create=!initial,dlg=el('room-dialog');
  txt('room-title',create?'새 작업장':'작업장 수정');
  el('room-name').value=initial?.name??'';
  el('room-day').value=initial?.date||date||localDay();
  el('room-form').onsubmit=guarded(async e=>{
   e.preventDefault();
   await change({action:create?'create':'update',id:initial?.id,version:initial?.version,name:el('room-name').value,date:el('room-day').value,ids:entity?[entity]:[]});
   dlg.close();closeSearch();
   if(create&&!entity&&room.date!==date)go(room.date)
  });
  dlg.showModal()
 }
 el('cancel-room').onclick=()=>el('room-dialog').close();
 el('new-room').onclick=()=>manage();
 el('exit-room').onclick=()=>{if(!edit){menu.hidePopover();activate('',false)}};
 scope.onchange=()=>{whole=!!room&&scope.selectedIndex===1;timeline()};
 periods.addEventListener('toggle',e=>{
  if(e.newState==='open'){
   el('review-day').value=date;
   markHistory(date,comparing()&&referenceDate)
  }
 });
 el('direct-date').onsubmit=e=>{e.preventDefault();go(el('review-day').value)};
 el('review-day').oninput=e=>{if(e.target.value)prepareDates(e.target.value)};
 function forYear(day,year){
  const next=String(year).padStart(4,'0')+day.slice(4);
  return next.endsWith('02-29')&&shift(next)!==next?next.slice(0,8)+'28':next
 }
 function destination(delta){
  const day=requestedDay||date;
  if(!day)return;
  return calendar()?forYear(day,Number(day.slice(0,4))+delta):delta<0?dates.findLast(d=>d<day):dates.find(d=>d>day)
 }
 for(const [id,delta] of [['earlier',-1],['later',1]]){
  el(id).onpointerenter=el(id).onfocus=()=>prepareDates(destination(delta));
  el(id).onclick=()=>go(destination(delta))
 }
 tick.oninput=()=>{
  if(!date||edit)return;
  requestedDay=calendar()?forYear(date,tick.valueAsNumber+1):dates[tick.valueAsNumber];
  if(!requestedDay)return;
  txt('current-day',requestedDay);
  cancelAnimationFrame(slideFrame);
  slideFrame=requestAnimationFrame(()=>go(requestedDay))
 };
 new ResizeObserver(()=>drawTicks(requestedDay||date)).observe(labels);
 const grip=el('right-edge');
 grip.onpointerdown=e=>grip.setPointerCapture(e.pointerId);
 grip.onpointermove=e=>{
  if(grip.hasPointerCapture(e.pointerId))document.documentElement.style.setProperty('--panel-width',Math.max(295,Math.min(innerWidth*.48,innerWidth-e.clientX-12))+'px')
 };
 setInterval(guarded(()=>{if(!edit&&!loading&&!document.hidden&&!el('room-dialog').open)return load()}),5000);
 return {key,project,load,show,highlight,bind,go,destination,day:()=>room?.date,first:()=>room?.ids[0]}
})();

const restoreSelection=(()=>{
 const selected=new Set(),dialog=el('restore-dialog'),form=el('restore-form');
 let direction,plans=[],busy=false;
 function reset(locations){
  selected.clear();
  el('restore-controls').hidden=true;
  txt('delta-note','');
  update()
 }
 function update(){
  const d=deltaReport,here=d.locations[d.index];
  el('restore-start').hidden=!!here||!d.locations.length||!!pinned||!!comparisonRevision;
  el('restore-controls').hidden=!here||!!pinned||!!comparisonRevision;
  if(here)txt('delta-note',entityName(picked)+' · 비교 '+referenceDate+' ↔ 작업 '+date);
  txt('mark-piece',(selected.has(here?.piece)?'구역 제외':'구역 선택')+' · '+selected.size);
  el('mark-piece').disabled=!here;
  for(const id of ['a-to-b','b-to-a'])el(id).disabled=!here&&!selected.size;
  repaint()
 }
 function highlight(){
  ctx.save();
  ctx.strokeStyle='#135dc0';ctx.lineWidth=2/z;
  for(const i of selected)ctx.stroke(deltaReport.areas[i][1]);
  if(deltaReport.index>=0)ctx.stroke(deltaReport.areas[deltaReport.locations[deltaReport.index].piece][1]);
  ctx.restore()
 }
 el('restore-start').onclick=()=>{openDelta(0);el('delta-menu').showPopover()}
 el('mark-piece').onclick=()=>{
  const d=deltaReport,k=d.locations[d.index].piece;
  if(selected.has(k))selected.delete(k);else selected.add(k);
  update()
 };
 el('clear-pieces').onclick=()=>{selected.clear();update()};
 function log(message){addText(el('preview-list'),'div',message)}
 function lock(value){
  busy=value;el('restore-save').disabled=value||!plans.length;
  for(const k of ['restore-close','preview-again','limit-start','limit-end'])el(k).disabled=value
 }
 function invalidate(){plans=[];el('restore-save').disabled=true}
 for(const id of ['limit-start','limit-end'])el(id).oninput=invalidate;
 dialog.oncancel=e=>{if(busy)e.preventDefault()};
 el('restore-close').onclick=()=>dialog.close();
 async function preview(){
  const d=deltaReport,keys=selected.size?[...selected]:[d.locations[d.index].piece];
  const [sourceDay,target]=direction?[referenceDate,date]:[date,referenceDate];
  const row=(direction?active:referenceActive).find(o=>o.id===picked);
  const from=el('limit-start').value,to=el('limit-end').value;
  const rev=cat.rev;
  el('preview-list').replaceChildren();invalidate();lock(true);
  try{
   if(!row||row.draft||!Number.isInteger(row.faceGeneration))throw Error('현재 편집할 수 없는 형상입니다.');
   if((from||to)&&!(from&&to&&from<=target&&target<=to))throw Error('대상 날짜를 포함하는 시작일과 종료일을 입력하세요.');
   for(const key of keys){
    const label='구역 '+(d.locations.findIndex(a=>a.piece===key)+1);
    try{
     const rings=d.raw[key][1];
     if(rings.length!==1)throw Error('내부 고리가 있는 구역은 직접 편집하세요.');
     const q={rev,date:target,sourceDay,id:row.id,hash:row.h,faceGeneration:row.faceGeneration,faceAction:'delta',piece:rings[0],periodRange:from?[from,to]:null};
     const result=await api('preview',q);
     if(d!==deltaReport)throw Error('비교 대상이 바뀌었습니다.');
     const ranges=new Set(result.affected.map(r=>r.start+' ~ '+r.end+' · '+r.owners.map(entityName).join(', ')));
     log(label+'\n'+[...ranges].join('\n'));
     plans.push({label,q:{...q,stamp:result.stamp}})
    }catch(error){log(label+' 보류 · '+error.message)}
   }
  }catch(error){log(error.message)}finally{lock(false)}
 }
 for(const id of ['a-to-b','b-to-a'])el(id).onclick=()=>{
  direction=id==='a-to-b';form.reset();
  txt('restore-title',el(id).textContent+' · '+entityName(picked));
  dialog.showModal();preview()
 };
 el('preview-again').onclick=preview;
 form.onsubmit=async e=>{
  e.preventDefault();if(busy||!plans.length)return;
  const reason=el('restore-reason').value.trim();if(!reason)return;
  lock(true);
  try{
   const sources=[await receiptFor(el('restore-source').files[0])],reference=await receiptFor(el('restore-reference').files[0]);
   const visual=await receiptFor(await new Promise(resolve=>cv.toBlob(resolve)),'증감 구역 비교');
   for(const {label,q} of plans){
    try{
     const result=await api('save',{...q,reason,approval:{confirmed:true,stamp:q.stamp,sources,reference,visual}});
     if(!result.localSaved)throw Error(result.conflict||'저장 확인 필요');
     log(label+(result.duplicate?' · 이미 적용됨':result.queued?' · 반영 대기':' · 검수 저장 완료'))
    }catch(error){log(label+' · 보류 · '+error.message)}
   }
   invalidate();el('preview-again').hidden=true;
   await refresh(date,true)
  }catch(error){log(error.message)}finally{lock(false)}
 };
 dialog.onclose=()=>{el('preview-again').hidden=false;invalidate()};
 return {update,reset,highlight}
})();
