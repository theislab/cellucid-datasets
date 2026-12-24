import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { mkdtemp, readFile, readdir, rm, stat, symlink, unlink, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { setTimeout as delay } from 'node:timers/promises';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { gunzipSync } from 'node:zlib';

import { describeStore, readArray, readObsm } from '../scripts/anndata_store.mjs';

const REPOSITORY_ROOT = fileURLToPath(new URL('../', import.meta.url));
const ANNDATA_ROOT = path.join(REPOSITORY_ROOT, 'anndata');
/** Session format 5: the format version is part of the signature. */
const MAGIC = Buffer.from('CELLUCID_SESSION/5\n', 'utf8');
const CATALOG = JSON.parse(await readFile(path.join(ANNDATA_ROOT, 'datasets.json'), 'utf8'));

/** The camera a dataset opens with before its starting view is applied. */
const OPENING_CAMERA = Object.freeze({
  navigationMode: 'orbit',
  orbit: Object.freeze({ radius: 3, targetRadius: 3, theta: 0.7853981633974483, phi: 0.7853981633974483, target: Object.freeze([0, 0, 0]) }),
  freefly: Object.freeze({ position: Object.freeze([1.5, 2.121320343559643, 1.4999999999999998]), yaw: -2.356194490192345, pitch: -0.7853981633974484 }),
});

/** The same over a flat map, which is seen from the front. */
const FLAT_CAMERA = Object.freeze({
  ...OPENING_CAMERA,
  navigationMode: 'planar',
  freefly: Object.freeze({ position: Object.freeze([0, 0, 3]), yaw: -Math.PI / 2, pitch: 0 }),
});

/**
 * The two reviewed views a sample opens with.
 *
 * A sample whose store holds maps opens on its flat one, colored by the obs
 * field that shows what the sample is of (its cell types, the layers of its
 * tissue, its clones), which the view requires. A sample that stores no
 * embedding (a Cell Ranger file, published as 10x Genomics serves it) opens
 * to the empty view: nothing drawn, colored by nothing, requiring no field,
 * framed by the camera the viewer opens with, until an embedding is
 * computed.
 */
const mapView = field => Object.freeze({
  activeField: Object.freeze({ views: [{ source: 'obs', key: field }] }),
  requires: Object.freeze({ obs: [field], var: [] }),
});
const EMPTY_VIEW = Object.freeze({
  activeField: Object.freeze({ views: [null] }),
  requires: Object.freeze({ obs: [], var: [] }),
});

/**
 * The reviewed starting view of every sample, per dataset.
 *
 * A preset records the application's cell-order digest of its sample. A
 * view of a stored map records it over the coordinates its store holds: the
 * stored values of its default 2-D embedding, each cell named by its original
 * position (`cell-order-digest.js`). The empty view records it
 * over the cells' obs names, each named by its original position. The
 * application recomputes it from the loaded dataset and refuses a preset whose
 * digest disagrees, so this suite recomputes it too — from the store
 * (`digestStoreCellOrder`), and from the names the viewer reads out of the
 * file (`a preset of the empty view records the digest of its file's obs
 * names`) — and compares the preset's with it: that is what lets it see a
 * preset go stale. The camera is the viewer's own opening one, over a flat map
 * at the distance that holds the box every map is scaled to: Reset camera,
 * which returns to it, shows every cell of whatever map is computed next.
 *
 * `pointSize` is the size of a sample whose cells are few enough to be drawn
 * larger than the size the viewer chooses for as many; `log` is a color scale
 * by orders of magnitude, for a number few cells hold high values of.
 */
const EXPECTED = Object.freeze({
  kang: Object.freeze({ view: mapView('cell_type'), cellCount: 24_673, varCount: 18_464 }),
  suo: Object.freeze({ view: mapView('cell_type'), cellCount: 560_646, varCount: 1_800 }),
  pancreas: Object.freeze({ view: mapView('cell_type'), cellCount: 3_696, varCount: 3_753, pointSize: '36.5' }),
  maynard: Object.freeze({ view: mapView('layer'), cellCount: 3_639, varCount: 21_842 }),
  papalexi: Object.freeze({ view: mapView('target'), cellCount: 20_729, varCount: 4_017 }),
  wu: Object.freeze({ view: mapView('clone_size'), cellCount: 19_967, varCount: 19_808, log: true }),
  pbmc10k: Object.freeze({ view: EMPTY_VIEW, cellCount: 11_769, varCount: 33_538 }),
  'pbmc10k-umap': Object.freeze({ view: mapView('leiden'), cellCount: 11_769, varCount: 33_538 }),
  'pbmc5k-protein': Object.freeze({ view: EMPTY_VIEW, cellCount: 5_247, varCount: 33_538 }),
  garcia: Object.freeze({ view: mapView('cell_type'), cellCount: 219_731, varCount: 8_192 }),
  he: Object.freeze({ view: mapView('cell_type'), cellCount: 71_650, varCount: 8_192 }),
  kanemaru: Object.freeze({ view: mapView('cell_type'), cellCount: 131_636, varCount: 8_192 }),
});
/**
 * The state domains a starting view's one root holds: every domain of the
 * viewer (`cellucid/assets/js/app/actions/domains.js`) but the cells that are
 * open and the person's own layout (`STARTING_VIEW_OMITTED_DOMAINS`,
 * `published-default.js`). This is a pin, not a second definition: `every
 * preset is a starting view the viewer accepts` below reads the viewer's
 * domains and fails when the two disagree. The pin exists so this suite still
 * governs the presets when it runs alone, which is how this repository's CI
 * runs it.
 */
const STARTING_VIEW_DOMAINS = Object.freeze([
  'mapping', 'field-overlays', 'gene-sets', 'views', 'active-field', 'filters', 'colors', 'visibility',
  'highlights', 'camera', 'camera-path', 'settings', 'analysis', 'figure',
]);
/**
 * The controls that may differ from one reviewed capture to the next, because
 * they follow the dataset or its reviewed view:
 *
 * - `velocity-field`, whose option list is rebuilt from the dataset's declared
 *   vector fields (`renderFieldSelectForActiveDim()` in
 *   `cellucid/assets/js/app/ui/modules/velocity-overlay-controls.js`).
 * - `point-size`, which a sample of few cells chooses (`EXPECTED`).
 *
 * Every other control is markup the reviewed captures share, so a divergence
 * outside this set is one dataset's view having silently drifted. That
 * includes `connectivity-limit`: its slider's range follows the edges the
 * viewer loaded, but a session records the person's edge preference
 * (`data-session-preference`), the same 250,000 in every preset until someone
 * moves the slider.
 *
 * Membership means a control *may* differ, not that it must.
 */
const DIFFERING_UI_CONTROL_IDS = Object.freeze([
  'point-size',
  'velocity-field',
]);
/**
 * The control types of the viewer's control inventory a `settings` value
 * holds. Accordion sections (`details`) and the theme are the `layout`
 * domain's, which a starting view does not hold; the sidebar's pressed-button
 * groups (the selection tool) are page chrome, which the file carries beside
 * its history (`EXPECTED_CHROME`).
 */
const UI_CONTROL_TYPES = Object.freeze([
  'checkbox',
  'color',
  'number',
  'range',
  'select',
  'text',
]);
/**
 * The sliders and switches whose record may be a word instead of a value: a
 * preference nobody has chosen (`data-session-preference-unchosen`,
 * `cellucid/assets/js/app/state-serializer/README.md`). A view that records
 * the 3D lighting's or the fog's `dimension` is drawn as the dimension it shows
 * is, whatever a visitor switches it to; a number stays through every switch. `automatic`
 * is the point size the open cells want, and the level of detail and frustum
 * culling the machine that opens the view needs.
 */
const UNCHOSEN_WORDS = Object.freeze({
  'lighting-strength': 'dimension',
  'fog-density': 'dimension',
  'point-size': 'automatic',
  'hp-lod-enabled': 'automatic',
  'hp-frustum-culling': 'automatic',
});
/**
 * The page chrome every reviewed view carries outside its history
 * (`chrome`, `cellucid/assets/js/app/session/history-file.js`,
 * `assertPageChrome`): the pressed button of each pressed-button group of the
 * sidebar, `data-state-serializer-pressed-group`. The reviewed views open
 * with the annotation selection tool, the one they were reviewed in; the
 * viewer puts it back after the view is shown (`applyPageChrome`), and every
 * later gesture is interpreted in it.
 */
const EXPECTED_CHROME = Object.freeze({ pressed: Object.freeze({ 'highlight-mode': 'highlight-mode-annotation' }) });
/**
 * The documented reviewed view: its coloring (`mapView`, `EMPTY_VIEW`), no
 * background chosen, nothing filtered, recolored, hidden,
 * renamed, made, kept, highlighted, analyzed or recorded. The theme, the panels
 * and the sidebar are the person's own (`layout`), which a starting view leaves
 * alone, and the background follows the theme until the person chooses one.
 */
const EXPECTED_BACKGROUND = 'theme';
const EXPECTED_FIELD_OVERLAYS = Object.freeze({
  renamedFields: [], renamedCategories: [], deletedFields: [], userFields: [],
});
const EXPECTED_GENE_SETS = Object.freeze({ sets: [] });
const EXPECTED_NO_FILTERS = Object.freeze({ views: [[]] });
const EXPECTED_NO_COLORS = Object.freeze({ views: [[]] });
const EXPECTED_ANALYSIS = Object.freeze({ windows: [], docked: null });
/** No camera path: the path the app opens with, and its playback settings. */
const EXPECTED_CAMERA_PATH = Object.freeze({
  keyframes: [], nextIndex: 1, loopBackKeyframeId: null, autoplay: false, loopPlayback: false,
  positionMethod: 'catmull-rom', rotationMethod: 'slerp', easing: 'linear', defaultSpeed: '30',
});
/**
 * Representations a starting view enables beside the store's defaults. Every
 * one is its sample's latent space read at two columns, which the viewer does
 * not show on its own: Pancreas opens with its PCA view enabled, the first
 * two components of the 50-component PCA it measures outliers in.
 */
const EXTRA_ENABLED = Object.freeze({
  pancreas: Object.freeze([{ key: 'X_pca', columns: [0, 1] }]),
});
/**
 * The data mapping of a sample that stores no embedding, the viewer's
 * defaults for a raw count matrix: no embedding, graph or latent space, genes
 * named by the var index, `X` shown as stored.
 */
const EMPTY_VIEW_MAPPING = Object.freeze({
  kind: 'anndata',
  embeddings: { enabled: [], defaults: { '1d': null, '2d': null, '3d': null } },
  knn: null, geneNames: 'index', expression: 'X', log1p: {}, highlyVariable: null, latent: null, vectorFields: [],
});

/** The modality mapped in the empty view of a file of several feature types: its genes. */
const EMPTY_VIEW_MODALITY = Object.freeze({ 'pbmc5k-protein': 'Gene Expression' });
/**
 * The presets are one review pass: re-captured together, so a preset
 * re-captured on its own, months from the others, shows a view nobody looked
 * at beside the rest.
 */
const MAXIMUM_REVIEW_PASS_SPAN_MS = 24 * 60 * 60 * 1000;
const PRESET_DATASET_IDS = Object.freeze(Object.keys(EXPECTED));

function assertExactKeys(value, expected, label) {
  assert.ok(
    value !== null && typeof value === 'object' && !Array.isArray(value),
    `${label} must be an object`,
  );
  assert.deepEqual(Object.keys(value).sort(), [...expected].sort(), `${label} must contain exactly the current fields`);
}

function readU32(buffer, offset, label) {
  assert.ok(offset + 4 <= buffer.length, `${label} length prefix must fit inside the session`);
  return buffer.readUInt32LE(offset);
}

const SCRATCH = new Float32Array(1);
const SCRATCH_BITS = new Uint32Array(SCRATCH.buffer);

/** MurmurHash3's scrambled block `k`, mixed into `h`. */
function murmur3Block(h, k) {
  k = Math.imul(k, 0xcc9e2d51);
  k = (k << 15) | (k >>> 17);
  k = Math.imul(k, 0x1b873593);
  h ^= k;
  h = (h << 13) | (h >>> 19);
  return (Math.imul(h, 5) + 0xe6546b64) | 0;
}

/** MurmurHash3 (x86, 32-bit) of four little-endian words under `seed`. */
function murmur3Words(words, seed) {
  let h = seed;
  for (const word of words) h = murmur3Block(h, word);
  return fmix32(h ^ 16);
}

/**
 * MurmurHash3 (x86, 32-bit) of bytes under seed 0, the reference algorithm:
 * 4-byte blocks read little-endian, a tail of 1 to 3 bytes, the length mixed
 * in before the finalizer.
 */
function murmur3Bytes(bytes) {
  const whole = bytes.length & ~3;
  let h = 0;
  for (let at = 0; at < whole; at += 4) {
    h = murmur3Block(h, bytes[at] | (bytes[at + 1] << 8) | (bytes[at + 2] << 16) | (bytes[at + 3] << 24));
  }
  const tail = bytes.length & 3;
  if (tail > 0) {
    let k = bytes[whole];
    if (tail > 1) k |= bytes[whole + 1] << 8;
    if (tail > 2) k |= bytes[whole + 2] << 16;
    k = Math.imul(k, 0xcc9e2d51);
    k = (k << 15) | (k >>> 17);
    h ^= Math.imul(k, 0x1b873593);
  }
  return fmix32(h ^ bytes.length);
}

function fmix32(h) {
  h ^= h >>> 16;
  h = Math.imul(h, 0x85ebca6b);
  h ^= h >>> 13;
  h = Math.imul(h, 0xc2b2ae35);
  h ^= h >>> 16;
  return h >>> 0;
}

/**
 * `cellOrderDigest()` from `cellucid/assets/js/data/cell-order-digest.js`
 * for 2-D points, transcribed: each cell's MurmurHash3 lanes of its original
 * position, the float32 bits of its two values and a zero word where a third
 * would be, summed, then finalized with the cell count. The order of the cells
 * does not matter; which cell each row is does.
 *
 * @param {Float32Array} values - Two stored values per row
 * @param {ArrayLike<number>} originals - The original position of each row
 */
function cellOrderDigest(values, originals) {
  let low = 0;
  let high = 0;
  const cells = values.length / 2;
  for (let row = 0; row < cells; row++) {
    const words = [Number(originals[row]) >>> 0];
    for (let axis = 0; axis < 2; axis++) {
      SCRATCH[0] = values[row * 2 + axis];
      const bits = SCRATCH_BITS[0];
      words.push((bits & 0x7f800000) === 0x7f800000 && (bits & 0x007fffff) !== 0 ? 0x7fc00000 : bits);
    }
    words.push(0);
    low = (low + murmur3Words(words, 0x9e3779b1)) >>> 0;
    high = (high + murmur3Words(words, 0x85ebca6b)) >>> 0;
  }
  return finishedDigest(low, high, cells);
}

/**
 * `cellOrderNameDigest()` from `cellucid/assets/js/data/cell-order-digest.js`,
 * transcribed: each cell's MurmurHash3 lanes of its original position, the
 * MurmurHash3 of its obs name's UTF-8 bytes, and two zero words, summed, then
 * finalized with the cell count.
 *
 * @param {ArrayLike<string>} names - One obs name per row, as stored
 * @param {ArrayLike<number>} originals - The original position of each row
 */
function cellOrderNameDigest(names, originals) {
  const utf8 = new TextEncoder();
  let low = 0;
  let high = 0;
  for (let row = 0; row < names.length; row++) {
    const words = [Number(originals[row]) >>> 0, murmur3Bytes(utf8.encode(names[row])), 0, 0];
    low = (low + murmur3Words(words, 0x9e3779b1)) >>> 0;
    high = (high + murmur3Words(words, 0x85ebca6b)) >>> 0;
  }
  return finishedDigest(low, high, names.length);
}

/** A digest's two lane sums, finalized with the cell count. */
function finishedDigest(low, high, cells) {
  const first = fmix32((high ^ fmix32(cells ^ 0x297a2d39)) >>> 0);
  const second = fmix32((low ^ fmix32(cells ^ 0x2c1b3c6d)) >>> 0);
  return first.toString(16).padStart(8, '0') + second.toString(16).padStart(8, '0');
}

/**
 * The cell-order digest of one store's default 2-D embedding, as the viewer
 * takes it: the stored values, each row named by its original position
 * (`obs['cellucid_original_position']`, the store being in priority order),
 * so the digest names the cells whatever order the store keeps them in.
 */
async function digestStoreCellOrder(datasetId) {
  const storeDir = path.join(ANNDATA_ROOT, `${datasetId}.zarr`);
  const described = await describeStore(storeDir);
  const key = described.cellucid.defaults.embedding2d;
  const obsm = await readObsm(storeDir, described.metadata, key);
  const { values: original } = await readArray(storeDir, described.metadata, 'obs/cellucid_original_position');
  assert.equal(original.length, obsm.cells, `${datasetId}: one original position per cell`);
  const values = new Float32Array(obsm.cells * 2);
  for (let row = 0; row < obsm.cells; row++) {
    for (let axis = 0; axis < 2; axis++) values[row * 2 + axis] = obsm.values[row * obsm.width + axis];
  }
  return { described, key, digest: cellOrderDigest(values, original) };
}

/**
 * One control record of the `settings` value, validated the way the viewer's
 * control inventory validates it before restoring anything
 * (`validateControlRecord()`, used by `app/state/domains/settings.js`). A
 * record that fails here is one the application skips: the restore applies the
 * preset's other controls and names this one as skipped.
 */
function assertUiControlRecord(controlId, record, label) {
  assert.ok(
    controlId.length > 0 && controlId === controlId.trim(),
    `${label} id must be a stable non-empty trimmed DOM id`,
  );
  assert.ok(
    record !== null && typeof record === 'object' && !Array.isArray(record),
    `${label} must be an object`,
  );
  assert.ok(
    UI_CONTROL_TYPES.includes(record.type),
    `${label} declares the unsupported control type ${JSON.stringify(record.type)}`,
  );
  const unchosen = Object.hasOwn(UNCHOSEN_WORDS, controlId) ? UNCHOSEN_WORDS[controlId] : null;
  if (record.type === 'checkbox') {
    assertExactKeys(record, ['type', 'checked'], label);
    if (unchosen !== null && record.checked === unchosen) return;
    assert.equal(
      typeof record.checked,
      'boolean',
      `${label} checked must be a boolean`,
    );
    return;
  }
  assertExactKeys(record, ['type', 'value'], label);
  assert.equal(
    typeof record.value,
    'string',
    `${label} value must be a string`,
  );
  if (record.type === 'range' || record.type === 'number') {
    if (unchosen !== null && record.value === unchosen) return;
    assert.ok(
      record.value.length > 0 && Number.isFinite(Number(record.value)),
      `${label} value ${JSON.stringify(record.value)} must be a finite numeric `
        + 'string, which the application requires before it will move the slider',
    );
    return;
  }
  if (record.type === 'color') {
    assert.match(
      record.value,
      /^#[0-9a-f]{6}$/,
      `${label} must be an exact lowercase six-digit hex color`,
    );
  }
}

/**
 * Session format 5 as `cellucid/assets/js/app/session/history-file.js` writes
 * it, and the History v2 records it holds (`cellucid/assets/js/app/history/model.js`).
 * A starting view names no cells and no genes.
 */
const MANIFEST_KEYS = Object.freeze([
  'createdAt', 'app', 'actions', 'scope', 'datasetFingerprint', 'source', 'requires', 'chrome',
  'activeHistory', 'histories', 'chunks',
]);
const HISTORY_KEYS = Object.freeze([
  'id', 'name', 'dataset', 'createdAt', 'by', 'start', 'removed', 'rootId', 'headId', 'activeBranch',
  'mainBranch', 'paused', 'branches', 'groups', 'steps', 'turns', 'notes', 'journal', 'chats',
  'nextStep', 'nextBranch', 'nextGroup', 'nextNote', 'nextJournal',
]);
const BRANCH_KEYS = Object.freeze(['id', 'name', 'base', 'tip', 'createdAt', 'by', 'lane', 'locked', 'archived', 'notes']);
const STEP_KEYS = Object.freeze([
  'id', 'parent', 'children', 'branch', 'kind', 'type', 'params', 'v', 'code', 'label', 'by', 'at', 'until',
  'merged', 'ms', 'touches', 'before', 'after', 'reads', 'readAt', 'status', 'reason', 'outcome', 'coalesceKey',
  'replayOf', 'squashed', 'notes', 'bookmark', 'group',
]);
/** Who made a starting view's one state: the dataset opening, nobody named. */
const OPENED_BY = Object.freeze({ origin: 'startup', agent: null, model: null, host: null, person: null, turn: null });
/** What a starting view holds of its one history (`trimToPublishedDefault`, `published-default.js`). */
const STARTING_VIEW_SCOPE = Object.freeze({
  content: 'history', results: 'include', notes: false, chats: false, journal: false, times: 'exact', source: 'name',
});
const CHUNK_BASE_KEYS = Object.freeze(['id', 'kind', 'priority', 'codec', 'storedBytes', 'uncompressedBytes']);
const CHUNK_KEYS = Object.freeze({
  steps: [...CHUNK_BASE_KEYS, 'history'],
  parts: CHUNK_BASE_KEYS,
  array: [...CHUNK_BASE_KEYS, 'digest', 'encoding'],
  values: CHUNK_BASE_KEYS,
});
/** Within a priority the kinds come in this order (`history-file.js`). */
const CHUNK_KIND_ORDER = Object.freeze(['steps', 'parts', 'array', 'values']);
const SPECIAL_NUMBERS = Object.freeze({ NaN: Number.NaN, Infinity: Infinity, '-Infinity': -Infinity, '-0': -0 });
const PART_NAME = /^[0-9a-f]{64}$/;

/**
 * A value as a starting view stores it (`cellucid/assets/js/app/history/value-parts.js`):
 * JSON with each typed array as `{"$array": "<type>:<length>:<sha256>"}`, each
 * number JSON cannot hold as `{"$number": …}`, and each sub-value of at least
 * 512 characters as `{"$part": <name>}`, stored once in a `parts` chunk.
 * Arrays come back as `{array: <type>, length}`, which is all this suite
 * compares of them; the viewer's reader, where it is checked out, compares
 * the elements and each joined value against its hash.
 */
function joinSkeleton(node, parts, label, joining = new Set()) {
  if (node === null || typeof node !== 'object') return node;
  if (Array.isArray(node)) return node.map((item, index) => joinSkeleton(item, parts, `${label}[${index}]`, joining));
  if (Object.hasOwn(node, '$array')) {
    assertExactKeys(node, ['$array'], `${label} array`);
    const match = /^([A-Za-z0-9]+):(0|[1-9]\d*):[0-9a-f]{64}$/.exec(node.$array);
    assert.ok(match !== null, `${label} names an array by its digest`);
    return { array: match[1], length: Number(match[2]) };
  }
  if (Object.hasOwn(node, '$number')) {
    assertExactKeys(node, ['$number'], `${label} number`);
    assert.ok(Object.hasOwn(SPECIAL_NUMBERS, node.$number), `${label} names a number JSON cannot hold`);
    return SPECIAL_NUMBERS[node.$number];
  }
  if (Object.hasOwn(node, '$part')) {
    assertExactKeys(node, ['$part'], `${label} part`);
    assert.ok(typeof node.$part === 'string' && PART_NAME.test(node.$part), `${label} names a part by its digest`);
    assert.ok(parts.has(node.$part), `${label} names a part the file holds`);
    assert.ok(!joining.has(node.$part), `${label} names a part inside itself`);
    joining.add(node.$part);
    const joined = joinSkeleton(parts.get(node.$part), parts, label, joining);
    joining.delete(node.$part);
    return joined;
  }
  return Object.fromEntries(Object.entries(node).map(([key, child]) => [key, joinSkeleton(child, parts, `${label}.${key}`, joining)]));
}

/** The parts and arrays a skeleton names, through the parts it names. */
function namedByValues(skeletons, parts) {
  const named = { parts: new Set(), arrays: new Set() };
  const queue = [...skeletons];
  while (queue.length > 0) {
    const node = queue.pop();
    if (node === null || typeof node !== 'object') continue;
    if (Array.isArray(node)) {
      queue.push(...node);
    } else if (typeof node.$array === 'string') {
      named.arrays.add(node.$array);
    } else if (typeof node.$part === 'string') {
      if (!named.parts.has(node.$part)) queue.push(parts.get(node.$part));
      named.parts.add(node.$part);
    } else {
      queue.push(...Object.values(node));
    }
  }
  return named;
}

/**
 * Read a published starting view (session format 5, `cellucid/assets/js/app/session/history-file.js`)
 * as this suite needs it, without the viewer: its manifest, its one history
 * of one root, and each state domain's value at that root. A starting view is
 * one history of one branch and one root, every chunk eager, no source and no
 * cells, no action, no journal and no conversation (`assertPublishedDefaultProfile`,
 * `published-default.js`), and its page chrome beside its history.
 */
function decodeStartingView(buffer, label) {
  assert.equal(
    buffer.subarray(0, MAGIC.length).compare(MAGIC),
    0,
    `${label} must use the current Cellucid session signature`,
  );
  let offset = MAGIC.length;
  const manifestLength = readU32(buffer, offset, `${label} manifest`);
  offset += 4;
  assert.ok(manifestLength > 0 && offset + manifestLength <= buffer.length, `${label} manifest must fit inside the session`);
  const manifest = JSON.parse(buffer.subarray(offset, offset + manifestLength).toString('utf8'));
  offset += manifestLength;
  assert.deepEqual(Object.keys(manifest), MANIFEST_KEYS, `${label} manifest holds exactly the current fields, in order (a starting view names no cells and no genes)`);
  assert.equal(manifest.source, null, `${label} is applied to the sample it ships beside, so it records no source`);
  assert.equal(new Date(manifest.createdAt).toISOString(), manifest.createdAt, `${label} createdAt must be canonical ISO`);
  const readAt = Date.now();
  assert.ok(
    Date.parse(manifest.createdAt) <= readAt,
    `${label} was captured at ${manifest.createdAt}, ahead of the `
      + `${new Date(readAt).toISOString()} clock reading it. A capture `
      + 'timestamp records something that already happened, so this file was '
      + 'either written by a machine whose clock is wrong or edited by hand',
  );
  assertExactKeys(manifest.app, ['version', 'catalog'], `${label} app stamp`);
  assert.match(manifest.app.version, /^\d+\.\d+\.\d+$/, `${label} names the viewer version that wrote it`);
  assert.match(manifest.app.catalog, /^[0-9a-f]{64}$/, `${label} names the action catalog it was written with`);
  assert.deepEqual(manifest.actions, [], `${label} holds no step, so it stamps no action`);
  assert.deepEqual(manifest.chrome, EXPECTED_CHROME, `${label} carries the reviewed selection tool as its page chrome`);

  assert.equal(manifest.histories.length, 1, `${label} holds one history`);
  const [history] = manifest.histories;
  assert.deepEqual(Object.keys(history), HISTORY_KEYS, `${label} history holds exactly the current fields, in order`);
  assert.equal(manifest.activeHistory, history.id);
  assert.deepEqual(manifest.scope, {
    histories: [history.id], branches: [{ history: history.id, branches: [history.mainBranch] }], ...STARTING_VIEW_SCOPE,
  }, `${label} scope`);
  assert.equal(history.name, 'Starting view');
  assert.deepEqual(history.by, OPENED_BY, `${label} was made by the dataset opening`);
  assert.deepEqual(history.start, { kind: 'opened', from: null, report: null, mapping: null });
  assert.equal(history.createdAt, Date.parse(manifest.createdAt), `${label} history was made when it was captured`);
  assert.deepEqual(
    [history.headId, history.nextStep, history.removed, history.paused, history.journal],
    [history.rootId, 1, null, null, null],
    `${label} is one state, recording, with no Recently deleted: its root is its head`,
  );
  assert.deepEqual(
    [history.groups, history.turns, history.notes, history.chats],
    [[], [], [], []],
    `${label} holds no group, turn, note or conversation`,
  );
  assert.equal(history.branches.length, 1, `${label} holds one branch`);
  const [branch] = history.branches;
  assert.deepEqual(Object.keys(branch), BRANCH_KEYS, `${label} branch holds exactly the current fields, in order`);
  assert.deepEqual(
    { id: branch.id, name: branch.name, base: branch.base, tip: branch.tip, notes: branch.notes },
    { id: history.mainBranch, name: 'Main', base: null, tip: history.rootId, notes: [] },
    `${label} branch`,
  );
  assert.equal(history.activeBranch, history.mainBranch);

  const steps = [];
  const values = new Map();
  const parts = new Map();
  const arrays = new Set();
  let kindIndex = 0;
  for (const [index, meta] of manifest.chunks.entries()) {
    assert.ok(Object.hasOwn(CHUNK_KEYS, meta.kind), `${label} chunk ${index} is of a kind a starting view holds`);
    assertExactKeys(meta, CHUNK_KEYS[meta.kind], `${label} chunk ${meta.id}`);
    assert.equal(meta.priority, 'eager', `${label} chunk ${meta.id}: a starting view holds its one state only`);
    assert.ok(CHUNK_KIND_ORDER.indexOf(meta.kind) >= kindIndex, `${label} chunk ${meta.id} comes in the order of its kind`);
    kindIndex = CHUNK_KIND_ORDER.indexOf(meta.kind);
    const storedLength = readU32(buffer, offset, `${label} chunk ${meta.id}`);
    offset += 4;
    assert.equal(storedLength, meta.storedBytes, `${label} chunk ${meta.id} stored length`);
    assert.ok(offset + storedLength <= buffer.length, `${label} chunk ${meta.id} must fit inside the session`);
    const stored = buffer.subarray(offset, offset + storedLength);
    offset += storedLength;
    assert.ok(meta.codec === 'gzip' || meta.codec === 'none', `${label} chunk ${meta.id} codec`);
    const decoded = meta.codec === 'gzip' ? gunzipSync(stored) : stored;
    assert.equal(decoded.length, meta.uncompressedBytes, `${label} chunk ${meta.id} decoded length`);
    if (meta.codec === 'gzip') {
      // Kept compressed only where that saves at least a sixteenth of its bytes.
      assert.ok(meta.storedBytes * 16 <= meta.uncompressedBytes * 15, `${label} chunk ${meta.id} is compressed only for a gain`);
    }
    if (meta.kind === 'steps') {
      assert.equal(meta.id, `steps/0/${history.steps.indexOf(meta.id)}`, `${label} chunk ${meta.id} is a steps chunk its history names, in order`);
      assert.equal(meta.history, history.id);
      steps.push(...JSON.parse(decoded.toString('utf8')));
    } else if (meta.kind === 'array') {
      assert.equal(meta.id, `array/${meta.digest}`);
      assert.ok(meta.encoding === 'raw' || meta.encoding === 'cell-set', `${label} array ${meta.digest} encoding`);
      if (meta.encoding === 'raw') {
        assert.equal(
          createHash('sha256').update(decoded).digest('hex'),
          meta.digest.slice(meta.digest.lastIndexOf(':') + 1),
          `${label} array ${meta.digest} holds the bytes its digest names`,
        );
      }
      arrays.add(meta.digest);
    } else {
      const pieces = meta.kind === 'parts' ? parts : values;
      assert.equal(meta.id, `${meta.kind}/eager/${[...manifest.chunks].filter(chunk => chunk.kind === meta.kind).indexOf(meta)}`);
      for (const [name, skeleton] of Object.entries(JSON.parse(decoded.toString('utf8')))) {
        assert.ok(!pieces.has(name), `${label} holds ${meta.kind} ${name} once`);
        pieces.set(name, skeleton);
      }
    }
  }
  assert.equal(offset, buffer.length, `${label} must not contain trailing bytes`);
  assert.deepEqual(
    manifest.chunks.filter(chunk => chunk.kind === 'steps').map(chunk => chunk.id),
    history.steps,
    `${label} holds exactly the steps chunks its history names`,
  );

  assert.equal(steps.length, 1, `${label} holds one step, its root`);
  const [root] = steps;
  assert.deepEqual(Object.keys(root), STEP_KEYS, `${label} root holds exactly the current fields, in order`);
  assert.deepEqual(
    {
      id: root.id, parent: root.parent, children: root.children, branch: root.branch, kind: root.kind, type: root.type,
      params: root.params, by: root.by, touches: root.touches, before: root.before, reads: root.reads,
      status: root.status, squashed: root.squashed, notes: root.notes, bookmark: root.bookmark, group: root.group,
    },
    {
      id: history.rootId, parent: null, children: [], branch: history.mainBranch, kind: 'root', type: null,
      params: null, by: OPENED_BY, touches: [], before: {}, reads: {},
      status: 'applied', squashed: null, notes: [], bookmark: null, group: null,
    },
    `${label} root`,
  );
  // Two domains with equal values (no filters, no colors) share one.
  assert.deepEqual([...values.keys()].sort(), [...new Set(Object.values(root.after))].sort(), `${label} values (exactly the root's)`);
  const named = namedByValues([...values.values()], parts);
  assert.deepEqual([...parts.keys()].sort(), [...named.parts].sort(), `${label} holds exactly the parts its values name`);
  assert.deepEqual([...arrays].sort(), [...named.arrays].sort(), `${label} holds exactly the arrays its values name`);
  const domains = {};
  for (const [domain, hash] of Object.entries(root.after)) {
    domains[domain] = joinSkeleton(values.get(hash), parts, `${label} ${domain}`);
  }
  return { manifest, history, root, values: domains };
}

/**
 * What a starting view holds, without how its chunks were stored: a chunk's
 * gzip bytes (and so its stored length, and whether gzip gained enough to be
 * kept) depend on the zlib the writer's Node was built with, never on the
 * session. Everything else -- the manifest, the history, the root step and
 * every domain's value, arrays by the digest of their raw bytes -- is the
 * session and is compared whole.
 */
function sessionContent({ manifest, history, root, values }) {
  const { chunks, ...header } = manifest;
  return {
    header,
    chunks: chunks.map(({ storedBytes, codec, ...chunk }) => chunk),
    history,
    root,
    values,
  };
}

async function loadPublishedPreset(datasetId) {
  const entry = CATALOG.datasets.find(candidate => candidate.id === datasetId);
  assert.ok(entry?.session, `the catalog must advertise a starting view for ${datasetId}`);
  const label = `anndata/${entry.session.path}`;
  const bytes = await readFile(path.join(ANNDATA_ROOT, decodeURIComponent(entry.session.path)));
  return { bytes, entry, label, ...decodeStartingView(bytes, label) };
}

test('every catalogued sample publishes one reviewed preset', () => {
  assert.deepEqual(
    CATALOG.datasets.map(entry => entry.id).sort(),
    [...PRESET_DATASET_IDS].sort(),
    'every sample in the catalog has a reviewed starting view pinned here, and no other',
  );
});

/**
 * The fingerprint, mapping and views of a sample's view of its store's
 * default 2-D embedding: the store's own name and counts, its cell order
 * recomputed from the store, its launch default embeddings.
 */
async function assertMapView(datasetId, { label, manifest, values }) {
  const store = await digestStoreCellOrder(datasetId);
  const { defaults } = store.described.cellucid;
  const fingerprint = manifest.datasetFingerprint;
  assert.deepEqual(
    { name: fingerprint.name, cellCount: fingerprint.cellCount, varCount: fingerprint.varCount },
    { name: store.described.cellucid.name, cellCount: store.described.x.shape[0], varCount: store.described.x.shape[1] },
    `${label} must name the store it ships beside`,
  );
  assert.deepEqual(fingerprint.cellOrder, {
    embedding: { key: store.key, columns: [0, 1] },
    dimension: 2,
    digest: store.digest,
  }, `${label} must record the cell order of the store's default 2-D embedding`);

  const mapping = fingerprint.dataMapping;
  const [{ name: modality }] = store.described.modalities;
  assert.deepEqual(
    Object.keys(mapping).sort(),
    ['kind', 'embeddings', 'knn', 'geneNames', 'expression', 'log1p', 'highlyVariable', 'latent', 'vectorFields', ...(modality === '' ? [] : ['modality'])].sort(),
  );
  // A MuData opens on its first modality, its genes.
  assert.equal(mapping.modality, modality === '' ? undefined : modality);
  // No sample records `uns['log1p']` or a `highly_variable` column.
  assert.deepEqual(mapping.log1p, {});
  assert.equal(mapping.highlyVariable, null);
  assert.equal(mapping.kind, 'anndata');
  const launch = (dimension, columns) => (
    Object.hasOwn(defaults, `embedding${dimension}d`) ? { key: defaults[`embedding${dimension}d`], columns } : null
  );
  assert.deepEqual(
    mapping.embeddings.defaults,
    { '1d': launch(1, [0]), '2d': launch(2, [0, 1]), '3d': launch(3, [0, 1, 2]) },
    `${label} must be captured on the store's launch default embeddings`,
  );
  assert.equal(mapping.latent, defaults.latentKey ?? null);
  assert.deepEqual(
    mapping.embeddings.enabled.filter(ref => ref.key === defaults.latentKey),
    EXTRA_ENABLED[datasetId] ?? [],
    `${label} enables exactly the reviewed views of its latent space`,
  );
  assert.equal(mapping.knn, store.described.metadata['obsp/connectivities/.zattrs'] === undefined ? null : 'connectivities');
  assert.equal(mapping.geneNames, 'index');
  assert.equal(mapping.expression, 'X');

  assert.deepEqual(values.views, {
    layout: 'grid',
    focus: 0,
    liveHidden: false,
    camerasLinked: true,
    views: [{ embedding: { key: defaults.embedding2d, columns: [0, 1] }, followsDefault: true, centroids: { points: false, labels: false } }],
  }, `${label} shows the live view alone, on the store's default 2-D embedding`);
}

/**
 * The fingerprint, mapping and views of the empty view of a sample published
 * as its source file: the counts its build record states, the cell order over
 * the cells' obs names (recomputed from the file where the viewer reads it,
 * `a preset of the empty view records the digest of its file's obs names`),
 * the data mapping of a raw count matrix, and the live view with no embedding.
 */
async function assertEmptyView(datasetId, { label, manifest, values }) {
  const record = JSON.parse(await readFile(path.join(REPOSITORY_ROOT, 'sources', `${datasetId}.json`), 'utf8'));
  const fingerprint = manifest.datasetFingerprint;
  assert.deepEqual(
    [fingerprint.cellCount, fingerprint.varCount],
    [record.input_contract.n_cells, record.input_contract.n_genes],
    `${label} must count the cells and genes of the file it ships beside`,
  );
  assertExactKeys(fingerprint.cellOrder, ['embedding', 'dimension', 'digest'], `${label} cell order`);
  assert.deepEqual(
    [fingerprint.cellOrder.embedding, fingerprint.cellOrder.dimension],
    [null, null],
    `${label} shows no embedding the file stores, so it records its cell order on the cells' obs names`,
  );
  assert.match(fingerprint.cellOrder.digest, /^[0-9a-f]{16}$/);
  const modality = EMPTY_VIEW_MODALITY[datasetId];
  assert.deepEqual(fingerprint.dataMapping, { ...EMPTY_VIEW_MAPPING, ...(modality === undefined ? {} : { modality }) }, `${label} is captured in the data mapping of a raw count matrix`);
  assert.deepEqual(values.views, {
    layout: 'grid',
    focus: 0,
    liveHidden: false,
    camerasLinked: true,
    views: [{ embedding: null, followsDefault: true, centroids: { points: false, labels: false } }],
  }, `${label} shows the live view alone, with no embedding`);
}

for (const datasetId of PRESET_DATASET_IDS) {
  const expected = EXPECTED[datasetId];
  test(`${datasetId} preset is its reviewed starting view`, async () => {
    const preset = await loadPublishedPreset(datasetId);
    const { bytes, entry, label, manifest, values } = preset;
    assert.equal(entry.session.path, `${datasetId}.cellucid-session`);
    assert.equal(entry.session.bytes, bytes.length, `${label} length must be the catalog's`);
    const digest = createHash('sha256').update(bytes).digest('hex');
    assert.equal(digest, entry.session.sha256, `${label} must be the bytes the catalog advertises`);
    assert.deepEqual(
      Object.keys(values).sort(),
      [...STARTING_VIEW_DOMAINS].sort(),
      `${label} must hold every state domain but the open cells and the person's layout`,
    );

    const fingerprint = manifest.datasetFingerprint;
    assertExactKeys(fingerprint, ['datasetId', 'name', 'cellCount', 'varCount', 'cellOrder', 'dataMapping'], `${label} fingerprint`);
    assert.deepEqual(manifest.requires, expected.view.requires, `${label} requires exactly the field it colors by`);
    // The name the catalog gives the sample is the one it opens under (the
    // store's own, or the catalog's for a file that names itself nowhere).
    assert.deepEqual([fingerprint.datasetId, fingerprint.name], [datasetId, entry.name], `${label} must name the sample it ships beside`);
    assert.deepEqual(
      [fingerprint.cellCount, fingerprint.varCount],
      [expected.cellCount, expected.varCount],
    );
    if (expected.view === EMPTY_VIEW) await assertEmptyView(datasetId, preset);
    else await assertMapView(datasetId, preset);
    assert.deepEqual(manifest.histories[0].dataset, { id: datasetId, name: fingerprint.name, cellOrder: fingerprint.cellOrder });
    // How the matrices are read is the viewer's to tell from the file: the state holds what somebody said of one, by matrix, and here nobody did.
    assert.deepEqual(values.mapping, { ...fingerprint.dataMapping, log1p: {} }, `${label} shows the data mapping its fingerprint names`);

    assert.deepEqual(values['active-field'], expected.view.activeField);
    assert.deepEqual(values.filters, EXPECTED_NO_FILTERS);
    assert.deepEqual(values.colors, expected.log === true ? { views: [[{ field: expected.view.activeField.views[0], log: true }]] } : EXPECTED_NO_COLORS);
    assert.deepEqual(values.visibility, { views: [{ array: 'Uint32Array', length: 0 }] }, `${label} hides no cell by hand`);
    assert.deepEqual(values.camera, { views: [expected.view === EMPTY_VIEW ? OPENING_CAMERA : FLAT_CAMERA] });
    assert.deepEqual(values['camera-path'], EXPECTED_CAMERA_PATH);

    assertExactKeys(values.settings, ['controls', 'figureExport'], `${label} settings`);
    assert.equal(values.settings.controls['background-select']?.value, EXPECTED_BACKGROUND);
    // What the machine a view was captured on needed is no part of the view everybody opens.
    for (const controlId of ['hp-lod-enabled', 'hp-frustum-culling']) {
      assert.deepEqual(values.settings.controls[controlId], { type: 'checkbox', checked: 'automatic' }, `${label} chooses ${controlId} for everybody`);
    }
    assert.deepEqual(values.settings.controls['point-size'], { type: 'range', value: expected.pointSize ?? 'automatic' });
    for (const [controlId, record] of Object.entries(values.settings.controls)) {
      assertUiControlRecord(controlId, record, `${label} control ${controlId}`);
    }
    assert.ok(
      values.settings.figureExport !== null && typeof values.settings.figureExport === 'object',
      `${label} holds the Figure export panel's settings`,
    );

    assert.deepEqual(values['field-overlays'], EXPECTED_FIELD_OVERLAYS);
    assert.deepEqual(values['gene-sets'], EXPECTED_GENE_SETS);
    assert.deepEqual(values.analysis, EXPECTED_ANALYSIS);
    const { highlights } = values;
    assert.equal(highlights.pages.length, 1, `${label} keeps one empty highlight page`);
    assert.deepEqual(highlights.pages[0].groups, []);
    assert.equal(highlights.active, highlights.pages[0].id);
  });
}

test('the reviewed presets were captured in one review pass', async () => {
  const captures = await Promise.all(PRESET_DATASET_IDS.map(async (datasetId) => {
    const { label, manifest } = await loadPublishedPreset(datasetId);
    return { at: Date.parse(manifest.createdAt), label, text: manifest.createdAt };
  }));
  const earliest = captures.reduce((low, one) => (one.at < low.at ? one : low));
  const latest = captures.reduce((high, one) => (one.at > high.at ? one : high));
  assert.ok(
    latest.at - earliest.at <= MAXIMUM_REVIEW_PASS_SPAN_MS,
    `${earliest.label} was captured at ${earliest.text} and ${latest.label} at ${latest.text}, `
      + 'outside the window one review pass takes',
  );
});

test('reviewed presets differ only where the datasets differ', async () => {
  const controlsByDataset = new Map(await Promise.all(PRESET_DATASET_IDS.map(async datasetId => [
    datasetId,
    (await loadPublishedPreset(datasetId)).values.settings.controls,
  ])));
  const [referenceId, ...otherIds] = PRESET_DATASET_IDS;
  const referenceControls = controlsByDataset.get(referenceId);
  const referenceIds = Object.keys(referenceControls).sort();
  const divergent = new Set();
  for (const datasetId of otherIds) {
    const controls = controlsByDataset.get(datasetId);
    assert.deepEqual(Object.keys(controls).sort(), referenceIds, `${datasetId} and ${referenceId} carry different control inventories`);
    for (const controlId of referenceIds) {
      if (JSON.stringify(controls[controlId]) !== JSON.stringify(referenceControls[controlId])) divergent.add(controlId);
    }
  }
  assert.deepEqual(
    [...divergent].filter(controlId => !DIFFERING_UI_CONTROL_IDS.includes(controlId)).sort(),
    [],
    'the reviewed presets must agree on every other control',
  );
  for (const controlId of DIFFERING_UI_CONTROL_IDS) {
    assert.ok(Object.hasOwn(referenceControls, controlId), `${controlId} is tolerated but no preset carries it`);
  }
  const figureExports = await Promise.all(PRESET_DATASET_IDS.map(async datasetId => (
    (await loadPublishedPreset(datasetId)).values.settings.figureExport
  )));
  for (const [index, figureExport] of figureExports.entries()) {
    assert.deepEqual(figureExport, figureExports[0], `${PRESET_DATASET_IDS[index]} and ${referenceId} carry different Figure export settings`);
  }
});

/* A preset is repinned while a build may write the same catalog (pinned_build.py's catalog_lock). */
test('repinning a preset waits for the catalog\'s other writer and keeps what it wrote', async () => {
  const { repinCatalogSession } = await import('../scripts/publish_session_preset.mjs');
  const folder = await mkdtemp(path.join(tmpdir(), 'cellucid-catalog-'));
  try {
    const catalogPath = path.join(folder, 'datasets.json');
    const lockPath = path.join(folder, '.datasets.json.lock');
    const catalog = { schema: 2, datasets: [{ id: 'a', path: 'a.zarr/' }, { id: 'b', path: 'b.zarr/' }] };
    await writeFile(catalogPath, JSON.stringify(catalog));
    await writeFile(lockPath, '', { flag: 'wx' });
    await assert.rejects(
      repinCatalogSession('a', 'c'.repeat(64), 5, { catalogPath, waitSeconds: 0.3 }),
      error => error.message.includes(lockPath) && /has been held for 0\.3 s/.test(error.message),
    );
    let done = false;
    const repinned = repinCatalogSession('a', 'c'.repeat(64), 5, { catalogPath }).finally(() => { done = true; });
    await delay(500);
    assert.equal(done, false, 'it wrote the catalog while another writer held it');
    // The other writer ends: what it read and wrote, then its lock.
    assert.deepEqual(JSON.parse(await readFile(catalogPath, 'utf8')), catalog);
    catalog.datasets[1].version = 'd'.repeat(64);
    await writeFile(catalogPath, JSON.stringify(catalog));
    await unlink(lockPath);
    assert.equal(await repinned, null);
    catalog.datasets[0].session = { path: 'a.cellucid-session', bytes: 5, sha256: 'c'.repeat(64) };
    assert.equal(await readFile(catalogPath, 'utf8'), `${JSON.stringify(catalog, null, 2)}\n`);
    // A refused write lets the catalog go too.
    await assert.rejects(repinCatalogSession('none', 'c'.repeat(64), 5, { catalogPath }), /lists no dataset "none"/);
    assert.deepEqual(await readdir(folder), ['datasets.json']);
  } finally {
    await rm(folder, { recursive: true });
  }
});

/* ------------------------------------------------------------------ *
 * The viewer's own rules, where the viewer repository is checked out.
 *
 * `scripts/publish_session_preset.mjs` imports the starting-view profile,
 * the trim, the fingerprint check, the data-mapping rules and the cell-order
 * digest from the viewer, so these tests ask the application itself whether it
 * accepts each preset. Only an absent *repository* is a reason to skip.
 * ------------------------------------------------------------------ */

/** The viewer checkout: beside this repository, or where `CELLUCID_WEB_ROOT` says. */
const VIEWER_REPOSITORY_URL = process.env.CELLUCID_WEB_ROOT
  ? pathToFileURL(`${path.resolve(process.env.CELLUCID_WEB_ROOT)}/`)
  : new URL('../../cellucid/', import.meta.url);

async function viewerRepositoryPresent() {
  try {
    return (await stat(VIEWER_REPOSITORY_URL)).isDirectory();
  } catch {
    return false;
  }
}

/**
 * Whether the viewer checkout is absent and the test may go without it (it is
 * then skipped). Where siblings are required (`CELLUCID_REQUIRE_SIBLINGS=1`) its
 * absence is a failure: a contract that skips in the job that is the gate holds
 * nothing.
 */
async function viewerAbsent(t, env = process.env) {
  if (await viewerRepositoryPresent()) return false;
  const what = 'the cellucid repository is not checked out beside this one';
  assert.notEqual(env.CELLUCID_REQUIRE_SIBLINGS, '1', `${what}, and CELLUCID_REQUIRE_SIBLINGS=1 asks for it`);
  t.skip(what);
  return true;
}

function viewerModule(relative) {
  return import(new URL(relative, VIEWER_REPOSITORY_URL).href);
}

/** A value read by the viewer, as this suite's own decoder gives it back. */
function asDecoded(value) {
  if (ArrayBuffer.isView(value)) return { array: value.constructor.name, length: value.length };
  if (value === null || typeof value !== 'object') return value;
  if (Array.isArray(value)) return value.map(asDecoded);
  return Object.fromEntries(Object.entries(value).map(([key, child]) => [key, asDecoded(child)]));
}

test('every preset is a starting view the viewer accepts, read as this suite reads it', async (t) => {
  if (await viewerAbsent(t)) return;
  const { readStartingView } = await import(new URL('../scripts/publish_session_preset.mjs', import.meta.url).href);
  const { DOMAIN_IDS } = await viewerModule('assets/js/app/actions/domains.js');
  const { STARTING_VIEW_OMITTED_DOMAINS } = await viewerModule('assets/js/app/session/published-default.js');
  assert.deepEqual(
    [...STARTING_VIEW_DOMAINS],
    DOMAIN_IDS.filter(id => !STARTING_VIEW_OMITTED_DOMAINS.includes(id)),
    "the pinned starting-view domains are the viewer's own",
  );
  for (const datasetId of PRESET_DATASET_IDS) {
    const preset = await loadPublishedPreset(datasetId);
    // The viewer's reader: the profile, every array against its digest, every
    // value against its hash, the one root.
    const view = await readStartingView(preset.bytes);
    assert.deepEqual(view.manifest, preset.manifest, `${preset.label} manifest`);
    assert.deepEqual(asDecoded(view.values), preset.values, `${preset.label} values`);
  }
});

test("every preset's fingerprint is the one the viewer derives from its store", async (t) => {
  if (await viewerAbsent(t)) return;
  const { loadPublishRule, readPublishedIdentity } = await import(
    new URL('../scripts/publish_session_preset.mjs', import.meta.url).href
  );
  const rule = await loadPublishRule();
  for (const datasetId of PRESET_DATASET_IDS) {
    const { label, manifest } = await loadPublishedPreset(datasetId);
    rule.assertDatasetFingerprint(manifest.datasetFingerprint, `${label} fingerprint`);
    assert.deepEqual(
      await readPublishedIdentity(datasetId, rule, manifest.datasetFingerprint),
      manifest.datasetFingerprint,
      `${label} must carry the fingerprint the viewer computes for its store: the counts, `
        + 'the default data mapping and the cell-order digest',
    );
  }
});

test("a preset of the empty view records the digest of its file's obs names", async (t) => {
  if (await viewerAbsent(t)) return;
  const { loadPublishRule, openCatalogDataset } = await import(
    new URL('../scripts/publish_session_preset.mjs', import.meta.url).href
  );
  const rule = await loadPublishRule();
  const empty = PRESET_DATASET_IDS.filter(datasetId => EXPECTED[datasetId].view === EMPTY_VIEW);
  assert.ok(empty.length > 0, 'a sample opens to the empty view, or this test asserts nothing');
  for (const datasetId of empty) {
    const { entry, label, manifest } = await loadPublishedPreset(datasetId);
    const source = await openCatalogDataset(entry, rule);
    try {
      // The open cells' names as the viewer reads them out of the file, in
      // the order it opened them, which its reader chooses (file order, or
      // a priority order that reads it faster): open cell i is at original
      // position openOrder[i], else kept[i], else i (`cell-identity.js`).
      const names = await source.getAdapter().getObsNames();
      const subset = source.getCellSubset();
      const originals = subset?.openOrder ?? subset?.kept ?? Uint32Array.from(names, (_, row) => row);
      assert.equal(names.length, manifest.datasetFingerprint.cellCount);
      assert.equal(
        manifest.datasetFingerprint.cellOrder.digest,
        cellOrderNameDigest(names, originals),
        `${label} must record the digest of its file's obs names`,
      );
    } finally {
      source.clear();
    }
  }
});

/**
 * A Save of the dataset the preset is the starting view of, as the viewer
 * writes one (`app/session/share-scope.js`, the whole history): the history
 * it was captured in, opened on every cell with the person's own layout,
 * then framed (`camera.set`) — and, given `made`, another step that made
 * content (a highlight).
 */
async function saveOf(preset, { made = false } = {}) {
  const { writeHistoryFile } = await viewerModule('assets/js/app/session/history-file.js');
  const { createBy, createStep, createHistory } = await viewerModule('assets/js/app/history/model.js');
  const { actionStamps } = await viewerModule('assets/js/app/session/app-stamp.js');
  const { getActionCatalog } = await viewerModule('assets/js/app/actions/index.js');
  const { readStartingView } = await import(new URL('../scripts/publish_session_preset.mjs', import.meta.url).href);
  const { hashValue } = await viewerModule('assets/js/app/history/value-pool.js');
  const { staleOfFiled } = await viewerModule('tests/helpers/owners-without-page.mjs');
  const { values: presetValues, root } = await readStartingView(preset.bytes);
  const pool = new Map();
  const put = async value => {
    const hash = await hashValue(value);
    pool.set(hash, value);
    return hash;
  };
  for (const [domain, hash] of Object.entries(root.after)) pool.set(hash, presetValues[domain]);
  const opened = {
    ...root.after,
    cells: await put({ open: null, genes: null }),
    layout: await put({ theme: 'light', sections: { 'session-section': true }, panels: [], sidebar: { open: true, width: null } }),
    camera: await put({ views: [structuredClone(OPENING_CAMERA)] }),
  };
  const { manifest } = preset;
  const at = Date.parse(manifest.createdAt);
  const person = createBy({ origin: 'user' });
  const catalog = getActionCatalog();
  const history = createHistory({
    id: manifest.histories[0].id, name: 'History 1', dataset: manifest.histories[0].dataset, createdAt: at,
    by: createBy({ origin: 'startup' }), rootValues: opened,
  });
  const add = step => {
    history.steps.find(candidate => candidate.id === step.parent).children.push(step.id);
    history.steps.push(step);
    history.headId = step.id;
    history.branches[0].tip = step.id;
    history.nextStep += 1;
  };
  add(createStep({
    id: 's1', parent: 's0', branch: history.mainBranch, type: 'camera.set', v: catalog.get('camera.set').version,
    params: { view: 'View 1', camera: presetValues.camera.views[0] }, label: 'Moved the camera of View 1', by: person, at,
    touches: ['camera'], before: { camera: opened.camera }, after: { camera: root.after.camera },
    reads: { views: opened.views }, coalesceKey: 'View 1',
  }));
  if (made) {
    const highlights = structuredClone(presetValues.highlights);
    highlights.pages[0].groups.push({ id: 'highlight_1', type: 'lasso', label: 'Lasso', enabled: true, cells: Uint32Array.of(0, 1, 2) });
    add(createStep({
      id: 's2', parent: 's1', branch: history.mainBranch, type: 'highlight.cells', v: catalog.get('highlight.cells').version,
      params: { cells: [0, 1, 2], label: 'Lasso', tool: 'lasso' }, label: 'Highlighted 3 cells as "Lasso"', by: person, at,
      touches: ['highlights'], before: { highlights: root.after.highlights }, after: { highlights: await put(highlights) },
      reads: { cells: opened.cells },
    }));
  }
  const blob = await writeHistoryFile({
    header: {
      createdAt: manifest.createdAt,
      datasetFingerprint: manifest.datasetFingerprint,
      source: { kind: 'sample', dataset: manifest.datasetFingerprint.datasetId },
      requires: manifest.requires,
    },
    app: manifest.app,
    actions: await actionStamps(history.steps, catalog),
    scope: {
      histories: [history.id], branches: [{ history: history.id, branches: [history.mainBranch] }], content: 'history',
      results: 'include', notes: true, chats: false, journal: true, times: 'exact', source: 'full',
    },
    history: { activeHistory: history.id, histories: [history] },
    // The steps stale at the head, by the history's own rule, as the page's Save writes them.
    stale: staleOfFiled({ histories: [history], valueOf: hash => pool.get(hash) }),
    valueOf: hash => pool.get(hash),
    chrome: manifest.chrome,
  });
  return new Uint8Array(await blob.arrayBuffer());
}

test('the publish helper reproduces every published preset from its save', async (t) => {
  if (await viewerAbsent(t)) return;
  const { trimSaveStateToPreset } = await import(
    new URL('../scripts/publish_session_preset.mjs', import.meta.url).href
  );
  for (const datasetId of PRESET_DATASET_IDS) {
    const preset = await loadPublishedPreset(datasetId);
    const save = await saveOf(preset);
    assert.notDeepEqual(Buffer.from(save), preset.bytes, 'the save is a history, not the starting view');
    const published = await trimSaveStateToPreset(save, datasetId);
    assert.deepEqual(
      sessionContent(decodeStartingView(Buffer.from(published.bytes), preset.label)),
      sessionContent(preset),
      `${preset.label} must hold exactly what the publish helper produces from its capture`,
    );
  }
});

test('the publish helper gives any catalog folder a starting view, and leaves the samples alone', async (t) => {
  if (await viewerAbsent(t)) return;
  const { publishSessionPreset } = await import(
    new URL('../scripts/publish_session_preset.mjs', import.meta.url).href
  );
  const samples = await readFile(new URL('../anndata/datasets.json', import.meta.url), 'utf8');
  const sample = JSON.parse(samples).datasets.find(({ id, path: stored }) => PRESET_DATASET_IDS.includes(id) && stored.endsWith('/'));
  const preset = await loadPublishedPreset(sample.id);
  const folder = await mkdtemp(path.join(tmpdir(), 'cellucid-catalog-'));
  try {
    // A lab's own catalog, its store under a name of its own.
    await symlink(fileURLToPath(new URL(`../anndata/${sample.path}`, import.meta.url)), path.join(folder, 'our-atlas.zarr'), 'dir');
    const catalogPath = path.join(folder, 'datasets.json');
    await writeFile(catalogPath, JSON.stringify({ schema: 2, datasets: [{ id: sample.id, path: 'our-atlas.zarr/' }] }));
    const savePath = path.join(folder, 'saved.cellucid-session');
    await writeFile(savePath, await saveOf(preset));
    await publishSessionPreset({ datasetId: sample.id, savePath, dryRun: false, catalogPath });

    const [{ session }] = JSON.parse(await readFile(catalogPath, 'utf8')).datasets;
    const view = await readFile(path.join(folder, session.path));
    assert.deepEqual([session.bytes, session.sha256], [view.byteLength, createHash('sha256').update(view).digest('hex')]);
    assert.deepEqual(sessionContent(decodeStartingView(view, session.path)), sessionContent(preset));
    assert.equal(await readFile(new URL('../anndata/datasets.json', import.meta.url), 'utf8'), samples);
  } finally {
    await rm(folder, { recursive: true });
  }
});

test('the publish helper refuses a capture that would lose recorded work', async (t) => {
  if (await viewerAbsent(t)) return;
  const { trimSaveStateToPreset } = await import(
    new URL('../scripts/publish_session_preset.mjs', import.meta.url).href
  );
  const datasetId = PRESET_DATASET_IDS.at(-1);
  const preset = await loadPublishedPreset(datasetId);
  await assert.rejects(
    async () => trimSaveStateToPreset(await saveOf(preset, { made: true }), datasetId),
    { code: 'starting-view-made-content' },
  );
});
