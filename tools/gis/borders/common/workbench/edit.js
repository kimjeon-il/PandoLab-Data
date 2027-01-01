let edit=null, photo=null, pending='', locallyQueued=false, moving=null;
const repairQueue=[];let repairRevision='';
const note=message=>txt('edit-note',message);
const settings=['lakes','overlay'];
const fail=err=>txt('msg',err.message);
let lastTransfer='';
function status(session){
 const t=session.transfer;
 if(t?.work){
   const state=JSON.stringify(t);
   if(lastTransfer!==state){
     lastTransfer=state;
     if(t.pending||t.error)txt('msg',t.error?'전송 대기 · 재시도 중':'전송 대기 '+t.pending+'건');
     else if(t.confirmed)txt('msg','원격 저장 완료'+(t.warning?' · 관련 작업 조회 실패':
       t.related.length?' · 관련 작업 '+[...new Set(t.related.map(row=>row.work))].join(', '):''));
   }
 }
 const wasPending=locallyQueued||!!pending;
 pending=session.pending===true?session.revision:session.pending||'';
 locallyQueued=!!session.queued;
 el('retry').hidden=!pending;
 if(locallyQueued)txt('msg',session.queueError?'로컬 수정안 보존 · 판본 반영 실패 · '+session.queueError:'로컬 수정안 저장됨 · 판본 반영 대기');
 else if(pending)txt('msg','로컬 지도 반영 완료 · 원격 동기화 대기'+(session.syncError?' · '+session.syncError:''));
 else if(wasPending)txt('msg','저장 및 동기화 완료');
}
function reviewLink(){
 const state={revision:cat.rev.split(':')[0],projection:'EPSG:8857',date,id:picked,view:[x,y,z],hierarchy:on('hierarchy')?'children':'outer',
   settings:Object.fromEntries(settings.map(k=>[k,on(k)])),issue:selectedIssue?Object.fromEntries(Object.entries(selectedIssue).filter(([k])=>k!=='polygons')):null};
 if(comparing())Object.assign(state,{before:referenceDate,base:referenceCatalog.rev.split(':')[0]});
 return location.origin+'/#'+encodeURIComponent(JSON.stringify(state))
}
el('copy').onclick=async()=>{
 try{await navigator.clipboard.writeText(reviewLink());txt('msg','검수 링크 복사됨')}
 catch(e){fail(e)}
};
async function openReview(){
 const state=location.hash?JSON.parse(decodeURIComponent(location.hash.slice(1))):{};
 pinned=state.revision||'';
 if(!pinned&&state.id){
  initialFocus=picked=state.id;
  if(state.before)compareControls(true)
 }
 el('latest').hidden=el('live').hidden=!pinned;
 if(pinned){
   if(!/^[0-9a-f]{40}$/.test(pinned)||state.view?.length!==3||!state.view.every(Number.isFinite)||state.view[2]<=0)throw Error('잘못된 검수 링크');
   [x,y,z]=state.view;picked=state.id;selectedIssue=state.issue;
   el('hierarchy').checked=state.hierarchy!=='outer';
   for(const k of settings)el(k).checked=state.settings[k];
   if(state.before){
    compareControls(true);
    comparisonRevision=state.base&&state.base!==pinned?state.base:'';
    if(comparisonRevision){previousCompare=['',''];txt('latest','비교 해제')}

   }
 }
 await workrooms.load(state.room);
 if(!location.hash&&workrooms.first())initialFocus=picked=workrooms.first();
 await refresh(state.date||workrooms.day()||localDay(),true,state.before||'');
 if(pinned)txt('sync','고정 판본 · '+pinned.slice(0,10));
 const session=await api('session');
 status(session);
 if(session.work&&!pinned){
   try{
     const result=await api('publications',{action:'restoreWork',work:session.work});
     if(result.restored)await refreshEdits();
     if(result.held)txt('msg','검토 대기 '+result.held+'건');
   }catch(error){txt('msg','원격 작업 확인 실패 · '+error.message)}
 }
}
el('latest').onclick=async()=>{
 try{
  if(previousCompare){
    await compareMode(...previousCompare);previousCompare=null;txt('latest','최신판과 비교');
  }else{
    const h=await api('head');
    const latest=h.rev.split(':')[0];
    if(latest===pinned){txt('msg','현재 표시 중인 판본이 최신입니다.');return}
    previousCompare=[comparing()?referenceDate:'',comparisonRevision];
    await compareMode(date,latest);txt('latest','이전 비교 복원');
  }
 }catch(e){fail(e)}
};
el('live').onclick=async()=>{
 history.replaceState(null,'',location.pathname);pinned='';previousCompare=null;comparisonRevision='';
 el('latest').hidden=el('live').hidden=true;compareControls(false);
 try{await refresh(date||localDay(),true)}catch(e){fail(e)}
};

el('photo').onchange=async e=>{
 try{
  const files=[...e.target.files],image=files.find(f=>/\.(png|jpe?g)$/i.test(f));
  const world=files.find(f=>/\.(pgw|jgw|wld)$/i.test(f));
  if(!image||!world||image.name.replace(/\.[^.]+$/,'')!==world.name.replace(/\.[^.]+$/,''))throw Error('이름이 같은 이미지와 좌표 파일을 선택하세요.');
  const affine=(await world.text()).trim().split(/\s+/).map(Number);
  if(affine.length!==6||!affine.every(Number.isFinite)||affine[0]*affine[3]===affine[1]*affine[2])throw Error('잘못된 좌표 정보');
  if(!confirm('EPSG:8857 미터 좌표로 보정된 자료인가요?'))return;
  const bitmap=await createImageBitmap(image);
  photo?.bitmap.close();photo={bitmap,affine,image,world};repaint()
 }catch(err){fail(err)}
};
function drawPhoto(){
 if(!edit||!photo||!on('photo-on'))return;
 ctx.save();ctx.globalAlpha=Number(el('opacity').value)/100;
 ctx.transform(...photo.affine.map(n=>n/unit));
 ctx.drawImage(photo.bitmap,-.5,-.5);ctx.restore()
}
el('opacity').oninput=el('photo-on').onchange=repaint;

