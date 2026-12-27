/** Official GeoNames source inventory and evidence-gated city candidates.
 * fetch: primary cities500 then independent allCountries coverage audit.
 * build: only pinned ZIP snapshot/metadata; review: explicit human-sourced ID actions.
 * Modern population and feature codes NEVER decide historical city identity or rank.
 */
import {randomUUID} from 'node:crypto';
import {existsSync,mkdirSync,readFileSync,lstatSync,linkSync,readdirSync,
  unlinkSync,statSync,writeFileSync,promises as fs} from 'node:fs';
import {dirname,join,resolve} from 'node:path';
import {Readable,Transform} from 'node:stream';
import {pipeline} from 'node:stream/promises';
import {fileURLToPath} from 'node:url';
import {downloadVerifiedRanges,requireDownloadSpace} from "../lib/verified-range-download.mjs";
import {verifyZip} from "pando:tools/lib/geonames-zip.mjs";
import {BASE_URL,LICENSE,POLICY,DETAIL_COUNTRIES,
  fileHash,parseRow,candidate,scanPrimary,scanSupplement,validateCandidates,
  summarize,auditKept,largest} from "pando:tools/lib/geonames-policy.mjs";
import {review} from "../lib/geonames-review.mjs";

export {BASE_URL,LICENSE,POLICY,parseRow,candidate,scanPrimary,scanSupplement,
  validateCandidates,summarize,auditKept,largest,review};
