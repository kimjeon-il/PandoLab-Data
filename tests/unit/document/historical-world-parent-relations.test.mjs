import { describe as contractSuite } from 'node:test';
import * as __country_dep0 from "node:test";
import * as __country_dep1 from "node:assert/strict";
import * as __country_dep2 from "pando:tools/build/builtin-world-compiler.mjs";
import * as __country_dep3 from "pando:tools/data/territorial-current-world.mjs";
import * as __country_dep4 from "pando:src/document/temporal.js";
import * as __country_dep5 from "node:crypto";
import * as __country_dep7 from "../../../tools/gis/borders/common/apply-post-2000-territorial-links.mjs";

// Original feature contract: historical-world-parent-relations.test.mjs
contractSuite("historical-world-parent-relations", () => {
const test = __country_dep0.default;
const assert = __country_dep1.default;
const { compileBuiltinWorldCatalog } = __country_dep2;
const { buildCurrentWorld } = __country_dep3;
const { temporalContains } = __country_dep4;






const box=(a,b)=>({type:'Polygon',coordinates:[[[a,50],[b,50],[b,51],[a,51],[a,50]]]});
function fixture(){
 const entity=(id,geometry)=>({entityId:id,entityKind:'general',names:{en:id},lifetime:{validFrom:null,validTo:null},
  parentEntityId:'',instantiation:{coverageMode:'explicit'},metadata:{},sourceInfo:{},
  geometryVersions:[{versionId:id+':baseline',validFrom:null,validTo:null,geometry}]});
 const germany=entity('source:DEU',box(0,2));
 germany.sourceInfo={featureId:'DEU',featureProperties:{name:'Germany'}};
 germany.geometryVersions=[
  {versionId:'before',validFrom:null,validTo:'1914-07-30',geometry:box(0,2)},
  {versionId:'empire',validFrom:'1914-07-31',validTo:'1914-07-31',geometry:box(0,8)},
  {versionId:'modern',validFrom:'1914-08-01',validTo:null,geometry:box(0,2)}];
 const entities=[germany,entity('source:east-prussia',box(3,5)),entity('source:west-prussia',box(5,7))];
 const view={schemaVersion:1,selections:[{entityId:'source:DEU',geometryVersionId:'modern'}],sourceInfo:{collectionMetadata:{type:'FeatureCollection'}}};
 const parentRelations=entities.slice(1).map(row=>({entityId:row.entityId,parentEntityId:'source:DEU',
  validFrom:'1914-07-31',validTo:'1914-07-31',basis:{sourceEntityId:'source:DEU',geometryVersionIds:['empire']}}));
 return {entities,view,policy:{schemaVersion:1,unknownPeerOverlap:'exclude-from-all',replacements:[],parentRelations},
  displayPolicy:{schema:'pandolab-builtin-display-policy',schemaVersion:1,revision:'synthetic-fixture',subunits:[],territoryMerges:[],sourceAttributions:{}}};
}
const compile=input=>compileBuiltinWorldCatalog({...input,currentWorld:buildCurrentWorld(input),availableSourceIds:new Set(['DEU'])});
function geometryAt(country,date){
 const binding=country.timelineRecords.geometryBindings.find(row=>temporalContains(row,date));
 return country.geometries.find(row=>row.id===binding?.geometryRef.id&&row.version===binding.geometryRef.version)?.geojson;
}

test('dated parent relations retain empire and province coordinates on one day without changing source or adjacent dates',()=>{
 const input=fixture(),before=structuredClone(input),result=compile(input),country=id=>result.countries.find(row=>row.entityId===id);
 assert.deepEqual(geometryAt(country('DEU'),'1914-07-31'),input.entities[0].geometryVersions[1].geometry);
 for(const source of input.entities.slice(1)){
  const actual=country(source.entityId);
  assert.deepEqual(geometryAt(actual,'1914-07-31'),source.geometryVersions[0].geometry);
  assert.deepEqual(actual.timelineRecords.parentRelations.map(({validFrom,validTo,parentId})=>({validFrom,validTo,parentId})),[
   {validFrom:null,validTo:'1914-07-30',parentId:''},
   {validFrom:'1914-07-31',validTo:'1914-07-31',parentId:'DEU'},
   {validFrom:'1914-08-01',validTo:null,parentId:''}]);
 }
 const baseline=compile({...input,policy:{...input.policy,parentRelations:[]}});
 for(const date of ['1914-07-30','1914-08-01','2026-11-05'])for(const actual of result.countries)
  assert.deepEqual(geometryAt(actual,date),geometryAt(baseline.countries.find(row=>row.entityId===actual.entityId),date));
 assert.deepEqual(input,before);
 assert.equal(result.coverageReport.adjustments.some(row=>row.validFrom==='1914-07-31'),false);
});

test('dated parent relations reject unknown, self, overlapping, unbounded and cyclic references',()=>{
 for(const update of [
  rule=>({...rule,parentEntityId:'source:missing'}),
  rule=>({...rule,parentEntityId:rule.entityId}),
  rule=>({...rule,validFrom:null}),
 ]){
  const input=fixture();input.policy.parentRelations=[update(input.policy.parentRelations[0])];
  assert.throws(()=>compile(input),/parent relation/i);
 }
 const overlapping=fixture();overlapping.policy.parentRelations.push({...overlapping.policy.parentRelations[0]});
 assert.throws(()=>compile(overlapping),/overlapping.*parent relation/i);
 const cyclic=fixture();cyclic.policy.parentRelations.push({...cyclic.policy.parentRelations[0],entityId:'source:DEU',parentEntityId:'source:east-prussia'});
 assert.throws(()=>compile(cyclic),/cyclic parent/i);
});


});

