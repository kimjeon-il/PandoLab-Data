const unit=254000/96;let modernShapes=[];
let roomIds=new Set();
let cat,date,active=[],referenceActive=[],referenceDate,picked='',report,deltaReport,loading=false,seq=0,analysis=0,drag,frame;
let comparisonRevision='',referenceCatalog;
let cache=new Map(),inflight=new Map(),pathProjection;
const on=id=>el(id).checked,txt=(id,v)=>el(id).textContent=v;
function parse(A){
 const B=[];
 for(let i=0;i<A.length;){
  let n=A[i++],a=Infinity,b=Infinity,c=-Infinity,d=-Infinity,path=new Path2D(),outline=null,strokeRings;
  const rings=[];
  while(n--){
   const t=A[i++],begin=i;
   let returning=false;
   for(let j=0;j<t;j++){
    const u=A[i++],v=A[i++];a=Math.min(a,u);b=Math.min(b,v);c=Math.max(c,u);d=Math.max(d,v);
    if(j)path.lineTo(u,v);else path.moveTo(u,v);
   }
   path.closePath();
   const end=i-2;
   const equal=(x,y)=>A[x]===A[y]&&A[x+1]===A[y+1];
   const fold=(x,y,z)=>{
    const dx=A[x]-A[y],dy=A[x+1]-A[y+1],ex=A[z]-A[y],ey=A[z+1]-A[y+1];
    return dx*ey===dy*ex&&dx*ex+dy*ey>0;
   };
   // Test exact projected backtracking, including partial returns across the seam.
   const last=end>begin&&equal(begin,end)?end-2:end;
   for(let k=begin;k<=last;k+=2){
    const prev=k===begin?last:k-2;
    if(equal(prev,k)||fold(prev,k,k===last?begin:k+2)){returning=true;break}
   }
   let clean;
   if(returning){
    const points=[];
    for(let k=begin;k<=last;k+=2){
     while(points.length>=2&&fold(points.at(-2),points.at(-1),k))points.pop();
     if(!points.length||!equal(points.at(-1),k))points.push(k);
    }
    let first=0;
    while(points.length-first>=3){
     if(equal(points[first],points.at(-1))||fold(points.at(-2),points.at(-1),points[first]))points.pop();
     else if(fold(points.at(-1),points[first],points[first+1]))first++;
     else break;
    }
    clean=points.length-first>=3?points.slice(first):[];
    if(clean.length)clean.push(clean[0]);
   }
   rings.push({begin,t,clean});
  }
  // Fill and picking retain the original projected ring.
  if(rings.some(r=>r.clean)){
   outline=new Path2D();strokeRings=[];
   for(const {begin,t,clean} of rings){
    const kept=clean??Array.from({length:t},(_,s)=>begin+s*2);
    strokeRings.push(kept.flatMap(k=>[A[k],A[k+1]]));
    for(const [j,k] of kept.entries()){
     if(j)outline.lineTo(A[k],A[k+1]);else outline.moveTo(A[k],A[k+1]);
    }
    if(kept.length)outline.closePath();
   }
  }
  B.push({a,b,c,d,path,outline,strokeRings,rings:rings.map(({begin,t})=>A.slice(begin,begin+t*2))})
 }B.coordinateBytes=A.byteLength;return B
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
// The outline is a display derivative. Keep the original rings for picking,
// editing and review. Orient shells and holes with land on the same side.
const ringDirections=new WeakMap();
function ringStep(r,hole){
 if(ringDirections.has(r))return ringDirections.get(r)*(hole?-1:1);
 let area=0;
 for(let i=0,j=r.length-2;i<r.length;j=i,i+=2)area+=r[j]*r[i+1]-r[i]*r[j+1];
 const direction=area<0?-2:2;
 ringDirections.set(r,direction);
 return direction*(hole?-1:1)
}
const normalizedFills=new WeakMap();
function silhouette(parts){
 const path=new Path2D();
 for(const p of parts){
   let fill=normalizedFills.get(p);
   if(!fill){
     // Reuse each consistently wound polygon across dates and regrouping.
     fill=p.path;
     if(p.rings.some((r,hole)=>ringStep(r,hole)<0)){
       fill=new Path2D();
       for(const [hole,r] of p.rings.entries()){
         const step=ringStep(r,hole),start=step>0?0:r.length-2;
         fill.moveTo(r[start],r[start+1]);
         for(let i=start+step;i>=0&&i<r.length;i+=step)fill.lineTo(r[i],r[i+1]);
         fill.closePath()
       }
     }
     normalizedFills.set(p,fill)
   }
   path.addPath(fill)
 }
 return path
}

// Two opposite copies in a single Canvas stroke still accumulate antialiasing.
// Look up exact, undirected source segments. The hash is only a bucket, never
// a tolerance. Index the larger ring once and probe with the smaller one.
const ringIndices=new WeakMap();
function edgeBucket(r,i,mask){
 const a=Math.imul((r[i]+r[i+2])*32768,73856093);
 const b=Math.imul((r[i+1]+r[i+3])*32768,19349663);
 const h=a^b;
 return (h^(h>>>16))&mask
}
function sharedEdges(r,s,match){
 if(r.length>s.length)return sharedEdges(s,r,(j,i,reverse)=>match(i,j,reverse));
 let index=ringIndices.get(s);
 if(!index){
   const mask=2**Math.ceil(Math.log2(s.length/2))-1;
   const heads=new Uint32Array(mask+1),next=new Uint32Array(s.length/2);
   for(let j=0;j+3<s.length;j+=2){
     const k=edgeBucket(s,j,mask);
     next[j/2]=heads[k];heads[k]=j+1
   }
   index={mask,heads,next};ringIndices.set(s,index)
 }
 const {mask,heads,next}=index;
 for(let i=0;i+3<r.length;i+=2){
   for(let j=heads[edgeBucket(r,i,mask)]-1;j>=0;j=next[j/2]-1){
     if(r[i]===s[j]&&r[i+1]===s[j+1]&&r[i+2]===s[j+2]&&r[i+3]===s[j+3])match(i,j,false);
     else if(r[i]===s[j+2]&&r[i+1]===s[j+3]&&r[i+2]===s[j]&&r[i+3]===s[j+1])match(i,j,true)
   }
 }
}
const OMIT=1,COINCIDENT=2,INTERNAL=4,EXTERNAL=8;
function boundaryRole(flags){
 return flags&OMIT?0:flags&EXTERNAL?1:flags&INTERNAL?2:1
}
function ringRoles(item,r,hole){
 const roles=new Uint8Array(r.length/2-1),step=ringStep(r,hole);
 const covers=[];
 for(const other of item.neighbors){
   const earlier=other.order<item.order,same=other.root===item.root;
   if(same&&item.owner!==item.root&&other.owner!==item.owner)covers.push(other.part);
   for(const [k,s] of (other.part.strokeRings??other.part.rings).entries()){
     if(!s.length)continue;
     const sameWinding=step===ringStep(s,k);
     sharedEdges(r,s,(i,j,reverse)=>{
       if(earlier)roles[i/2]|=OMIT;
       else if(!same)roles[i/2]|=EXTERNAL;
       else if(reverse===sameWinding)roles[i/2]|=other.owner===item.owner?OMIT:INTERNAL;
       else roles[i/2]|=COINCIDENT
     })
   }
 }
 // A parent may include the entire child, with no matching cut in its
 // own outline. Test one midpoint per unshared run between contacts.
 if(covers.length){
   for(let i=0;i<roles.length;){
     if(roles[i]){i++;continue}
     let end=i+1;
     while(end<roles.length&&!roles[end])end++;
     const j=2*Math.floor((i+end-1)/2),u=(r[j]+r[j+2])/2,v=(r[j+1]+r[j+3])/2;
     if(covers.some(p=>p.a<u&&u<p.c&&p.b<v&&v<p.d&&ctx.isPointInPath(p.path,u,v,'evenodd')))roles.fill(INTERNAL,i,end);
     i=end
   }
 }
 return roles
}
function outlinePaths(item){
 const p=item.part;
 if(!item.neighbors.length)return [null,p.outline??p.path];
 const paths=[null,null,null];
 for(const [hole,r] of (p.strokeRings??p.rings).entries()){
   if(!r.length)continue;
   const roles=ringRoles(item,r,hole);
   // Keep each run continuous through the ring seam, including its dash phase.
   const first=boundaryRole(roles[0]);
   let start=roles.findIndex(f=>boundaryRole(f)!==first);
   const closed=start<0;
   if(closed&&p.rings.length===1&&first===1)return [null,p.outline??p.path];
   if(closed)start=0;
   let last=0;
   for(let n=0;n<roles.length;n++){
     const i=(start+n)%roles.length,role=boundaryRole(roles[i]);
     if(role){
       const path=paths[role]??=new Path2D();
       if(last!==role)path.moveTo(r[2*i],r[2*i+1]);
       path.lineTo(r[2*i+2],r[2*i+3])
     }
     last=role
   }
   if(closed&&last)paths[last].closePath()
 }
 return paths
}

// A date change usually affects very few neighbors. Cache only their numeric
// identities, so unchanged islands don't retain older editions through links.
const partStrokes=new WeakMap();
let partSerial=0;
function boundaries(rows,roots){
 const items=[];
 for(const owner of rows)for(const part of owner.parts){
   if(!partStrokes.has(part))partStrokes.set(part,{id:++partSerial});
   items.push({part,owner,root:roots.get(owner.id),order:items.length,neighbors:[]})
 }
 const west=items.slice().sort((l,r)=>l.part.a-r.part.a);
 for(let i=0;i<west.length;i++){
   const a=west[i];
   for(let j=i+1;j<west.length&&west[j].part.a<=a.part.c;j++){
     const b=west[j];
     if(a.part.d<b.part.b||a.part.b>b.part.d)continue;
     a.neighbors.push(b);b.neighbors.push(a)
   }
 }
 return items
}
function strokesFor(item){
 if(item.paths)return item.paths;
 const cache=partStrokes.get(item.part);
 const key=item.neighbors.map(n=>partStrokes.get(n.part).id*8+4*(n.order<item.order)+2*(n.root===item.root)+(n.owner===item.owner));
 const nested=item.owner!==item.root;
 if(cache.nested!==nested||cache.key.length!==key.length||key.some((k,i)=>k!==cache.key[i])){
   cache.paths=outlinePaths(item);cache.key=key;cache.nested=nested
 }
 return item.paths=cache.paths
}

const groupedRows=new WeakMap();
function scene(rows){
 if(groupedRows.has(rows))return groupedRows.get(rows);
 const groups=new Map(),byId=new Map(rows.map(o=>[o.id,o])),roots=new Map();
 const expanded=rows.slice().sort((a,b)=>Number(!!a.admin)-Number(!!b.admin));
 for(const row of expanded){
   let root=row;
   for(let n=0;!root.admin&&n<rows.length&&byId.has(root.parent);n++)root=byId.get(root.parent);
   roots.set(row.id,root);
   if(!groups.has(root))groups.set(root,[]);
   groups.get(root).push(row)
 }
 const folded=Array.from(groups,([root,members])=>{
   if(members.length===1)return root;
   const parts=members.flatMap(o=>o.parts);
   return {...root,parts,members,silhouette:silhouette(parts)}
 });
 const result={folded,expanded,roots,edges:boundaries(expanded,roots)};
 groupedRows.set(rows,result);
 return result
}
function shown(rows){
 const view=scene(rows);
 return on('hierarchy')?view.expanded:view.folded
}
const territoryPalette=['#b5d8dc','#d9cbb1','#c6d9ae','#d8bdd0','#c8cce9','#e6c0a5','#c3d5c6','#dbcfa1','#bcd4eb','#d9c4bc','#c8d6a8','#dbc5e1'];
function territoryColor(root,selection,neighbors){
 if(root.admin)return root.admin.owner.color||paletteFor(root.admin.territorialOwnerId);
 if(root.nominalColor)return root.nominalColor;
 if(root.id===selection)return '#ffdf99';
 if(!roomIds.size)return neighbors?.includes(root.id)?'#c3dfce':'#ecefee';
 if(!roomIds.has(root.id))return '#ecefee';
 return paletteFor(root.id)
}
function paletteFor(id){
 let value=0;for(const c of id)value=(value*31+c.charCodeAt(0))>>>0;
 return territoryPalette[value%territoryPalette.length]
}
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
 const view=scene(rows),parts=[],internal=[],dashes=[],modern=[];
 const visible=({a,b,c,d})=>a<=x+width/2/z&&c>=x-width/2/z&&b<=y+H/2/z&&d>=y-H/2/z&&
   (!region||region.intersects(a,b,c,d));
 const preview=o=>edit?.q.repairs&&edit.stage>=3&&edit.previewView!=='before'&&edit.displayOwners?.has(o.id+'|'+o.h)?edit.display?.get(o.h):null;
 for(const o of view.folded){
   ctx.fillStyle=territoryColor(o,selection,neighbors);
   if(o.members&&!o.admin){
     const replaced=edit?o.members.filter(preview):[];
     const pieces=replaced.length?o.members.filter(m=>!replaced.includes(m)).flatMap(m=>m.parts):o.parts;
     if(!replaced.length&&!pieces.some(visible))continue;
     ctx.fill(replaced.length?silhouette(pieces):o.silhouette,'nonzero');
     for(const m of replaced)ctx.fill(preview(m),'evenodd');
     continue
   }
   const replacement=preview(o);
   for(const p of replacement?[{a:-Infinity,b:-Infinity,c:Infinity,d:Infinity,path:replacement}]:o.parts)if(visible(p)){
     ctx.fill(p.path,'evenodd');
     if(!o.admin)continue;
     ctx.save();ctx.clip(p.path,'evenodd');
     // A regional owner may extend outside this administration. Only the
     // intersection gets the occupation fill and the occupier's stripes.
     for(const region of o.regions??[]){
       ctx.fillStyle=territoryColor(region.row,selection,neighbors);
       for(const part of region.row.parts)if(visible(part)&&part.a<=p.c&&part.c>=p.a&&part.b<=p.d&&part.d>=p.b)
         ctx.fill(part.path,'evenodd')
     }
     const scale=devicePixelRatio;ctx.setTransform(scale,0,0,scale,0,0);
     ctx.strokeStyle=o.admin.occupier.color||paletteFor(o.admin.occupierId);ctx.lineWidth=2.6;ctx.beginPath();
     for(let i=0;i<W+H;i+=9*Math.SQRT2){ctx.moveTo(i,0);ctx.lineTo(i-H,H)}
     ctx.stroke();ctx.restore();
   }
 }
 // Point-in-path coverage checks operate in the source path's coordinates.
 ctx.save();ctx.resetTransform();
 for(const item of view.edges)if(visible(item.part)&&!preview(item.owner)){
   const [,outer,inner]=strokesFor(item);
   if(outer)(item.owner.admin?dashes:parts).push(outer);
   if(inner)internal.push(inner)
 }
 if(on('overlay'))for(const item of scene(modernShapes).edges)if(visible(item.part)){
   const [,outer,inner]=strokesFor(item);
   if(outer)modern.push(outer);
   if(inner&&on('hierarchy'))modern.push(inner)
 }
 ctx.restore();
 if(on('lakes')){drawLakeLayer(width);drawCoastalLagoonWater(width)}
 ctx.strokeStyle='#14191e';ctx.lineWidth=.72/z;ctx.lineCap='butt';
 for(const path of parts)ctx.stroke(path);
 ctx.save();
 if(on('hierarchy')){
   ctx.setLineDash([3/z,2/z]);ctx.lineWidth=1.1/z;ctx.lineJoin='miter';
   for(const path of internal)ctx.stroke(path);
 }
 ctx.lineJoin='round';ctx.setLineDash([5/z,4/z]);ctx.lineWidth=1.25/z;
 for(const path of dashes)ctx.stroke(path);ctx.restore();
 drawPhoto();
  if(on('overlay')){ctx.strokeStyle='#1964cf';ctx.lineWidth=1.3/z;ctx.setLineDash([5/z,3/z]);for(const path of modern)ctx.stroke(path);ctx.setLineDash([])}
  if(comparing()){
   ctx.strokeStyle='#8c4eb1';ctx.lineWidth=1.25/z;ctx.setLineDash([5/z,3/z]);
   const same=new Set(rows.map(o=>o.parts));
   for(const o of shown(referenceActive))if(!same.has(o.parts)&&!(deltaReport&&o.id===picked))for(const p of o.parts)if(visible(p))ctx.stroke(p.outline??p.path);
   if(deltaReport)ctx.stroke(deltaReport.outline);
   ctx.setLineDash([]);
  }
 ctx.restore()
}
// Hit regions belong to the last painted frame, in CSS pixels.
const reviewPins=[];
let plainMap=false;
function drawPins(){
 reviewPins.length=0;
 if(plainMap||edit||loading||!picked||pinch||(!findings.length&&!deltaReport))return;
 // A marker hidden behind a panel must not crowd out a visible one.
 const view=mapWindow(),left=(W-view.w)/2+view.dx,top=(H-view.h)/2+view.dy;
 const right=left+view.w,bottom=top+view.h;
 ctx.save();ctx.font='bold 12px sans-serif';ctx.textAlign='center';ctx.textBaseline='middle';
 function mark(bounds,label,color,open,selected=false){
  const [a,b,c,d]=bounds,u=W/2+((a+c)/2-x)*z,v=H/2+(y-(b+d)/2)*z;
  if(!(u>=left&&u<=right&&v>=top&&v<=bottom))return;
  const radius=Math.max(12,ctx.measureText(label).width/2+5);
  const pad=radius+4;
  if(2*pad>Math.min(view.w,view.h))return;
  const px=Math.min(right-pad,Math.max(left+pad,u+24));
  const py=Math.min(bottom-pad,Math.max(top+pad,v-top<46?v+29:v-28));
  if(reviewPins.some(p=>Math.hypot(px-p.px,py-p.py)<radius+p.radius+5))return;
  ctx.lineWidth=1;ctx.strokeStyle=color;ctx.beginPath();ctx.moveTo(u,v);ctx.lineTo(px,py);ctx.stroke();
  ctx.fillStyle=color;ctx.beginPath();ctx.arc(u,v,2.4,0,2*Math.PI);ctx.fill();
  ctx.fillStyle=selected?color:'white';ctx.beginPath();ctx.arc(px,py,radius,0,2*Math.PI);
  ctx.shadowColor='#19313d46';ctx.shadowBlur=5;ctx.fill();ctx.shadowBlur=0;
  if(selected){ctx.strokeStyle='white';ctx.lineWidth=2;ctx.stroke()}
  ctx.fillStyle=selected?'white':color;ctx.fillText(label,px,py);
  reviewPins.push({px,py,radius,open})
 }
 const current=findings.findIndex(e=>selectedIssue&&resultKey(e)===resultKey(selectedIssue));
 if(current>=0)mark(findings[current].bounds,String(findings[current].number),'#096455',()=>locate(findings[current]),true);
 if(deltaReport&&comparing()&&deltaReport.index>=0){
  const index=deltaReport.index;
  if(index>=0)mark(deltaReport.locations[index].box,'Δ'+(index+1),'#744198',()=>openDelta(index));
  const start=Math.floor(Math.max(0,deltaReport.index)/30)*30;
  for(let i=start;i<Math.min(start+30,deltaReport.locations.length)&&reviewPins.length<4;i++)
   mark(deltaReport.locations[i].box,'Δ'+(i+1),'#744198',()=>openDelta(i))
 }
 for(let i=0;i<findings.length&&reviewPins.length<9;i++){
  const item=findings[i];
  if(item.kind!=='shared'&&item.kind!=='neighbor')mark(item.bounds,String(item.number),'#13685d',()=>locate(item))
 }
 ctx.restore()
}
function paintDetails(){
 ctx.save();mapTransform();
 if(deltaReport&&comparing()){paintArea(deltaReport.areas,['#239e60a0','#e05256a0']);restoreSelection.highlight()}
  if(selectedIssue?.line&&!edit){
   const [first,...rest]=selectedIssue.line;
   ctx.save();ctx.strokeStyle='#c24b25';ctx.lineWidth=3/z;ctx.beginPath();ctx.moveTo(...first);
   for(const point of rest)ctx.lineTo(...point);
   ctx.stroke();ctx.restore()
  }else if(selectedIssue?.bounds&&!selectedIssue.polygons&&!edit){const [a,b,c,d]=selectedIssue.focusBounds||selectedIssue.bounds;ctx.save();ctx.strokeStyle='#c24b25';ctx.lineWidth=2/z;ctx.setLineDash([5/z,3/z]);ctx.strokeRect(a,b,c-a,d-b);ctx.restore()}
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
 for(const o of scene(rows).folded)if(ids.has(o.id)&&!o.admin)for(const p of o.parts){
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
     old.admin===o.admin&&old.regions===o.regions&&old.nominalColor===o.nominalColor
 })
}
function paintSelection(rows,dp,resized){
 const lakes=on('lakes'),overlay=on('overlay'),children=on('hierarchy');
 const key=[x,y,z,H,dp,lakes,overlay&&modernShapes,children];
 const offset=baseMap&&(baseMap.width-W)*dp/2;
 const reusable=baseMap&&key.every((v,i)=>v===baseMap.key[i])&&sameTerritories(baseMap.rows,rows)&&
   (offset===0||(offset>0&&Number.isInteger(offset)&&baseMap.croppable));
 const marks=[W,cat?.rev,date,plainMap,picked,report,selectedIssue,findings,scopedResult?.issueAreaPaths?.length?scopedResult.issueAreaPaths:null,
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
   const key=edit?hash+'@'+edit[2]:hash;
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
 const res=await fetch('/'+url,q?{method:'POST',headers,body:JSON.stringify(q)}:{}).catch(error=>{
  throw Object.assign(error,{connectionFailed:true})
 });
 if(res.status===403)reviewToken=null;
 if(!res.ok)throw Object.assign(Error((await res.text()).slice(0,450)),{status:res.status});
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
 for(const row of rows)if(row.admin?.regionalOwners&&!c.outlineOnly){
   row.regions=row.admin.regionalOwners.filter(r=>r.validFrom<=d&&d<=r.validTo).map(r=>{
     const target=byId.get(r.territorialOwnerId);
     if(!target)throw Error('지역별 귀속 대상의 형상이 없습니다. '+r.territorialOwnerId);
     target.nominalColor=r.owner.color||paletteFor(target.id);
     return {...r,row:target}
   })
 }
 function depth(o,seen=new Set()){if(!o||seen.has(o.id))return 0;seen.add(o.id);return 1+depth(byId.get(o.parent),seen)}
 return rows.sort((a,b)=>depth(a)-depth(b));
}
// Only immutable projected paths cross a page reload. Drafts, permissions,
// dates, and generation numbers belong to this live review.
const requests=new Map();
// Keep the current display pinned. Path2D and picking both keep coordinates.
const pathBudget=(navigator.deviceMemory<=2?24:navigator.deviceMemory<=4?48:128)*1024*1024;
function pathUsage(){
 let bytes=0;
 for(const parts of cache.values())bytes+=parts.coordinateBytes;
 return bytes
}
function trimPaths(used,limit){
 let bytes=pathUsage();
 for(const [k,parts] of cache){
  if(bytes<=limit)break;
  if(!used.has(k)){cache.delete(k);bytes-=parts.coordinateBytes}
 }
}
// The shared projection store already verifies and persists these bytes.
async function fetchPaths(group,source,cache){
  const buf=await api('shapes',{ids:group,rev:source.rev},true);
  let i=0;
  for(const id of group){
   const n=new DataView(buf,i,4).getUint32(0,true);i+=4;
   if(!n||n%4||i+n>buf.byteLength)throw Error('Invalid projection length');
   cache.set(id,parse(new Float32Array(buf,i,n/4)));
   i+=n;
  }
  if(i!==buf.byteLength)throw Error('Unexpected projection bytes');
}
async function loadShapes(rows,source,ready,valid){
 const generation=seq;
 valid??=()=>generation===seq;
 const flights=inflight,paths=cache,ids=[],wait=new Set();
 for(const id of new Set(rows.filter(o=>!o.draft).map(o=>o.h))){
  if(cache.has(id)){const parts=cache.get(id);cache.delete(id);cache.set(id,parts)}
  else if(flights.has(id))wait.add(flights.get(id));
  else ids.push(id);
 }
 // A newer date can join just the batches it needs. Do not queue the
 // rest of a superseded date behind one shared promise.
 const pending=Promise.all(wait);
 async function fill(){
  if(!ids.length)return;
  if(!valid()||paths!==cache)return;
  const missing=ids.filter(id=>!paths.has(id));
  if(!missing.length)return;
  if(missing.length<ids.length)ready();
  const prepared=new Set(source.prepared);
  const fast=missing.filter(id=>prepared.has(id)),slow=missing.filter(id=>!prepared.has(id));
  async function batch(group){
   const fresh=[],tasks=new Set();
   for(const id of group){
    if(paths.has(id))continue;
    if(flights.has(id))tasks.add(flights.get(id));
    else fresh.push(id)
   }
   if(fresh.length){
    const task=fetchPaths(fresh,source,paths).finally(()=>{for(const id of fresh)flights.delete(id)});
    for(const id of fresh)flights.set(id,task);
    tasks.add(task)
   }
   await Promise.all(tasks)
  }
  if(fast.length){await batch(fast);if(slow.length&&valid())ready()}
  for(let i=0;i<slow.length&&valid()&&paths===cache;i+=8){
   await batch(slow.slice(i,i+8));
   if(i+8<slow.length&&valid())ready()
  }
 }
 await Promise.all([pending,fill()]);
}
// Rank immutable paths by navigation intent, then by reuse across years.
// One idle batch at a time, with no draft replay, audit or selection changes.
let warmTimer,warmVersion=0,warming=false;
function prepareDates(hint){
 const version=++warmVersion,source=cat,day=date;
 clearTimeout(warmTimer);
 if(!source?.faceState||!source.projection)return;
 const valid=()=>version===warmVersion&&cat===source&&!loading&&!edit&&!document.hidden;
 const queue=[],wanted=new Set();
 function plan(){
  const prepared=new Set(source.prepared),scores=new Map();
  function add(h,score){
   if(!h||cache.has(h)||source.roomLayer?.index.has(h))return;
   scores.set(h,(scores.get(h)||0)+score)
  }
  const nearby=new Set([workrooms.destination(-1),workrooms.destination(1),shift(day,-1),shift(day,1)].filter(Boolean));
  const lo=shift(day,-1),hi=shift(day,1);
  for(const row of source.rows){
   if(hint){
    const h=current(row,hint);
    if(h)wanted.add(h);
    add(h,100000)
   }
   for(const d of nearby)add(current(row,d),10000);
   for(const [a,b,h] of row.geo){
    const start=first(a),end=last(b),years=Number(end.slice(0,4))-Number(start.slice(0,4));
    if(start<=hi&&end>=lo)add(h,1000);
    else if(prepared.has(h))add(h,500+Math.min(400,years));
    else if(years>=10)add(h,Math.min(400,years))
   }
  }
  const ranked=[...scores].sort((a,b)=>b[1]-a[1]);
  for(const [h] of ranked)queue.push({h,prepared:prepared.has(h)})
 }
 async function step(){
  if(!valid())return;
  if(warming){schedule(100);return}
  if(!queue.length)plan();
  if(!queue.length)return;
  if(wanted.has(queue[0].h)&&pathUsage()>=pathBudget*.9){
   const keep=new Set([...active,...referenceActive,...modernShapes].map(row=>row.h));
   for(const h of wanted)keep.add(h);
   trimPaths(keep,pathBudget*.8)
  }
  if(pathUsage()>=pathBudget*.9)return;
  const fast=queue[0].prepared,group=[];
  while(queue.length&&queue[0].prepared===fast&&group.length<(fast?24:3))group.push(queue.shift());
  warming=true;
  try{await loadShapes(group,source,()=>{},valid)}
  finally{warming=false}
  if(valid()&&queue.length)schedule(fast?16:80)
 }
 function schedule(delay){
  warmTimer=setTimeout(()=>step().catch(error=>console.warn('Date preview unavailable',error)),delay)
 }
 schedule(hint?70:350)
}
document.addEventListener('visibilitychange',()=>{if(!document.hidden&&!loading)prepareDates()});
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
  if(source.roomLayer?.index.has(row.h)){
   row.roomPreview=row.draft=true;
   row.parts=source.roomLayer.paths.get(row.h);
   continue
  }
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
 const waiting=rows.filter(o=>o.roomPreview&&!o.parts);
 if(waiting.length){
  const {id,digest,index,paths}=source.roomLayer;
  const packet=await api('rooms',{action:'preview',id,digest,indices:waiting.map(o=>index.get(o.h))});
  for(const row of waiting){
   const bytes=Uint8Array.from(atob(packet[index.get(row.h)]),ch=>ch.charCodeAt(0));
   row.parts=parse(new Float32Array(bytes.buffer));
   paths.set(row.h,row.parts)
  }
 }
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
 return !!row&&!row.roomPreview&&!loading&&displayToken===seq&&Number.isInteger(row.faceGeneration)&&
  row.faceGeneration===(cat.faceState?.generation??row.faceGeneration)&&!pinned&&!repairQueue.length;
}
function refresh(d,update=false,compareDate=referenceDate){
 if(!d||d.length!==10||edit)return Promise.resolve();
 const key=JSON.stringify([d,update,compareDate,workrooms.key(),pinned,comparisonRevision,comparing(),picked,on('overlay')]);
 if(currentRequest?.key===key)return currentRequest.task;
 const task=displayDate(d,update,compareDate).finally(()=>{
  if(currentRequest?.task===task)currentRequest=null;
 });
 currentRequest={key,task};
 return task;
}
async function displayDate(d,update,compareDate,carried){
 ++warmVersion;clearTimeout(warmTimer);
 const started=performance.now();
 ++analysis;const token=++seq;loading=true;el('tip').hidden=true;el('copy').disabled=true;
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
 const base=cat?.baseCatalog??cat;
 const input=update?.faceState?{...base,faceState:mergeFaceState(base.faceState,update.faceState),sync:update.sync}:
  update||!base?await loadCatalog(pinned,base):base;
 const c=await workrooms.project(input);
 if(token!==seq)return;
 // Detach old requests too, so a late response cannot populate a new projection.
 if(pathProjection!==c.projection){
  cache=new Map();inflight=new Map();pathProjection=c.projection;
 }
 const next=dateRows(c,d);

 const modernRows=needModern?c.rows.flatMap(f=>f.geo.filter(v=>!v[1]).map(v=>({
   id:f.id,parent:f.parents.find(p=>!p[1])?.[2],h:v[2]
 }))):[];
 draftRows(next,c,d);

 // A read-only room must not trigger a save or retry of another room's
 // pending changes. Never substitute an older published outline for them.
 const deferred=new Set(),outside=new Set();
 let backgroundError='';
 if(c.roomLayer&&roomIds.has(selected)&&next.some(o=>o.roomPreview)){
  const required=new Set(roomIds);
  for(const row of next)for(const region of row.regions??[])required.add(region.row.id);
  for(const row of next)if(row.draft&&!row.parts&&!required.has(row.id)){
   if(row.waiting)deferred.add(row);
   else outside.add(row)
  }
 }
 const groups=[[next,c,d]];

 const rc=multi&&selectedRev&&selectedRev!==c.rev.split(':')[0]?
  (referenceCatalog?.rev.startsWith(selectedRev+':')&&!update?referenceCatalog:await loadCatalog(selectedRev,referenceCatalog?.baseCatalog??referenceCatalog)):c;
 if(token!==seq)return;
 const before=multi?dateRows({rows:rc.rows.filter(o=>o.id===selected),outlineOnly:true},ref):[];
 if(before.length){draftRows(before,rc,ref);groups.push([before,rc,ref])}
 const all=[...next,...before];
 function publish(final=false){
  if(token!==seq||edit)return;
  for(const row of all)if(!row.draft)row.parts=cache.get(row.h);
  const pending=all.filter(o=>!o.parts&&!deferred.has(o));
  if(final&&pending.length)throw Error('표시 형상이 누락되었습니다.');
  if(!final&&!pending.length&&presented)return;
  if(!final&&!all.some(o=>o.parts)&&!cat)return;
  if(c!==cat)syncLabel(c.sync);
  const ready=rows=>rows.filter(o=>o.parts&&!o.regions?.some(r=>!r.row.parts));
  active=ready(next);referenceActive=ready(before);
  referenceDate=ref;referenceCatalog=rc;
  cat=c;date=d;displayToken=token;
  modernShapes=modernRows.filter(o=>cache.has(o.h)).map(o=>({...o,parts:cache.get(o.h)}));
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
 const needsCarry=row=>row.waiting&&!deferred.has(row);
 const waiting=groups.filter(([rows])=>rows.some(needsCarry));
 if(waiting.length){
  // Room outlines belong to the verified attachment and do not depend on
  // pending edits in other regions. Publish them before retrying a carry.
  if(c.roomLayer){
   await Promise.all(groups.map(([rows,source,day])=>loadDrafts(rows.filter(o=>o.roomPreview),source,day)));
   if(token!==seq)return;
   partial();
  }
  const key=JSON.stringify(waiting.map(([,source])=>[source.rev,source.faceState.pendingKey]));
  if(key===carried)throw Error('편집 반영 대기 중');
  await Promise.all([
   ...waiting.map(([rows,source,day])=>api('faces',{rev:source.rev,date:day,ids:rows.filter(needsCarry).map(row=>row.id)})),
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
  await loadDrafts(rows.filter(o=>o.id!==selected&&!deferred.has(o)&&!outside.has(o)),source,day);
  if(!source.faceState)await loadShapes(rows,source,partial);
  else if(rows.some(o=>o.draft))partial();
 })());
 if(outside.size)jobs.push(loadDrafts([...outside],c,d).catch(error=>{
  if(error.status!==409)throw error;
  backgroundError=error.message;
  for(const row of outside)deferred.add(row)
 }));
 jobs.push(loadShapes([...next,...modernRows],c,partial).then(partial));
 if(before.length)jobs.push(loadShapes(before,rc,partial).then(partial));
 await Promise.all(jobs);
 if(token!==seq)return;
 if(edit){displayToken=0;return}
 loading=false;
 publish(true);
 const used=new Set([...all,...modernRows].map(o=>o.h));
 trimPaths(used,pathBudget);
 const names=[...deferred].map(row=>row.name);
 txt('msg',names.length?'작업장 밖 편집 반영 대기 · '+names.slice(0,3).join(', ')+(names.length>3?' 외 '+(names.length-3)+'곳':'')+(backgroundError?' · '+backgroundError:''):'');
 const row=active.find(o=>o.id===picked);
 el('begin').disabled=!editable(row);el('face-begin').hidden=!editable(row);
 el('edit-toggle').disabled=!!pinned||!!row?.roomPreview||!picked;
 if(scopedResult)renderResults();
 prepareDates();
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
let scopedResult,showAllResults=false,resultFilter='';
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
 el('inspection').append(root);
 const advice=addText(root,'div','');advice.className='advice';
 const more=addText(root,'details','');
 addText(more,'summary','근거 및 다른 조치');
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
   const cancel=addText(advice,'button','취소');
   cancel.setAttribute('aria-pressed','true');
   cancel.onclick=()=>removeRepair(queued)
 }else if(entry.kind==='collapsed-component'&&entry.issueNumber&&canRepair){
   addText(advice,'strong','왕복 잔선 제거');
   const button=addText(advice,'button','담기');button.className='accent';
   button.onclick=()=>queueRepair(entry,picked,'collapsed-component');
 }
 if(!queued&&(entry.kind==='overlap'||entry.kind==='gap')&&entry.issueNumber&&!entry.reason&&canRepair){
   const fill=entry.kind==='gap',buttons=new Map();
   advice.append(more);
   const hint=more.firstElementChild;
   hint.textContent='수정 방향 확인 중…';
   const accept=addText(advice,'button','담기');accept.className='accent';accept.disabled=true;
   const choices=addText(more,'div','');choices.className='choices';
   function choose(target){
    entry.target=target;hint.textContent=buttons.get(target).textContent;
    for(const [id,button] of buttons)button.setAttribute('aria-pressed',id===target);
    accept.disabled=false
   }
   accept.onclick=()=>queueRepair(entry,entry.target,fill?'fill':'subtract');
   for(const target of fill?entry.owners:[picked,entry.peer]){
     if(!active.some(o=>o.id===target))continue;
     const button=addText(choices,'button',entityName(target)+(fill?'에 틈 메우기':'에서 겹침 제거'));
     buttons.set(target,button);button.onclick=()=>{choose(target);more.open=false}
   }
   if(buttons.has(entry.target))choose(entry.target);else delete entry.target;
   const query={rev:cat.rev,generation:cat.faceState?.generation,date,id:picked,mode:'repair-recommendation',kind:entry.kind,peer:entry.peer,issueNumber:entry.issueNumber};
   // Give rapid navigation priority over an automatic recommendation.
   const request=()=>{
    if(!root.isConnected||edit)return;
    repairRecommendation(query).then(result=>{
     if(!root.isConnected||date!==query.date||picked!==query.id||cat.rev!==query.rev||cat.faceState?.generation!==query.generation)return;
     const target=result.recommended,button=buttons.get(target);
     if(button){
       if(!entry.target)choose(target);
       const match=result.scores.find(s=>s.id===target);
       addText(more,'small',entityName(target)+' 기준으로 현대 공유 국경과 일치하는 구간이 '+match.addedMetres.toLocaleString('ko-KR',{maximumFractionDigits:3})+'m 늘어납니다.');
     }else{
       if(!entry.target)hint.textContent='추천 보류 · 귀속 확인';
       if(result.coordinateMatch&&result.blocked)addText(more,'small',entityName(result.coordinateMatch)+' · '+result.blocked)
     }
    }).catch(error=>{
      if(!root.isConnected)return;
      if(!entry.target)hint.textContent='추천 보류';
      addText(more,'small',error.message)
    })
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
 if(more.children.length===1)more.remove();
 else if(queued&&advice.querySelector('strong')){
   more.firstElementChild.textContent=advice.querySelector('strong').textContent;
   advice.querySelector('strong').replaceWith(more)
 }
}
function reveal(list,b){
 const item=b.getBoundingClientRect(),area=list.getBoundingClientRect();
 if(item.top<area.top)list.scrollTop+=item.top-area.top;
 else if(item.bottom>area.bottom)list.scrollTop+=item.bottom-area.bottom
}
function locate(entry,move=true){
 if(move&&deltaReport?.index>=0){
  deltaReport.index=-1;restoreSelection.update();renderDeltas()
 }
 selectedIssue=entry;
 for(const [i,b] of el('finding').querySelectorAll('.result-row').entries())b.setAttribute('aria-pressed',String(findings[i]===entry));
 if(move){
   fitBox(entry.bounds);
   if(entry.focusRadius>0&&entry.focusRadius*z<4){
     centerView(...entry.focusPoint,Math.min(2000000,40/entry.focusRadius))
   }
 }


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
const resultTypes={overlap:'겹침',gap:'틈',shared:'공유선',neighbor:'인접','collapsed-component':'왕복선','exact-boundary':'정밀 좌표'};
function renderFilter(q,issues){
 const menu=el('filter-menu'),summary=el('summary-stats');
 menu.replaceChildren();summary.replaceChildren();
 const counts=new Map();
 for(const e of issues){
  const kind=resultTypes[e.kind]||'기타';
  counts.set(kind,(counts.get(kind)||0)+1)
 }
 if(!counts.has(resultFilter))resultFilter='';
 function option(label,count,all=false,filter=''){
  const b=addText(menu,'button',label);
  if(count!=null)addText(b,'span',count+'건');
  b.setAttribute('aria-pressed',showAllResults===all&&resultFilter===filter);
  b.onclick=()=>{
   menu.hidePopover();showAllResults=all;resultFilter=filter;
   selectedIssue=null;el('finding').scrollTop=0;
   renderResults()
  }
 }
 option('모든 오류',issues.length);
 for(const [label,n] of counts)option(label,n,false,label);
 option('전체 결과',null,true);
 summary.textContent=showAllResults?'전체 결과':resultFilter||'오류';
 if(!showAllResults)addText(summary,'strong',(resultFilter?counts.get(resultFilter):issues.length)+'건');
 summary.title='예외 '+q.exceptions.length+'건 · 공유 국경 '+q.arcs.length+'개 · 인접 객체 '+q.neighbors.length+'개'
}
function renderResults(){
 const q=scopedResult;if(!q)return;
 const box=el('finding'),scroll=box.scrollTop;
 const anchor=box.querySelector('[aria-pressed=true]')?.getBoundingClientRect().top;
 el('finding-detail')?.remove();box.replaceChildren();
 const groups=new Map();
 for(const raw of [...q.issues,...(showAllResults?q.exceptions.map(e=>({...e,exception:true,label:'예외 · '+e.label})):[])]){
   if(!raw.bounds)continue;
   const entry={...raw,...describeDiagnostic(raw.label)};
   const k=JSON.stringify([entry.kind||'issue',entry.peer,entry.bounds,entry.issueNumber,entry.exactEdges]);
   if(groups.has(k)){
     const group=groups.get(k);group.label+=' · '+entry.label;
     if(entry.explanation)group.explanation=[group.explanation,entry.explanation].filter(Boolean).join(' ');
   }else groups.set(k,entry);
 }
 const items=[...groups.values()];
 const issues=items.filter(e=>!e.exception);
 renderFilter(q,issues);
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
 items.forEach((entry,i)=>{entry.number=i+1});
 findings=resultFilter?items.filter(e=>(resultTypes[e.kind]||'기타')===resultFilter):items;
 bulkActions(q);
 el('result-filters').hidden=q.partial&&!items.length;
 el('step').hidden=findings.length<2;
 const previous=selectedIssue&&findings.find(e=>resultKey(e)===resultKey(selectedIssue));
 for(const entry of findings){
   const b=addText(box,'button','');b.className=queuedRepair(entry)?'result-row queued':'result-row';
   b.setAttribute('aria-pressed','false');addText(b,'span',String(entry.number)).className='pin';
   const kind=entry.kind==='exact-boundary'?null:resultTypes[entry.kind];
   const name=entry.peer?entityName(entry.peer):entry.owners?.filter(id=>id!==picked).map(entityName).join(' · ');
   if(kind)addText(b,'span',entry.exception?'예외':kind).className='kind '+entry.kind;
   const label=kind?name||(entry.kind==='collapsed-component'?entityName(picked):entry.label):[entry.label,name].filter(Boolean).join(' · ');
   addText(b,'span',label).className='result-label';b.title=entry.label+(name?' · '+name:'');
   if(entry.meters!=null)addText(b,'small',entry.meters>=1000?(entry.meters/1000).toFixed(2)+' km':entry.meters.toFixed(2)+' m');
   if(entry.km2!=null)addText(b,'small',areaLabel(entry.km2*1e6));
   b.onclick=()=>locate(entry)
 }
 if(previous){const focus=selectedIssue.focusBounds;locate(previous,false);if(focus)selectedIssue={...previous,focusBounds:focus}}
 else if(findings.length)locate(findings[0],false);
 else{selectedIssue=null;el('step').hidden=true}
 if(!findings.length&&!q.partial)addText(box,'small','오류 없음');
 box.scrollTop=scroll;
 if(previous){
  const selected=box.querySelector('[aria-pressed=true]');
  if(anchor!=null)box.scrollTop+=selected.getBoundingClientRect().top-anchor;
  reveal(box,selected)
 }
 repaint()
}
function showScoped(q){
 scopedResult=q;
 q.issueAreaPaths=q.issues.filter(e=>(e.kind==='overlap'||e.kind==='gap')&&e.polygons).map(e=>{
   const path=new Path2D();
   for(const polygon of e.polygons)for(const ring of polygon){
     path.moveTo(...ring[0]);for(const point of ring.slice(1))path.lineTo(...point);path.closePath()
   }
   return {key:resultKey(e),path}
 });
 txt('review-status','');
 if(selectedIssue?.kind==='shared'||selectedIssue?.kind==='neighbor')showAllResults=true;
 renderResults()
}
function resetInspection(){
 for(const menu of document.querySelectorAll('article :popover-open,#delta-menu:popover-open'))menu.hidePopover();
 clearTimeout(inspectionTimer);
 findings=[];scopedResult=report=deltaReport=null;
 for(const item of ['step','bulk-actions','result-filters','restore-start','restore-controls'])el(item).hidden=true;
 el('finding-detail')?.remove();el('finding').replaceChildren();el('finding').hidden=false;
 el('delta-list').replaceChildren();txt('delta-count','');el('jump-deltas').disabled=true;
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
 if(id!==picked){initialFocus='';resultFilter='';showAllResults=false;selectedIssue=null;el('finding').scrollTop=0}
 if(id&&id!==picked&&autoCompare&&!pinned&&adjacentPeriodFor(id,-1)){
  picked=id;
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
  picked='';selectedIssue=null;workrooms.show();el('detail').hidden=true;document.querySelector('article').hidden=true;
  return compareMode('')
 }
 resetInspection();
 picked=id;
 const token=++analysis;
 const f=cat?.rows.find(o=>o.id===id)||referenceCatalog?.rows.find(o=>o.id===id),o=active.find(o=>o.id===id);
 if(!pinned&&o?.parent)el('hierarchy').checked=true;
 el('face-begin').hidden=!editable(o);
 el('begin').disabled=!editable(o);el('edit-toggle').disabled=!!pinned||!!o?.roomPreview||!id||loading;
 document.querySelector('article').hidden=!f;el('detail').hidden=!f;
 workrooms.show();
 if(o&&initialFocus===id){initialFocus='';focus()}
 if(f){
  txt('name',describe(f,date));
  const parent=cat.rows.find(g=>g.id===o?.parent);
  txt('meta',!o?'이 날짜에 형상 없음':o.regions?.length?'지역별 귀속 · '+o.regions.map(r=>r.owner.name).join(', ')+' / 나머지 · '+o.admin.owner.name:parent?'상위 '+describe(parent,date):'');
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
 if(o?.roomPreview){
  const group=cat.roomLayer.data.definitions.find(f=>f.id===id)?.sampleGroup;
  txt('review-status',group?group+' 검수안 · 경계와 전환일 추정 포함':'작업장 검수안 · 읽기 전용')
 }
 else if(o?.draft)txt('review-status','편집판 · 원본 검수 결과와 분리됨');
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
 const delay=Math.max(0,(visited.has(key)||inspections.has(key)?160:280)-(performance.now()-started));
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
   await new Promise(resolve=>setTimeout(resolve,145));
   if(token!==analysis)return;
   const data=await api('difference',{rev:cat.rev,date,before:referenceDate,id,referenceRevision:referenceCatalog.rev.split(':')[0]});
   if(token!==analysis)return;
   r=prepareDifference(data);
   comparisonPaths.set(key,r);
   if(comparisonPaths.size>6)comparisonPaths.delete(comparisonPaths.keys().next().value)
  }
  const {locations}=r;
  deltaReport={...r,index:-1};
  el('jump-deltas').disabled=!locations.length;
  restoreSelection.reset(locations);
  txt('delta-count','증감 '+locations.length+'곳');
  const summary=el('compare-summary');summary.replaceChildren();
  for(const [name,n,css] of [['증가',r.gained,'delta-gain'],['감소',r.lost,'delta-loss']]){
    const stat=addText(summary,'div','');stat.className='delta-stat '+css;
    stat.setAttribute('aria-label',name);addText(stat,'span',(n?(css==='delta-gain'?'+':'−'):'')+areaLabel(n*1e6))
  }
  repaint();
 }catch(e){if(token===analysis)txt('compare-summary','변화 비교 실패 · '+e.message)}
}
function point(e){return [x+(e.offsetX-W/2)/z,y-(e.offsetY-H/2)/z]}
function hit(a,b,rows=active){
 const covers=o=>o.parts.some(p=>a>=p.a&&a<=p.c&&b>=p.b&&b<=p.d&&ctx.isPointInPath(p.path,a*devicePixelRatio,b*devicePixelRatio,'evenodd'));
 const o=shown(rows).findLast(covers);
 if(!o?.regions?.length)return o;
 const region=o.regions.find(r=>covers(r.row));
 return {...o,name:o.name+' · '+(region?.owner??o.admin.owner).name,regionalId:region?.territorialOwnerId}
}
cv.onwheel=e=>{e.preventDefault();zoom(Math.exp(-e.deltaY*.0016),e.offsetX-W/2,e.offsetY-H/2)};
const touchPoints=new Map();
let pinch=null;
function touchPosition(e){return [e.offsetX,e.offsetY]}
function pinchGeometry(){
 const [a,b]=[...touchPoints.values()];
 return {distance:Math.hypot(a[0]-b[0],a[1]-b[1]),center:[(a[0]+b[0])/2,(a[1]+b[1])/2]}
}
let holdTimer;
function stopHold(){
 clearTimeout(holdTimer);
 if(!plainMap)return false;
 plainMap=false;lastPaint=null;repaint();return true
}
cv.onpointerdown=e=>{
 stopHold();
 cv.focus({preventScroll:true});cv.setPointerCapture(e.pointerId);el('tip').hidden=true;
 if(e.pointerType==='touch'){
   touchPoints.set(e.pointerId,touchPosition(e));
   if(touchPoints.size===2){pinch=pinchGeometry();drag=null;return}
   if(touchPoints.size>2)return
 }
 drag=[e.clientX,e.clientY,x,y];
 if(!edit&&e.button===0&&reviewPins.length)holdTimer=setTimeout(()=>{
  if(!drag||pinch||edit)return;
  plainMap=true;lastPaint=null;repaint()
 },260)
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
 if(drag){
  if(plainMap||Math.hypot(e.clientX-drag[0],e.clientY-drag[1])<4)return;
  clearTimeout(holdTimer);
  if(edit?.stage===1&&!edit.old)clearHover();x=drag[2]-(e.clientX-drag[0])/z;y=drag[3]+(e.clientY-drag[1])/z;repaint();return}
 if(edit){editHover(point(e));return}
 const [a,b]=point(e),o=hit(a,b,active),tip=el('tip');tip.hidden=!o;
 if(o){
  tip.textContent=o.name;
  tip.style.left=Math.max(4,Math.min(W-tip.offsetWidth-4,e.offsetX+14))+'px';
  tip.style.top=Math.max(4,e.offsetY-tip.offsetHeight-10)+'px'
 }

}
cv.onpointerup=e=>{
 if(stopHold()){touchPoints.delete(e.pointerId);drag=null;return}
 if(touchPoints.delete(e.pointerId)&&pinch){if(touchPoints.size<2)pinch=null;drag=null;repaint();return}
 if(drag&&Math.hypot(e.clientX-drag[0],e.clientY-drag[1])<4){
   const p=point(e);
   if(edit){if(edit.tool!=='pan'&&edit.stage<=2)editClick(p)}
   else if(!loading&&reviewPins.some(pin=>{
    if(Math.hypot(e.offsetX-pin.px,e.offsetY-pin.py)>pin.radius+3)return false;
    pin.open();return true
   })){drag=null;repaint();return}
   else {
     const target=hit(...p,active)||hit(...p,referenceActive);
     selectedIssue=null;
     select(target?.regionalId&&picked===target.id?target.regionalId:target?.id||'',true)
   }
 }
 drag=null;repaint()
};
cv.onpointercancel=e=>{stopHold();touchPoints.delete(e.pointerId);pinch=null;drag=null;repaint()};cv.onpointerleave=()=>{el('tip').hidden=true;if(edit?.stage===1&&!edit.old){clearHover();repaint()}};
el('home').onclick=home;el('focus').onclick=focus;el('clear').onclick=()=>select('');
document.addEventListener('keydown',e=>{
 if(edit||!picked||document.querySelector('dialog[open],:popover-open')||e.target.closest('input:not([type=range]),textarea,select'))return;
 if(e.key==='Escape')select('');
 else if((e.key==='ArrowDown'||e.key==='ArrowUp')&&findings.length&&e.target!==el('ticks')){
  e.preventDefault();step(e.key==='ArrowDown'?1:-1)
 }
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
 if(!cat){closeSearch();return}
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
   b.onclick=()=>chooseSearch(index).catch(fail)
 }
}
async function chooseSearch(index){
 const item=searchItems[index];if(!item||edit)return;
 closeSearch();el('pick').value='';
 return openEntity(item.row)
}
async function openEntity(f){
 const nearest=!current(f,date)&&f.geo.length?
  f.geo.map(period=>contextDay(f,period)).filter(Boolean)
   .sort((a,b)=>Math.abs(Date.parse(a)-Date.parse(date))-Math.abs(Date.parse(b)-Date.parse(date)))[0]:null;
 if(nearest){
  picked=initialFocus=f.id;selectedIssue=null;showAllResults=false;resultFilter='';
  comparisonRevision='';previousCompare=null;
  await workrooms.go(nearest);
 }else select(f.id,true)
}
el('pick').onclick=()=>{if(el('search-results').hidden)renderSearch()};
el('pick').oninput=renderSearch;el('pick').onfocus=renderSearch;
el('pick').onkeydown=e=>{
 if(e.key==='Escape'){closeSearch();el('pick').blur();e.stopPropagation();return}
 if(e.isComposing)return;
 if(!searchItems.length)return;
 if(e.key==='ArrowDown'||e.key==='ArrowUp'){
   e.preventDefault();searchIndex=(searchIndex+(e.key==='ArrowDown'?1:-1)+searchItems.length)%searchItems.length;
   for(const [i,b] of [...el('search-results').querySelectorAll('button:first-child')].entries())b.setAttribute('aria-selected',String(i===searchIndex));
   el('search-results').children[searchIndex]?.scrollIntoView({block:'nearest'})
 }else if(e.key==='Enter'){e.preventDefault();chooseSearch(Math.max(0,searchIndex)).catch(fail)}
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
  const center=button.id==='date-button';
  const alignLeft=['rooms-button','summary-stats','jump-deltas'].includes(button.id);
  const left=center?rect.left+(rect.width-width)/2:alignLeft?rect.left:rect.right-width;
  menu.style.left=Math.max(pad,Math.min(innerWidth-pad-width,left))+'px';
  menu.style.top=(height<=below||below>=above?rect.bottom+pad:rect.top-height-pad)+'px';
  menu.style.visibility='visible'
 }
 const observer=new ResizeObserver(position);
 menu.addEventListener('beforetoggle',event=>{
  if(event.newState==='open'){
   observer.observe(button);observer.observe(menu);
   window.addEventListener('resize',position);
   document.addEventListener('scroll',position,true);
   queueMicrotask(position)
  }else{
   menu.style.visibility='';observer.disconnect();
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
   }else if(!locallyQueued&&!pending&&(h.syncWarning||/^(연결|원격|갱신 실패 · 재시도 중)/.test(el('msg').textContent)))txt('msg',h.syncWarning||'');
  }
  catch(e){txt('msg',(e.connectionFailed?'연결 끊김':'갱신 실패')+' · 재시도 중 '+e.message)}
  finally{setTimeout(poll,1800)}
 }setTimeout(poll,1800)
}

function areaLabel(m){
 return m<10000?m.toLocaleString('ko-KR',{maximumFractionDigits:3})+' ㎡':(m/1e6).toLocaleString('ko-KR',{maximumFractionDigits:4})+' ㎢'
}
el('delta-menu').addEventListener('toggle',e=>{
 if(e.newState==='open'&&deltaReport)renderDeltas()
});
function renderDeltas(){
 const d=deltaReport,list=el('delta-list');
 list.replaceChildren();
 if(!d?.locations.length)return;
 txt('which',d.index<0?'증감 '+d.locations.length+'곳':(d.index+1)+' / '+d.locations.length);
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
 if(d.index>=0)reveal(list,list.querySelector('[aria-pressed=true]'))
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
 if(!n||i<0||i>=n)return;
 d.index=i;
 const a=d.locations[i];fitBox(a.box);restoreSelection.update();renderDeltas();
 txt('which',(a.kind?'감소 ':'증가 ')+(d.index+1)+' / '+n)
};
