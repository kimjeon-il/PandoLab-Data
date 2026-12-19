import { createReadStream } from 'node:fs';
import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { isDeepStrictEqual as equal } from 'node:util';
import 'pando:assets/js-vendor/polygon-clipping.min.js';
import { coordinateChainHash, polygonRings } from './lsib-coordinate-audit.mjs';
import { validateLSIBCountryRepair } from './lsib-screen-native.mjs';

const fail = message => { throw Error('LSIB current alignment: ' + message); };
const parts = geometry => geometry.type === 'Polygon' ? [geometry.coordinates] : geometry.coordinates;
const metresPerDegree = 111195.08;
const stepMetres = 12.5;
const precisionMetres = .05;
const operationLimit = 25_000_000;
const requestByteLimit = 12 * 1024 * 1024;

function validateLine(line) {
  if (!Array.isArray(line) || line.length < 2 || line.length > 10000 ||
      line.some(p => !Array.isArray(p) || p.length !== 2 || !p.every(Number.isFinite) ||
        Math.abs(p[0]) > 180 || Math.abs(p[1]) >= 90)) fail('invalid bounded line');
  if (line.some((p, i) => i && Math.abs(p[0] - line[i - 1][0]) > 180))
    fail('split the antimeridian before selecting a section');
  if (new Set(line.map(p => p.join(','))).size !== line.length) fail('ambiguous or repeated line coordinates');
}

function wantedArc(geometry, target) {
  const { polygonIndex, ringIndex, startIndex, endIndex } = target;
  const ring = polygonRings(geometry).find(r => r.polygonIndex === polygonIndex && r.ringIndex === ringIndex)?.coordinates;
  if (!ring || ringIndex !== 0 || !Number.isSafeInteger(startIndex) || !Number.isSafeInteger(endIndex) ||
      startIndex < 0 || endIndex <= startIndex || endIndex >= ring.length ||
      endIndex - startIndex >= ring.length - 1 || !equal(ring[0], ring.at(-1)))
    fail('select a nonwrapping portion of an existing exterior ring');
  return ring.slice(startIndex, endIndex + 1);
}

function sqDistance([x,y], [ax,ay], [bx,by]) {
  const dx = bx - ax, dy = by - ay;
  const t = Math.min(1, Math.max(0, ((x - ax)*dx + (y - ay)*dy) / (dx*dx + dy*dy)));
  return (x - (ax+t*dx))**2 + (y - (ay+t*dy))**2;
}

function directedDistance(source, target) {
  const samples = [];
  let sampled = 0, length = 0, maximum = 0;
  function distance(point) {
    if (++sampled * (target.length - 1) > operationLimit) fail('split the section to fit the measurement budget');
    let nearest = Infinity;
    for (let i = 1; i < target.length; i++)
      nearest = Math.min(nearest,sqDistance(point,target[i-1],target[i]));
    return Math.sqrt(nearest);
  }
  for (let i = 1; i < source.length; i++) {
    const [x,y] = source[i-1], [nx,ny] = source[i], dx = nx-x, dy = ny-y;
    const segment = Math.hypot(dx,dy), count = Math.ceil(segment/stepMetres), weight = segment/count;
    length += segment;
    maximum = Math.max(maximum,distance(source[i-1]));
    for (let j = 0; j < count; j++) {
      const t = (j+.5)/count, error = distance([x+dx*t,y+dy*t]);
      samples.push({error,weight});
      maximum = Math.max(maximum,error);
    }
  }
  maximum = Math.max(maximum,distance(source.at(-1)));
  let accumulated = 0;
  const p95 = samples.sort((a,b) => a.error-b.error).find(({weight}) => (accumulated += weight) >= .95*length);
  return { p95Metres:p95.error, maximumMetres:maximum, samples:sampled };
}