function setStage(stage){
 edit.stage=stage;
 const transfer=edit.q.faceAction==='ownership',faces=edit.q.faceGeneration!==undefined;
 el('face-tools').hidden=!transfer||stage!==1||!edit.face;
 el('face-dates').hidden=!faces||transfer||stage!==2;
 el('export').hidden=faces;
 txt('save',faces?'로컬 영토 조각 저장':'저장 및 동기화');
 for(const [i,id] of ['range-tools','line-tools','confirm-tools','save-tools'].entries()){
   el(id).hidden=i+1!==stage;
   const step=el('edit-steps').children[i];
   if(i+1===stage)step.setAttribute('aria-current','step');else step.removeAttribute('aria-current')
 }
 el('edit-back').disabled=stage===1;el('panel-body').scrollTop=0;
 if(stage===1)note('수정할 국경을 클릭하세요. 주황색 손잡이로 범위를 조절합니다.');
 if(transfer){
  el('range-tools').hidden=true;
  if(stage===1)note('지도를 클릭해 변경할 영토 조각을 선택하세요.');
 }
 if(stage===2)setTool('vertex');
 if(stage===4){
   el('reuse-photo-label').hidden=!photo;
   const modern=edit.q.modern,repairs=edit.q.repairs;
   el('modern-approval').hidden=!(modern||repairs);el('manual-approval').hidden=!!(modern||repairs);
   if(modern){
     if(!el('reason').value.trim())el('reason').value=modern.coast?'해당 시점의 육지 해안선에 맞춰 보정':'기존 역사 국경의 좌표를 확인된 현대 국경선에 맞춰 보정';
     txt('modern-reference-note',(modern.coast?'해안선 자료 ':'현대 국경 자료 ')+(modern.parts?modern.parts.length+'개 구간':modern.hash.slice(0,12))+' 재사용 · 원래 역사 형상 기록 보존');
   }
   if(repairs){if(!el('reason').value.trim())el('reason').value='검수한 실제 겹침 및 틈 일괄 수정';txt('modern-reference-note',repairs.length+'개 수정안과 동일 형상 적용 기간');}
   note(modern||repairs?'확인한 형상 변경을 저장합니다.':'변경 근거와 참고 자료를 확인하세요.');updateReady()
 }
 repaint()
}
function setTool(tool){
 edit.tool=tool;
 for(const id of ['pan','vertex','redraw'])el(id+'-tool').setAttribute('aria-pressed',String(tool===id));
 el('finish-redraw').hidden=tool!=='redraw';
 el('delete-point').disabled=tool!=='vertex'||edit.selectedPoint==null;
 note({pan:'지도를 끌어 이동하세요.',vertex:'점을 선택하거나 끌어 이동하세요. 선을 누르면 점이 추가됩니다.',redraw:'고정점 사이에서 새 경계를 클릭해 그린 뒤 적용하세요.'}[tool])
}
let inspectionView;
function editing(next){
 if(next&&!edit)inspectionView={x,y,z,scroll:el('finding').scrollTop,id:picked,date};
 if(next){
  for(const menu of document.querySelectorAll(':popover-open'))menu.hidePopover();
  closeSearch()
 }
 clearTimeout(hoverTimer);edit=next;moving=null;
 el('face-begin').hidden=!!edit||!editable(active.find(o=>o.id===picked));
 announceEdit(next?.q.id?[next.q]:[]).catch(fail);
 el('tools').hidden=!edit;el('inspection').hidden=!!edit;document.querySelector('article').classList.toggle('editing',!!edit);
 if(!edit&&inspectionView?.id===picked&&inspectionView.date===date){
   ({x,y,z}=inspectionView);el('finding').scrollTop=inspectionView.scroll
 }
 if(!picked){
  document.querySelector('article').hidden=el('detail').hidden=!edit;
  txt('name',edit?'수정안 확인':'');txt('meta','')
 }
 for(const area of document.querySelectorAll('header,#comparison,#timeline,#clear,#join-room'))area.inert=!!edit;
 el('join-room').hidden=!!edit||!picked||roomIds.has(picked);
 el('targets').replaceChildren();el('save').disabled=true;
 el('reuse-photo').checked=false;el('source-file').value=el('reference-file').value=el('proof').value=el('reason').value='';
 el('boundary-certainty').value='source';el('opposite-side').value='review';
 if(edit){el('direct').setAttribute('aria-pressed','false');edit.mode='auto';edit.tool='vertex';edit.selectedPoint=null;setStage(1);updateRangeButtons()}
 repaint()
}
function queuedRepair(entry){
 return entry.issueNumber&&repairQueue.find(op=>op.date===date&&op.issueNumber===entry.issueNumber)
}
function removeRepair(op){
 const i=repairQueue.indexOf(op);
 if(i===-1||edit)return;
 repairQueue.splice(i,1);
 if(!repairQueue.length)repairRevision='';
 renderRepairQueue();
 txt('msg',repairQueue.length?repairQueue.length+'개 수정안 대기 중':'수정 대기열이 비었습니다.')
}
function renderRepairQueue(){
 bulkActions(scopedResult);
 const box=el('repair-items');box.replaceChildren();
 if(repairQueue.length>1)addText(box,'button','전체 취소').onclick=()=>{
  repairQueue.length=0;repairRevision='';renderRepairQueue();txt('msg','수정 대기열이 비었습니다.')
 };
 txt('queue-size',String(repairQueue.length));
 el('queue-toggle').classList.toggle('filled',!!repairQueue.length);
 el('queue-toggle').setAttribute('aria-label','담은 수정안 '+repairQueue.length+'건');
 el('queue-actions').hidden=el('unqueue').disabled=el('repair-preview').disabled=!repairQueue.length;
 if(!repairQueue.length)el('repair-queue').hidePopover();
 if(el('bulk-actions').hidden)el('batch-menu').hidePopover();
 if(!edit&&selectedIssue&&el('finding-detail'))resultDetail(selectedIssue,true);
 for(const [i,row] of el('finding').querySelectorAll('.result-row').entries()){
  row.classList.toggle('queued',!!queuedRepair(findings[i]))
 }
 el('begin').disabled=!editable(active.find(o=>o.id===picked));
 el('face-begin').hidden=el('begin').disabled;
 for(const op of repairQueue){
   const row=addText(box,'div','');row.className='repair-item';
   const label=addText(row,'span',entityName(op.id)+(op.kind==='fill'?' · 틈 메우기':op.kind==='collapsed-component'?' · 왕복 잔선 제거':' · 겹침 제거'));
   addText(label,'small',op.date);
   addText(row,'button','취소').onclick=()=>removeRepair(op);
 }
}
function queueRepair(entry,target,kind,defer=false){
 if(loading||edit||pinned||!entry.issueNumber)return;
 if(repairQueue.length&&repairRevision!==cat.rev){txt('msg','기존 수정안의 판본이 달라졌습니다. 먼저 변경을 확인하세요.');return}
 const object=active.find(o=>o.id===target);if(!object)return;
 const op={date,id:target,source:picked,kind,issueNumber:entry.issueNumber};
 if(kind==='subtract')op.peer=target===picked?entry.peer:picked;
 const prior=queuedRepair(entry);
 if(prior)repairQueue.splice(repairQueue.indexOf(prior),1);
 repairQueue.push(op);
 repairRevision=cat.rev;if(defer)return;renderRepairQueue();txt('msg',repairQueue.length+'개 수정안 대기 중');
}
el('unqueue').onclick=()=>removeRepair(repairQueue.at(-1));
el('repair-preview').onclick=async()=>{
 if(!repairQueue.length||loading||edit||pinned)return;
 editing({q:{rev:repairRevision,faceGeneration:cat.faceState.generation,repairs:structuredClone(repairQueue)},undo:[],redo:[],change:0});
 edit.dirty=true;setStage(3);await el('preview').onclick()
};
el('face-limit').onchange=()=>{el('face-span').hidden=!el('face-limit').checked};
el('begin').onclick=()=>{
 el('face-limit').checked=false;el('face-span').hidden=true;
 el('arc-from').value=date;el('arc-to').value=date;
 const o=active.find(o=>o.id===picked);
 if(editable(o))editing({q:{rev:cat.rev,date,id:picked,faceGeneration:o.faceGeneration,continuous:true},undo:[],redo:[],change:0})
};
el('face-begin').onclick=()=>{
 const o=active.find(o=>o.id===picked);
 if(editable(o)){
  editing({q:{rev:cat.rev,date,id:picked,faceGeneration:o.faceGeneration,faceAction:'ownership'},undo:[],redo:[],change:0})
 }
};
function faceName(id){return entityName(id)}
el('face-preview').onclick=async()=>{
 const current=edit;
 if(!current?.face||current.busy)return;
 current.busy=true;
 try{
   const t={face:current.face.face,from:current.face.owner,owner:el('face-owner').value,start:el('face-from').value,end:el('face-to').value};
   const result=await api('preview',{...current.q,transfer:t});
   if(edit!==current)return;
   Object.assign(edit.q,{transfer:t,stamp:result.stamp});
   edit.dirty=true;edit.confirmedStamp=null;setStage(3);
   txt('targets','조각 '+t.face+' · '+faceName(t.from)+' → '+faceName(t.owner));
   txt('review-confirmation',t.start+' ~ '+t.end+' · 경계 좌표 유지');
   el('continue-save').disabled=false;note('조각과 귀속 기간을 확인하세요. 로컬에만 저장됩니다.')
 }catch(e){if(edit===current)note(e.message)}finally{current.busy=false}
};
el('cancel').onclick=()=>{if(edit?.q.repairs||!edit?.dirty||confirm('편집한 내용을 폐기하고 종료할까요?'))editing(null)};
const dist=(a,b)=>Math.hypot(a[0]-b[0],a[1]-b[1])*z;
function vertices(){return [edit.old[0],...edit.q.inside.map(v=>typeof v==='number'?edit.old[v]:v?.sourceCut?v.preview:v),edit.old.at(-1)]}
function selectionRequest(q){
 if(!q.boundary)return q;
 const {start,end,...request}=q;
 return {...request,section:edit.source.slice(start,end+1)}
}
function snapshot(){return {ring:edit.ring,source:edit.source,old:edit.old,stops:edit.stops,q:{...edit.q,inside:edit.q.inside?.slice()}}}
function invalidate(){
 edit.change++;edit.confirmedStamp=null;delete edit.q.stamp;delete edit.q.selected;edit.preview=null;edit.display=null;edit.precisionIssues=[];edit.highlight=null;edit.dirty=!!edit.old&&(edit.q.inside.length!==edit.old.length-2||edit.q.inside.some((v,i)=>v!==i+1));
 el('save').disabled=true;el('targets').replaceChildren();repaint()
}
function record(){edit.undo.push(snapshot());edit.redo=[]}
function replaceInside(v){record();delete edit.q.modern;edit.q.inside=v;edit.selectedPoint=null;invalidate();updateRangeButtons()}
function historyStep(from,to){
 if(!edit[from].length)return;
 edit[to].push(snapshot());Object.assign(edit,edit[from].pop());invalidate();edit.selectedPoint=null;updateRangeButtons()
}
el('undo').onclick=()=>historyStep('undo','redo');
el('redo').onclick=()=>historyStep('redo','undo');
function updateRangeButtons(){
 el('accept-range').disabled=!edit.old||edit.busy;
 el('reset-range').disabled=!edit.ring;
 el('undo').disabled=!edit.undo.length;el('redo').disabled=!edit.redo.length
}
function setRange(a,b,recordChange=true){
 if(edit.q.faceGeneration!==undefined&&a>b)[a,b]=[b,a];
 if(a===b)return;
 if(recordChange&&edit.old)record();
 const ring=edit.ring;
 edit.old=a<b?ring.slice(a,b+1):ring.slice(a).concat(ring.slice(0,b+1));
 delete edit.q.modern;Object.assign(edit.q,{start:a,end:b,inside:edit.old.slice(1,-1).map((_,i)=>i+1)});
 announceEdit([edit.q]).catch(fail);
 edit.stops=[];invalidate();updateRangeButtons();note('선택 범위를 확인하고 선 수정 버튼을 누르세요.')
}
function nearestIndex(p,ring=edit.ring){
 let best=Infinity,index=-1;
 for(let i=0;i<ring.length;i++){const d=dist(p,ring[i]);if(d<best){best=d;index=i}}
 return {index,distance:best}
}
function nearestSegment(p,line,closed=false){
 let best=Infinity,index=-1,closest=null,parameter=null;
 for(let i=0;i<line.length-(closed?0:1);i++){
   const [a,b]=line[i],[c,d]=line[(i+1)%line.length],u=c-a,v=d-b;
   const t=Math.max(0,Math.min(1,((p[0]-a)*u+(p[1]-b)*v)/(u*u+v*v||1)));
   const next=[a+t*u,b+t*v],distance=dist(p,next);
   if(distance<best){best=distance;index=i;closest=next;parameter=t}
 }
 return {index,distance:best,closest,parameter}
}
let hoverTimer;
function clearHover(){
 clearTimeout(hoverTimer);
 if(edit){edit.hoverKey=null;edit.hover=null;edit.hoverScope=null}
}
function editHover(p){
 if(edit?.q.faceAction)return;
 if(!edit||edit.stage!==1||edit.old||edit.busy)return;
 if(edit.mode==='direct'&&edit.ring){const hit=nearestIndex(p);const a=edit.q.start,b=hit.index;edit.hover=hit.distance<=16&&a!==b?(a<b?edit.ring.slice(a,b+1):edit.ring.slice(a).concat(edit.ring.slice(0,b+1))):null;repaint();return}
 const owner=active.find(o=>o.id===picked);
 let best=14,segment=null;
 for(const part of owner?.parts||[]){
   if(p[0]<part.a-14/z||p[0]>part.c+14/z||p[1]<part.b-14/z||p[1]>part.d+14/z)continue;
   for(const raw of part.rings){
     for(let i=0;i<raw.length-2;i+=2){
       const a=[raw[i],raw[i+1]],b=[raw[i+2],raw[i+3]];
       const d=nearestSegment(p,[a,b]).distance;
       if(d<best){best=d;segment=[a,b]}
     }
   }
 }
 const key=segment?JSON.stringify(segment):null;
 if(key===edit.hoverKey)return;
 clearHover();edit.hoverKey=key;edit.hover=segment;edit.hoverScope=null;repaint();
 if(!key||edit.mode==='direct')return;
 const current=edit;
 hoverTimer=setTimeout(async()=>{
   if(current.hoverBusy)return;
   current.hoverBusy=true;
   try{
     const q=current.q;
     const result=await api('vertices',{rev:q.rev,date:q.date,id:q.id,faceGeneration:q.faceGeneration,position:p,scope:true,radius:80/z});
     if(edit!==current||current.stage!==1||current.old||current.busy||current.hoverKey!==key||result.distance*z>16)return;
     const {points,start,end}=result;
     current.hoverScope=result;current.hover=start<end?points.slice(start,end+1):points.slice(start).concat(points.slice(0,end+1));
     repaint()
   }catch(e){if(edit===current&&current.hoverKey===key)note('구간 미리보기 실패 · '+e.message)}
   finally{current.hoverBusy=false}
 },220)

}
el('direct').onclick=()=>{
 edit.mode=edit.mode==='direct'?'auto':'direct';
 el('direct').setAttribute('aria-pressed',String(edit.mode==='direct'));
 el('reset-range').click()
};
el('reset-range').onclick=()=>{
 clearHover();if(edit.old)record();edit.ring=null;edit.old=null;edit.hover=null;delete edit.q.start;delete edit.q.end;delete edit.q.boundary;delete edit.q.modern;invalidate();updateRangeButtons();
 note(edit.mode==='direct'?'시작점을 선택하세요.':'국경선을 클릭하세요.')
};
el('restore-draft').onclick=()=>el('draft-file').click();
el('draft-file').onchange=async e=>{
 const current=edit,file=e.target.files[0];e.target.value='';
 if(!file||!edit||edit.busy)return;
 try{
   const draft=JSON.parse(await file.text()),q=draft.request;
   if(q?.repairs){
     if(!Array.isArray(q.repairs)||!q.repairs.length||q.rev!==cat.rev)
       throw Error('일괄 수정안의 지도 판본이나 대상이 달라졌습니다.');
     if(edit.dirty&&!confirm('현재 초안을 불러올 수정안으로 교체할까요?'))return;
     editing({q:{rev:cat.rev,faceGeneration:q.faceGeneration,repairs:structuredClone(q.repairs)},undo:[],redo:[],change:0});
     edit.dirty=true;setStage(3);await el('preview').onclick();
     return;
   }
   if(!q||q.id!==edit.q.id||q.date!==edit.q.date||!q.boundary||q.rev!==cat.rev||q.faceGeneration!==edit.q.faceGeneration)
     throw Error('수정안을 작성한 객체와 날짜를 먼저 선택하세요. 원본 형상도 일치해야 합니다.');
   if(edit.dirty&&!confirm('현재 초안을 불러올 수정안으로 교체할까요?'))return;
   edit.busy=true;
   const request={...q,rev:cat.rev,revision:cat.rev.split(':')[0],scope:true,restoreRange:true,position:[x,y]};
   delete request.stamp;delete request.selected;delete request.export;
   const r=await api('vertices',request);
   if(edit!==current)return;
   edit.ring=r.ringPoints;edit.source=r.source;edit.q={rev:cat.rev,date,id:picked,faceGeneration:q.faceGeneration,boundary:q.boundary};
   setRange(r.start,r.end,false);edit.q.inside=q.inside;if(q.modern)edit.q.modern=q.modern;
   edit.stops=r.pins;edit.undo=[];edit.redo=[];edit.dirty=true;
   el('reason').value=draft.reason||'';
   el('boundary-certainty').value=draft.boundaryCertainty||'source';
   el('opposite-side').value=draft.oppositeSide||'review';
   setStage(2);
   if(draft.sourceReceipt){
     edit.busy=false;
     await el('preview').onclick();
   }else note('수정안을 불러왔습니다. 변경 확인을 누르세요.')
 }catch(err){if(edit===current)note(err.message)}
 finally{if(edit===current){edit.busy=false;updateRangeButtons()}}
};

