import {lstatSync,readFileSync,realpathSync} from 'node:fs';
import {isAbsolute} from 'node:path';
import {containedPath,contentHash} from 'pando:tools/data/library-content.mjs';

// This file is itself bound to the DLL manifest. Only compiled Pando inputs
// participate in the native pin, independent of unrelated tool revisions.
const inputs=[
  ['src/data/native/src/losslessjson.cpp','62af873069de4eb5c71cd73abe11599039a62f83c700c66084d1161c51a7ae70'],
  ['src/data/native/include/pandolab/losslessjson.h','d97ba6d7e19dcdcf8c18354e7d6fd63421dbf2a8fff806ca750b02e584670aab'],
];

export function verifyQgisInputs(root=process.env.PANDO_CONSUMER_ROOT){
  if(!root||!isAbsolute(root))throw Error('Absolute PANDO_CONSUMER_ROOT required for QGIS');
  const base=realpathSync(root);
  for(const [name,expected] of inputs){
    const path=containedPath(base,name);
    if(!lstatSync(path).isFile()||
       contentHash(readFileSync(path,'utf8').replaceAll('\r\n','\n'))!==expected)
      throw Error('Native QGIS dependency mismatch: '+name);
  }
}