function topology(before, after, targets, neighbours) {
  const clip = globalThis.polygonClipping;
  for (const {id,polygonIndex} of targets) {
    const polygons = parts(after[id]), polygon = polygons[polygonIndex];
    const [shell,...holes] = polygon;
    if (holes.some(hole => clip.difference([hole],[shell]).length))
      fail('the new exterior no longer encloses an existing hole');
    if (polygons.some((other,index) => index !== polygonIndex && clip.intersection(polygon,other).length))
      fail('the changed component overlaps an existing island');
    for (const [neighbourId,neighbour] of Object.entries(neighbours)) {
      const other = parts(neighbour);
      if (clip.xor(clip.intersection(parts(before[id]),other),clip.intersection(polygons,other)).length)
        fail('overlap with neighbour changed: ' + neighbourId);
    }
  }
  if (targets.length === 2) {
    const [a,b] = targets.map(({id}) => id);
    if (clip.intersection(parts(after[a]),parts(after[b])).length ||
        clip.xor(clip.union(parts(before[a]),parts(before[b])),clip.union(parts(after[a]),parts(after[b]))).length)
      fail('shared correction changes overlap, gaps or the joint exterior');
  }
}

/** Propose a patch for an explicitly matched reference section, with no source writes. */
export function buildCurrentAlignment({ geometries, targets, reference, replacement = reference, neighbours = {} }) {
  if (!geometries || !Array.isArray(targets) || ![1,2].includes(targets.length) ||
      new Set(targets.map(t => t.id)).size !== targets.length ||
      Object.keys(geometries).length !== targets.length ||
      targets.some(t => !Object.hasOwn(geometries,t.id))) fail('provide one coastal owner or two shared owners');
  const originals = targets.map(t => wantedArc(geometries[t.id],t));
  const old = originals[0];
  for (const line of [old,reference,replacement]) validateLine(line);
  if (targets.length === 2 && !equal(old,originals[1].toReversed())) fail('current owners must carry reciprocal arcs');
  for (const line of [reference,replacement])
    if (!equal(old[0],line[0]) || !equal(old.at(-1),line.at(-1))) fail('mismatched section anchors');
  const referenceIndices = new Map(reference.map((point,index) => [point.join(','),index]));
  const indices = replacement.map(point => referenceIndices.get(point.join(',')));
  if (indices.some((n,i) => n === undefined || (i > 0 && n <= indices[i-1])))
    fail('replacement must retain ordered vertices from the selected reference');
  const [lon,lat] = old[0];
  if ([...old,...reference].some(([x,y]) => Math.abs(x-lon)>2 || Math.abs(y-lat)>2))
    fail('split the section for a local metric comparison');
  const project = line => line.map(([x,y]) =>
    [(x-lon)*metresPerDegree*Math.cos(lat*Math.PI/180),(y-lat)*metresPerDegree]);
  const ref = project(reference);
  const distances = line => ({forward:directedDistance(project(line),ref), reverse:directedDistance(ref,project(line))});
  const before = distances(old), after = distances(replacement);
  const changes = ['forward','reverse'].map(direction => ({
    p95:before[direction].p95Metres-after[direction].p95Metres,
    maximum:before[direction].maximumMetres-after[direction].maximumMetres,
  }));
  if (changes.some(c => c.maximum < -precisionMetres || c.p95 < -precisionMetres) ||
      !changes.some(c => c.p95 > precisionMetres)) fail('bidirectional distance does not improve');
  const result = structuredClone(geometries);
  targets.forEach(({id,polygonIndex,ringIndex,startIndex,endIndex},i) => {
    const ring = parts(result[id])[polygonIndex][ringIndex];
    ring.splice(startIndex,endIndex-startIndex+1,...structuredClone(i ? replacement.toReversed() : replacement));
  });
  topology(geometries,result,targets,neighbours);
  return { geometries:result, targets:structuredClone(targets),
    hashes:{ old:coordinateChainHash(old), reference:coordinateChainHash(reference), replacement:coordinateChainHash(replacement) },
    distance:{ before,after,stepMetres,precisionMetres,projectionOrigin:[lon,lat] } };
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  if (process.argv.length !== 3) fail('provide one reviewed section request JSON');
  const input = process.argv[2] === '-' ? process.stdin : createReadStream(process.argv[2]);
  const chunks = [];
  let total = 0;
  for await (const chunk of input) {
    total += chunk.length;
    if (total > requestByteLimit) fail('split the request into bounded sections');
    chunks.push(chunk);
  }
  const request = JSON.parse(Buffer.concat(chunks,total));
  const candidate = buildCurrentAlignment(request);
  const after = candidate.geometries;
  const expectedUnion = request.targets.length === 1 ? Object.values(after)[0] : null;
  await validateLSIBCountryRepair({before:request.geometries,after,expectedUnion});
  console.log(JSON.stringify(candidate));
}