el('accept-range').onclick=async()=>{
 if(!edit.old||edit.busy)return;
 const current=edit;edit.busy=true;updateRangeButtons();
 try{
   const result=await api('vertices',{...selectionRequest(edit.q),scope:true,position:edit.old[0]});
   if(edit!==current)return;
   edit.stops=result.pins;setStage(2)
 }catch(e){note(e.message)}finally{if(edit===current){edit.busy=false;updateRangeButtons()}}
};
el('edit-back').onclick=()=>{
 if(edit.saving)return;
 if(edit.q.faceAction&&edit.stage===3){setStage(1);return}
 if((edit.q.repairs||edit.q.modern?.whole)&&edit.stage===3){editing(null);return}
 if(edit.stage===2){
   if(edit.dirty&&(edit.q.inside.length!==edit.old.length-2||edit.q.inside.some((v,i)=>v!==i+1))&&!confirm('구간을 다시 선택하면 현재 선 수정이 취소됩니다. 계속할까요?'))return;
   setStage(1)
 }else if(edit.stage===3)setStage(2);
 else if(edit.stage===4)setStage(3)
};
el('pan-tool').onclick=()=>{edit.redraw=null;setTool('pan')};
el('vertex-tool').onclick=()=>{edit.redraw=null;setTool('vertex');repaint()};
el('redraw-tool').onclick=()=>{edit.redraw=[];setTool('redraw');repaint()};
el('finish-redraw').onclick=()=>{
 if(!edit.redraw?.length)return note('새 경계를 먼저 그리세요.');
 const stops=edit.stops||[];
 let at=-1;
 for(const pin of stops){
   const index=edit.redraw.findIndex((p,i)=>i>at&&dist(p,pin)<.001);
   if(index<0)return note('주황색 고정점을 순서대로 연결하세요.');
   at=index
 }
 replaceInside(edit.redraw);edit.redraw=null;setTool('vertex')
};
function deletePoint(i){
 if(i==null||i<0)return;
 if((edit.stops||[]).some(p=>dist(p,vertices()[i+1])<.01))return note('주황색 고정점은 삭제할 수 없습니다.');
 replaceInside(edit.q.inside.toSpliced(i,1));setTool('vertex')
}
el('delete-point').onclick=()=>deletePoint(edit.selectedPoint);
cv.addEventListener('keydown',e=>{
 if(!edit||edit.stage!==2)return;
 if(e.key==='Delete'&&edit.selectedPoint!=null){e.preventDefault();el('delete-point').click()}
 if(e.key==='Escape'&&edit.tool==='redraw'){edit.redraw=null;setTool('vertex');repaint()}
});
async function editClick(p){
 const current=edit;
 if(edit.busy)return;
 try{
   if(edit.stage===1){
     if(edit.q.faceAction){
       edit.busy=true;
       const face=await api('vertices',{...edit.q,position:p});
       if(edit!==current)return;
       edit.face=face;delete edit.q.stamp;
       txt('face-name','조각 '+face.face+' · '+faceName(face.owner));
       options('face-owner',face.members.filter(k=>k!==face.owner).map(k=>[k,faceName(k)]));
       el('face-from').value=date;el('face-to').value=face.end;
       el('face-tools').hidden=false;repaint();return
     }
     if(edit.mode==='direct'&&edit.ring&&!edit.old){
       const hit=nearestIndex(p);if(hit.distance>16||hit.index===edit.q.start)throw Error('같은 링의 다른 끝점을 선택하세요.');
       setRange(edit.q.start,hit.index,false);return
     }
     const suggested=edit.hoverScope&&nearestSegment(p,edit.hover).distance<16?edit.hoverScope:null;clearHover();edit.busy=true;updateRangeButtons();
     const r=suggested&&edit.mode==='auto'?suggested:await api('vertices',{rev:edit.q.rev,date:edit.q.date,id:edit.q.id,faceGeneration:edit.q.faceGeneration,position:p,scope:true,direct:edit.mode==='direct',radius:80/z});
     if(edit!==current)return;
     if(r.distance*z>16)throw Error('강조된 국경선 가까이 클릭하세요.');
   edit.ring=r.points;edit.source=r.source;edit.q.boundary=r.boundary;edit.hover=null;edit.old=null;
   if(r.faceGeneration!==undefined)edit.q.faceGeneration=r.faceGeneration;
     if(edit.mode==='direct'){edit.q.start=r.index;note('끝점을 선택하세요.');repaint()}
     else setRange(r.start,r.end,false);
     return
   }
   if(edit.stage!==2||edit.tool==='pan'||edit.busy)return;
   if(edit.tool==='redraw'){
     const snap=(edit.stops||[]).find(v=>dist(p,v)<10);
     edit.redraw.push(snap||p);repaint();return
   }
   const i=near(p);if(i>=0){edit.selectedPoint=i;setTool('vertex');repaint();return}
   const hit=nearestSegment(p,vertices());
   if(hit.distance<12){
     if(edit.q.faceGeneration===undefined)throw Error('정확한 공유선 분할은 영토 조각 정본에서만 지원합니다.');
     const original=[0,...edit.q.inside,edit.old.length-1],a=original[hit.index],b=original[hit.index+1];
     if(!Number.isInteger(a)||!Number.isInteger(b)||b!==a+1)throw Error('원본 선분에서 분할점을 선택하세요. 새로 그린 선은 먼저 저장하고 다시 선택하세요.');
     if(!(hit.parameter>0&&hit.parameter<1))return;
     replaceInside(edit.q.inside.toSpliced(hit.index,0,{sourceCut:{segmentIndex:a,parameter:hit.parameter},preview:hit.closest}))
   }
 }catch(e){if(edit===current)note(e.message)}
 finally{if(edit===current){current.busy=false;updateRangeButtons()}}
}
function strokePath(line,color,dashed=false){
 if(!line?.length)return;
 ctx.strokeStyle=color;ctx.lineWidth=2.5/z;ctx.setLineDash(dashed?[5/z,4/z]:[]);
 ctx.beginPath();ctx.moveTo(...line[0]);for(const p of line.slice(1))ctx.lineTo(...p);ctx.stroke();ctx.setLineDash([])
}
function drawPrecisionIssues(){
 if(edit?.stage<3)return;
 ctx.save();ctx.strokeStyle='#ca2338';ctx.lineWidth=2/z;
 for(const issue of edit.precisionIssues||[]){
   if(!issue.position)continue;
   ctx.beginPath();ctx.arc(...issue.position,8/z,0,Math.PI*2);ctx.stroke();
 }
 ctx.restore();
}
function drawEdit(){
 if(!edit)return;
 if(edit.q.faceAction){
  if(edit.face)for(const path of edit.face.paths)strokePath(path,edit.previewView==='before'?'#8d5b6c':'#007c6d');
  return
 }
 if(edit.q.repairs){
   if(edit.previewView==='both')for(const {kind,path} of edit.repairAreas||[]){
     ctx.save();ctx.fillStyle=kind==='fill'?'#239e60a0':'#da315c9c';ctx.strokeStyle=kind==='fill'?'#177746':'#be2450';ctx.lineWidth=2/z;ctx.fill(path,'evenodd');ctx.stroke(path);ctx.restore()
   }
   drawPrecisionIssues();return
 }
 ctx.save();
 if(!edit.ring){strokePath(edit.hover,'#008d7a');ctx.restore();return}
 const line=edit.old?edit.preview||vertices():edit.ring;
 if(!edit.old&&edit.hover)strokePath(edit.hover,'#116ed0');
 const view=edit.previewView||'both';
 if(edit.stage>=3&&edit.display){
   for(const [hash,path] of edit.display){
     if(edit.highlight&&edit.highlight!==hash)continue;
     if(view!=='before'){
       ctx.fillStyle='#1b91702e';ctx.fill(path,'evenodd');ctx.strokeStyle='#007c6d';ctx.lineWidth=1.7/z;ctx.stroke(path)
     }
     if(view!=='after'){
       ctx.strokeStyle='#8d5b6c';ctx.lineWidth=1.7/z;ctx.setLineDash([5/z,4/z]);
       for(const p of cache.get(hash)||[])ctx.stroke(p.path);ctx.setLineDash([])
     }
   }
 }
 if(edit.old&&view!=='after')strokePath(edit.old,'#8d5b6c',true);
 if(view==='both')for(const path of edit.conflictPaths||[])strokePath(path,'#116ed0');
 if(view!=='before')strokePath(line,'#007c6d');
 if(edit.redraw)strokePath([edit.old[0],...edit.redraw,edit.old.at(-1)],'#116ed0');
 if(edit.stage<=2){
   line.forEach(([u,v],i)=>{
     if(Math.abs(u-x)*z>W/2+6||Math.abs(v-y)*z>H/2+6)return;
     const fixed=edit.old&&(i===0||i===line.length-1)||!edit.old&&i===edit.q.start;
     ctx.fillStyle=fixed?'#e46a19':i===edit.selectedPoint+1?'#116ed0':'#007c6d';
     ctx.beginPath();ctx.arc(u,v,(fixed?5:3)/z,0,Math.PI*2);ctx.fill()
   });
   for(const [u,v] of edit.stops||[]){ctx.fillStyle='#e46a19';ctx.beginPath();ctx.arc(u,v,5/z,0,Math.PI*2);ctx.fill()}
   for(const [u,v] of edit.blocked||[]){ctx.strokeStyle='#cb2735';ctx.lineWidth=2/z;ctx.beginPath();ctx.arc(u,v,9/z,0,Math.PI*2);ctx.stroke()}
 }
 ctx.restore();drawPrecisionIssues()
}
function near(p){
 if(!edit.old)return -1;
 let best=9,k=-1;
 vertices().slice(1,-1).forEach((v,i)=>{const d=dist(p,v);if(d<best){best=d;k=i}});
 return k
}
cv.addEventListener('pointerdown',e=>{
 if(!edit)return;
 clearTimeout(hoverTimer);
 if(edit.saving||edit.busy||e.button!==0){e.stopImmediatePropagation();return}
 if(!edit.old)return;
 const p=point(e);
 if(edit.stage===1){
   const endpoint=dist(p,edit.old[0])<10?'start':dist(p,edit.old.at(-1))<10?'end':null;
   if(endpoint){e.stopImmediatePropagation();cv.setPointerCapture(e.pointerId);moving={endpoint,original:snapshot()}}
   return
 }
 if(edit.stage!==2||edit.tool!=='vertex')return;
 if(dist(p,edit.old[0])<9||dist(p,edit.old.at(-1))<9){e.stopImmediatePropagation();note('구간 시작점과 끝점은 이전 단계에서 범위를 조절하세요.');return}
 const i=near(p);if(i<0)return;
 const position=vertices()[i+1];
 if((edit.stops||[]).some(v=>dist(position,v)<.01)){e.stopImmediatePropagation();note('다른 시기 또는 상대 객체의 공유 국경 접점입니다. 연결된 경계와 함께 수정해야 합니다.');return}
 edit.selectedPoint=i;setTool('vertex');edit.preview=null;e.stopImmediatePropagation();cv.setPointerCapture(e.pointerId);moving={i,original:snapshot()};
},true);
cv.addEventListener('pointermove',e=>{
 if(!moving||edit.saving)return;
 if(moving.endpoint){
   const index=nearestIndex(point(e)).index;
   const a=moving.endpoint==='start'?index:edit.q.start,b=moving.endpoint==='end'?index:edit.q.end;
   if(a!==b)setRange(a,b,false)
 }else{edit.q.inside=moving.original.q.inside.with(moving.i,point(e));repaint()}
},true);
cv.addEventListener('pointerup',e=>{
 if(!moving)return;
 const item=moving;moving=null;
 if(item.endpoint||JSON.stringify(item.original.q.inside)!==JSON.stringify(edit.q.inside)){
   edit.undo.push(item.original);edit.redo=[];delete edit.q.modern;invalidate();updateRangeButtons()
 }
},true);
cv.addEventListener('pointercancel',()=>{if(moving){Object.assign(edit,moving.original);moving=null;repaint()}});
cv.oncontextmenu=e=>{
 if(!edit?.old||edit.saving||edit.stage!==2||edit.tool!=='vertex')return;
 e.preventDefault();const i=near(point(e));if(i>=0)deletePoint(i)
};
el('preview').onclick=async()=>{
 const current=edit;edit.confirmedStamp=null;el('continue-save').disabled=true;
 if(edit.q.faceGeneration!==undefined&&!edit.q.faceAction){
   if(el('face-limit').checked)edit.q.periodRange=[el('arc-from').value,el('arc-to').value];
   else delete edit.q.periodRange;
 }
 if(edit.redraw&&!edit.q.modern?.whole)return note('그린 선을 적용하거나 꼭짓점 편집으로 돌아가세요.');
 if(moving||(!edit.old&&!edit.q.repairs))return note('먼저 양 끝점을 선택하세요.');
 const token=++edit.change;
 el('save').disabled=true;note(edit.q.repairs?'일괄 수정안 확인 중…':'공유 구간 확인 중…');
 try{
   const r=await api('preview',{...selectionRequest(edit.q),display:true});
   if(current!==edit||token!==edit.change)return;
   announceEdit(r.faceEdit?[edit.q]:r.targets).catch(fail);
   edit.preview=r.line;edit.stops=r.pins;edit.display=new Map();edit.precisionIssues=r.precision?.issues||[];
   edit.displayOwners=new Set(r.targets.map(t=>t.id+'|'+t.hash));
   edit.repairAreas=(r.repairAreas||[]).map(g=>{const path=new Path2D();for(const ring of g.polygons){path.moveTo(...ring[0]);for(const p of ring.slice(1))path.lineTo(...p);path.closePath()}return {kind:g.kind,path}});
   for(const g of r.display||[]){
     const path=new Path2D();
     const polygons=g.type==='Polygon'?[g.polygons]:g.polygons;
     for(const poly of polygons)for(const ring of poly){path.moveTo(...ring[0]);for(const p of ring.slice(1))path.lineTo(...p);path.closePath()}
     edit.display.set(g.hash,path)
   }repaint();
   edit.q.stamp=r.stamp;edit.q.selected??=r.targets.map(t=>t.key);
   const box=el('targets');box.replaceChildren();
   let group=null,groupId=null;
   for(const t of [...r.targets,...r.similar].sort((a,b)=>a.id.localeCompare(b.id)||a.start.localeCompare(b.start))){
     if(groupId!==t.id){
       groupId=t.id;group=addText(box,'section','');group.className='target-group';
       const entity=cat.rows.find(o=>o.id===t.id);
       addText(group,'strong',entity?describe(entity,date):t.id)
     }
     const label=addText(group,'label',''),input=document.createElement('input');
     const connected=r.groups?.find(g=>g.keys.includes(t.key));
     input.type='checkbox';input.checked=!!t.key;input.disabled=!t.key||!!connected?.required;input.value=t.key||'';
     if(connected?.required)label.title='현재 편집 구간과 함께 변경해야 하는 대상';
     label.append(input,(t.key?'':'유사선 · ')+(cat.rows.find(o=>o.id===t.id)?describe(cat.rows.find(o=>o.id===t.id),date):t.id)+' '+(t.start||'…')+' ~ '+(t.end||'현재'));
     input.onchange=()=>{if(connected)for(const option of box.querySelectorAll('input'))if(connected.keys.includes(option.value))option.checked=input.checked;edit.change++;edit.q.selected=[...box.querySelectorAll('input:checked')].map(i=>i.value);delete edit.q.stamp;el('save').disabled=true;el('continue-save').disabled=true;el('preview').click()}
     input.checked=edit.q.selected.includes(t.key);
     if(t.coverageWarning)addText(group,'small','이 기간에는 상대 객체 형상이 다릅니다. 차감 범위를 확인하세요.');
     if(t.key){const locate=addText(label,'button','지도에서 보기');locate.type='button';locate.onclick=e=>{
       e.preventDefault();edit.highlight=edit.highlight===t.hash?null:t.hash;
       const parts=cache.get(t.hash);
       if(parts?.length){const bounds=parts.reduce((a,p)=>[Math.min(a[0],p.a),Math.min(a[1],p.b),Math.max(a[2],p.c),Math.max(a[3],p.d)],[Infinity,Infinity,-Infinity,-Infinity]);fitBox(bounds)}
       repaint()
     }}
   }
   txt('review-confirmation',edit.q.repairs?'수정 대상과 동일 형상의 모든 적용 기간을 확인하세요.':edit.q.modern?(edit.q.modern.coast?'선택 시점의 해안선과 적용 구간을 확인하세요.':'선택한 역사 시기에도 같은 국경 경로인지 확인하고 진행하세요.'):'수정 형상과 적용 대상·기간을 확인하고 진행하세요.');edit.previewView='both';for(const b of document.querySelectorAll('[data-preview]'))b.setAttribute('aria-pressed',String(b.dataset.preview==='both'));setStage(3);el('continue-save').disabled=false;
   note(edit.q.repairs?edit.q.repairs.length+'개 수정 · '+edit.q.selected.length+'개 적용 기간':'공유 대상 '+edit.q.selected.length+'건 · 내부 접점 '+r.anchors.length+(edit.q.modern?.whole?'개 연결':'개 고정'));
   if(r.faceEdit){
     txt('targets','공유 경계 '+edit.q.boundary.edge+' · '+r.affected.length+'개 기간');
     for(const span of r.affected)addText(box,'div',span.start+' ~ '+span.end+' · '+span.owners.map(id=>entityName(id)).join(', '));
     txt('review-confirmation','좌표 변경은 이 경계를 공유하는 양쪽 조각에 함께 적용됩니다. 특정 시기의 소속만 바꾸려면 영토 조각 귀속 변경을 사용하세요.');
     note('공유선 한 곳을 변경합니다. 이 변경은 로컬에만 저장됩니다.')
   }
   const precision=r.precision||{repaired:0,issues:[]};
   if(precision.repaired)addText(box,'small',`Float32 오류 ${precision.repaired}개 자동 교정`);
   if(precision.preexisting?.length)addText(box,'small',`변경 구간 밖의 기존 표시 오류 ${precision.preexisting.length}개 유지`);
   if(precision.issues.length){
     el('continue-save').disabled=true;
     for(const issue of precision.issues){
       const line=addText(box,'section','');
       addText(line,'small',`Float32 오류 · ${issue.owners.join(' / ')} · ${issue.reason}`);
       if(issue.position){const locate=addText(line,'button','오류 위치 보기');locate.type='button';locate.onclick=()=>{const [x0,y0]=issue.position;fitBox([x0-.02,y0-.02,x0+.02,y0+.02])};}
     }
     note('Float32 오류 위치를 확인해 수정하세요.');
   }
   for(const s of r.segments){
     const ids=new Set(r.targets.filter(t=>s.targets.includes(t.key)).map(t=>t.id));
     addText(box,'small',s.start.map(n=>n.toFixed(4)).join(', ')+' → '+s.end.map(n=>n.toFixed(4)).join(', ')+' · '+[...ids].join(' / '))
   }
 }catch(e){if(current===edit)note(e.message)}
};
for(const btn of document.querySelectorAll('[data-preview]'))btn.onclick=()=>{
 edit.previewView=btn.dataset.preview;for(const b of document.querySelectorAll('[data-preview]'))b.setAttribute('aria-pressed',String(b===btn));repaint()
};
el('continue-save').onclick=()=>{if(edit.q.stamp){edit.confirmedStamp=edit.q.stamp;setStage(4)}};
function updateReady(){
 if(!edit)return;
 const missing=[];
 if(!el('reason').value.trim())missing.push('변경 근거');
 if(!el('proof').files.length){
   if(!edit.q.modern&&!edit.q.repairs){
     if(!el('source-file').files.length&&!(photo&&on('reuse-photo')))missing.push('사료');
     if(!el('reference-file').files.length)missing.push('1:1천만 비교 자료');
   }

 }
 if(!edit.q.stamp||edit.confirmedStamp!==edit.q.stamp)missing.push('변경 확인');
 txt('save-ready',missing.length?'필요한 항목 · '+missing.join(' · '):'저장할 준비가 됐습니다.');
 el('save').disabled=missing.length>0||!!edit.saving
}
for(const id of ['reason','source-file','reference-file','proof','reuse-photo'])el(id).addEventListener('input',updateReady);
el('export').onclick=async()=>{
 try{
  if(!edit.q.stamp)throw Error('변경 미리보기를 먼저 실행하세요.');
  const result=await api('preview',{...selectionRequest(edit.q),export:true});
  const receipt=()=>({reference:'',sha256:''});
  const digest=async g=>{
    const bytes=new TextEncoder().encode(JSON.stringify([g.type,g.coordinates]));
    const hash=await crypto.subtle.digest('SHA-256',bytes);
    return Array.from(new Uint8Array(hash),v=>v.toString(16).padStart(2,'0')).join('');
  };
  result.evidence={};
  result.reason=el('reason').value;
  result.boundaryCertainty=el('boundary-certainty').value;
  result.oppositeSide=el('opposite-side').value;
  for(const t of result.targets){
    if(!result.request.selected.includes(t.key))continue;
    result.evidence[t.key]={
      schemaVersion:1,status:'pending',entityId:t.id,validFrom:t.start||null,validTo:t.end||null,
      geometrySha256:await digest(result.shapes[t.hash]),master:receipt(),source:receipt(),
      comparison:{reference:receipt(),arcSha256:'',extent:[],scaleDenominator:10000000,
        projection:{definition:'EPSG:8857',units:'metre',evidence:receipt()}},
      method:'reviewed-display-generalization',parameters:{},visual:receipt(),
      topology:{status:'pending',checks:[],evidence:receipt()},counterpartVersions:[],fixedAnchors:[]
    }
  }
  const a=document.createElement('a');a.download='review-draft.json';
  a.href=URL.createObjectURL(new Blob([JSON.stringify(result)]));a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000)
 }catch(e){note(e.message)}
};
const receiptHashes=new WeakMap();
async function receiptFor(blob,reference){
 if(!blob?.size)throw Error('원자료와 1:1천만 비교 자료를 선택하세요.');
 let sha256=receiptHashes.get(blob);
 if(!sha256){
   const hash=await crypto.subtle.digest('SHA-256',await blob.arrayBuffer());
   sha256=Array.from(new Uint8Array(hash),n=>n.toString(16).padStart(2,'0')).join('');
   receiptHashes.set(blob,sha256);
 }
 return {reference:reference||blob.name,sha256}
}
async function approvalInput(){
 const proof=el('proof').files[0];
 if(proof){
   const file=JSON.parse(await proof.text());
   return {evidence:file.evidence??file}
 }
 if(!edit.q.stamp||edit.confirmedStamp!==edit.q.stamp)throw Error('변경 확인 단계에서 다시 확인하세요.');
 const stamp=edit.q.stamp;
 const boundaryCertainty=el('boundary-certainty').value,oppositeSide=el('opposite-side').value;
 if(edit.q.modern||edit.q.repairs){
   const visual=await receiptFor(await new Promise(resolve=>cv.toBlob(resolve)),'검수 화면 '+stamp);
   return {approval:{confirmed:true,stamp,sameHistoricalRoute:true,visual,boundaryCertainty,oppositeSide}}
 }
 const sources=[];
 for(const file of el('source-file').files)sources.push(await receiptFor(file));
 if(!sources.length&&photo&&on('reuse-photo')){sources.push(await receiptFor(photo.image),await receiptFor(photo.world))}
 if(!sources.length)throw Error('사료 파일을 선택하세요.');
 const reference=await receiptFor(el('reference-file').files[0]);
 const visual=await receiptFor(await new Promise(resolve=>cv.toBlob(resolve)),'검수 화면 '+stamp);
 return {approval:{confirmed:true,stamp,sources,reference,visual,boundaryCertainty,oppositeSide}}
}
el('save').onclick=async()=>{
 if(edit.saving||!edit.q.stamp||edit.stage!==4||el('save').disabled)return;
 edit.saving=true;el('tools').inert=true;
 try{
   const reason=el('reason').value.trim();
   if(!reason)throw Error('변경 근거를 입력하세요.');
   if(edit.approvedStamp!==edit.q.stamp){
     edit.approvedStamp=edit.q.stamp;
     edit.operationId=crypto.randomUUID();
   }
   const payload={...edit.q,...await approvalInput(),reason,operationId:edit.operationId,compareConflict:true};
   const r=await api('save',selectionRequest(payload));
   if(r.conflict){
     edit.conflictPaths=r.paths;
     edit.previewView='both';
     setStage(3);
     repaint();
     return note(r.conflict+' · 파랑은 최신 국경, 점선은 수정 전 국경입니다.');
   }
   if(!r.localSaved)throw Error('로컬 수정안 저장을 확인하지 못했습니다.');
   if(edit.q.repairs){repairQueue.length=0;repairRevision='';renderRepairQueue()}
   editing(null);status(r);
   if(r.faceSaved){
     await refreshEdits();
     txt('msg',r.remote==='failed'?'로컬 저장됨 · 전송 대기열 기록 실패':
       r.remote==='pending'?'전송 대기':r.queued?'로컬 저장 완료 · 적용 대기 중':
       r.duplicate?'이미 적용된 수정입니다.':'로컬에 저장했습니다.');
   }
 }catch(e){if(edit)note(e.message);else fail(e)}
 finally{if(edit){edit.saving=false;updateReady()}el('tools').inert=false}
};
const editorId=crypto.randomUUID();
let presenceTimer,presenceSeq=0;
async function announceEdit(targets=[]){
 clearInterval(presenceTimer);
 const version=++presenceSeq;
 const scope=targets.map(({id,boundary,transfer})=>({id,edge:boundary?.edge,face:transfer?.face}));
 const send=async()=>{
   const result=await api('presence',{actor:editorId,targets:scope});
   if(version!==presenceSeq)return;
   el('shared-warning').hidden=!edit||!result.shared;
 };
 if(targets.length)presenceTimer=setInterval(()=>send().catch(fail),15000);
 await send();
}

