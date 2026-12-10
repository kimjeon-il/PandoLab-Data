// Consume the staged candidate through the Viewer catalog, polygon mesh and globe picker.
import assert from 'node:assert/strict';
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';

const [baselinePath, candidatePath, catalogDirectory] = process.argv.slice(2);
const root = process.env.PANDO_CONSUMER_ROOT;
if (!root || !baselinePath || !candidatePath) throw new Error('Viewer checkout and both snapshot paths are required');
const load = name => import(pathToFileURL(resolve(root, name)).href);
const { encodeBuiltinCountries, finalizeBuiltinWorldFiles, readBuiltinCountry } =
  await load('tools/data/builtin-country-bytes.mjs');
const { resolveBuiltinWorldGeometry } = await load('src/data/builtin-world-catalog.js');
await load('src/rendering/workers/polygon-mesh-core.js');
const engine = globalThis.PandoLabPolygonMeshCore;
engine.setSharedCore(globalThis.PandoLabSphericalCore);
const { combineGlobeCountryMeshes } = await load('scripts/lib/globe-preview-assets.mjs');
const { decodeGlobeMesh } = await load('src/rendering/globe-mesh.js');
const { buildGlobeSpatialIndex } = await load('src/rendering/globe-spatial-partition.js');
const { pickGlobeSlotsCooperative } = await load('src/rendering/globe-picking.js');
const { createGlobeCamera } = await load('src/rendering/globe-camera.js');

const baseline = JSON.parse(readFileSync(baselinePath, 'utf8'));
const replacement = JSON.parse(readFileSync(candidatePath, 'utf8'));
assert.equal(replacement.revision, baseline.revision);
const owner = 'AAA', objectRef = { domain: 'territorial', id: owner };
const rows = baseline.objects.map(row => replacement.objects.find(change =>
  change.id === row.id && change.validFrom === row.validFrom && change.validTo === row.validTo) ?? row);
const dates = ({ validFrom, validTo }) => ({ validFrom, validTo });
const bindings = rows.map((row, i) => ({ id: 'binding-' + i, objectRef, geometryRef: row.geometryRef, ...dates(row) }));
const country = {
  schemaVersion: 2, entityId: owner, sourceBindings: bindings,
  identity: { id: owner, geometry: null, properties: { entityKind: 'general', metadata: {} } },
  geometries: rows.map(({ geometryRef, geometry }) => ({ ...geometryRef, geojson: geometry })),
  timelineRecords: {
    schemaVersion: 3,
    lifetimes: [{ id: 'life', objectRef, validFrom: rows[0].validFrom, validTo: null }],
    parentRelations: [{ id: 'root', objectRef, validFrom: rows[0].validFrom, validTo: null,
      parentId: '', coverageMode: 'explicit' }],
    geometryBindings: bindings, propertyBindings: [],
  },
};
const index = { schema: 'pandolab-builtin-world', schemaVersion: 2,
  geometryAssets: [], entities: [{ entityId: owner, coverage: bindings.map(dates) }] };
const files = finalizeBuiltinWorldFiles(index, encodeBuiltinCountries(index, [country], new Map()));
const read = file => files.get(file);
const catalog = JSON.parse(read('index.json'));
const compiled = readBuiltinCountry(catalog.entities[0], catalog, read);
const camera = createGlobeCamera({ center: [.03, 0], zoom: 10 }, { width: 800, height: 600 });

async function checkMonth(month, expected, probes) {
  const [active] = resolveBuiltinWorldGeometry(catalog, catalog.readIndex, month);
  assert.equal(active.owner, owner);
  assert.equal(active.asset.id, expected.geometryRef.id);
  const { geojson: geometry } = compiled.geometries.find(row => row.id === active.asset.id);
  const mesh = engine.buildPolygonMeshFeatures([{ id: owner, geometry }], { validate: true });
  const packed = combineGlobeCountryMeshes([{ id: owner, geometry: expected.geometryRef,
    vertices: mesh.positions, indices: mesh.triangleIndices, units: 1e-6 }]);
  const globe = decodeGlobeMesh(packed.buffer);
  const spatial = buildGlobeSpatialIndex(globe);
  for (const [coordinate, isLand] of probes) {
    const ray = camera.worldRay(camera.projectVisibleCoordinate(coordinate));
    assert.deepEqual(await pickGlobeSlotsCooperative(globe, spatial, ray), isLand ? [0] : []);
  }
}

const pre = baseline.objects[0], post = replacement.objects[0];
await checkMonth('1999-12', pre, [[[.023,-.010],false],[[.03,-.013],false],[[.02,.02],true]]);
await checkMonth('2000-01', post, [[[.023,-.010],true],[[.03,-.013],false],[[.02,.02],true]]);

for (const [name, bytes] of files) {
  const path = resolve(catalogDirectory, name);
  mkdirSync(dirname(path), { recursive: true });
  writeFileSync(path, bytes);
}
