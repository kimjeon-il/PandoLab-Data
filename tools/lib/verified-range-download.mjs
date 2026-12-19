/** The caller owns a new private handle through transfer and ZIP verification. */
import {statfsSync} from 'node:fs';
import {dirname} from 'node:path';

export function requireDownloadSpace(file,size) {
  if(!Number.isSafeInteger(size)||size<=0||size>4294967296)
    throw Error('Invalid source download size');
  if(size<1024**3)return;
  const disk=statfsSync(dirname(file));
  if(disk.bavail*disk.bsize<size+5*1024**3)
    throw Error('Insufficient space for source download and 5 GiB headroom');
}

function natural(value, label, max) {
  if (!Number.isSafeInteger(value) || value < 1 || value > max)
    throw Error('Invalid '+label);
  return value;
}
async function checkedFetch(fetcher, url, init, ms) {
  const res = await fetcher(url, { ...init, signal: AbortSignal.timeout(ms), redirect:'follow' });
  return res;
}
export async function downloadVerifiedRanges({ url, output, handle, workers = 6, chunkMiB = 64, fetcher = fetch,
  quiet = false }) {
  if (!/^https?:\/\//u.test(url) || !output || !handle) throw Error('HTTP(S) URL and --output required');
  natural(workers, 'worker count', 32);
  natural(chunkMiB, 'chunk MiB', 128);
  const headers={ 'Accept-Encoding':'identity' };
  const head=await checkedFetch(fetcher,url,{method:'HEAD',headers},30000);
  if (!head.ok || head.headers.get('accept-ranges')?.toLowerCase()!=='bytes')
    throw Error('Server does not advertise byte ranges');
  const contentLength=head.headers.get('content-length');
  const size=Number(contentLength);
  if (!contentLength || !Number.isSafeInteger(size) || size<=0) throw Error('Invalid Content-Length');
  const etag=head.headers.get('etag'), modified=head.headers.get('last-modified');
  requireDownloadSpace(output,size);
  const st=await handle.stat();
  if(st.size!==0||!st.isFile()||st.nlink!==1)throw Error('Expected a fresh isolated download');
  const chunkSize=chunkMiB*1024*1024, ranges=[];
  for(let start=0;start<size;start+=chunkSize)
    ranges.push([start,Math.min(size-1,start+chunkSize-1)]);
  let transferred=0,index=0,failed=null;
  await handle.truncate(size);
  async function worker() {
    while(index<ranges.length && !failed) {
      const [start,end]=ranges[index++];
      try {
        let lastError;
        for(let attempt=0;attempt<4;attempt++){
          try {
            const partHeaders={...headers,Range:'bytes='+start+'-'+end};
            if(etag||modified)partHeaders['If-Range']=etag||modified;
            const res=await checkedFetch(fetcher,url,{method:'GET',headers:partHeaders},90000);
            const expected='bytes '+start+'-'+end+'/'+size;
            if(res.status!==206 || res.headers.get('content-range')!==expected)
              throw Error('Bad range response: '+res.status+' '+res.headers.get('content-range'));
            if(res.headers.get('content-encoding') && res.headers.get('content-encoding')!=='identity')
              throw Error('Unexpected content-encoding in range response');
            const bytes=Buffer.from(await res.arrayBuffer());
            if(bytes.length!==end-start+1)throw Error('Short range '+start+'-'+end+': '+bytes.length);
            let written=0;
            while(written<bytes.length){
              const part=await handle.write(bytes,written,bytes.length-written,start+written);
              if(!part.bytesWritten)throw Error('Empty file write');
              written+=part.bytesWritten;
            }
            transferred+=bytes.length;
            if(!quiet)console.log('received='+transferred+' of '+size);
            lastError=null;break;
          } catch(error) {
            lastError=error;
            if(attempt===3)throw error;
          }
        }
        if(lastError)throw lastError;
      }catch(error){failed=error;return;}
    }
  }
  await Promise.all(Array.from({length:Math.min(workers,ranges.length)},()=>worker()));
  if(failed)throw failed;
  if(transferred!==size)throw Error('Downloaded byte count mismatch');
  await handle.sync();
  const tail=await checkedFetch(fetcher,url,{method:'HEAD',headers},30000);
  if(!tail.ok||tail.headers.get('content-length')!==String(size)||
     tail.headers.get('etag')!==etag||tail.headers.get('last-modified')!==modified)
    throw Error('Source changed during ranged download');
  return {size,downloaded:transferred};
}
