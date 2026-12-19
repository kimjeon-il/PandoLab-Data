const unit=254000/96;let modernParts=[];
let cat,date,active=[],referenceActive=[],referenceDate,picked='',report,deltaReport,loading=false,seq=0,analysis=0,drag,frame;
let comparisonRevision='',referenceCatalog;
const cache=new Map(),on=id=>el(id).checked,txt=(id,v)=>el(id).textContent=v;
function parse(A){
 const B=[];
 for(let i=0;i<A.length;){
  let n=A[i++],a=Infinity,b=Infinity,c=-Infinity,d=-Infinity,path=new Path2D(),outline=null;
  const rings=[];
  while(n--){
   const t=A[i++],begin=i;
   let returning=false;
   for(let j=0;j<t;j++){
    const u=A[i++],v=A[i++];a=Math.min(a,u);b=Math.min(b,v);c=Math.max(c,u);d=Math.max(d,v);
    if(j)path.lineTo(u,v);else path.moveTo(u,v);
    if(j>=2&&u===A[i-6]&&v===A[i-5])returning=true;
   }
   path.closePath();rings.push({begin,t,returning});
  }
  if(rings.some(r=>r.returning)){
   // A -> B -> A adds no territory but Canvas draws a spurious branch.
   // Keep the original ring for fill, picking, and validity inspection.
   outline=new Path2D();
   for(const {begin,t,returning} of rings){
    const points=[];
    for(let j=0;j<t;j++){
     const k=begin+j*2,previous=points.at(-2);
     if(returning&&previous!==undefined&&A[k]===A[previous]&&A[k+1]===A[previous+1])points.pop();
     else points.push(k);
    }
    for(const [j,k] of (points.length>=4?points:Array.from({length:t},(_,s)=>begin+s*2)).entries()){
     if(j)outline.lineTo(A[k],A[k+1]);else outline.moveTo(A[k],A[k+1]);
    }
    outline.closePath();
   }
  }
  B.push({a,b,c,d,path,outline,rings:rings.map(({begin,t})=>A.slice(begin,begin+t*2))})
 }return B
}