// Original feature contract: post-2000-territorial-links.test.mjs
contractSuite("post-2000-territorial-links", () => {
const test = __country_dep0.default;
const assert = __country_dep1.default;
const { createHash } = __country_dep5;
// Post-2000 planning is exercised on a complete independent country corpus.
const { planPost2000CountryLinks } = __country_dep7;






const hash=o=>createHash('sha256').update(JSON.stringify(o)).digest('hex');
test('transition plan reuses existing geometry and does not predate independence',()=>{
 const geometry={type:'Polygon',coordinates:[[[0,0],[1,0],[1,1],[0,0]]]};
 const source=(id,from,versionId,validTo=null)=>({
   schemaVersion:2,entityId:'source:'+id,entityKind:'general',lineageId:id.toLowerCase(),
   names:{ko:id,en:id},alternateNames:[],lifetime:{validFrom:from,validTo},
   parentEntityId:'',instantiation:{mode:'independent',countryUpdates:{}},
   geometryVersions:[{versionId,validFrom:from,validTo,geometry:structuredClone(geometry)}],
   metadata:{},sourceInfo:{},
 });
 const yugoslavia=source('yugoslavia','1918-12-01',
   'source:federal-republic-of-yugoslavia:1992-2003-r1','2003-02-04');
 yugoslavia.geometryVersions[0].validFrom='1992-04-27';
 yugoslavia.sourceInfo.geometryRecipes=[{id:'historical-country:federal-republic-of-yugoslavia:1992-2003-r1',
   validFrom:'1992-04-27',validTo:'2003-02-04'}];
 yugoslavia.sourceInfo.importProvenance={versionIds:{}};
 const sources=[yugoslavia,
   source('TLS','2002-05-20','source:TLS:2002-2026-independence-r1'),
   source('KOS','2008-02-17','source:KOS:independence-r1'),
   source('SRB','2006-06-05','source:SRB:independence-r1'),
   source('MNE','2006-06-03','source:MNE:independence-r1'),
   source('SDN','1956-01-01','source:sudan:1956-2011-r1','2011-07-08'),
   source('SDS','2011-07-09','source:SDS:2011-07-09-independence-r1')];
 const lineages=['tls','kos'].map(id=>({schemaVersion:2,lineageId:id,
   names:{ko:id},entityRefs:['source:'+(id==='tls'?'TLS':'KOS')],relations:[]}));
 const policy={schemaVersion:1,replacements:[]};
 const plan=planPost2000CountryLinks(sources,lineages,policy);
 const byId=new Map(sources.map(x=>[x.entityId,x]));
 if(plan.already){
  assert.ok(byId.has('source:untaet-east-timor'));
  assert.ok(byId.has('source:unmik-kosovo'));
  return;
 }
 const existingYugoslavia=byId.get('source:yugoslavia');
 const newYugo=plan.updated[0];
 const written=new Map([...sources,...plan.updated,...plan.created].map(row=>[row.entityId,row]));
 const reopened=JSON.parse(JSON.stringify([...written.values()]));
 const again=planPost2000CountryLinks(reopened,lineages,plan.policy);
 assert.equal(again.already,true);
 assert.deepEqual(again.created,[]);
 assert.deepEqual(again.updated,[]);
 assert.equal(reopened.find(row=>row.entityId===newYugo.entityId).geometryVersions.at(-1).versionId,
   'source:serbia-montenegro:2003-2006-r1');
 assert.equal(hash(newYugo.geometryVersions.at(-1).geometry),hash(existingYugoslavia.geometryVersions.at(-1).geometry));
 assert.equal(newYugo.geometryVersions.at(-1).validFrom,'2003-02-04');
 assert.equal(newYugo.lifetime.validTo,'2006-06-02');
 const timor=plan.created.find(x=>x.entityId==='source:untaet-east-timor');
 const kosovo=plan.created.find(x=>x.entityId==='source:unmik-kosovo');
 assert.equal(hash(timor.geometryVersions[0].geometry),hash(byId.get('source:TLS').geometryVersions[0].geometry));
 assert.equal(hash(kosovo.geometryVersions[0].geometry),hash(byId.get('source:KOS').geometryVersions[0].geometry));
 assert.deepEqual(timor.lifetime,{validFrom:'1999-10-25',validTo:'2002-05-19'});
 assert.deepEqual(kosovo.lifetime,{validFrom:'1999-06-10',validTo:'2008-02-16'});
 assert.equal(byId.get('source:TLS').lifetime.validFrom,'2002-05-20');
 assert.equal(byId.get('source:KOS').lifetime.validFrom,'2008-02-17');
 assert.equal(byId.get('source:SDN').geometryVersions[0].validTo,'2011-07-08');
 assert.equal(byId.get('source:SDS').geometryVersions[0].validFrom,'2011-07-09');
});
});
