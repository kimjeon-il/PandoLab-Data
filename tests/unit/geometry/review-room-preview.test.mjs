import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

test('a government without territory is visible in room notes without adding a map owner',async()=>{
 const code=readFileSync(new URL('../../../tools/gis/borders/common/workbench/rooms.js',import.meta.url),'utf8');
 const room={id:'r',ids:[],preview:{digest:'preview'}};
 const occupation=[{occupierId:'A',phase:'wartime',validFrom:'1918-03-04',validTo:'1918-06-20'}];
 const preview={periods:[['B','1918-03-04','1918-06-20']],exclude:[],names:{},definitions:[
  {id:'B',name:'Area',occupation,parents:[]},
  {id:'C',name:'Council',status:'unmapped-review',notes:'Local powers unresolved.'}
 ]};
 const fields=new Map(),labels=[];
 const field=()=>({addEventListener(){},setAttribute(){},replaceChildren(){},style:{setProperty(){}},
  classList:{toggle(){}},matches(){return false}});
 function el(id){
  if(!fields.has(id))fields.set(id,field());
  return fields.get(id)
 }
 const context=vm.createContext({
  el,addText(_parent,_tag,value){labels.push(value);return field()},
  cat:null,active:[],picked:'',pinned:false,sessionStorage:{getItem:()=>room.id,setItem(){}},
  ResizeObserver:class {observe(){}},setInterval(){},txt(){},repaint(){},entityName:id=>id,
  scene:()=>({roots:new Map()}),api:async(_path,q)=>q.action==='list'?{rooms:[room]}:preview
 });
 const rooms=vm.runInContext(code+'\nworkrooms',context);
 await rooms.load();
 const base={rows:[]};
 const catalog=await rooms.project(base);
 context.cat=catalog;
 el('rooms-menu').onbeforetoggle({newState:'open'});
 assert.ok(labels.includes('Council · 영토 미확정'));
 assert.ok(labels.includes('Local powers unresolved.'));
 assert.equal(catalog.rows.length,1);
 assert.equal(catalog.rows[0].id,'B');
 assert.deepEqual(catalog.rows[0].occupation,occupation);
 assert.equal(catalog.rows[0].parents.length,0);
 assert.equal(base.rows.length,0);
});