const comparing=()=>!el('comparison').hidden;
const viewportWidth=()=>cv.clientWidth;
let pinned='',solo=false,selectedIssue=null,findings=[],previousCompare;
function shown(rows){
 const ids=new Set(rows.map(o=>o.id));
 return rows.filter(o=>on('hierarchy')||!ids.has(o.parent)).sort((a,b)=>Number(!!a.admin)-Number(!!b.admin));
}
const territoryPalette=['#b5d8dc','#d9cbb1','#c6d9ae','#d8bdd0','#c8cce9','#e6c0a5','#c3d5c6','#dbcfa1','#bcd4eb','#d9c4bc','#c8d6a8','#dbc5e1'];
function childColor(id){let value=0;for(const c of id)value=(value*31+c.charCodeAt(0))>>>0;return territoryPalette[value%territoryPalette.length]}
function paintArea(areas,colors){
 for(const [k,path] of areas){ctx.fillStyle=colors[k];ctx.fill(path,'evenodd')}
}
function paint(rows){
 const width=W;ctx.save();
 ctx.translate(width/2,H/2);ctx.scale(z,-z);ctx.translate(-x,-y);ctx.lineJoin='round';
 const parts=[],dashes=[],visible=({a,b,c,d})=>a<=x+width/2/z&&c>=x-width/2/z&&b<=y+H/2/z&&d>=y-H/2/z;
 const childMode=on('hierarchy'),liveIds=new Set(rows.map(o=>o.id)),parents=new Set(rows.map(o=>o.parent).filter(p=>liveIds.has(p)));
 for(const o of shown(rows)){
   ctx.fillStyle=o.id===picked?'#ffdf99':report?.neighbors.includes(o.id)?'#c3dfce':childMode&&parents.has(o.id)?'#e4c989':childMode&&liveIds.has(o.parent)?childColor(o.id):'#f4f1e4';
   if(o.admin)ctx.fillStyle=o.admin.owner.color;
   for(const p of o.parts)if(visible(p)){
     ctx.fill(p.path,'evenodd');
     if(!o.admin){parts.push(p.outline??p.path);continue}
     dashes.push(p.outline??p.path);ctx.save();ctx.clip(p.path,'evenodd');
     const scale=devicePixelRatio;ctx.setTransform(scale,0,0,scale,0,0);
     ctx.strokeStyle=o.admin.occupier.color;ctx.lineWidth=2.6;ctx.beginPath();
     for(let i=0;i<W+H;i+=9*Math.SQRT2){ctx.moveTo(i,0);ctx.lineTo(i-H,H)}
     ctx.stroke();ctx.restore();
   }
 }
 if(on('lakes')){drawLakeLayer(width);drawCoastalLagoonWater(width)}
 ctx.strokeStyle='#14191e';ctx.lineWidth=.72/z;
 for(const path of parts)ctx.stroke(path);
 ctx.save();ctx.setLineDash([5/z,4/z]);ctx.lineWidth=1.25/z;
 for(const path of dashes)ctx.stroke(path);ctx.restore();
 drawPhoto();
 if(!solo){
  if(on('overlay')){ctx.strokeStyle='#1964cf';ctx.lineWidth=1.3/z;ctx.setLineDash([5/z,3/z]);for(const p of modernParts)if(visible(p))ctx.stroke(p.outline??p.path);ctx.setLineDash([])}
  if(comparing()){
   ctx.strokeStyle='#8c4eb1';ctx.lineWidth=1.25/z;ctx.setLineDash([5/z,3/z]);
   const same=new Set(shown(active).map(o=>o.h));
   for(const o of shown(referenceActive))if(!same.has(o.h)&&!(deltaReport&&o.id===picked))for(const p of o.parts)if(visible(p))ctx.stroke(p.outline??p.path);
   if(deltaReport)ctx.stroke(deltaReport.outline);
   ctx.setLineDash([]);
  }
  if(deltaReport&&comparing())paintArea(deltaReport.areas,['#239e60a0','#e05256a0']);
  if(selectedIssue?.bounds&&!selectedIssue.polygons&&!edit){const [a,b,c,d]=selectedIssue.focusBounds||selectedIssue.bounds;ctx.save();ctx.strokeStyle='#c24b25';ctx.lineWidth=2/z;ctx.setLineDash([5/z,3/z]);ctx.strokeRect(a,b,c-a,d-b);ctx.restore()}
  drawEdit();
  if(scopedResult?.draftPaths){
  ctx.save();ctx.strokeStyle='#00825a';ctx.lineWidth=2.4/z;ctx.beginPath();
  for(const line of scopedResult.draftPaths){ctx.moveTo(...line[0]);for(const p of line.slice(1))ctx.lineTo(...p)}
  ctx.stroke();ctx.restore()
 }
 if(scopedResult?.changedPaths){
  ctx.save();ctx.strokeStyle='#cc3572';ctx.lineWidth=2/z;ctx.beginPath();
  for(const [[a,b],[c,d]] of scopedResult.changedPaths){ctx.moveTo(a,b);ctx.lineTo(c,d)}
  ctx.stroke();ctx.restore()
 }
 if(report)paintArea(report.areas,['#a400ccab','#ff7200bc','#ccad58b0','#e05256b0','#77818e44','#5268ca36','#60bccc25','#c79b3148','#8661b944','#da478855']);
 if(!edit&&scopedResult?.overlapPaths){
   ctx.save();
   for(const item of scopedResult.overlapPaths){
     const selected=selectedIssue&&resultKey(selectedIssue)===item.key;
     ctx.fillStyle=selected?'#d52c63b8':'#e4537280';ctx.strokeStyle=selected?'#ac1645':'#c73356';
     ctx.lineWidth=(selected?2:1)/z;ctx.fill(item.path,'evenodd');ctx.stroke(item.path)
   }
   ctx.restore()
 }

 }
 ctx.restore();
}
function draw(){
 if(!boxes.length)return;
 W=cv.clientWidth;H=cv.clientHeight;const dp=devicePixelRatio;
 if(cv.width!==Math.round(W*dp)||cv.height!==Math.round(H*dp)){cv.width=Math.round(W*dp);cv.height=Math.round(H*dp)}
 ctx.setTransform(dp,0,0,dp,0,0);ctx.fillStyle='#bfdde8';ctx.fillRect(0,0,W,H);
 paint(solo?referenceActive:active);
 if(comparing()){
   ctx.fillStyle='#173e4ee8';ctx.fillRect(8,8,255,28);
   ctx.fillStyle='white';ctx.font='bold 13px sans-serif';
   ctx.fillText(solo?'비교일 '+referenceDate:referenceDate+' → '+date,16,27);
 }
 txt('scale','1 : '+Math.round(1e7/z).toLocaleString('ko-KR'));
 txt('state',date?date+' · '+shown(active).length+'개 · '+cat.rev.slice(0,8):'')
}
function repaint(){if(!frame)frame=requestAnimationFrame(()=>{frame=0;draw()})}
function home(){x=y=0;z=.96*Math.min(viewportWidth()/13040,cv.clientHeight/6400);draw()}
function focus(){
 const f=active.find(o=>o.id===picked)||referenceActive.find(o=>o.id===picked);if(!f)return;
 const p=f.parts.reduce((a,b)=>(a.c-a.a)*(a.d-a.b)>(b.c-b.a)*(b.d-b.b)?a:b);
 z=Math.min(1000,.78*Math.min(Math.max(160,viewportWidth()-Math.min(300,viewportWidth()/3))/(p.c-p.a),H/(p.d-p.b)));
 x=(p.a+p.c)/2;y=(p.b+p.d)/2;draw()
}
function zoom(f,a=0,b=0){const n=Math.max(.004,Math.min(2000,z*f));x+=a*(1/z-1/n);y-=b*(1/z-1/n);z=n;repaint()}
const first=a=>!a?'0001-01-01':a.startsWith('-')?'0001-01-01':a.length===4?a+'-01-01':a.length===7?a+'-01':a;
const last=b=>!b?'9999-12-31':b.length===4?b+'-12-31':b.length===7?shift(b+'-01',0,1,-1):b;
function shift(d,years=0,months=0,days=0){
 const v=new Date(d+'T00:00:00Z');v.setUTCFullYear(v.getUTCFullYear()+years,v.getUTCMonth()+months,v.getUTCDate()+days);
 return v.getUTCFullYear()>9999?'9999-12-31':v.getUTCFullYear()<1?'0001-01-01':v.toISOString().slice(0,10)
}
const at=(rs,d)=>rs.find(([a,b])=>first(a)<=d&&d<=last(b));
function current(f,d){return at(f.life,d)&&at(f.geo,d)?.[2]}
async function api(url,q,bin=false){
 const headers={};
 if(['save','retry'].includes(url))headers['X-Review']=(await api('session')).token;
 if(q?.rev)q={revision:q.rev.split(':')[0],...q};
 const res=await fetch('/'+url,q?{method:'POST',headers,body:JSON.stringify(q)}:{});
 if(!res.ok)throw Error((await res.text()).slice(0,450));
 return bin?res.arrayBuffer():res.json()
}
function options(id,rows){el(id).replaceChildren(...rows.map(([v,label])=>new Option(label,v)))}
function describe(f,d){return at(f.names,d)?.[2]||f.base||f.names.find(n=>n[2])?.[2]||f.id}
function dateRows(c,d){
 const rows=c.rows.filter(f=>current(f,d)).map(f=>({...f,admin:f.occupation?.find(r=>r.phase==='wartime'&&r.validFrom<=d&&d<=r.validTo),h:current(f,d),name:describe(f,d),parent:at(f.parents,d)?.[2]}));
 const byId=new Map(rows.map(o=>[o.id,o]));
 function depth(o,seen=new Set()){if(!o||seen.has(o.id))return 0;seen.add(o.id);return 1+depth(byId.get(o.parent),seen)}
 return rows.sort((a,b)=>depth(a)-depth(b));
}
async function refresh(d,update=false){
 if(!d||d.length!==10)return;
 if(edit)return; ++analysis;const token=++seq;loading=true;el('copy').disabled=true;txt('msg','등록 형상 불러오는 중…');
 try{
 const c=update||!cat?await api('catalog',{revision:pinned}):cat;
 if(comparing()&&comparisonRevision&&comparisonRevision!==c.rev.split(':')[0])el('ref-date').value=d;
 const ref=el('ref-date').value,selectedRev=comparisonRevision,multi=comparing();
 let rc=c;
 if(multi&&selectedRev){
  rc=referenceCatalog?.rev.startsWith(selectedRev+':')?referenceCatalog:await api('catalog',{revision:selectedRev});
 }
 const modernRows=c.rows.flatMap(f=>f.geo.filter(v=>!v[1]).map(v=>({h:v[2]})));
 const next=dateRows(c,d),before=multi?dateRows(rc,ref):[];
 async function loadShapes(rows,source,revision=source.rev.split(':')[0]){
  const ids=[...new Set(rows.map(o=>o.h).filter(h=>!cache.has(h)))];
  if(!ids.length)return;
  const buf=await api('shapes',{ids,rev:source.rev,revision},true);let i=0;
  if(token!==seq)return;
  for(const id of ids){let n=new DataView(buf,i,4).getUint32(0,true);i+=4;cache.set(id,parse(new Float32Array(buf,i,n/4)));i+=n}
  if(i!==buf.byteLength)throw Error('형상 응답 길이 불일치');
 }
 const needModern=on('overlay');
 await loadShapes(needModern?[...next,...modernRows]:next,c);
 if(token!==seq)return;
 if(multi)await loadShapes(before,rc,selectedRev||rc.rev.split(':')[0]);
 if(token!==seq)return;
 for(const o of [...next,...before])o.parts=cache.get(o.h);
 if(needModern)modernParts=modernRows.flatMap(o=>cache.get(o.h));
 if(c!==cat){syncLabel(c.sync);txt('rev','work/active '+c.rev.slice(0,12)+' · 현대 022와 후속 보정 포함')}
 active=next;referenceActive=before;referenceDate=ref;referenceCatalog=rc;

 cat=c;date=d;el('date').value=d;
 updateComparisonRevision();
 const used=new Set([...active,...referenceActive,...(needModern?modernRows:[])].map(o=>o.h));
 if(cache.size>Math.max(390,used.size+50))for(const k of cache.keys())if(!used.has(k))cache.delete(k);
 txt('msg','');select(picked);
 }catch(e){if(token===seq){txt('msg','갱신 실패 · '+e.message);if(date)el('date').value=date}}
 finally{if(token===seq){loading=false;el('copy').disabled=!cat}}
}
function syncLabel(s){
 const short=v=>v.slice(0,8);
 txt('sync',(s.state==='동기화됨'?short(s.local):'로컬 '+short(s.local)+' · 원격 '+short(s.remote))+' · '+s.state)
}
function adjacentPeriodFor(id,step){
 const f=cat?.rows.find(o=>o.id===id);
 if(!f)return;
 const current=at(f.geo,date);
 const seq=step<0?[...f.geo].reverse():f.geo;
 const other=seq.find(v=>(step<0?last(v[1])<date:first(v[0])>date)&&v[2]!==current?.[2]);
 return other&&(step<0?last(other[1]):first(other[0]))

}
let scopedResult,showAllResults=false,resultListScroll=0;
function entityName(id){
 const row=cat?.rows.find(o=>o.id===id)||referenceCatalog?.rows.find(o=>o.id===id);
 return row?describe(row,date):id
}
function overlapsBox(a,b){
 return a&&b&&a[0]<=b[2]&&a[2]>=b[0]&&a[1]<=b[3]&&a[3]>=b[1]
}
function resultKey(e){return JSON.stringify([e.kind||'issue',e.peer||'',e.arc||'',e.bounds])}
function entityBounds(id){
 const o=active.find(v=>v.id===id)||referenceActive.find(v=>v.id===id);
 return o?.parts.reduce((a,p)=>[Math.min(a[0],p.a),Math.min(a[1],p.b),Math.max(a[2],p.c),Math.max(a[3],p.d)],[Infinity,Infinity,-Infinity,-Infinity])
}
function relatedArcs(entry){
 return scopedResult?.arcs.filter(a=>entry.arc?a.arc===entry.arc:entry.peer&&a.peer===entry.peer&&overlapsBox(entry.bounds,a.bounds))||[]
}
function resultDetail(entry){
 const root=el('finding-detail');if(!el('finding').hidden)resultListScroll=el('panel-body').scrollTop;root.replaceChildren();root.hidden=false;el('finding').hidden=true;
 el('step').hidden=false;
 const back=addText(root,'button','‹ 검수 목록');back.className='detail-back';
 back.onclick=()=>{root.hidden=true;el('finding').hidden=false;el('step').hidden=true;selectedIssue=null;el('panel-body').scrollTop=resultListScroll;repaint()};
 addText(root,'strong',entry.peer?entityName(entry.peer)+' · '+entry.label:entry.label);

 if(entry.peer&&(cat?.rows.some(o=>o.id===entry.peer)||referenceCatalog?.rows.some(o=>o.id===entry.peer))){
   const btn=addText(root,'button',entityName(entry.peer)+' 검수하기');
   btn.onclick=()=>select(entry.peer,true)
 }
 if(entry.km2!=null){
   const area=entry.km2<.01?(entry.km2*1e6).toLocaleString('ko-KR',{maximumFractionDigits:3})+' m²':entry.km2.toLocaleString('ko-KR',{maximumFractionDigits:4})+' km²';
   addText(root,'small',(entry.kind==='overlap'?'실제 겹침 면적 ':'')+area)
 }
 if(entry.reason)addText(root,'small',entry.reason);
 for(const a of relatedArcs(entry)){
   const panel=addText(root,'details','');
   panel.open=entry.kind==='shared';
   addText(panel,'summary',entityName(a.peer)+' · 공유 국경 '+a.edges+'개 선분');
   addText(panel,'small',(a.start||'…')+' ~ '+(a.end||'현재')+' · 현대 일치 '+a.modern+'/'+a.edges);
   addText(panel,'div',a.evidence?.join(' · ')||'역사 귀속 근거 미등록');
   const button=addText(panel,'button','공유 구간 위치 보기');button.onclick=()=>{selectedIssue={...entry,focusBounds:a.bounds};fitBox(a.bounds)};
 }
}
function locate(entry,move=true){
 selectedIssue=entry;
 for(const [i,b] of [...el('finding').children].entries())b.setAttribute('aria-pressed',String(findings[i]===entry));
 if(move)fitBox(entry.bounds);
 txt('segment',[entry.label,entry.peer?entityName(entry.peer):''].filter(Boolean).join(' · '));
 txt('count',(findings.indexOf(entry)+1)+' / '+findings.length);
 resultDetail(entry);if(move)el('panel-body').scrollTop=0;repaint()
}
function step(n){
 if(findings.length)locate(findings[(Math.max(n>0?-1:0,findings.findIndex(e=>selectedIssue&&resultKey(e)===resultKey(selectedIssue)))+n+findings.length)%findings.length])
}
el('prior').onclick=()=>step(-1);el('following').onclick=()=>step(1);
function renderResults(){
 const q=scopedResult;if(!q)return;
 const box=el('finding');box.replaceChildren();
 const groups=new Map();
 for(const entry of [...q.issues,...q.exceptions.map(e=>({...e,label:'예외 · '+e.label}))]){
   if(!entry.bounds)continue;
   const k=JSON.stringify([entry.kind||'issue',entry.peer,entry.bounds]);
   if(groups.has(k))groups.get(k).label+=' · '+entry.label;
   else groups.set(k,{...entry});
 }
 const items=[...groups.values()];
 if(showAllResults){
   for(const arc of q.arcs){
     if(items.some(e=>e.kind!=='shared'&&e.peer===arc.peer&&overlapsBox(e.bounds,arc.bounds)))continue;
     items.push({kind:'shared',label:'공유 국경',peer:arc.peer,bounds:arc.bounds,arc:arc.arc})
   }
   for(const peer of q.neighbors){
     if(items.some(e=>e.peer===peer)||q.arcs.some(a=>a.peer===peer))continue;
     const bounds=entityBounds(peer);
     if(bounds)items.push({kind:'neighbor',label:'인접 객체',peer,bounds})
   }
 }
 findings=items;
 el('result-filters').hidden=false;
 el('issues-only').setAttribute('aria-pressed',String(!showAllResults));
 el('all-results').setAttribute('aria-pressed',String(showAllResults));
 el('step').hidden=!findings.length;
 txt('count',findings.length+'개 구간');
 const previous=selectedIssue&&findings.find(e=>resultKey(e)===resultKey(selectedIssue));
 for(const entry of findings){
   const b=addText(box,'button','');b.className='result-row';
   addText(b,'span',entry.peer?entityName(entry.peer):entry.label).className='result-label';
   if(entry.peer)addText(b,'small',entry.label);
   addText(b,'span','›').className='chevron';
   b.onclick=()=>locate(entry)
 }
 if(previous){const focus=selectedIssue.focusBounds;locate(previous,false);if(focus)selectedIssue={...previous,focusBounds:focus}}
 else{selectedIssue=null;box.hidden=false;el('finding-detail').hidden=true;el('step').hidden=true;txt('segment','')}
 if(!findings.length)addText(box,'small','표시할 문제 후보가 없습니다.');
 draw()
}
el('issues-only').onclick=()=>{showAllResults=false;selectedIssue=null;renderResults()};
el('all-results').onclick=()=>{showAllResults=true;selectedIssue=null;renderResults()};
function showScoped(q){
 scopedResult=q;
 q.overlapPaths=q.issues.filter(e=>e.kind==='overlap'&&e.polygons).map(e=>{
   const path=new Path2D();
   for(const polygon of e.polygons)for(const ring of polygon){
     path.moveTo(...ring[0]);for(const point of ring.slice(1))path.lineTo(...point);path.closePath()
   }
   return {key:resultKey(e),path}
 });
 const stats=el('summary-stats');stats.replaceChildren();stats.hidden=false;
 for(const [label,count] of [['문제 후보',q.issues.length],['예외',q.exceptions.length],['공유 국경',q.arcs.length]]){
   const item=addText(stats,'div','');item.className='summary-stat'+(label==='문제 후보'&&count?' problem':'');
   addText(item,'strong',String(count));addText(item,'span',label)
 }
 txt('review-status',q.examined!=null&&q.total!=null?q.examined+' / '+q.total+' 객체 대조 완료':'검수 완료');
 if(selectedIssue?.kind==='shared'||selectedIssue?.kind==='neighbor')showAllResults=true;
 txt('info',q.summary+(q.draftPaths?' · 초록색 초안':'')+(q.cached?' · 재사용':'')+(q.changeCount!=null?' · 변경 선분 '+q.changeCount:''));
 renderResults()
}
function select(id,move=false){
 if(edit)return;
 if(!id&&comparing()){picked='';el('detail').hidden=true;document.querySelector('article').hidden=true;return compareMode('')}  if(id!==picked){selectedIssue=null;showAllResults=false;el('panel-body').scrollTop=0} findings=[];el('step').hidden=true;scopedResult=null;el('result-filters').hidden=true;el('finding-detail').hidden=true;el('finding').hidden=false;el('finding').replaceChildren();el('summary-stats').hidden=true;txt('review-status','');
 for(const [button,step] of [['earlier',-1],['later',1],['previous-period',-1],['following-period',1]])el(button).disabled=!id||!adjacentPeriodFor(id,step);
 picked=id;report=null;deltaReport=null;const token=++analysis;txt('compare-summary','');el('regions').hidden=true;txt('which','');
 const f=cat?.rows.find(o=>o.id===id)||referenceCatalog?.rows.find(o=>o.id===id),o=active.find(o=>o.id===id);
 el('begin').disabled=!!pinned||!o;
 document.querySelector('article').hidden=!f;el('detail').hidden=!f;txt('segment','');txt('info','');
 if(f){
  txt('name',describe(f,date)+(o?'':' · 이 날짜에 형상 없음'));
  const parent=cat.rows.find(g=>g.id===o?.parent);
  const binding=at(f.geo,date);txt('meta',[date,parent?'상위 '+describe(parent,date):'',binding?(binding[0]||'…')+' ~ '+(binding[1]||'현재'):'형상 없음'].filter(Boolean).join(' · '));
  options('period',f.geo.map(([a,b],i)=>[i,(a||'…')+' ~ '+(b||'현재')]));
  el('period').selectedIndex=f.geo.indexOf(at(f.geo,date));el('period').title=o?.h||'';
  if(move&&(o||referenceActive.some(v=>v.id===id)))focus();
  if(o&&!comparing())inspect(id,token);
  if(comparing())inspectDifference(id,token)
 }
 draw()
}

