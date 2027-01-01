import {compareTemporalKeys, normalizeTemporalInterval, temporalFollowingDay} from 'pando:viewer/src/document/temporal.js';

const key = ref => JSON.stringify([ref.id, ref.version]);
const day = (value, end) => value ? (end ? value.endKey : value.startKey) : null;
const equal = (a,b) => a === b || (a && b && compareTemporalKeys(a,b) === 0);

// Replace one complete history, preserving unchanged observations, cached
// transport bindings and any asset still used by another lake.
export function withLakeHistory(catalog, {identity, lifetime, bindings, geometries}) {
  const ref = identity.objectRef, id = ref.id;
  if (!id || ref.domain !== 'hydroBuiltin' || identity.entityKind !== 'lake' || !bindings.length)
    throw Error('Invalid lake history');
  const other = row => row.objectRef.id !== id || row.objectRef.domain !== ref.domain;
  const tr = catalog.timelineRecords;
  if (other(lifetime) || bindings.some(other)) throw Error('Mixed lake identities '+id);
  const life = normalizeTemporalInterval(lifetime.validFrom,lifetime.validTo);
  const existing = new Map(catalog.geometries.map(row=>[key(row.geometryRef),row]));
  const assets = new Map();
  for (const entry of geometries) {
    const k = key(entry.geometryRef);
    if (assets.has(k) || !entry.asset?.sha256 || !entry.land?.sha256) throw Error('Invalid lake asset '+k);
    if (existing.has(k) && JSON.stringify(existing.get(k)) !== JSON.stringify(entry))
      throw Error('Changed immutable lake version '+k);
    assets.set(k,entry);
  }
  let expected = day(life.start,false);
  // Some composite identities predate the first composite geometry. Preserve
  // the existing interval served by the constituent lakes, never extend it.
  const first = tr.geometryBindings.find(row=>!other(row));
  const originalLife = tr.lifetimes.find(row=>!other(row));
  if (!expected && originalLife?.validFrom === null && first?.validFrom &&
      first.validFrom === bindings[0].validFrom && first.geometryRef.id === bindings[0].geometryRef.id) {
    const priorAsset = existing.get(key(first.geometryRef));
    const replacements = priorAsset?.replaces ?? [];
    const coverage = replacements.filter(ref => tr.geometryBindings.some(row =>
      row.objectRef.id === ref.id && row.validFrom === null && row.validTo === null));
    if (coverage.length) expected = normalizeTemporalInterval(first.validFrom,null).start.startKey;
  }
  const referenced = new Set();
  for (const [i,binding] of bindings.entries()) {
    const interval = normalizeTemporalInterval(binding.validFrom,binding.validTo);
    if (!equal(expected,day(interval.start,false))) throw Error('Gap or overlap in lake history '+id);
    const end = day(interval.end,true);
    if (i === bindings.length-1) {
      if (!equal(end,day(life.end,true))) throw Error('Incomplete lake history '+id);
    } else {
      if (!end) throw Error('Unbounded intermediate lake interval '+id);
      expected = temporalFollowingDay(end);
    }
    const k = key(binding.geometryRef);
    if (!assets.has(k) && !existing.has(k)) throw Error('Missing lake geometry '+k);
    referenced.add(k);
  }
  if ([...assets.keys()].some(k=>!referenced.has(k))) throw Error('Unused lake geometry '+id);
  const geometryBindings = tr.geometryBindings.filter(other).concat(bindings);
  const lifetimes = tr.lifetimes.filter(other).concat(lifetime);
  for (const rows of [geometryBindings,lifetimes]) {
    const ids = new Set();
    for (const row of rows) {
      if (!row.id || ids.has(row.id)) throw Error('Duplicate lake record '+row.id);
      ids.add(row.id);
    }
  }
  const used = new Set(geometryBindings.map(row=>key(row.geometryRef)));
  const prior = new Set(tr.geometryBindings.filter(row=>!other(row)).map(row=>key(row.geometryRef)));
  for (const [k,row] of assets) existing.set(k,row);
  return {...catalog, identities:catalog.identities.filter(other).concat(identity),
    timelineRecords:{...tr,lifetimes,geometryBindings},
    geometries:[...existing].filter(([k])=>!prior.has(k)||used.has(k)).map(([,row])=>row)};
}
