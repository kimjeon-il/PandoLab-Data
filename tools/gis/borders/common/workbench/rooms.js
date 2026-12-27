// Workspace membership is independent of the review selection and map journal.
const workrooms=(()=>{
 let rooms=[],room,dates=[],requested=sessionStorage.getItem('workroom'),writing=0;
 function notice(message){txt('room-status',message)}
 function guarded(action){
  return async event=>{try{await action(event)}catch(error){notice(error.message);txt('msg',error.message)}};
 }
 function bind(row,id){
  const included=room?.ids.includes(id);
  const b=addText(row,'button',included?'×':'＋');
  b.title=(included?'작업장에서 빼기 · ':'작업장에 추가 · ')+entityName(id);
  b.onclick=guarded(async()=>{
   if(!room)return manage(null,id);
   await change({action:included?'remove':'add',entity:id});
   closeSearch();el('pick').value=''
  });
 }
 function rowFor(host,id){
  const row=addText(host,'div','');row.className='room-row';
  const b=addText(row,'button',entityName(id));
  b.style.setProperty('--swatch',id===picked?'#ffcf72':childColor(id));
  b.setAttribute('aria-pressed',id===picked);
  b.onclick=guarded(async()=>{
   const f=cat.rows.find(v=>v.id===id);
   if(!f)throw Error('이 판본에 없는 객체입니다.');
   await openEntity(f)
  });
  bind(row,id)
 }
 function roster(){
  const box=el('countries');box.replaceChildren();
  if(!cat)return;
  const button=el('rooms-button');
  if(room&&button.parentNode!==el('room-heading'))el('room-heading').prepend(button);
  if(!room&&button.parentNode===el('room-heading'))el('search-box').after(button);
  el('roster').hidden=!room;
  txt('room-size',room?room.ids.length+'개':'');
  if(room&&!room.ids.length)addText(box,'small','검색 결과에서 ＋로 추가하세요.');
  for(const id of room?.ids||[])rowFor(box,id);
  roomIds=new Set(room?.ids||[]);baseMap=lastPaint=null;repaint()
 }
 function highlight(d,ref){
  el('review-day').value=d;
  const box=el('history');
  let selected;
  for(const [b,p] of periods){
   const here=!!at([p],d),before=ref&&!!at([p],ref);
   if(here){
    selected=b;
    if(picked===historyId)txt('working-day',(p[0]||'…')+' ~ '+(p[1]||'현재'))
   }
   if(b.getAttribute('aria-pressed')!==String(here))b.setAttribute('aria-pressed',here);
   const tag=b.lastElementChild,title=here?'현재':before?'비교':'';
   if(tag.textContent!==title)tag.textContent=title;
  }
  if(!selected&&picked===historyId)txt('working-day','');
  if(selected){
   const row=selected.getBoundingClientRect(),view=box.getBoundingClientRect();
   if(row.top<view.top||row.bottom>view.bottom)box.scrollTop+=row.top-view.top-(view.height-row.height)/2;
  }
  const tick=el('ticks');
  tick.value=Math.max(0,dates.findLastIndex(a=>a<=d));
  el('earlier').disabled=!dates.some(a=>a<d);el('later').disabled=!dates.some(a=>a>d)
 }
 const periods=new Map();
 let historySource,historyId;
 function timeline(){
  if(!cat)return;
  el('scope').options[1].disabled=!room;
  if(!room)el('scope').selectedIndex=0;
  const ids=el('scope').selectedIndex===1?roomIds:new Set([picked]);
  const changes=new Set();
  for(const f of cat.rows)if(ids.has(f.id)){
   for(const p of reviewPeriods(f,cat)){
    const start=contextDay(f,p,first(p[0]));
    if(start)changes.add(start)
   }
   for(const [a,b] of [...f.life,...f.names,...f.parents]){
    if(a)changes.add(first(a));
    if(b&&last(b)<'9999-12-31')changes.add(shift(last(b),0,0,1))
   }
  }
  dates=[...changes].sort();
  const tick=el('ticks');
  tick.max=Math.max(0,dates.length-1);tick.disabled=!dates.length;
  highlight(date,comparing()&&referenceDate)
 }
 function show(){
  if(!cat)return;
  roster();
  if(!deltaReport)el('restore-controls').hidden=true;
  if(historySource!==cat||historyId!==picked){
   historySource=cat;historyId=picked;
   const box=el('history');box.replaceChildren();periods.clear();
   const f=cat.rows.find(r=>r.id===picked);
   for(const p of f?reviewPeriods(f,cat):[]){
    const day=contextDay(f,p,first(p[0]));
    if(!day)continue;
    const b=addText(box,'button',(p[0]||'…')+' ~ '+(p[1]||'현재'));
    addText(b,'small','');
    b.onclick=()=>go(day);periods.set(b,p)
   }
  }
  timeline()
 }
 function go(day){
  if(!day||edit)return timeline();
  if(autoCompare&&!comparisonRevision){
   const prior=adjacentPeriodFor(picked,-1,day);
   if(prior){compareControls(true);return refresh(day,false,prior)}
  }
  compareControls(false);comparisonRevision='';previousCompare=null;
  return refresh(day,false,'')
 }
 function activate(id,move){
  room=rooms.find(r=>r.id===id);
  el('exit-room').hidden=!room;
  requested=room?.id||'';
  sessionStorage.setItem('workroom',requested);
  if(cat&&move&&room&&!pinned){picked=room.ids[0]||'';go(room.date)}
  show();
  txt('rooms-button',room?.name||'작업장');
  el('rooms-button').title=room?room.name+' · 작업장 변경':'작업장 목록';
  if(menu.matches(':popover-open'))renderRooms()
 }
 async function load(){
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
  notice('작업장 저장됨')
 }
 const menu=el('rooms-menu');
 function renderRooms(){
  const list=el('room-list');
  list.replaceChildren();
  if(!rooms.length)addText(list,'p','저장된 작업장이 없습니다.');
  for(const other of rooms){
   const row=addText(list,'div','');
   const open=addText(row,'button',other.name);
   open.setAttribute('aria-pressed',other.id===requested);
   open.title=other.date+' · '+other.ids.length+'개';
   open.onclick=()=>{menu.hidePopover();activate(other.id,true)};
   addText(row,'button','수정').onclick=()=>manage(other);
   addText(row,'button','삭제').onclick=guarded(async()=>{
    if(!confirm('“'+other.name+'” 작업장과 메모를 삭제할까요?'))return;
    await change({action:'delete',id:other.id,version:other.version});
    notice('작업장 삭제됨')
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
 el('exit-room').onclick=()=>{if(!edit)activate('',false)};
 el('scope').onchange=timeline;
 el('review-day').onchange=e=>go(e.target.value);
 el('earlier').onclick=()=>go(dates.findLast(d=>d<(date)));
 el('later').onclick=()=>go(dates.find(d=>d>(date)));
 el('ticks').oninput=e=>go(dates[e.target.value]);
 el('surround').onchange=()=>{baseMap=lastPaint=null;repaint()};
 for(const left of [true,false]){
  const grip=el(left?'left-edge':'right-edge');
  grip.onpointerdown=e=>grip.setPointerCapture(e.pointerId);
  grip.onpointermove=e=>{
   if(grip.hasPointerCapture(e.pointerId))document.documentElement.style.setProperty(left?'--rail':'--panel-width',Math.max(left?180:280,Math.min(innerWidth*.4,left?e.clientX:innerWidth-e.clientX))+'px')
  }
 }
 setInterval(guarded(()=>{if(!edit&&!loading&&!document.hidden&&!el('room-dialog').open)return load()}),5000);
 return {load,show,highlight,bind,go,day:()=>room?.date}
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
 el('restore-start').onclick=()=>openDelta(0);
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
