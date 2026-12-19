import assert from 'node:assert/strict';
import test from 'node:test';
import { buildCurrentAlignment } from '../../../tools/gis/lsib/lsib-current-alignment.mjs';

const west = { type:'Polygon', coordinates:[[[0,0],[1,0],[1,1],[0,1],[0,0]],
  [[.1,.1],[.1,.2],[.2,.2],[.2,.1],[.1,.1]]] };
const east = { type:'MultiPolygon', coordinates:[[[[1,0],[2,0],[2,1],[1,1],[1,0]]],
  [[[3,0],[4,0],[4,1],[3,1],[3,0]]]] };
const reference = [[1,0],[1.001,.5],[1,1]];
const targets = [
  { id:'west', polygonIndex:0, ringIndex:0, startIndex:1, endIndex:2 },
  { id:'east', polygonIndex:0, ringIndex:0, startIndex:3, endIndex:4 },
];

test('the same reviewed arc updates both owners while preserving the hole and separate island', () => {
  const input = { geometries:{ west,east }, targets, reference };
  const candidate = buildCurrentAlignment(input);
  assert.deepEqual(candidate.geometries.west.coordinates[0].slice(1,4),reference);
  assert.deepEqual(candidate.geometries.east.coordinates[0][0].slice(3,6),reference.toReversed());
  assert.deepEqual(candidate.geometries.west.coordinates[1],west.coordinates[1]);
  assert.deepEqual(candidate.geometries.east.coordinates[1],east.coordinates[1]);
  assert.equal(input.geometries.west.coordinates[0].length,5);
  assert.ok(candidate.distance.after.forward.maximumMetres<1e-8);
  assert.ok(candidate.distance.before.forward.p95Metres>0);
});

test('a coast correction can move the outer edge but preserves the existing hole', () => {
  const candidate = buildCurrentAlignment({ geometries:{ west }, targets:[targets[0]], reference });
  assert.deepEqual(candidate.geometries.west.coordinates[0].slice(1,4),reference);
  assert.deepEqual(candidate.geometries.west.coordinates[1],west.coordinates[1]);
});

test('inconsistent peers, wrong anchors, crossings and already aligned lines are rejected', () => {
  const geometries = { west,east };
  assert.throws(() => buildCurrentAlignment({geometries,targets,reference:[[1,0],[1,2]]}),/anchor/);
  assert.throws(() => buildCurrentAlignment({geometries,targets,reference:[[1,0],[.15,.15],[1,1]]}),/hole|valid|overlap/i);
  assert.throws(() => buildCurrentAlignment({geometries,targets,reference,replacement:[[1,0],[1,1]]}),/improv/);
  const mismatchedEast = structuredClone(east);
  mismatchedEast.coordinates[0][0].splice(4,0,[.999,.5]);
  assert.throws(() => buildCurrentAlignment({geometries:{west,east:mismatchedEast},
    targets:[targets[0],{...targets[1],endIndex:5}],reference}),/reciprocal/);
});

test('an unsplit antimeridian arc is held for explicit split geometry', () => {
  const seam = { type:'Polygon',coordinates:[[[179,0],[-179,0],[-179,1],[179,1],[179,0]]] };
  assert.throws(() => buildCurrentAlignment({ geometries:{ seam },
    targets:[{id:'seam',polygonIndex:0,ringIndex:0,startIndex:0,endIndex:1}],
    reference:[[179,0],[180,.1],[-179,0]] }),/antimeridian/);
});