const ROOT=process.env.PANDO_CONSUMER_ROOT;
const CACHE=fileURLToPath(new URL('../../.pando-cache/places',import.meta.url));
const readJson=path=>JSON.parse(readFileSync(path,'utf8'));
export function writeJson(path,contents){
  mkdirSync(dirname(path),{recursive:true});
  writeFileSync(path,JSON.stringify(contents,null,2)+'\n');
}
async function downloadBody(url,file,handle,fetcher) {
  const result=await fetcher(url,{headers:{'User-Agent':'PandoLab-place-data-audit/1',
    'Accept-Encoding':'identity'},signal:AbortSignal.timeout(900000)});
  if(!result.ok||!result.body)throw Error('HTTP '+result.status);
  const expected=Number(result.headers.get('content-length')||0),
    updated=result.headers.get('last-modified'),etag=result.headers.get('etag');
  requireDownloadSpace(file,expected||4294967296);
  let count=0;
  const counter=new Transform({transform(chunk,encoding,callback){
    count+=chunk.length;
    if(count>4294967296)return callback(Error('Official ZIP exceeds approved maximum size'));
    callback(null,chunk);
  }});
  await pipeline(Readable.fromWeb(result.body),counter,handle.createWriteStream());
  if(expected&&count!==expected)throw Error('short transfer '+count+' != '+expected);
  return {expected,total:count,lastModified:updated,etag,resolvedUrl:result.url};
}
async function inspectHead(url,fetcher){
  const res=await fetcher(url,{method:'HEAD',headers:{'Accept-Encoding':'identity'},
    signal:AbortSignal.timeout(30000)});
  if(!res.ok)throw Error('HEAD HTTP '+res.status);
  const contentLength=res.headers.get('content-length');
  if(!contentLength||!Number.isSafeInteger(Number(contentLength))||Number(contentLength)<=0)
    throw Error('Missing verified Content-Length');
  return {size:Number(contentLength),lastModified:res.headers.get('last-modified'),
    etag:res.headers.get('etag'),resolvedUrl:res.url};
}
function checkDirectory(cache){
  for(let p=resolve(cache);;p=dirname(p)){
    const s=lstatSync(p,{throwIfNoEntry:false});
    if(s&&(!s.isDirectory()||s.isSymbolicLink()))throw Error('Linked download directory: '+p);
    if(p===dirname(p))break;
  }
}
function fileId(path){
  const s=lstatSync(path,{bigint:true,throwIfNoEntry:false});
  if(!s)return null;
  if(!s.isFile()||s.isSymbolicLink())throw Error('Unexpected download file: '+path);
  return s.dev+':'+s.ino+':'+s.birthtimeNs;
}
// Only clean the two files allocated by this attempt, including after a crash.
// Linking the verified pair refuses to replace a concurrent writer's result.
async function finishAttempt(cache,name,lease,owned){
  checkDirectory(cache);
  const target=join(cache,name+'.zip'),info=join(cache,name+'.source.json');
  const body=lease+'.part',metadata=lease+'.meta';
  for(const [path,id] of [[body,owned.body],[metadata,owned.metadata]]){
    const found=fileId(path);
    if(found&&found!==id)throw Error('Changed download stage preserved: '+path);
  }
  if(fileId(target)===owned.body&&fileId(info)!==owned.metadata){
    if(fileId(info))throw Error('Competing source metadata preserved: '+info);
    const data=readJson(metadata);
    if(data.sha256!==await fileHash(target)||data.member!==name+'.txt')
      throw Error('Incomplete ZIP publication preserved');
    linkSync(metadata,info);
  }
  for(const [path,id] of [[body,owned.body],[metadata,owned.metadata]]){
    if(fileId(path)===id)unlinkSync(path);
  }
  fileId(lease);
  if(JSON.stringify(readJson(lease))!==JSON.stringify(owned))throw Error('Download owner changed');
  unlinkSync(lease);
}
async function recoverAttempts(cache,name){
  for(const child of readdirSync(cache)){
    if(!child.startsWith('.'+name+'-')||!/^\.(cities500|allCountries)-[0-9a-f-]{36}\.lease$/.test(child))continue;
    const lease=join(cache,child);
    fileId(lease);
    const owner=readJson(lease);
    if(owner.schema!=='geonames-stage-v1'||!Number.isSafeInteger(owner.pid)||owner.pid<1||
       !owner.body||!owner.metadata||owner.name!==child)throw Error('Invalid GeoNames download lease');
    try{process.kill(owner.pid,0);}
    catch(error){
      if(error.code==='ESRCH'){await finishAttempt(cache,name,lease,owner);continue;}
      if(error.code!=='EPERM')throw error;
    }
    throw Error('Active GeoNames download: '+name);
  }
}
export async function fetchSource(name,cache,{fetcher=fetch,baseUrl=BASE_URL}={}){
  if(!['cities500','allCountries'].includes(name))throw Error('Unapproved GeoNames source '+name);
  checkDirectory(cache);
  mkdirSync(cache,{recursive:true});
  await recoverAttempts(cache,name);
  const target=join(cache,name+'.zip'),metadataPath=join(cache,name+'.source.json');
  if(!!fileId(target)!==!!fileId(metadataPath))throw Error('Incomplete source pair preserved: '+target);
  const url=baseUrl+name+'.zip',failures=[];
  if(existsSync(target)){
    const meta=readJson(metadataPath),found=await fileHash(target);
    if(found!==meta.sha256||meta.url!==url||meta.member!==name+'.txt'||statSync(target).size!==meta.bytes)
      throw Error(target+': cached source identity mismatch; refusing to reuse it');
    console.log(name+': using verified cache '+meta.sha256);
    return {source:name,status:'cached',failures:[]};
  }
  for(let attempt=1;attempt<=2;attempt++){
    const child='.'+name+'-'+randomUUID()+'.lease',lease=join(cache,child);
    const partial=lease+'.part',metaPath=lease+'.meta';
    const handle=await fs.open(partial,'wx+');
    let owned,bodyId,metaId;
    try{
      bodyId=fileId(partial);
      writeFileSync(metaPath,'',{flag:'wx'});
      metaId=fileId(metaPath);
      const state={schema:'geonames-stage-v1',pid:process.pid,name:child,body:bodyId,metadata:metaId};
      writeFileSync(lease,JSON.stringify(state),{flag:'wx'});
      owned=state;
      const ranged=name==='allCountries'&&attempt===1;
      let info;
      if(ranged) {
        const head=await inspectHead(url,fetcher);
        const result=await downloadVerifiedRanges({url,output:partial,handle,workers:6,chunkMiB:8,
          fetcher,quiet:true});
        const again=await inspectHead(url,fetcher);
        if(result.size!==head.size||again.size!==head.size||again.etag!==head.etag||
            again.lastModified!==head.lastModified)
          throw Error('source changed during ranged download');
        info={total:result.size,lastModified:head.lastModified,etag:head.etag,
          resolvedUrl:head.resolvedUrl};
      }else info=await downloadBody(url,partial,handle,fetcher);
      await handle.close();
      const expected=name+'.txt',member=await verifyZip(partial,expected);
      if(fileId(target)||fileId(metadataPath))
        throw Error('Concurrent verified source already exists: '+target);
      const metadata={url,resolvedUrl:info.resolvedUrl,
        downloadedAt:new Date().toISOString(),lastModified:info.lastModified,
        zipMemberTimestamp:member.timeISO,geonamesDerived:true,license:LICENSE,
        licenseUrl:'https://creativecommons.org/licenses/by/4.0/',
        bytes:statSync(partial).size,sha256:await fileHash(partial),member:expected,
        downloadMethod:ranged?'verified-http-ranges':'http-stream'};
      checkDirectory(cache);
      if(fileId(partial)!==owned.body||fileId(metaPath)!==owned.metadata||
         lstatSync(partial).nlink!==1||lstatSync(metaPath).nlink!==1)throw Error('Download changed');
      writeJson(metaPath,metadata);
      linkSync(partial,target);
      linkSync(metaPath,metadataPath);
      console.log(name+': completed '+metadata.bytes.toLocaleString('en-US')+' bytes');
      return {source:name,status:'downloaded',failures};
    }catch(error){
      failures.push({stage:'official-download',attempt,url,error:error.name+': '+error.message});
      console.error(name+': attempt '+attempt+' failed: '+error.message);
    }finally {
      await handle.close();
      if(owned)await finishAttempt(cache,name,lease,owned);
      else {
        checkDirectory(cache);
        if(bodyId&&fileId(partial)===bodyId)unlinkSync(partial);
        if(metaId&&fileId(metaPath)===metaId)unlinkSync(metaPath);
      }
    }
  }
  return {source:name,status:'failed',failures};
}
export async function fetchSources(cache=CACHE,options={}){
  const fetchOne=options.fetchSource||((name)=>fetchSource(name,cache,options));
  const primary=await fetchOne('cities500');
  writeJson(join(cache,'fetch-attempts.json'),[primary]);
  const secondary=await fetchOne('allCountries');
  const attempts=[primary,secondary];
  writeJson(join(cache,'fetch-attempts.json'),attempts);
  if(attempts.every(x=>x.status==='failed'))
    throw Error('Both official sources failed; see fetch-attempts.json before selecting a verified mirror');
  return attempts;
}
export async function build(cache=CACHE,statsPath=join(ROOT,'geography/global/places/records/geonames-statistics.json')){
  const primaryName=existsSync(join(cache,'cities500.source.json'))?'cities500':'allCountries';
  const [rows,primary]=await scanPrimary(primaryName,cache);
  validateCandidates(rows);rows.sort((a,b)=>a.geonameId-b.geonameId);
  const sources={[primaryName]:readJson(join(cache,primaryName+'.source.json'))};
  let supplement=null;
  if(primaryName!=='allCountries'&&existsSync(join(cache,'allCountries.source.json'))){
    supplement=await scanSupplement(cache,rows);
    sources.allCountries=readJson(join(cache,'allCountries.source.json'));
  }
  const byCountry=new Map();
  for(const row of rows){
    if(!byCountry.has(row.countryCode))byCountry.set(row.countryCode,[]);
    byCountry.get(row.countryCode).push(row);
  }
  const sourceCountries=new Set([...Object.keys(primary.sourceCountryRows),
    ...Object.keys(supplement?.sourceCountryRows||{})]);
  const countryCounts=Object.fromEntries([...sourceCountries].sort().map(code=>
    [code,(byCountry.get(code)||[]).length]));
  const details={};
  for(const code of DETAIL_COUNTRIES){
    const country=byCountry.get(code)||[];
    const low=country.filter(row=>row.population<POLICY.populationMinimum)
      .sort((a,b)=>a.population-b.population||a.geonameId-b.geonameId);
    const samples=new Map([...low.slice(0,6),...low.slice(-6)].map(row=>[row.geonameId,row]));
    details[code]={...summarize(country),top30:largest(country,30),
      under50kAdminSamples:[...samples.values()]};
    if(code==='KR')details[code].allRows=country;
  }
  const attempts=join(cache,'fetch-attempts.json');
  const stats={policy:POLICY,primarySource:primaryName,sources,primary,
    totals:summarize(rows),countryCounts,countryDetails:details,
    audit:auditKept(rows),supplement,fetchAttempts:existsSync(attempts)?readJson(attempts):[]};
  const candidatePath=join(cache,'candidates.ndjson');
  mkdirSync(cache,{recursive:true});
  writeFileSync(candidatePath,rows.map(row=>JSON.stringify(row)).join('\n')+(rows.length?'\n':''));
  stats.candidateArtifact={path:'candidates.ndjson',rows:rows.length,
    sha256:await fileHash(candidatePath),bytes:statSync(candidatePath).size};
  writeJson(statsPath,stats);
  console.log(primaryName+': '+primary.rawRows.toLocaleString('en-US')+' -> '+
    rows.length.toLocaleString('en-US')+' candidates; '+candidatePath);
  return stats;
}
function argsOf(argv){
  const options={};
  for(let i=0;i<argv.length;i++){
    const flag=argv[i];
    if(!['--cache','--stats','--reviews','--review-overrides'].includes(flag))
      throw Error('Unknown option '+flag);
    if(!argv[i+1]||argv[i+1].startsWith('--'))throw Error('Missing option '+flag);
    options[flag.slice(2)]=argv[++i];
  }
  return options;
}
export async function main(argv=process.argv.slice(2)){
  const command=argv[0],options=argsOf(argv.slice(1));
  if(!['fetch','build','review'].includes(command))throw Error('Expected fetch, build or review');
  const cache=options.cache||CACHE;
  if(command==='fetch')return fetchSources(cache);
  if(command==='build')return build(cache,
    options.stats||join(ROOT,'geography/global/places/records/geonames-statistics.json'));
  const reviews=options.reviews||join(ROOT,'geography/global/places/records/candidate-reviews.json');
  let overrides=options['review-overrides']||null;
  const defaultReviews=join(ROOT,'geography/global/places/records/candidate-reviews.json');
  const defaultOverride=join(ROOT,'geography/global/places/records/candidate-review-overrides.json');
  if(!overrides&&resolve(reviews)===resolve(defaultReviews)&&existsSync(defaultOverride))
    overrides=defaultOverride;
  return review(cache,reviews,
    options.stats||join(ROOT,'geography/global/places/records/candidate-review-summary.json'),overrides);
}
if(process.argv[1]&&resolve(process.argv[1])===fileURLToPath(import.meta.url)){
  main().catch(error=>{console.error('place-candidates: '+error.message);process.exitCode=1;});
}
