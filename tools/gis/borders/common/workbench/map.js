const unit=254000/96;let modernParts=[];
let roomIds=new Set();
let cat,date,active=[],referenceActive=[],referenceDate,picked='',report,deltaReport,loading=false,seq=0,analysis=0,drag,frame;
let comparisonRevision='',referenceCatalog;
let cache=new Map(),inflight=new Map(),pathProjection;
const on=id=>el(id).checked,txt=(id,v)=>el(id).textContent=v;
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

let comparisonEnabled=false,autoCompare=true;
const comparing=()=>comparisonEnabled;
// x/y always refer to the center of the fixed canvas. Only deliberate camera
// moves use the part that is visible between the workroom and review panels.
function mapWindow(){
 const box=el('map-window').getBoundingClientRect(),screen=cv.getBoundingClientRect();
 return {w:box.width,h:box.height,dx:box.left-screen.left+(box.width-screen.width)/2,
         dy:box.top-screen.top+(box.height-screen.height)/2}
}
function centerView(u,v,scale,view=mapWindow()){
 z=scale;x=u-view.dx/z;y=v+view.dy/z;draw()
}
let pinned='',selectedIssue=null,findings=[],previousCompare;
// Keep editable paths separate. Consistent winding makes adjacent faces,
// enclaves and overlapping parent/child fills a single nonzero silhouette.
const groupedRows=new WeakMap();
function silhouette(parts){
 const path=new Path2D();
 for(const p of parts)for(const [hole,r] of p.rings.entries()){
   let area=0;
   for(let i=0,j=r.length-2;i<r.length;j=i,i+=2)area+=r[j]*r[i+1]-r[i]*r[j+1];
   const step=(area<0)===!!hole?2:-2,start=step>0?0:r.length-2;
   path.moveTo(r[start],r[start+1]);
   for(let i=start+step;i>=0&&i<r.length;i+=step)path.lineTo(r[i],r[i+1]);
   path.closePath()
 }
 return path
}
function shown(rows){
 const expand=on('hierarchy'),keep=comparing()?picked:'';
 const cached=groupedRows.get(rows);
 if(cached?.expand===expand&&cached.keep===keep)return cached.list;
 const groups=new Map(),byId=new Map(rows.map(o=>[o.id,o]));
 for(const row of rows){
   let root=row;
   if(!expand)for(let n=0;n<rows.length&&root.id!==keep&&byId.has(root.parent);n++)root=byId.get(root.parent);
   if(!groups.has(root))groups.set(root,[]);
   groups.get(root).push(row)
 }
 const list=Array.from(groups,([root,members])=>{
   if(members.length===1)return root;
   const parts=members.flatMap(o=>o.parts);
   return {...root,parts,members,silhouette:silhouette(parts)}
 }).sort((a,b)=>Number(!!a.admin)-Number(!!b.admin));
 groupedRows.set(rows,{expand,keep,list});
 return list
}
const territoryPalette=['#b5d8dc','#d9cbb1','#c6d9ae','#d8bdd0','#c8cce9','#e6c0a5','#c3d5c6','#dbcfa1','#bcd4eb','#d9c4bc','#c8d6a8','#dbc5e1'];
function childColor(id){let value=0;for(const c of id)value=(value*31+c.charCodeAt(0))>>>0;return territoryPalette[value%territoryPalette.length]}
function paintArea(areas,colors){
 for(const [k,path] of areas){ctx.fillStyle=colors[k];ctx.fill(path,'evenodd')}
}
function mapTransform(){
 ctx.translate(W/2,H/2);ctx.scale(z,-z);ctx.translate(-x,-y);ctx.lineJoin='round'
}
function paint(rows,selection,neighbors,region){
 const width=W;
 ctx.save();
 ctx.fillStyle='#bfdde8';ctx.fillRect(0,0,W,H);
 mapTransform();
 const parts=[],dashes=[];
 const visible=({a,b,c,d})=>a<=x+width/2/z&&c>=x-width/2/z&&b<=y+H/2/z&&d>=y-H/2/z&&
   (!region||region.intersects(a,b,c,d));
 const childMode=on('hierarchy'),liveIds=new Set(rows.map(o=>o.id)),parents=new Set(rows.map(o=>o.parent).filter(p=>liveIds.has(p)));
 const preview=o=>edit?.q.repairs&&edit.stage>=3&&edit.previewView!=='before'&&edit.displayOwners?.has(o.id+'|'+o.h)?edit.display?.get(o.h):null;
 for(const o of shown(rows)){
   ctx.fillStyle=o.id===selection?'#ffdf99':neighbors?.includes(o.id)?'#c3dfce':childMode&&parents.has(o.id)?'#e4c989':childMode&&liveIds.has(o.parent)?childColor(o.id):'#f4f1e4';
   if(roomIds.size&&o.id!==selection){
     if(!roomIds.has(o.id)&&!on('surround'))continue;
     ctx.fillStyle=roomIds.has(o.id)?childColor(o.id):'#ecefee';
   }
   if(o.admin)ctx.fillStyle=o.admin.owner.color;
   if(o.members&&!o.admin){
     const replaced=edit?o.members.filter(preview):[];
     const pieces=replaced.length?o.members.filter(m=>!replaced.includes(m)).flatMap(m=>m.parts):o.parts;
     if(!replaced.length&&!pieces.some(visible))continue;
     // Cover internal strokes with one opaque fill, including shared seams.
     ctx.save();ctx.strokeStyle='#14191e';ctx.lineWidth=1.44/z;
     for(const p of pieces)if(visible(p))ctx.stroke(p.outline??p.path);
     for(const m of replaced)ctx.stroke(preview(m));
     ctx.fill(replaced.length?silhouette(pieces):o.silhouette,'nonzero');
     for(const m of replaced)ctx.fill(preview(m),'evenodd');
     ctx.restore();
     continue
   }
   const replacement=preview(o);
   for(const p of replacement?[{a:-Infinity,b:-Infinity,c:Infinity,d:Infinity,path:replacement}]:o.parts)if(visible(p)){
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
  if(on('overlay')){ctx.strokeStyle='#1964cf';ctx.lineWidth=1.3/z;ctx.setLineDash([5/z,3/z]);for(const p of modernParts)if(visible(p))ctx.stroke(p.outline??p.path);ctx.setLineDash([])}
  if(comparing()){
   ctx.strokeStyle='#8c4eb1';ctx.lineWidth=1.25/z;ctx.setLineDash([5/z,3/z]);
   const same=new Set(shown(rows).map(o=>o.parts));
   for(const o of shown(referenceActive))if(!same.has(o.parts)&&!(deltaReport&&o.id===picked))for(const p of o.parts)if(visible(p))ctx.stroke(p.outline??p.path);
   if(deltaReport)ctx.stroke(deltaReport.outline);
   ctx.setLineDash([]);
  }
 ctx.restore()
}
// Hit regions belong to the last painted frame, in CSS pixels.
const reviewPins=[];
function drawPins(){
 reviewPins.length=0;
 if(edit||loading||!picked||pinch||(!findings.length&&!deltaReport))return;
 // A marker hidden behind a panel must not crowd out a visible one.
 const view=mapWindow(),left=(W-view.w)/2+view.dx,top=(H-view.h)/2+view.dy;
 const right=left+view.w,bottom=top+view.h;
 ctx.save();ctx.font='bold 12px sans-serif';ctx.textAlign='center';ctx.textBaseline='middle';
 function mark(bounds,label,color,open){
  const [a,b,c,d]=bounds,u=W/2+((a+c)/2-x)*z,v=H/2+(y-(b+d)/2)*z;
  if(!(u>=left&&u<=right&&v>=top&&v<=bottom))return;
  const radius=Math.max(12,ctx.measureText(label).width/2+5);
  const pad=radius+4;
  if(2*pad>Math.min(view.w,view.h))return;
  const px=Math.min(right-pad,Math.max(left+pad,u+24));
  const py=Math.min(bottom-pad,Math.max(top+pad,v-top<46?v+29:v-28));
  if(reviewPins.some(p=>Math.hypot(px-p.px,py-p.py)<radius+p.radius+5))return;
  ctx.lineWidth=1;ctx.strokeStyle=color;ctx.beginPath();ctx.moveTo(u,v);ctx.lineTo(px,py);ctx.stroke();
  ctx.fillStyle=color;ctx.beginPath();ctx.arc(px,py,radius,0,2*Math.PI);ctx.fill();
  ctx.fillStyle='white';ctx.fillText(label,px,py);
  reviewPins.push({px,py,radius,open})
 }
 const current=findings.findIndex(e=>selectedIssue&&resultKey(e)===resultKey(selectedIssue));
 if(current>=0)mark(findings[current].bounds,String(current+1),'#075348',()=>locate(findings[current]));
 if(deltaReport&&comparing()){
  const index=deltaReport.index;
  if(index>=0)mark(deltaReport.locations[index].box,'Δ'+(index+1),'#744198',()=>openDelta(index));
  const start=Math.floor(Math.max(0,deltaReport.index)/30)*30;
  for(let i=start;i<Math.min(start+30,deltaReport.locations.length)&&reviewPins.length<4;i++)
   mark(deltaReport.locations[i].box,'Δ'+(i+1),'#744198',()=>openDelta(i))
 }
 for(let i=0;i<findings.length&&reviewPins.length<9;i++){
  const item=findings[i];
  if(item.kind!=='shared'&&item.kind!=='neighbor')mark(item.bounds,String(i+1),'#13685d',()=>locate(item))
 }
 ctx.restore()
}
function paintDetails(){
 ctx.save();mapTransform();
 if(deltaReport&&comparing()){paintArea(deltaReport.areas,['#239e60a0','#e05256a0']);restoreSelection.highlight()}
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
 if(!edit&&scopedResult?.issueAreaPaths){
   ctx.save();
   for(const item of scopedResult.issueAreaPaths){
     const selected=selectedIssue&&resultKey(selectedIssue)===item.key;
     ctx.fillStyle=selected?'#d52c63b8':'#e4537280';ctx.strokeStyle=selected?'#ac1645':'#c73356';
     ctx.lineWidth=(selected?2:1)/z;ctx.fill(item.path,'evenodd');ctx.stroke(item.path)
   }
   ctx.restore()
 }
 ctx.restore();
}
// The neutral map never includes a selection, review marks or an edit.
// Opening the side panel can narrow the viewport without changing its centre.
let baseMap,lastPaint;
function selectionRegion(rows,neighbors,dp){
 if(!picked&&!neighbors?.length)return null;
 const ids=new Set(neighbors);
 if(picked)ids.add(picked);
 const clip=new Path2D(),bands=[];
 // Merge island bounds in horizontal strips. Snap clips to device pixels so
 // adjacent pieces and antialiased outlines are repainted together.
 const strip=32,scale=z*dp,cx=(W/2-x*z)*dp,cy=(H/2+y*z)*dp;
 for(const o of shown(rows))if(ids.has(o.id)&&!o.admin)for(const p of o.parts){
   const left=Math.max(0,Math.floor(cx+p.a*scale)-2),right=Math.min(cv.width,Math.ceil(cx+p.c*scale)+2);
   const top=Math.max(0,Math.floor(cy-p.d*scale)-2),bottom=Math.min(cv.height,Math.ceil(cy-p.b*scale)+2);
   if(left>=right||top>=bottom)continue;
   for(let i=Math.floor(top/strip);i*strip<bottom;i++){
     const band=bands[i]??={left,right};
     band.left=Math.min(band.left,left);band.right=Math.max(band.right,right)
   }
 }
 if(!bands.length)return null;
 const bounds=[];
 bands.forEach(({left,right},i)=>{
   clip.rect(left,i*strip,right-left,strip);
   bounds.push([(left-cx-2*dp)/scale,(cy-(i+1)*strip-2*dp)/scale,
                (right-cx+2*dp)/scale,(cy-i*strip+2*dp)/scale])
 });
 // Clip the cached image, not the vector strokes. Rasterizing a complex
 // clipped path changes antialiasing along the very borders being reviewed.
 clip.rect(0,0,cv.width,cv.height);
 return {clip,intersects:(a,b,c,d)=>bounds.some(([l,s,r,n])=>a<=r&&b<=n&&c>=l&&d>=s)}
}
function sameTerritories(previous,rows){
 // A catalog refresh replaces the rows even when their dated paths and
 // paint order stay the same. Draft paths can change under the same hash.
 return previous===rows||previous.length===rows.length&&rows.every((o,i)=>{
   const old=previous[i];
   return old.id===o.id&&old.parent===o.parent&&old.h===o.h&&
     old.draft===o.draft&&(!o.draft||old.parts===o.parts)&&
     old.admin?.owner.color===o.admin?.owner.color&&old.admin?.occupier.color===o.admin?.occupier.color
 })
}
function paintSelection(rows,dp,resized){
 const lakes=on('lakes'),overlay=on('overlay'),children=on('hierarchy');
 const key=[x,y,z,H,dp,lakes,overlay&&modernParts,children];
 const offset=baseMap&&(baseMap.width-W)*dp/2;
 const reusable=baseMap&&key.every((v,i)=>v===baseMap.key[i])&&sameTerritories(baseMap.rows,rows)&&
   (offset===0||(offset>0&&Number.isInteger(offset)&&baseMap.croppable));
 const marks=[W,cat?.rev,picked,report,selectedIssue,findings,scopedResult?.issueAreaPaths?.length?scopedResult.issueAreaPaths:null,
              scopedResult?.changedPaths,scopedResult?.draftPaths];
 if(reusable&&!resized&&lastPaint&&marks.every((v,i)=>v===lastPaint[i]))return false;
 lastPaint=null;
 if(!reusable){
   paint(rows,'',null);
   const image=baseMap?.image??document.createElement('canvas');
   if(image.width!==cv.width)image.width=cv.width;
   if(image.height!==cv.height)image.height=cv.height;
   image.getContext('2d').drawImage(cv,0,0);
   baseMap={key,rows,width:W,image,croppable:!lakes&&!rows.some(o=>o.admin)};
 }
 const region=selectionRegion(rows,report?.neighbors,dp);
 if(region)paint(rows,picked,report?.neighbors,region);
 if(region||reusable){
   ctx.save();ctx.resetTransform();
   if(region)ctx.clip(region.clip,'evenodd');
   ctx.drawImage(baseMap.image,reusable?-offset:0,0);
   ctx.restore()
 }
 lastPaint=marks;
 return true
}
function draw(){
 if(!boxes.length)return;
 W=cv.clientWidth;H=cv.clientHeight;const dp=devicePixelRatio;
 if(!W||!H)return;
 const resized=cv.width!==Math.round(W*dp)||cv.height!==Math.round(H*dp);
 if(resized){cv.width=Math.round(W*dp);cv.height=Math.round(H*dp)}
 ctx.setTransform(dp,0,0,dp,0,0);
 const multi=comparing(),rows=active;
 if(edit||multi||loading||drag||pinch){
   lastPaint=null;
   paint(rows,picked,report?.neighbors);
 }else if(!paintSelection(rows,dp,resized))return;
 paintDetails();drawPins();
 txt('scale','1 : '+Math.round(1e7/z).toLocaleString('ko-KR'));
 txt('state',cat?(comparing()?'형상 비교':shown(active).length+'개')+' · '+cat.rev.slice(0,8):'')
}
function repaint(){if(!frame)frame=requestAnimationFrame(()=>{frame=0;draw()})}
function home(){
 const view=mapWindow();
 centerView(0,0,.96*Math.min(view.w/13040,view.h/6400),view)
}
function focus(){
 if(comparing()){
  const parts=[...shown(active),...shown(referenceActive)].filter(o=>o.id===picked).flatMap(o=>o.parts);
  if(parts.length)fitBox(parts.reduce((b,p)=>[Math.min(b[0],p.a),Math.min(b[1],p.b),Math.max(b[2],p.c),Math.max(b[3],p.d)],[Infinity,Infinity,-Infinity,-Infinity]));
  return;
 }
 const f=shown(active).find(o=>o.id===picked);if(!f)return;
 const p=f.parts.reduce((a,b)=>(a.c-a.a)*(a.d-a.b)>(b.c-b.a)*(b.d-b.b)?a:b);
 const view=mapWindow();
 centerView((p.a+p.c)/2,(p.b+p.d)/2,Math.min(1000,.78*Math.min(view.w/(p.c-p.a),view.h/(p.d-p.b))),view)
}
function zoom(f,a,b){
 if(a===undefined){const view=mapWindow();a=view.dx;b=view.dy}
 const n=Math.max(.004,Math.min(selectedIssue?.focusRadius?2000000:Math.max(2000,z),z*f));
 x+=a*(1/z-1/n);y-=b*(1/z-1/n);z=n;repaint()
}
const first=a=>!a?'0001-01-01':a.startsWith('-')?'0001-01-01':a.length===4?a+'-01-01':a.length===7?a+'-01':a;
const last=b=>!b?'9999-12-31':b.length===4?b+'-12-31':b.length===7?shift(b+'-01',0,1,-1):b;
function shift(d,years=0,months=0,days=0){
 const v=new Date(d+'T00:00:00Z');v.setUTCFullYear(v.getUTCFullYear()+years,v.getUTCMonth()+months,v.getUTCDate()+days);
 return v.getUTCFullYear()>9999?'9999-12-31':v.getUTCFullYear()<1?'0001-01-01':v.toISOString().slice(0,10)
}
const at=(rs,d)=>rs.find(([a,b])=>first(a)<=d&&d<=last(b));
function current(f,d){return at(f.life,d)&&at(f.geo,d)?.[2]}
function localDay(){
 const now=new Date();return [now.getFullYear(),String(now.getMonth()+1).padStart(2,'0'),String(now.getDate()).padStart(2,'0')].join('-')
}
function contextDay(row,period,preferred=date||localDay()){
 const valid=row.life.map(([a,b])=>[first(a)>first(period[0])?first(a):first(period[0]),last(b)<last(period[1])?last(b):last(period[1])]).filter(([a,b])=>a<=b);
 const dates=valid.map(([a,b])=>preferred<a?a:preferred>b?b:preferred);
 return dates.sort((a,b)=>Math.abs(Date.parse(a)-Date.parse(preferred))-Math.abs(Date.parse(b)-Date.parse(preferred)))[0];
}
// Navigation follows the reviewed outlines. Shape loading and editing still
// use the original catalog bindings and the journal generation.
function reviewPeriods(row,source){
 const changes=source.faceState?.ranges[row.id]||[];
 const periods=[];
 for(const [a,b,hash] of row.geo){
  const lo=first(a),hi=last(b),starts=new Set([lo]);
  const edits=changes.filter(([x,y])=>x<=hi&&y>=lo);
  for(const [x,y] of edits){
   if(x>lo)starts.add(x);
   if(y<hi)starts.add(shift(y,0,0,1));
  }
  const dates=[...starts].sort();
  for(const [i,d] of dates.entries()){
   const edit=edits.findLast(([x,y])=>x<=d&&d<=y);
   const key=edit?(edit[3]||hash+'@'+edit[2]):hash;
   const end=dates[i+1]?shift(dates[i+1],0,0,-1):b;
   const prev=periods.at(-1);
   if(prev&&prev[2]===key&&shift(last(prev[1]),0,0,1)===d)prev[1]=end;
   else periods.push([i?d:a,end,key])
  }
 }
 return periods
}
function shapeOptions(id,row,day){
 const periods=row?reviewPeriods(row,comparisonRevision?referenceCatalog:cat):[];
 options(id,[['','형상 선택'],...periods.map(([a,b],i)=>[i,(a||'…')+' ~ '+(b||'현재')])]);
 const index=periods.indexOf(at(periods,day||''));
 el(id).value=index<0?'':String(index);
 el(id).options[0].disabled=true;
}

let reviewToken;
async function api(url,q,bin=false,progress=null){
 const headers=progress?{Accept:'application/x-ndjson'}:{};
 if(['rooms','save','presence','publications','release'].includes(url))headers['X-Review']=reviewToken??(await api('session')).token;
 if(q?.rev)q={revision:q.rev.split(':')[0],...q};
 const res=await fetch('/'+url,q?{method:'POST',headers,body:JSON.stringify(q)}:{});
 if(res.status===403)reviewToken=null;
 if(!res.ok)throw Error((await res.text()).slice(0,450));
 if(url==='session'){const session=await res.json();reviewToken=session.token;return session}
 if(progress&&res.headers.get('Content-Type')==='application/x-ndjson'){
  const reader=res.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer='';
  while(true){
   const {done,value}=await reader.read();
   if(done)throw Error('검수 결과 수신이 중단되었습니다.');
   buffer+=value;
   const lines=buffer.split('\n');buffer=lines.pop();
   for(const line of lines){
    const result=JSON.parse(line);
    if(result.error)throw Error(result.error);
    if(!result.partial)return result;
    progress(result)
   }
  }
 }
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
// Only immutable projected paths cross a page reload. Drafts, permissions,
// dates, and generation numbers belong to this live review.
const requests=new Map();
const pathDB=new Promise((resolve,reject)=>{
 const open=indexedDB.open('review-paths',1);
 open.onupgradeneeded=()=>{
  open.result.createObjectStore('shapes');
  open.result.createObjectStore('sizes');
 };
 open.onsuccess=()=>resolve(open.result);
 open.onerror=()=>reject(open.error);
}).catch(error=>{console.warn('Projection cache unavailable',error);return null});
function dbResult(req){
 return new Promise((resolve,reject)=>{
  req.onsuccess=()=>resolve(req.result);
  req.onerror=()=>reject(req.error);
 });
}
async function checksum(bytes){
 const digest=await crypto.subtle.digest('SHA-256',bytes);
 return Array.from(new Uint8Array(digest)).join('.');
}
async function persist(projection,entries){
 const db=await pathDB;
 if(!db||!projection)return;
 const prepared=await Promise.all(entries.map(async ([id,data])=>[projection+id,{data,hash:await checksum(data)}]));
 const tx=db.transaction(['shapes','sizes'],'readwrite');
 const finished=new Promise((resolve,reject)=>{tx.oncomplete=resolve;tx.onabort=()=>reject(tx.error)});
 const sizes=tx.objectStore('sizes'),shapes=tx.objectStore('shapes');
 for(const [key,row]of prepared){
  shapes.put(row,key);
  sizes.put({key,bytes:row.data.byteLength,time:Date.now()},key);
 }
 const all=sizes.getAll();
 all.onsuccess=()=>{
  let total=0;
  for(const row of all.result.sort((a,b)=>b.time-a.time)){
   total+=row.bytes;
   if(total>64*1024*1024){sizes.delete(row.key);shapes.delete(row.key)}
  }
 };
 await finished;
}
async function restorePaths(ids,projection,cache){
 const db=await pathDB;
 if(!db||!projection)return;
 const store=db.transaction('shapes').objectStore('shapes');
 await Promise.all(ids.map(async id=>{
  const row=await dbResult(store.get(projection+id));
  if(row&&row.hash===await checksum(row.data))cache.set(id,parse(new Float32Array(row.data)));
 }));
}
async function fetchPaths(ids,source,ready,cache){
 try{await restorePaths(ids,source.projection,cache)}catch(error){console.warn('Projection cache read failed',error)}
 const missing=ids.filter(id=>!cache.has(id));
 if(!missing.length)return;
 if(missing.length<ids.length)ready();
 const prepared=new Set(source.prepared);
 async function batch(group){
  if(!group.length)return;
  const buf=await api('shapes',{ids:group,rev:source.rev},true),rows=[];
  let i=0;
  for(const id of group){
   const n=new DataView(buf,i,4).getUint32(0,true);i+=4;
   if(!n||n%4||i+n>buf.byteLength)throw Error('Invalid projection length');
   cache.set(id,parse(new Float32Array(buf,i,n/4)));
   rows.push([id,buf.slice(i,i+n)]);i+=n;
  }
  if(i!==buf.byteLength)throw Error('Unexpected projection bytes');
  persist(source.projection,rows).catch(error=>console.warn('Projection cache write failed',error));
 }
 const fast=source.prepared?missing.filter(h=>prepared.has(h)):missing;
 const slow=source.prepared?missing.filter(h=>!prepared.has(h)):[];
 if(fast.length){await batch(fast);if(slow.length)ready()}
 for(let i=0;i<slow.length;i+=16){
  await batch(slow.slice(i,i+16));
  if(i+16<slow.length)ready();
 }
}
async function loadShapes(rows,source,ready){
 const flights=inflight,ids=[],wait=new Set();
 for(const id of new Set(rows.filter(o=>!o.draft).map(o=>o.h))){
  if(cache.has(id)){const parts=cache.get(id);cache.delete(id);cache.set(id,parts)}
  else if(flights.has(id))wait.add(flights.get(id));
  else ids.push(id);
 }
 if(ids.length){
  const task=fetchPaths(ids,source,ready,cache).finally(()=>{for(const id of ids)flights.delete(id)});
  for(const id of ids)flights.set(id,task);
  wait.add(task);
 }
 await Promise.all(wait);
}
async function loadCatalog(revision,previous){
 const data=await api('catalog',{revision,knownCatalogId:previous?.catalogId,knownProjection:previous?.projection});
 if(!data.baseCatalogId)return data;
 if(data.baseCatalogId!==previous?.catalogId)throw Error('Catalog base changed');
 const {baseCatalogId,changes,order,...next}=data;
 if(!changes)return {...next,rows:previous.rows,prepared:next.prepared??previous.prepared};
 const byId=new Map(previous.rows.map(row=>[row.id,row]));
 for(const row of changes)byId.set(row.id,row);
 const rows=order.map(id=>byId.get(id));
 if(rows.some(row=>!row))throw Error('Incomplete catalog delta');
 const prepared=new Set([...(previous.projection===next.projection?previous.prepared||[]:[]),...(next.prepared||[])]);
 const bound=new Set(rows.flatMap(row=>row.geo.map(binding=>binding[2])));
 return {...next,rows,prepared:[...prepared].filter(h=>bound.has(h))};
}
function mergeFaceState(previous,patch){
 if(!patch.after)return patch;
 if(previous.generation!==patch.after)throw Error('Edit generation changed');
 const {after,...state}=patch;
 state.ranges={...previous.ranges};
 for(const [id,ranges] of Object.entries(patch.ranges)){
  state.ranges[id]=[...(previous.ranges[id]||[]),...ranges];
 }
 state.stamps=[...previous.stamps,...(patch.stamps||[])];
 return state;
}
const draftPaths=new Map();
function draftRows(rows,source,day){
 const state=source.faceState;
 for(const row of rows){
  row.faceGeneration=state?.generation;
  const stamps=state?.ranges[row.id]?.filter(([a,b])=>a<=day&&day<=b).map(r=>state.stamps[r[2]-1]);
  row.waiting=state?.waiting?.[row.id]?.some(([a,b])=>a<=day&&day<=b);
  row.draft=!state||row.waiting||!!stamps?.length;
  if(row.draft&&state&&!row.waiting){
   row.draftKey=JSON.stringify([source.projection,row.id,row.h,stamps]);
   const saved=draftPaths.get(row.draftKey);
   if(saved&&saved.start<=day&&day<=saved.end)row.parts=saved.parts;
  }
 }
}
async function loadDrafts(rows,source,day){
 const ids=rows.filter(o=>o.draft&&!o.parts).map(o=>o.id);
 if(!ids.length)return;
 const q={rev:source.rev,date:day,ids},key=JSON.stringify([q,source.projection,source.faceState?.generation]);
 if(!requests.has(key))requests.set(key,api('faces',q).finally(()=>requests.delete(key)));
 const packet=await requests.get(key);
 if(source.faceState&&packet.generation!==source.faceState.generation)throw Error('편집 세대 변경 · 다시 확인 중');
 for(const row of rows)if(row.draft&&!row.parts){
  row.faceGeneration=packet.generation;
  if(Object.hasOwn(packet.paths,row.id)){
   const bytes=Uint8Array.from(atob(packet.paths[row.id]),ch=>ch.charCodeAt(0));
   row.parts=parse(new Float32Array(bytes.buffer));
   if(row.draftKey){
    const [start,end]=packet.intervals[row.id];
    if(start>day||end<day)throw Error('편집 기간 불일치');
    draftPaths.set(row.draftKey,{start,end,parts:row.parts});
    if(draftPaths.size>32)draftPaths.delete(draftPaths.keys().next().value);
   }
  }else if(!source.faceState)row.draft=false;
  else throw Error('미게시 형상이 누락되었습니다.');
 }
}
let currentRequest,displayToken=0,initialFocus='';
function editable(row){
 return !!row&&!loading&&displayToken===seq&&Number.isInteger(row.faceGeneration)&&
  row.faceGeneration===(cat.faceState?.generation??row.faceGeneration)&&!pinned&&!repairQueue.length;
}
function refresh(d,update=false,compareDate=referenceDate){
 if(!d||d.length!==10||edit)return Promise.resolve();
 const key=JSON.stringify([d,update,compareDate,pinned,comparisonRevision,comparing(),picked,on('overlay')]);
 if(currentRequest?.key===key)return currentRequest.task;
 const task=displayDate(d,update,compareDate).finally(()=>{
  if(currentRequest?.task===task)currentRequest=null;
 });
 currentRequest={key,task};
 return task;
}
async function displayDate(d,update,compareDate,carried){
 const started=performance.now();
 ++analysis;const token=++seq;loading=true;el('copy').disabled=true;
 let presented=false;
 if(date&&d!==date)selectedIssue=null;
 resetInspection();
 workrooms.highlight(d,comparing()&&compareDate);
 txt('review-status','형상 준비 중…');
 el('begin').disabled=true;el('face-begin').hidden=true;
 el('manual').hidePopover();el('edit-toggle').disabled=true;
 txt('msg','등록 형상 불러오는 중…');
 const selectedRev=comparisonRevision,multi=comparing(),selected=picked;
 const ref=multi?compareDate:'';

 const needModern=on('overlay');
 try{
 const c=update?.faceState?{...cat,faceState:mergeFaceState(cat.faceState,update.faceState),sync:update.sync}:
  update||!cat?await loadCatalog(pinned,cat):cat;
 if(token!==seq)return;
 // Detach old requests too, so a late response cannot populate a new projection.
 if(pathProjection!==c.projection){
  cache=new Map();inflight=new Map();pathProjection=c.projection;
 }
 const next=dateRows(c,d);

 const modernRows=needModern?c.rows.flatMap(f=>f.geo.filter(v=>!v[1]).map(v=>({h:v[2]}))):[];
 draftRows(next,c,d);

 const groups=[[next,c,d]];

 const rc=multi&&selectedRev&&selectedRev!==c.rev.split(':')[0]?
  (referenceCatalog?.rev.startsWith(selectedRev+':')&&!update?referenceCatalog:await loadCatalog(selectedRev,referenceCatalog)):c;
 if(token!==seq)return;
 const before=multi?dateRows({rows:rc.rows.filter(o=>o.id===selected)},ref):[];
 if(before.length){draftRows(before,rc,ref);groups.push([before,rc,ref])}
 const all=[...next,...before];
 function publish(final=false){
  if(token!==seq||edit)return;
  for(const row of all)if(!row.draft)row.parts=cache.get(row.h);
  const pending=all.filter(o=>!o.parts);
  if(final&&pending.length)throw Error('표시 형상이 누락되었습니다.');
  if(!final&&!pending.length&&presented)return;
  if(!final&&!all.some(o=>o.parts)&&!cat)return;
  if(c!==cat)syncLabel(c.sync);
  const ready=rows=>rows.filter(o=>o.parts);
  active=ready(next);referenceActive=ready(before);
  referenceDate=ref;referenceCatalog=rc;
  cat=c;date=d;displayToken=token;
  modernParts=modernRows.flatMap(o=>cache.get(o.h)??[]);
  updateComparisonRevision();
  if(!presented&&!pending.some(o=>o.id===picked)){
   presented=true;
   select(picked,false,next,started)
  }
  if(!final&&pending.length){
   const names=[...new Set(pending.map(o=>o.name))];
   txt('msg','준비 중 · '+names.slice(0,3).join(', ')+(names.length>3?' 외 '+(names.length-3)+'곳':''));
   repaint()
  }
 }
 const partial=()=>publish(false);
 if(c.faceState)partial();
 // Publish available paths immediately. Resolve carry only when a visible
 // owner and date actually intersect a pending approval.
 const waiting=groups.filter(([rows])=>rows.some(row=>row.waiting));
 if(waiting.length){
  const key=JSON.stringify(waiting.map(([,source])=>[source.rev,source.faceState.pendingKey]));
  if(key===carried)throw Error('편집 반영 대기 중');
  await Promise.all([
   ...waiting.map(([rows,source,day])=>api('faces',{rev:source.rev,date:day,ids:rows.filter(row=>row.waiting).map(row=>row.id)})),
   loadShapes([...next,...modernRows],c,partial).then(partial),
   ...(before.length?[loadShapes(before,rc,partial).then(partial)]:[])
  ]);
  if(token!==seq)return;
  if(edit||repairQueue.length){displayToken=0;return}
  // Re-evaluate the effective ranges, including edits committed in the meantime.
  return displayDate(d,true,compareDate,key);
 }
 // Resolve the selected pair before a large batch of unrelated outlines.
 const jobs=groups.map(async ([rows,source,day])=>{
  const focus=rows.filter(o=>o.id===selected&&!o.parts);
  if(!focus.length)return;
  if(focus.some(o=>o.draft))await loadDrafts(focus,source,day);
  await loadShapes(focus,source,partial);
  partial()
 });
 for(const [rows,source,day] of groups)jobs.push((async()=>{
  await loadDrafts(rows.filter(o=>o.id!==selected),source,day);
  if(!source.faceState)await loadShapes(rows,source,partial);
  else if(rows.some(o=>o.draft))partial();
 })());
 jobs.push(loadShapes([...next,...modernRows],c,partial).then(partial));
 if(before.length)jobs.push(loadShapes(before,rc,partial).then(partial));
 await Promise.all(jobs);
 if(token!==seq)return;
 if(edit){displayToken=0;return}
 loading=false;
 publish(true);
 const used=new Set([...all,...modernRows].map(o=>o.h));
 const budget=Math.max(560,used.size+50);
 for(const k of cache.keys()){if(cache.size<=budget)break;if(!used.has(k))cache.delete(k)}
 txt('msg','');
 const row=active.find(o=>o.id===picked);
 el('begin').disabled=!editable(row);el('face-begin').hidden=!editable(row);
 el('edit-toggle').disabled=!!pinned;
 if(scopedResult)renderResults();
 }catch(e){if(token===seq){
  if(presented&&displayToken===token){
   displayToken=0;txt('msg','주변 형상 대기 중 · '+e.message)
  }else{
   displayToken=0;el('begin').disabled=true;el('face-begin').hidden=true;
   txt('msg','갱신 실패 · '+e.message)
  }
 }}
 finally{if(token===seq){loading=false;repaint();el('copy').disabled=!cat||displayToken!==seq}}
}
function syncLabel(s){
 const short=v=>v.slice(0,8);
 txt('sync',(s.state==='동기화됨'?short(s.local):'로컬 '+short(s.local)+' · 원격 '+short(s.remote))+' · '+s.state)
}
function adjacentPeriodFor(id,step,atDate=date){
 const f=cat?.rows.find(o=>o.id===id);
 if(!f)return;
 const periods=reviewPeriods(f,cat);
 const current=at(periods,atDate);
 const seq=step<0?periods.reverse():periods;
 const other=seq.find(v=>(step<0?last(v[1])<atDate:first(v[0])>atDate)&&v[2]!==current?.[2]);
 return other&&contextDay(f,other,atDate)

}
let scopedResult,showAllResults=false;
function entityName(id){
 const row=cat?.rows.find(o=>o.id===id)||referenceCatalog?.rows.find(o=>o.id===id);
 return row?describe(row,date):id
}
function overlapsBox(a,b){
 return a&&b&&a[0]<=b[2]&&a[2]>=b[0]&&a[1]<=b[3]&&a[3]>=b[1]
}
function resultKey(e){return JSON.stringify([e.kind||'issue',e.peer||'',e.arc||'',e.bounds,e.issueNumber,e.exactEdges])}
function entityBounds(id){
 const o=active.find(v=>v.id===id)||referenceActive.find(v=>v.id===id);
 return o?.parts.reduce((a,p)=>[Math.min(a[0],p.a),Math.min(a[1],p.b),Math.max(a[2],p.c),Math.max(a[3],p.d)],[Infinity,Infinity,-Infinity,-Infinity])
}
function relatedArcs(entry){
 return scopedResult?.arcs.filter(a=>entry.arc?a.arc===entry.arc:entry.peer&&a.peer===entry.peer&&overlapsBox(entry.bounds,a.bounds))||[]
}
const repairRecommendations=new Map();
function repairRecommendation(query){
 const key=JSON.stringify(query);
 if(!repairRecommendations.has(key)){
   const request=api('review',query).catch(error=>{repairRecommendations.delete(key);throw error});
   repairRecommendations.set(key,request);
   if(repairRecommendations.size>128)repairRecommendations.delete(repairRecommendations.keys().next().value);
 }
 return repairRecommendations.get(key)
}
function resultDetail(entry,explicit){
 el('finding-detail')?.remove();
 const root=document.createElement('div');
 root.id='finding-detail';
 el('review-detail').append(root);
 const advice=addText(root,'div','');advice.className='advice';
 const more=addText(root,'details','');
 addText(more,'summary','판정 근거와 조치');
 const canRepair=!pinned&&!loading&&displayToken===seq&&!scopedResult.partial;
 el('step').hidden=findings.length<2;
 if(entry.peer&&entry.peer!==picked&&(cat?.rows.some(o=>o.id===entry.peer)||referenceCatalog?.rows.some(o=>o.id===entry.peer))){
   const btn=addText(more,'button',entityName(entry.peer)+' 검수하기');
   btn.onclick=()=>select(entry.peer,true)
 }
 if(entry.kind==='exact-boundary'){
   addText(advice,'small','정본에 면적이 있는 차이가 있습니다. 화면 좌표로는 경계를 보존할 수 없어 자동 수정을 제공하지 않습니다.');
   const coords=addText(more,'details','');
   addText(coords,'summary','정본 경위도와 평면 면적 확인');
   const proof=addText(coords,'small',entry.areaDegrees2+' °²\n'+entry.exactEdges.map(edge=>edge.map(p=>p.join(', ')).join(' → ')).join('\n'));
   proof.style.cssText='white-space:pre-wrap;overflow-wrap:anywhere';
 }
 if(entry.km2>0&&(entry.peer||entry.owners?.length)){
   const area=entry.km2<.01?(entry.km2*1e6).toLocaleString('ko-KR',{maximumSignificantDigits:6})+' m²':entry.km2.toLocaleString('ko-KR',{maximumFractionDigits:4})+' km²';
   addText(more,'small',(entry.kind==='overlap'?'실제 겹침 면적 ':'')+area)
 }
 const note=[entry.reason,entry.explanation].filter(Boolean).join(' ');
 if(note)addText(advice,'small',note);
 const queued=queuedRepair(entry);
 if(queued){
   advice.classList.add('queued');
   addText(advice,'strong',queued.kind==='collapsed-component'?'왕복 잔선 제거':entityName(queued.id)+(queued.kind==='fill'?'에 틈 메우기':'에서 겹침 제거'));
   const cancel=addText(advice,'button','담기 취소');
   cancel.setAttribute('aria-pressed','true');
   cancel.onclick=()=>removeRepair(queued)
 }else if(entry.kind==='collapsed-component'&&entry.issueNumber&&canRepair){
   addText(advice,'strong','왕복 잔선 제거');
   const button=addText(advice,'button','수정안 담기');button.className='accent';
   button.onclick=()=>queueRepair(entry,picked,'collapsed-component');
 }
 if(!queued&&(entry.kind==='overlap'||entry.kind==='gap')&&entry.issueNumber&&!entry.reason&&canRepair){
   const fill=entry.kind==='gap',buttons=new Map();
   const hint=addText(advice,'strong','수정 방향 확인 중…');
   const choices=addText(more,'div','');choices.className='choices';
   for(const target of fill?entry.owners:[picked,entry.peer]){
     if(!active.some(o=>o.id===target))continue;
     const button=addText(choices,'button',entityName(target)+(fill?'에 틈 메우기':'에서 겹침 제거'));
     buttons.set(target,button);button.onclick=()=>queueRepair(entry,target,fill?'fill':'subtract');
   }
   const query={rev:cat.rev,generation:cat.faceState?.generation,date,id:picked,mode:'repair-recommendation',kind:entry.kind,peer:entry.peer,issueNumber:entry.issueNumber};
   // Give rapid navigation priority over an automatic recommendation.
   const request=()=>{
    if(!root.isConnected)return;
    repairRecommendation(query).then(result=>{
     if(!root.isConnected||date!==query.date||picked!==query.id||cat.rev!==query.rev||cat.faceState?.generation!==query.generation)return;
     const target=result.recommended,button=buttons.get(target);
     if(button){
       hint.textContent=button.textContent;
       const accept=addText(advice,'button','수정안 담기');accept.className='accent';
       accept.onclick=button.onclick;
       const match=result.scores.find(s=>s.id===target);
       addText(more,'small','현대 공유 국경과 일치하는 구간이 '+match.addedMetres.toLocaleString('ko-KR',{maximumFractionDigits:3})+'m 늘어납니다.');
     }else if(result.coordinateMatch&&result.blocked){
       hint.textContent=entityName(result.coordinateMatch)+'의 수정안이 현대 국경과 더 일치하지만 자동 적용은 보류합니다. '+result.blocked;
     }else hint.textContent='추천 보류 · 귀속 근거 확인 필요';
     if(!button)more.firstChild.textContent='판정 근거와 수동 수정';
    }).catch(error=>{if(root.contains(hint))hint.textContent='추천 보류 · '+error.message})
   };
   if(explicit||repairRecommendations.has(JSON.stringify(query)))request();else setTimeout(request,550)
 }
 for(const a of relatedArcs(entry)){
   const panel=addText(more,'details','');
   if(entry.kind==='shared')more.open=panel.open=true;
   addText(panel,'summary',entityName(a.peer)+' · 공유 국경 '+a.edges+'개 선분');
   addText(panel,'small',(a.start||'…')+' ~ '+(a.end||'현재')+' · 현대 일치 '+a.modern+'/'+a.edges);
   addText(panel,'div',a.evidence?.join(' · ')||'역사 귀속 근거 미등록');
   const button=addText(panel,'button','공유 구간 위치 보기');button.onclick=()=>{selectedIssue={...entry,focusBounds:a.bounds};fitBox(a.bounds)};
 }
 if(!advice.children.length)advice.remove();
 if(more.children.length===1)more.remove()
}
function reveal(list,b){
 const item=b.getBoundingClientRect(),area=list.getBoundingClientRect();
 if(item.top<area.top)list.scrollTop+=item.top-area.top;
 else if(item.bottom>area.bottom)list.scrollTop+=item.bottom-area.bottom
}
function locate(entry,move=true){
 if(move&&deltaReport?.index>=0){
  deltaReport.index=-1;restoreSelection.update();renderDeltas();
  txt('which',deltaReport.locations.length+'곳')
 }
 selectedIssue=entry;
 for(const [i,b] of el('finding').querySelectorAll('.result-row').entries())b.setAttribute('aria-pressed',String(findings[i]===entry));
 if(move){
   fitBox(entry.bounds);
   if(entry.focusRadius>0&&entry.focusRadius*z<4){
     centerView(...entry.focusPoint,Math.min(2000000,40/entry.focusRadius))
   }
 }

 txt('count',(findings.indexOf(entry)+1)+' / '+findings.length);
 resultDetail(entry,move);
 if(move)reveal(el('finding'),el('finding').querySelector('[aria-pressed=true]'));
 repaint()
}
function step(n){
 if(findings.length)locate(findings[(Math.max(n>0?-1:0,findings.findIndex(e=>selectedIssue&&resultKey(e)===resultKey(selectedIssue)))+n+findings.length)%findings.length])
}
el('prior').onclick=()=>step(-1);el('following').onclick=()=>step(1);
function describeDiagnostic(label){
 const match=/^(WGS84|Float32) (.+)$/.exec(label);
 if(!match)return {label};
 const display=match[1]==='Float32',scope=display?'화면 표시':'원본',problem=match[2];
 const reason=problem.split('[')[0].trim();
 const descriptions={
   'Self-intersection':'경계선이 자기 자신과 교차합니다.',
   'Ring Self-intersection':'하나의 닫힌 경계선이 자기 자신과 교차합니다.',
   'Hole lies outside shell':'내부 구멍이 바깥 경계 밖에 있습니다.',
   'Holes are nested':'내부 구멍이 다른 구멍 안에 포함되어 있습니다.',
   'Nested shells':'외곽 형상끼리 포함 관계가 잘못되었습니다.',
   'Disconnected interior':'영역 내부가 서로 연결되지 않습니다.',
   'Too few points in geometry component':'영역을 만들기 위한 꼭짓점이 부족합니다.',
   'Invalid Coordinate':'사용할 수 없는 좌표가 포함되어 있습니다.',
   'Ring is not closed':'경계선의 처음과 끝이 연결되지 않았습니다.'
 };
 return {label:scope+' 형상 오류',explanation:descriptions[reason]||'폴리곤의 경계 또는 내부 영역 구조가 유효하지 않습니다.'};
}

let pendingBatch=null;
function bulkActions(result){
 const box=el('bulk-actions');box.replaceChildren();box.hidden=true;
 if(loading||displayToken!==seq||pinned||!result||result.partial||result!==scopedResult)return;
 if(repairQueue.length&&repairRevision!==cat.rev)return;
 const queued=new Set(repairQueue.filter(op=>op.date===date).map(op=>op.issueNumber));
 const entries=result.issues.filter(e=>['gap','overlap'].includes(e.kind)&&e.issueNumber&&!e.reason&&!queued.has(e.issueNumber));
 if(!entries.length)return;
 box.hidden=false;
 const add=(e,target)=>queueRepair(e,target,e.kind==='gap'?'fill':'subtract',true);
 const button=addText(box,'button',entries.length+'건 현대 국경 대조 · 추천 일괄 추가');
 button.className='accent';
 button.onclick=async()=>{
   const id=picked,rev=cat.rev,day=date,generation=cat.faceState?.generation;
   pendingBatch=result;
   button.disabled=true;
   const started=performance.now();
   const progress=()=>{
     button.textContent=entries.length+'건 현대 국경·기간 대조 중 · '+Math.floor((performance.now()-started)/1000)+'초'
   };
   progress();
   const timer=setInterval(progress,1000);
   try{
     const items=entries.map(({kind,peer,issueNumber})=>({kind,peer,issueNumber}));
     const results=await api('review',{id,rev,date:day,mode:'repair-batch',items});
     if(result!==scopedResult||rev!==cat.rev||day!==date||id!==picked||generation!==cat.faceState?.generation)return;
     if(!button.isConnected||edit||loading){txt('review-status','검수 화면이 바뀌어 추천을 중단했습니다. 다시 실행하세요.');return}
     if(!Array.isArray(results)||results.length!==entries.length)throw Error('최신 검수기에서 다시 열어 주세요.');
     const before=repairQueue.length;
     results.forEach(({recommended},i)=>{if(recommended)add(entries[i],recommended)});
     renderRepairQueue();
     const n=repairQueue.length-before;
     const blocked=results.filter(r=>r.blocked);
     const reasons=[...new Set(blocked.map(r=>r.blocked))];
     txt('review-status',entries.length+'건 중 '+n+'건 추가 · 근거 부족 '+(entries.length-n-blocked.length)+'건 · 보류 '+blocked.length+'건');
     if(reasons.length)addText(el('review-status'),'div',reasons[0]+(reasons.length>1?' 외 '+(reasons.length-1)+'가지':''));
     el('review-status').scrollIntoView({block:'nearest'})
   }catch(error){
     if(result===scopedResult)txt('review-status','추천 실패 · '+error.message)
   }finally{if(pendingBatch===result)pendingBatch=null;clearInterval(timer);button.disabled=false;button.textContent=entries.length+'건 현대 국경 대조 · 추천 일괄 추가'}
 };
 const groups=new Map();
 for(const entry of entries){
   const owners=entry.kind==='gap'?entry.owners:[picked,entry.peer];
   const key=JSON.stringify([entry.kind,...owners.slice().sort()]);
   if(!groups.has(key))groups.set(key,{owners,items:[]});
   groups.get(key).items.push(entry)
 }
 for(const kind of ['gap','overlap']){
   const matching=entries.filter(e=>e.kind===kind&&(kind==='overlap'||e.owners.includes(picked)));
   if(matching.length<2||[...groups.values()].some(g=>g.items[0].kind===kind&&g.items.length===matching.length))continue;
   const b=addText(box,'button',entityName(picked)+(kind==='gap'?'에 틈 ':'에서 겹침 ')+matching.length+'건 일괄 추가');
   b.onclick=()=>{for(const item of matching)add(item,picked);renderRepairQueue()}
 }
 for(const {owners,items} of groups.values()){
   if(items.length<2)continue;
   const fill=items[0].kind==='gap';
   const detail=document.createElement('details');box.append(detail);
   addText(detail,'summary',owners.map(entityName).join(' · ')+(fill?' 틈 ':' 겹침 ')+items.length+'건');
   for(const owner of owners){
     if(!active.some(o=>o.id===owner))continue;
     const b=addText(detail,'button',entityName(owner)+(fill?'에 모두 메우기':'에서 모두 제거'));
     b.onclick=()=>{for(const item of items)add(item,owner);renderRepairQueue()}
   }
 }
}
function renderResults(){
 const q=scopedResult;if(!q)return;
 const box=el('finding'),scroll=box.scrollTop;
 const anchor=box.querySelector('[aria-pressed=true]')?.getBoundingClientRect().top;
 el('finding-detail')?.remove();box.replaceChildren();
 const groups=new Map();
 for(const raw of [...q.issues,...(showAllResults?q.exceptions.map(e=>({...e,label:'예외 · '+e.label})):[])]){
   if(!raw.bounds)continue;
   const entry={...raw,...describeDiagnostic(raw.label)};
   const k=JSON.stringify([entry.kind||'issue',entry.peer,entry.bounds,entry.issueNumber,entry.exactEdges]);
   if(groups.has(k)){
     const group=groups.get(k);group.label+=' · '+entry.label;
     if(entry.explanation)group.explanation=[group.explanation,entry.explanation].filter(Boolean).join(' ');
   }else groups.set(k,entry);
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
 findings=items;bulkActions(q);
 el('result-filters').hidden=false;
 el('issues-only').setAttribute('aria-pressed',String(!showAllResults&&!(deltaReport?.index>=0)));
 el('all-results').setAttribute('aria-pressed',String(showAllResults&&!(deltaReport?.index>=0)));
 el('step').hidden=findings.length<2||deltaReport?.index>=0;
 txt('count',findings.length+'개 구간');
 const previous=selectedIssue&&findings.find(e=>resultKey(e)===resultKey(selectedIssue));
 for(const [index,entry] of findings.entries()){
   const b=addText(box,'button','');b.className=queuedRepair(entry)?'result-row queued':'result-row';
   b.setAttribute('aria-pressed','false');addText(b,'span',String(index+1)).className='pin';
   const kind={overlap:'겹침',gap:'틈',shared:'공유선',neighbor:'인접','collapsed-component':'왕복선'}[entry.kind];
   const name=entry.peer?entityName(entry.peer):entry.owners?.map(entityName).join(' · ');
   if(kind)addText(b,'span',entry.label.startsWith('예외')?'예외':kind).className='kind '+entry.kind;
   const label=kind?name||entry.label:[entry.label,name].filter(Boolean).join(' · ');
   addText(b,'span',label).className='result-label';b.title=entry.label+(name?' · '+name:'');
   if(entry.km2!=null)addText(b,'small',areaLabel(entry.km2*1e6));
   b.onclick=()=>locate(entry)
 }
 if(previous){const focus=selectedIssue.focusBounds;locate(previous,false);if(focus)selectedIssue={...previous,focusBounds:focus}}
 else if(!showAllResults&&findings.length&&!(deltaReport?.index>=0))locate(findings[0],false);
 else{selectedIssue=null;el('step').hidden=true}
 if(!findings.length&&!q.partial)addText(box,'small','검수 완료 · 표시할 오류가 없습니다.');
 box.scrollTop=scroll;
 if(previous){
  const selected=box.querySelector('[aria-pressed=true]');
  if(anchor!=null)box.scrollTop+=selected.getBoundingClientRect().top-anchor;
  reveal(box,selected)
 }
 if(deltaReport?.index>=0)el('step').hidden=true;
 repaint()
}
el('issues-only').onclick=()=>{
 showAllResults=false;selectedIssue=null;el('finding').scrollTop=0;
 if(deltaReport?.index>=0){deltaReport.index=-1;restoreSelection.update();renderDeltas();txt('which',deltaReport.locations.length+'곳')}
 renderResults()
};
el('all-results').onclick=()=>{
 showAllResults=true;selectedIssue=null;el('finding').scrollTop=0;
 if(deltaReport?.index>=0){deltaReport.index=-1;restoreSelection.update();renderDeltas();txt('which',deltaReport.locations.length+'곳')}
 renderResults()
};
function showScoped(q){
 scopedResult=q;
 q.issueAreaPaths=q.issues.filter(e=>(e.kind==='overlap'||e.kind==='gap')&&e.polygons).map(e=>{
   const path=new Path2D();
   for(const polygon of e.polygons)for(const ring of polygon){
     path.moveTo(...ring[0]);for(const point of ring.slice(1))path.lineTo(...point);path.closePath()
   }
   return {key:resultKey(e),path}
 });
 const stats=el('summary-stats');stats.replaceChildren();stats.hidden=false;
 const overlaps=q.issues.filter(e=>e.kind==='overlap').length,gaps=q.issues.filter(e=>e.kind==='gap').length;
 const precision=q.issues.filter(e=>e.kind==='exact-boundary').length;
 for(const [label,count] of [[q.partial?'현재 오류':'오류',q.issues.length],['겹침',overlaps],['틈',gaps],['정밀 좌표',precision],['기타',q.issues.length-overlaps-gaps-precision],['예외',q.exceptions.length]]){
   if(!count&&stats.children.length)continue;
   const item=addText(stats,'span','');item.className='summary-stat'+(stats.children.length===1&&count?' problem':'');
   addText(item,'span',label+' ');addText(item,'strong',String(count)+(stats.children.length===1?'건':''))
 }
 el('all-results').title='공유 국경 '+q.arcs.length+'개 · 인접 객체 '+q.neighbors.length+'개';
 txt('review-status','');
 stats.title=q.partial?'검수 미완료':q.examined!=null&&q.total!=null?q.examined+' / '+q.total+' 객체 대조 완료':'검수 완료';
 if(selectedIssue?.kind==='shared'||selectedIssue?.kind==='neighbor')showAllResults=true;
 renderResults()
}
function resetInspection(){
 for(const menu of document.querySelectorAll('article :popover-open'))menu.hidePopover();
 clearTimeout(inspectionTimer);
 findings=[];scopedResult=report=deltaReport=null;
 for(const item of ['step','bulk-actions','result-filters','summary-stats','restore-start','restore-controls','jump-deltas','regions','delta-list'])el(item).hidden=true;
 el('finding-detail')?.remove();el('finding').replaceChildren();el('finding').hidden=false;
 el('delta-list').replaceChildren();
 txt('review-status','');txt('compare-summary','');txt('which','')
}
function prepareNearby(id,token){
 // Read at most one already projected, published binding in each direction.
 // No audit, draft resolution or geometry preparation is started speculatively.
 if(!cat.prepared?.length||!cat.faceState)return;
 setTimeout(()=>{
  if(token!==analysis||loading||edit)return;
  const source=cat,row=source.rows.find(o=>o.id===id);
  if(!row)return;
  const prepared=new Set(source.prepared);
  for(const step of [1,-1]){
   const day=adjacentPeriodFor(id,step);
   if(!day)continue;
   const h=current(row,day);
   if(!h||cache.has(h)||inflight.has(h)||!prepared.has(h))continue;
   const rows=[{id,h}];
   draftRows(rows,source,day);
   if(!rows[0].draft)loadShapes(rows,source,()=>{}).catch(error=>console.warn('Adjacent outline unavailable',error))
  }
 },350)
}
function select(id,move=false,rows=active,started=performance.now()){
 if(edit)return;
 if(id!==picked)initialFocus='';
 if(id&&id!==picked&&autoCompare&&!pinned&&adjacentPeriodFor(id,-1)){
  picked=id;selectedIssue=null;showAllResults=false;el('finding').scrollTop=0;
  // Fit only after the selected period and its panel are visible.
  initialFocus=move?id:'';
  compareMode(adjacentPeriodFor(id,-1)).catch(fail);
  return
 }
 if(id&&id!==picked&&comparing()){
  compareControls(false);comparisonRevision='';previousCompare=null;
  picked=id;selectedIssue=null;
  refresh(date).then(()=>{if(move&&picked===id)focus()}).catch(fail);
  return;
 }
 if(!id&&comparing()){
  picked='';workrooms.show();el('detail').hidden=true;document.querySelector('article').hidden=true;
  return compareMode('')
 }
 if(id!==picked){selectedIssue=null;showAllResults=false;el('finding').scrollTop=0}
 resetInspection();
 picked=id;
 const token=++analysis;
 const f=cat?.rows.find(o=>o.id===id)||referenceCatalog?.rows.find(o=>o.id===id),o=active.find(o=>o.id===id);
 el('face-begin').hidden=!editable(o);
 el('begin').disabled=!editable(o);
 document.querySelector('article').hidden=!f;el('detail').hidden=!f;
 workrooms.show();
 if(o&&initialFocus===id){initialFocus='';focus()}
 if(f){
  txt('name',describe(f,date)+(o?'':' · 이 날짜에 형상 없음'));
  const parent=cat.rows.find(g=>g.id===o?.parent);
  const binding=at(reviewPeriods(f,cat),date);txt('meta',[parent?'상위 '+describe(parent,date):'',binding?'':'형상 없음'].filter(Boolean).join(' · '));
  const prior=adjacentPeriodFor(id,-1),next=adjacentPeriodFor(id,1);
  shapeOptions('period',referenceCatalog?.rows.find(v=>v.id===id)??f,comparing()?referenceDate:prior||next);
  el('previous-shape').disabled=!prior;
  el('next-shape').disabled=!next;
  el('prior-period').disabled=!prior;
  const previous=prior&&at(reviewPeriods(f,cat),prior);
  txt('compare-label',comparisonRevision?'판본 비교':previous&&at([previous],comparing()?referenceDate:prior)?'직전과 비교':'구간 비교');
  el('compare-on').disabled=!comparing()&&!prior&&!next;
  if(move&&(o||referenceActive.some(v=>v.id===id)))focus();
 }
 if(o?.draft)txt('review-status','편집판 · 원본 검수 결과와 분리됨');
 else if(o){scheduleInspection(id,token,rows,started);prepareNearby(id,token)}
 if(comparing()){
  if(o?.draft||referenceActive.some(v=>v.draft))txt('compare-summary','편집판은 게시 후 비교할 수 있습니다.');
  else inspectDifference(id,token)
 }
 repaint()
}

// Only remember whether to skip the delay. The server validates the
// neighborhood, review recipe and current rules before returning cached results.
let inspectionTimer;
const inspections=new Map(),visited=new Set();
function scheduleInspection(id,token,rows,started){
 const query={rev:cat.rev,date,id,tol:.25};
 if(comparisonRevision)Object.assign(query,{before:referenceDate,referenceRevision:referenceCatalog.rev.split(':')[0]});
 const coverage=on('hierarchy')&&rows.some(o=>o.parent===id);
 const key=JSON.stringify([query,cat.displayFormat,coverage]);
 txt('review-status','검수 대기 중…');
 const delay=visited.has(key)||inspections.has(key)?0:Math.max(0,300-(performance.now()-started));
 inspectionTimer=setTimeout(()=>{
  if(token!==analysis)return;
  txt('review-status','검수 중…');
  if(!inspections.has(key)){
   const pending={};
   const main=api('review',query,false,value=>{
    pending.preview=value;pending.onPreview(value)
   });
   const children=coverage?api('check',{...query,coverageOnly:true,issues:true,compare:false}):null;
   inspections.set(key,Object.assign(pending,{main,children}));
   Promise.allSettled([main,children]).then(([a,b])=>{
    inspections.delete(key);
    if(a.status==='fulfilled'&&b.status==='fulfilled'){
     visited.add(key);if(visited.size>96)visited.delete(visited.values().next().value)
    }
   })
  }
  const pending=inspections.get(key),{main,children}=pending;
  let result,extra,mainError,childError;
  function display(){
   if(token!==analysis)return;
   const status=[];
   if(mainError)status.push('국경 검수 실패 · '+mainError.message);
   else if(!result)status.push('국경 검수 중…');
   else if(result.partial)status.push('공유 국경 확인 중…');
   else if(!result.arcs)status.push(result.summary);
   if(children&&!extra)status.push(childError?'하위 객체 검수 실패 · '+childError.message:'하위 객체 검수 중…');
   if(extra)report={...extra,areas:areaPaths(extra.areas)};
   if(result?.arcs||extra){
    const q={arcs:[],neighbors:[],exceptions:[],...result,partial:!!status.length,
      issues:[...(result?.issues||[]),...(extra?.coverageBoxes||[]).map(e=>({...e,label:'하위 객체가 상위 영역 밖에 있음'}))]};
    showScoped(q)
   }
   txt('review-status',status.join(' · '))
  }
  pending.onPreview=value=>{result=value;display()};
  if(pending.preview)pending.onPreview(pending.preview);
  main.then(value=>{result=value;display()},error=>{mainError=error;display()}).catch(fail);
  if(children)children.then(value=>{extra=value;display()},error=>{childError=error;display()}).catch(fail)
 },delay)
}
function areaPaths(areas){
 return areas.map(([k,poly])=>{const p=new Path2D();for(const ring of poly){ring.forEach(([x,y],i)=>i?p.lineTo(x,y):p.moveTo(x,y));p.closePath()}return [k,p]});
}
// Reuse prepared canvas paths only. Selection, marks and restore directions
// are specific to the current visit. Both effective rows have passed draftRows.
const comparisonPaths=new Map();
function prepareDifference(r){
  const outline=new Path2D();
  for(const line of r.paths){outline.moveTo(...line[0]);for(const p of line.slice(1))outline.lineTo(...p)}
  const locations=r.areas.map(([kind,[ring]],piece)=>{
    const box=[Infinity,Infinity,-Infinity,-Infinity];
    for(const [u,v] of ring){box[0]=Math.min(box[0],u);box[1]=Math.min(box[1],v);box[2]=Math.max(box[2],u);box[3]=Math.max(box[3],v)}
    return {piece,kind,box,size:(box[2]-box[0])*(box[3]-box[1])}
  }).sort((a,b)=>b.size-a.size);
  return {areas:areaPaths(r.areas),raw:r.areas,outline,locations,gained:r.gained,lost:r.lost}
}
async function inspectDifference(id,token){
 try{
  txt('compare-summary','증감 대조 중…');
  const effective=(source,rows)=>[source.projection,rows.find(o=>o.id===id)?.h??null];
  const key=JSON.stringify([id,effective(referenceCatalog,referenceActive),effective(cat,active)]);
  let r=comparisonPaths.get(key);
  if(!r){
   const data=await api('difference',{rev:cat.rev,date,before:referenceDate,id,referenceRevision:referenceCatalog.rev.split(':')[0]});
   if(token!==analysis)return;
   r=prepareDifference(data);
   comparisonPaths.set(key,r);
   if(comparisonPaths.size>6)comparisonPaths.delete(comparisonPaths.keys().next().value)
  }
  const {locations}=r;
  deltaReport={...r,index:-1};
  el('regions').hidden=true;
  restoreSelection.reset(locations);renderDeltas();txt('which',locations.length+'곳');
  const summary=el('compare-summary');summary.replaceChildren();
  for(const [name,n,css] of [['증가',r.gained,'delta-gain'],['감소',r.lost,'delta-loss']]){
    const stat=addText(summary,'div','');stat.className='delta-stat '+css;
    addText(stat,'small',name);addText(stat,'span',(n?(css==='delta-gain'?'+':'−'):'')+areaLabel(n*1e6))
  }
  repaint();
 }catch(e){if(token===analysis)txt('compare-summary','변화 비교 실패 · '+e.message)}
}
function point(e){return [x+(e.offsetX-W/2)/z,y-(e.offsetY-H/2)/z]}
function hit(a,b,rows=active){
 return shown(rows).findLast(o=>(!roomIds.size||on("surround")||roomIds.has(o.id)||o.id===picked)&&o.parts.some(p=>a>=p.a&&a<=p.c&&b>=p.b&&b<=p.d&&ctx.isPointInPath(p.path,a*devicePixelRatio,b*devicePixelRatio,'evenodd')))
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
 cv.focus({preventScroll:true});cv.setPointerCapture(e.pointerId);el('tip').hidden=true;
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
 const [a,b]=point(e),o=hit(a,b,active),tip=el('tip');tip.hidden=!o;
 if(o){tip.textContent=o.name;tip.style.left=Math.min(W-150,e.offsetX+14)+'px';tip.style.top=Math.max(0,e.offsetY-40)+'px'}

}
cv.onpointerup=e=>{
 if(touchPoints.delete(e.pointerId)&&pinch){if(touchPoints.size<2)pinch=null;drag=null;return}
 if(drag&&Math.hypot(e.clientX-drag[0],e.clientY-drag[1])<4){
   const p=point(e);
   if(edit){if(edit.tool!=='pan'&&edit.stage<=2)editClick(p)}
   else if(!loading&&reviewPins.some(pin=>{
    if(Math.hypot(e.offsetX-pin.px,e.offsetY-pin.py)>pin.radius+3)return false;
    pin.open();return true
   })){drag=null;repaint();return}
   else {selectedIssue=null;select((hit(...p,active)||hit(...p,referenceActive))?.id||'')}
 }
 drag=null
};
cv.onpointercancel=e=>{touchPoints.delete(e.pointerId);pinch=null;drag=null};cv.onpointerleave=()=>{el('tip').hidden=true;if(edit?.stage===1&&!edit.old){clearHover();repaint()}};
el('home').onclick=home;el('focus').onclick=focus;el('clear').onclick=()=>select('');
document.addEventListener('keydown',e=>{
 if(e.key==='Escape'&&!edit&&picked&&!document.querySelector('dialog[open],:popover-open')&&!e.target.closest('input,textarea,select'))select('')
});
el('plus').onclick=()=>zoom(1.5);el('minus').onclick=()=>zoom(1/1.5);el('nom').onclick=()=>zoom(1/z);
el('lakes').onchange=draw;el('overlay').onchange=()=>refresh(date);

el('hierarchy').onchange=()=>{
 let id=picked;
 if(!on('hierarchy')){
   const rows=new Map([...referenceActive,...(active)].map(o=>[o.id,o])),seen=new Set();
   while(rows.has(rows.get(id)?.parent)&&!seen.has(id)){seen.add(id);id=rows.get(id).parent}
 }
 select(id)
};
function updateComparisonRevision(){
 const cross=comparing()&&!!cat&&!!comparisonRevision&&comparisonRevision!==cat.rev.split(':')[0];
 el('comparison-revision').hidden=!cross;
 if(cross)txt('comparison-revision','발견 판본 '+cat.rev.slice(0,8)+' / 비교 판본 '+comparisonRevision.slice(0,8))
}
function compareControls(enabled){
 comparisonEnabled=enabled;
 el('compare-on').checked=enabled;
 el('comparison').hidden=!enabled;
}
async function compareMode(before,base=''){
 if(edit)return;
 comparisonRevision=base;
 compareControls(!!before);
 if(!before){previousCompare=null;txt('latest','최신판과 비교')}
 await refresh(date,false,before)
}
function compareSelected(){
 const source=comparisonRevision?referenceCatalog:cat;
 const row=source.rows.find(o=>o.id===picked);
 const period=row&&reviewPeriods(row,source)[Number(el('period').value)];
 if(period){
  const context=contextDay(row,period,referenceDate||date);
  if(context)return compareMode(context,comparisonRevision)
 }
}
el('compare-on').onchange=e=>{
 autoCompare=e.target.checked;
 if(autoCompare)return compareSelected();
 return compareMode('')
};
el('period').onchange=()=>{autoCompare=true;return compareSelected()};
el('prior-period').onclick=()=>{autoCompare=true;return compareMode(adjacentPeriodFor(picked,-1))};
for(const [id,step] of [['previous-shape',-1],['next-shape',1]])el(id).onclick=()=>workrooms.go(adjacentPeriodFor(picked,step));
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
   const row=addText(box,'div','');const b=addText(row,'button','');b.type='button';b.setAttribute('aria-selected','false');workrooms.bind(row,item.row.id);
   addText(b,'span',item.name).className='search-name';
   if(!item.live)addText(b,'small',(item.row.life[0]?.[0]||'')+' ~ '+(item.row.life.at(-1)?.[1]||'현재'));
   b.onclick=()=>chooseSearch(index)
 }
}
async function chooseSearch(index){
 const item=searchItems[index];if(!item||edit)return;
 closeSearch();el('pick').value='';
 return openEntity(item.row)
}
async function openEntity(f){
 if(comparing()){compareControls(false);comparisonRevision='';previousCompare=null;}
 if(!current(f,date)&&f.geo.length){
   const contexts=f.geo.map(period=>contextDay(f,period)).filter(Boolean);
   const nearest=contexts.sort((a,b)=>Math.abs(Date.parse(a)-Date.parse(date))-Math.abs(Date.parse(b)-Date.parse(date)))[0];
   if(nearest){picked=f.id;selectedIssue=null;if(at(f.parents,nearest))el('hierarchy').checked=true;await refresh(nearest);focus();return}
 }else if(referenceActive.length){picked=f.id;selectedIssue=null;if(at(f.parents,date))el('hierarchy').checked=true;await refresh(date);focus();return}
 if(active.find(o=>o.id===f.id)?.parent&&!on('hierarchy'))el('hierarchy').checked=true;
 select(f.id,true)
}
el('pick').oninput=renderSearch;el('pick').onfocus=renderSearch;
el('pick').onkeydown=e=>{
 if(e.key==='Escape'){closeSearch();return}
 if(!searchItems.length)return;
 if(e.key==='ArrowDown'||e.key==='ArrowUp'){
   e.preventDefault();searchIndex=(searchIndex+(e.key==='ArrowDown'?1:-1)+searchItems.length)%searchItems.length;
   for(const [i,b] of [...el('search-results').querySelectorAll('button:first-child')].entries())b.setAttribute('aria-selected',String(i===searchIndex));
   el('search-results').children[searchIndex]?.scrollIntoView({block:'nearest'})
 }else if(e.key==='Enter'){e.preventDefault();chooseSearch(Math.max(0,searchIndex))}
};
// Dismissing a menu on the canvas must not begin a pan, pick a country or
// trigger an edit. Suppress the gesture before the editor's capture handler.
document.addEventListener('pointerdown',e=>{
 const menu=document.querySelector(':popover-open');
 const dismissSearch=!el('search-results').hidden&&!el('search-box').contains(e.target);
 if(dismissSearch)closeSearch();
 if(e.target===cv&&(menu||dismissSearch)){
  if(menu)menu.hidePopover();
  e.preventDefault();e.stopPropagation()
 }
},true);

function bindMenu(button){
 const menu=button.popoverTargetElement;
 function position(){
  if(!menu.matches(':popover-open'))return;
  if(!button.getClientRects().length){menu.hidePopover();return}
  const rect=button.getBoundingClientRect(),pad=6;
  const above=rect.top-2*pad,below=innerHeight-rect.bottom-2*pad;
  menu.style.maxHeight=Math.max(0,above,below)+'px';
  const {width,height}=menu.getBoundingClientRect();
  const alignLeft=button.id==='rooms-button'||button.id==='queue-toggle';
  const left=alignLeft?rect.left:rect.right-width;
  menu.style.left=Math.max(pad,Math.min(innerWidth-pad-width,left))+'px';
  menu.style.top=(height<=below||below>=above?rect.bottom+pad:rect.top-height-pad)+'px'
 }
 const observer=new ResizeObserver(position);
 menu.addEventListener('beforetoggle',event=>{
  if(event.newState==='open'){
   observer.observe(button);observer.observe(menu);
   window.addEventListener('resize',position);
   document.addEventListener('scroll',position,true);
   requestAnimationFrame(position)
  }else{
   observer.disconnect();
   window.removeEventListener('resize',position);
   document.removeEventListener('scroll',position,true)
  }
 })
}
for(const button of document.querySelectorAll('[popovertarget]'))bindMenu(button);
function fitBox(b){
 const [a,c,e,f]=b;
 const view=mapWindow();
 centerView((a+e)/2,(c+f)/2,Math.min(2000,.85*Math.min(view.w/Math.max(e-a,.0001),view.h/Math.max(f-c,.0001))),view);
}
function addText(root,tag,value){
 const e=document.createElement(tag);e.textContent=value;root.append(e);return e;
}
const resizeMap=new ResizeObserver(()=>{lastPaint=null;repaint()});
resizeMap.observe(cv);
resizeMap.observe(el('map-window'));
async function prepareBackground(background){
 const arrays=[new ArrayBuffer(0),await background];
 layers.push(...arrays.map(a=>new Float32Array(a)));
 boxes.push(parse(layers[0]),[]);
 const A=layers[1],B=boxes[1];
 for(let i=0;i<A.length;){let n=A[i++],p=i,a=Infinity,b=Infinity,c=-Infinity,d=-Infinity;while(n--){let t=A[i++];while(t--){let u=A[i++],v=A[i++];a=Math.min(a,u);b=Math.min(b,v);c=Math.max(c,u);d=Math.max(d,v)}}B.push([a,b,c,d,p,i])}
 if(!pinned&&!picked)home();else draw();
}
function readHead(){
 return api('head',{rev:cat?.rev,generation:cat?.faceState?.generation,pendingKey:cat?.faceState?.pendingKey,incremental:true});
}
function headUpdate(h){
 if(h.displayFormat!==cat?.displayFormat||h.rev!==cat?.rev)return true;
 if(h.faceState)return h;
 return h.generation!==cat?.faceState?.generation||h.pendingKey!==(cat?.faceState?.pendingKey??null)||!displayToken;
}
async function refreshEdits(){
 const token=seq;
 const h=await readHead();
 if(token!==seq||edit||pinned)return;
 const update=headUpdate(h);
 if(update)await refresh(date,update);
}
async function start(){
 const background=api(1,null,true);
 const opening=openReview();
 await Promise.all([opening,prepareBackground(background)]);
 async function poll(){
  try{
   if(loading||currentRequest||edit||pinned||el('restore-dialog').open)return;
   const token=seq;
   const h=await readHead();
   if(token!==seq||loading||edit||pinned)return;
   syncLabel(h.sync);status(h);
   const update=headUpdate(h);
   if(h.rev!==cat?.rev)repairRecommendations.clear();
   if(!pendingBatch&&!repairQueue.length&&update){
    await refresh(date||localDay(),update);
    if(!edit)status(h);
   }else if(!locallyQueued&&!pending&&(h.syncWarning||/^(연결|원격)/.test(el('msg').textContent)))txt('msg',h.syncWarning||'');
  }
  catch(e){txt('msg','연결 끊김 · 재시도 중 '+e.message)}
  finally{setTimeout(poll,1800)}
 }setTimeout(poll,1800)
}

function areaLabel(m){
 return m<10000?m.toLocaleString('ko-KR',{maximumFractionDigits:3})+' ㎡':(m/1e6).toLocaleString('ko-KR',{maximumFractionDigits:4})+' ㎢'
}
el('jump-deltas').onclick=()=>{
 if(deltaReport?.locations.length)openDelta(Math.max(0,deltaReport.index))
};
function renderDeltas(){
 el('jump-deltas').hidden=!deltaReport?.locations.length;
 txt('jump-deltas','증감 '+(deltaReport?.locations.length||0)+'곳');
 const d=deltaReport,list=el('delta-list'),open=d.index>=0;
 el('result-filters').hidden=!scopedResult&&!d.locations.length;
 el('jump-deltas').setAttribute('aria-pressed',open);
 el('issues-only').setAttribute('aria-pressed',!open&&!showAllResults);
 el('all-results').setAttribute('aria-pressed',!open&&showAllResults);
 el('finding').hidden=open;el('regions').hidden=list.hidden=!open;
 list.replaceChildren();
 if(!open)return;
 const start=Math.floor(Math.max(0,d.index)/30)*30;
 for(let i=start;i<Math.min(start+30,d.locations.length);i++){
  const a=d.locations[i],b=addText(list,'button','');
  const m=pieceMetres(d.raw[a.piece][1]);
  b.setAttribute('aria-pressed',i===d.index);
  addText(b,'span','Δ'+(i+1)).className='pin';
  addText(b,'span',a.kind?'영토 감소':'영토 증가');
  addText(b,'small',(a.kind?'−':'+')+areaLabel(m));
  b.onclick=()=>openDelta(i);
 }
 reveal(list,list.querySelector('[aria-pressed=true]'))
}
function pieceMetres(rings){
 return rings.reduce((sum,ring,index)=>{
  const [x0,y0]=ring[0];let cross=0;
  for(let i=1;i<ring.length;i++){
   const [u,v]=ring[i-1],[a,b]=ring[i];
   cross+=(u-x0)*(b-y0)-(a-x0)*(v-y0)
  }
  return sum+(index?-1:1)*Math.abs(cross)*unit*unit/2
 },0)
}
for(const [id,step] of [['before-area',-1],['after-area',1]])el(id).onclick=()=>{
 const d=deltaReport,n=d.locations.length;
 openDelta(d.index<0?(step>0?0:n-1):(d.index+n+step)%n)
};
function openDelta(i){
 const d=deltaReport,n=d.locations.length;
 selectedIssue=null;el('finding-detail')?.remove();el('step').hidden=true;
 el('finding').querySelector('[aria-pressed=true]')?.setAttribute('aria-pressed','false');
 d.index=i;
 const a=d.locations[i];fitBox(a.box);restoreSelection.update();renderDeltas();
 txt('which',(a.kind?'감소 ':'증가 ')+(d.index+1)+' / '+n)
};