async function inspect(id,token){
 txt('review-status','국경 대조 중…');txt('info','');
 try{
   const query={rev:cat.rev,date,id,tol:.25};
   if(comparing())Object.assign(query,{before:referenceDate,referenceRevision:referenceCatalog.rev.split(':')[0]});
   const coverage=active.some(o=>o.parent===id)&&on('hierarchy');
   const [q,extra]=await Promise.all([api('review',query),coverage?api('check',{...query,coverageOnly:true,issues:true,compare:false}):null]);
   if(token!==analysis)return;
   if(extra){
     report={...extra,areas:areaPaths(extra.areas)};
     q.summary+=extra.summary;
     q.issues.push(...extra.coverageBoxes.map(e=>({...e,label:'산하 미배정 후보'})));
   }
   if(q.arcs)showScoped(q);else{txt('review-status',q.summary);txt('info',q.summary)}
 }catch(e){if(token===analysis)txt('review-status','검수 실패 · '+e.message)}
}
function areaPaths(areas){
 return areas.map(([k,poly])=>{const p=new Path2D();for(const ring of poly){ring.forEach(([x,y],i)=>i?p.lineTo(x,y):p.moveTo(x,y));p.closePath()}return [k,p]});
}
async function inspectDifference(id,token){
 try{
  const r=await api('difference',{rev:cat.rev,date,before:referenceDate,id,referenceRevision:referenceCatalog.rev.split(':')[0]});
  if(token!==analysis)return;
  const outline=new Path2D();
  for(const line of r.paths){outline.moveTo(...line[0]);for(const p of line.slice(1))outline.lineTo(...p)}
  const locations=r.areas.map(([kind,[ring]])=>{
    const box=[Infinity,Infinity,-Infinity,-Infinity];
    for(const [u,v] of ring){box[0]=Math.min(box[0],u);box[1]=Math.min(box[1],v);box[2]=Math.max(box[2],u);box[3]=Math.max(box[3],v)}
    return {kind,box,size:(box[2]-box[0])*(box[3]-box[1])}
  }).sort((a,b)=>b.size-a.size);
  deltaReport={areas:areaPaths(r.areas),outline,locations,index:-1};
  el('regions').hidden=!locations.length;
  const summary=el('compare-summary');summary.replaceChildren();
  for(const [name,n,css] of [['영토 증가',r.gained,'delta-gain'],['영토 감소',r.lost,'delta-loss']]){
    const stat=addText(summary,'div','');stat.className='delta-stat '+css;
    addText(stat,'small',name);addText(stat,'span',(css==='delta-gain'?'+':'−')+n.toLocaleString('ko-KR',{minimumFractionDigits:2,maximumFractionDigits:2})+' km²')
  }
  draw();
 }catch(e){if(token===analysis)txt('compare-summary','변화 비교 실패 · '+e.message)}
}
function point(e){return [x+(e.offsetX-W/2)/z,y-(e.offsetY-H/2)/z]}
function hit(a,b,rows=active){
 return shown(rows).findLast(o=>o.parts.some(p=>a>=p.a&&a<=p.c&&b>=p.b&&b<=p.d&&ctx.isPointInPath(p.path,a*devicePixelRatio,b*devicePixelRatio,'evenodd')))
}
cv.onwheel=e=>{e.preventDefault();zoom(Math.exp(-e.deltaY*.0016),e.offsetX-W/2,e.offsetY-H/2)};
const touchPoints=new Map();
let pinch=null;
function touchPosition(e){return [e.offsetX,e.offsetY]}
function pinchGeometry(){
 const [a,b]=[...touchPoints.values()];
 return {distance:Math.hypot(a[0]-b[0],a[1]-b[1]),center:[(a[0]+b[0])/2,(a[1]+b[1])/2]}
}
cv.onpointerdown=e=>{
 cv.focus();cv.setPointerCapture(e.pointerId);el('tip').hidden=true;
 if(e.pointerType==='touch'){
   touchPoints.set(e.pointerId,touchPosition(e));
   if(touchPoints.size===2){pinch=pinchGeometry();drag=null;return}
   if(touchPoints.size>2)return
 }
 drag=[e.clientX,e.clientY,x,y]
};
cv.onpointermove=e=>{
 if(touchPoints.has(e.pointerId)){
   touchPoints.set(e.pointerId,touchPosition(e));
   if(pinch&&touchPoints.size>=2){
     const next=pinchGeometry();
     if(pinch.distance>0){x-=(next.center[0]-pinch.center[0])/z;y+=(next.center[1]-pinch.center[1])/z;zoom(next.distance/pinch.distance,next.center[0]-W/2,next.center[1]-H/2)}
     pinch=next;return
   }
 }
 if(drag){if(edit?.stage===1&&!edit.old)clearHover();x=drag[2]-(e.clientX-drag[0])/z;y=drag[3]+(e.clientY-drag[1])/z;repaint();return}
 if(edit){editHover(point(e));return}
 const [a,b]=point(e),o=hit(a,b,solo?referenceActive:active),tip=el('tip');tip.hidden=!o;
 if(o){tip.textContent=o.name;tip.style.left=Math.min(W-150,e.offsetX+14)+'px';tip.style.top=Math.max(0,e.offsetY-40)+'px'}

}
cv.onpointerup=e=>{
 if(touchPoints.delete(e.pointerId)&&pinch){if(touchPoints.size<2)pinch=null;drag=null;return}
 if(drag&&Math.hypot(e.clientX-drag[0],e.clientY-drag[1])<4){
   const p=point(e);
   if(edit){if(edit.tool!=='pan'&&edit.stage<=2)editClick(p)}
   else {selectedIssue=null;select((solo?hit(...p,referenceActive):hit(...p)||hit(...p,referenceActive))?.id||'')}
 }
 drag=null
};
cv.onpointercancel=e=>{touchPoints.delete(e.pointerId);pinch=null;drag=null};cv.onpointerleave=()=>{el('tip').hidden=true;if(edit?.stage===1&&!edit.old){clearHover();repaint()}};
el('solo').onclick=()=>{solo=!solo;el('solo').setAttribute('aria-pressed',String(solo));repaint()};
el('home').onclick=home;el('focus').onclick=focus;el('clear').onclick=()=>select('');
el('plus').onclick=()=>zoom(1.5);el('minus').onclick=()=>zoom(1/1.5);el('nom').onclick=()=>zoom(1/z);
el('lakes').onchange=draw;el('overlay').onchange=()=>refresh(date);