let publishing=false;
el('open-publish').onclick=async()=>{
 if(!cat||publishing||edit||pinned)return txt('msg','현재 판본에서 편집을 마친 후 게시하세요.');
 const box=el('publication'),button=el('release-action'),list=el('publication-list');
 el('more').hidePopover();
 const revision=cat.rev.split(':')[0];
 button.disabled=true;
 list.replaceChildren();
 txt('publication-state','조각 변경 내역 확인 중…');
 box.showModal();
 try{
   const {items,token,conflicts,revision:listedRevision,resumeViewer}=await api('publications',{revision});
   for(const conflict of conflicts){
     const row=document.createElement('div');
     row.textContent='보류 · '+conflict.message;
     list.append(row);
   }
   for(const {reason,ranges} of items){
     const row=document.createElement('div');
     row.textContent=[reason,...ranges.map(r=>r.start+' – '+r.end+' · '+r.owners.join(', '))].join(' / ');
     list.append(row);
   }
   txt('publication-state',resumeViewer?'데이터는 이미 게시됐습니다. 같은 판본으로 Viewer 연결을 다시 확인합니다.':
     items.length?'표시된 변경을 작업 브랜치 데이터와 Viewer에 반영합니다.':'이 판본에 저장된 변경이 없습니다.');
   button.textContent=resumeViewer?'Viewer 연결 재시도':items.length+'건 게시';
   button.disabled=!items.length;
   button.onclick=async()=>{
     button.disabled=true;publishing=true;
     txt('publication-state','통합 판본 준비 및 원격 검증 중…');
     try{
       const result=await api('release',{revision:listedRevision,token});
       txt('publication-state',(result.held?.length?'일부 게시 · 보류 '+result.held.length+'건':'게시 완료')+
         ' · '+result.revision+(result.retries?' · 자동 재시도 '+result.retries+'회':''));
       await refresh(date,true);
     }catch(error){txt('publication-state',error.message)}
     finally{publishing=false}
   };
 }catch(error){txt('publication-state',error.message)}
};
start().catch(fail);