el('hierarchy').onchange=()=>{
 let id=picked;
 if(!on('hierarchy')){
   const rows=new Map([...referenceActive,...active].map(o=>[o.id,o])),seen=new Set();
   while(rows.has(rows.get(id)?.parent)&&!seen.has(id)){seen.add(id);id=rows.get(id).parent}
 }
 select(id)
};
function updateComparisonRevision(){
 const cross=comparing()&&!!cat&&!!comparisonRevision&&comparisonRevision!==cat.rev.split(':')[0];
 el('reference-date').hidden=cross;
 el('comparison-revision').hidden=!cross;
 if(cross)txt('comparison-revision','발견 판본 '+cat.rev.slice(0,8)+' / 비교 판본 '+comparisonRevision.slice(0,8))
}
function compareControls(enabled){
 for(const id of ['comparison','change-legend'])el(id).hidden=!enabled;
 el('review-detail').hidden=enabled||!!edit;
 el('end-date').setAttribute('aria-pressed',String(!enabled));
 el('object-compare').setAttribute('aria-pressed',String(enabled));
 el('panel-body').scrollTop=0;
 solo=false;el('solo').setAttribute('aria-pressed','false')
}
async function compareMode(before,base=''){
 if(edit)return;
 comparisonRevision=base;
 compareControls(!!before);
 el('ref-date').value=before;
 if(!before){previousCompare=null;txt('latest','최신판과 비교')}
 await refresh(date)
}
el('object-compare').onclick=()=>{previousCompare=null;txt('latest','최신판과 비교');return compareMode(adjacentPeriodFor(picked,-1)||shift(date,0,0,-1))};
el('end-date').onclick=()=>{if(comparing())return compareMode('')};
cv.onkeydown=e=>{if(e.code==='Space'&&comparing()){e.preventDefault();solo=true;repaint()}};
window.addEventListener('keyup',e=>{if(e.code==='Space'){solo=false;repaint()}});
window.addEventListener('blur',()=>{solo=false;repaint()});
el('ref-date').onchange=()=>refresh(date);
el('swap-dates').onclick=()=>{const old=el('ref-date').value;el('ref-date').value=date;go(old)};
for(const [id,step] of [['earlier',-1],['later',1],['previous-period',-1],['following-period',1]]){
 el(id).onclick=()=>{
  const target=adjacentPeriodFor(picked,step);if(!target)return;
  if(id==='earlier'||id==='later')go(target);
  else{el('ref-date').value=target;refresh(date)}
 }
}
function go(d){refresh(d)}
el('date').onchange=e=>go(e.target.value);
el('period').onchange=e=>go(first((cat.rows.find(o=>o.id===picked)||referenceCatalog.rows.find(o=>o.id===picked)).geo[e.target.value][0]));
let searchItems=[],searchIndex=-1;
function closeSearch(){el('search-results').hidden=true;searchIndex=-1}
function renderSearch(){
 const query=el('pick').value.trim().toLocaleLowerCase('ko-KR'),box=el('search-results');
 box.replaceChildren();searchItems=[];searchIndex=-1;
 if(!query||!cat){closeSearch();return}
 const rows=[...new Map([...(referenceCatalog?.rows||[]),...cat.rows].map(o=>[o.id,o])).values()];
 searchItems=rows.map(row=>{
   const name=describe(row,date),names=[name,row.base,row.id,...row.names.map(v=>v[2])].filter(Boolean);
   const matches=names.map(v=>v.toLocaleLowerCase('ko-KR')).filter(v=>v.includes(query));
   return {row,name,score:matches.length?Math.min(...matches.map(v=>v===query?0:v.startsWith(query)?1:2)):Infinity,live:!!current(row,date)}
 }).filter(v=>Number.isFinite(v.score)).sort((a,b)=>a.score-b.score||Number(b.live)-Number(a.live)||a.name.localeCompare(b.name,'ko')).slice(0,30);
 box.hidden=false;
 if(!searchItems.length){addText(box,'small','검색 결과 없음');return}
 for(const [index,item] of searchItems.entries()){
   const b=addText(box,'button','');b.type='button';b.setAttribute('aria-selected','false');
   addText(b,'span',item.name).className='search-name';
   if(!item.live)addText(b,'small','다른 시점 · '+(item.row.life[0]?.[0]||'')+' ~ '+(item.row.life.at(-1)?.[1]||'현재'));
   b.onclick=()=>chooseSearch(index)
 }
}
async function chooseSearch(index){
 const item=searchItems[index];if(!item||edit)return;
 closeSearch();el('pick').value='';
 const f=item.row;
 if(!current(f,date)&&f.geo.length){
   const nearest=f.geo.reduce((best,v)=>Math.abs(Date.parse(first(v[0]))-Date.parse(date))<Math.abs(Date.parse(first(best[0]))-Date.parse(date))?v:best);
   if(!confirm(describe(f,date)+'의 형상이 있는 '+first(nearest[0])+'로 이동할까요?'))return;
   await refresh(first(nearest[0]))
 }
 if(active.find(o=>o.id===f.id)?.parent&&!on('hierarchy'))el('hierarchy').checked=true;
 select(f.id,true)
}
el('pick').oninput=renderSearch;el('pick').onfocus=renderSearch;
el('pick').onkeydown=e=>{
 if(e.key==='Escape'){closeSearch();return}
 if(!searchItems.length)return;
 if(e.key==='ArrowDown'||e.key==='ArrowUp'){
   e.preventDefault();searchIndex=(searchIndex+(e.key==='ArrowDown'?1:-1)+searchItems.length)%searchItems.length;
   for(const [i,b] of [...el('search-results').children].entries())b.setAttribute('aria-selected',String(i===searchIndex));
   el('search-results').children[searchIndex]?.scrollIntoView({block:'nearest'})
 }else if(e.key==='Enter'){e.preventDefault();chooseSearch(Math.max(0,searchIndex))}
};
document.addEventListener('pointerdown',e=>{if(!el('search-box').contains(e.target))closeSearch()});
function fitBox(b){
 const [a,c,e,f]=b;
 x=(a+e)/2;y=(c+f)/2;z=Math.min(2000,.85*Math.min(viewportWidth()/Math.max(e-a,.0001),H/Math.max(f-c,.0001)));draw();
}
function addText(root,tag,value){
 const e=document.createElement(tag);e.textContent=value;root.append(e);return e;
}
new ResizeObserver(repaint).observe(cv);
async function start(){
 const arrays=[new ArrayBuffer(0),await api(1,null,true)];
 layers.push(...arrays.map(a=>new Float32Array(a)));
 boxes.push(parse(layers[0]),[]);
 const A=layers[1],B=boxes[1];
 for(let i=0;i<A.length;){let n=A[i++],p=i,a=Infinity,b=Infinity,c=-Infinity,d=-Infinity;while(n--){let t=A[i++];while(t--){let u=A[i++],v=A[i++];a=Math.min(a,u);b=Math.min(b,v);c=Math.max(c,u);d=Math.max(d,v)}}B.push([a,b,c,d,p,i])}
 home();await openReview();
 async function poll(){
  try{if(!loading&&!edit&&!pinned){const h=await api('head');syncLabel(h.sync);status(h);if(!loading&&!edit&&!pinned&&h.rev!==cat?.rev){await refresh(date||el('date').value,true);status(h);}else if(!locallyQueued&&!pending&&!loading&&(h.syncWarning||/^(연결|원격)/.test(el('msg').textContent)))txt('msg',h.syncWarning||'')}}
  catch(e){txt('msg','연결 끊김 · 재시도 중 '+e.message)}
  finally{setTimeout(poll,1800)}
 }setTimeout(poll,1800)
}

for(const [id,step] of [['before-area',-1],['after-area',1]])el(id).onclick=()=>{
 const d=deltaReport,n=d.locations.length;
 d.index=d.index<0?(step>0?0:n-1):(d.index+n+step)%n;
 const a=d.locations[d.index];fitBox(a.box);
 txt('which',(a.kind?'감소 ':'증가 ')+(d.index+1)+' / '+n)
};
