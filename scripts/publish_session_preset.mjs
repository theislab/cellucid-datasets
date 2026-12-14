#!/usr/bin/env node
/**
 * Turn a Save into a published `anndata/<id>.cellucid-session`.
 *
 * These two are different documents, and the difference is invisible in the
 * result. A Save (session format 4) holds the dataset's history: every
 * tracker, every step, the cells it was open on and the person's own layout.
 * A published starting view is one tracker of one root and no step, with no
 * source, no cells and no layout (`assertPublishedDefaultProfile`), so
 * publishing makes the capture's head the one root and drops the rest
 * (`trimToPublishedDefault`).
 *
 * Dropping the steps is lossless only while they made no content. A highlight,
 * a gene set, a camera path, a renamed or user-made field dropped from a
 * capture is gone — the store holds it nowhere else — and the file that ships
 * still loads, so nothing downstream ever notices. The viewer's publish step
 * refuses such a capture, naming what it would lose.
 *
 * Identity is the second difference, and it is invisible in the same way. A
 * capture may be taken under another dataset id than the store's own (a local
 * copy, a served folder), and the viewer compares the id before it applies a
 * published default, so a preset shipped with the capture's id would be
 * refused every time and the sample would open with none of its view applied.
 * This script restates the id — after opening the sample the catalog lists
 * under it (`anndata/<id>.zarr/`, or one file such as a Cell Ranger `.h5`)
 * with the viewer's own reader, reading its name and counts, deriving the data
 * mapping the viewer opens it with, and recomputing the cell-order digest from
 * the file (the stored values of the embedding the view records it on, or the
 * cells' obs names when the view shows no embedding the file stores), so the
 * rename is only ever applied to a capture that really was taken against it.
 *
 * The rules are not restated here. The starting-view profile, the trim and
 * its refusal, the fingerprint check, the data-mapping rules and the digest
 * all come from the viewer repository checked out beside this one, so this
 * script cannot drift from what the application will accept.
 *
 *   node scripts/publish_session_preset.mjs --dataset pancreas \
 *       --from ~/Downloads/cellucid-session-<date>.cellucid-session
 *
 * `--dry-run` reports what would be written without touching the tree. The
 * reviewed camera pinned in `tests/session-presets-contract.test.mjs` is *not*
 * updated here; the script prints what it published, because repinning a view
 * nobody has looked at is exactly the step that should stay deliberate.
 */

import { createHash } from 'node:crypto';
import { openAsBlob } from 'node:fs';
import { readFile, stat, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

import { listStoreFiles } from './anndata_store.mjs';

const REPOSITORY_ROOT = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  '..',
);
const ANNDATA_ROOT = path.join(REPOSITORY_ROOT, 'anndata');
const CATALOG_PATH = path.join(ANNDATA_ROOT, 'datasets.json');
/** The viewer checkout: beside this repository, or where `CELLUCID_WEB_ROOT` says. */
const VIEWER_REPOSITORY_URL = process.env.CELLUCID_WEB_ROOT
  ? pathToFileURL(`${path.resolve(process.env.CELLUCID_WEB_ROOT)}/`)
  : new URL('../../cellucid/', import.meta.url);
const VIEWER_MODULES = Object.freeze({
  publishedDefault: 'assets/js/app/session/published-default.js',
  historyFile: 'assets/js/app/session/history-file.js',
  sessionContext: 'assets/js/app/session/session-context.js',
  cellOrderDigest: 'assets/js/data/cell-order-digest.js',
  dataMapping: 'assets/js/data/data-mapping.js',
  mappingCandidates: 'assets/js/data/data-mapping-candidates.js',
  // The viewer's reader worker, run in this process (as its Node tests run it).
  inProcessReader: 'tests/helpers/anndata-reader-in-process.mjs',
  fileSource: 'assets/js/data/anndata-file-source.js',
});

/** The preset of one dataset, beside its store. */
export function presetPath(datasetId) {
  return path.join(ANNDATA_ROOT, `${datasetId}.cellucid-session`);
}

/**
 * The viewer's own publish rule.
 *
 * Loaded rather than reimplemented, and loaded lazily so the failure when the
 * viewer is not checked out beside this repository is one sentence a maintainer
 * can act on rather than a module-resolution stack.
 */
export async function loadPublishRule() {
  try {
    const modules = {};
    for (const [name, relative] of Object.entries(VIEWER_MODULES)) {
      modules[name] = await import(new URL(relative, VIEWER_REPOSITORY_URL).href);
    }
    return {
      ...modules.publishedDefault,
      assertDatasetFingerprint: modules.sessionContext.assertDatasetFingerprint,
      CELL_ORDER_NAMES_ROUTE: modules.cellOrderDigest.CELL_ORDER_NAMES_ROUTE,
      mappingEmbeddingPath: modules.mappingCandidates.mappingEmbeddingPath,
      AnnDataFileSource: modules.fileSource.AnnDataFileSource,
      openHistoryFile: modules.historyFile.openHistoryFile,
      readHistoryFileManifest: modules.historyFile.readHistoryFileManifest,
      dataMapping: modules.dataMapping,
    };
  } catch (cause) {
    throw new Error(
      'Publishing a preset needs the viewer repository checked out beside '
        + `this one, at ${fileURLToPath(VIEWER_REPOSITORY_URL)}. It owns the `
        + 'rules for what a starting view may hold and which data mapping a '
        + 'dataset opens with, and those rules are not copied here on purpose: '
        + 'a copy is what goes stale.',
      { cause },
    );
  }
}

/** One dataset of the catalog, by id. */
async function catalogEntry(datasetId) {
  const catalog = JSON.parse(await readFile(CATALOG_PATH, 'utf8'));
  const entry = catalog.datasets?.find(candidate => candidate.id === datasetId);
  if (entry === undefined) {
    throw new Error(`anndata/datasets.json lists no dataset "${datasetId}", so no preset is published for it.`);
  }
  return entry;
}

/**
 * One dataset of the catalog, opened by the viewer itself as the catalog
 * opens it: its store folder (`<id>.zarr/`) as a picked folder, or its one
 * file as a picked file, read by the viewer's reader (its reader worker run in
 * this process, as the viewer's Node tests run it), named by the catalog
 * where the file names itself nowhere. Everything a published identity holds
 * is read from it: the name, the counts, the data mapping the viewer opens it
 * with (`getMappingCandidates().defaults`: the file's launch defaults where it
 * states them, the viewer's default rules everywhere else, with every input
 * those rules read read as the viewer reads it), and the cell-order digest.
 * The caller clears it.
 *
 * @param {{id: string, name: string, path: string}} entry - A catalog entry
 * @param {object} rule - From {@link loadPublishRule}.
 * @returns {Promise<object>} The viewer's AnnData file source, opened.
 */
export async function openCatalogDataset(entry, rule) {
  const location = path.join(ANNDATA_ROOT, decodeURIComponent(entry.path));
  const options = { datasetId: entry.id, name: entry.name, preferFileName: true, description: '', source: { name: 'Samples' } };
  const source = new rule.AnnDataFileSource();
  // The reader reports each read on the console; this step reports its own.
  const log = console.log;
  console.log = () => {};
  try {
    if (entry.path.endsWith('/')) {
      const files = [];
      for (const name of await listStoreFiles(location)) {
        const file = new File([await openAsBlob(path.join(location, name))], path.basename(name));
        Object.defineProperty(file, 'webkitRelativePath', { value: `${path.basename(location)}/${name}` });
        files.push(file);
      }
      await source.loadFolder(files, options);
    } else {
      await source.loadFile(new File([await openAsBlob(location)], path.basename(location)), options);
    }
    return source;
  } catch (error) {
    source.clear();
    throw error;
  } finally {
    console.log = log;
  }
}

/**
 * The capture's data mapping, if a published default may carry it: the
 * store's default mapping, with any further representations enabled beside
 * the default ones.
 *
 * Every group but the enabled set must be the default — the embedding each
 * dimension opens on, the neighbor graph, the gene names, the expression,
 * the latent space and the vector bindings — so the sample opens on the store
 * as published. Enabling more is what a published view may add: the Pancreas
 * view enables the first two components of its PCA, which is its latent space
 * and so is not shown on its own. Each added representation must be an `obsm`
 * array of the sample, read at 1 to 3 of its columns; the viewer restores the
 * enabled set when it applies the view.
 *
 * @returns {object} The canonical mapping the published default carries.
 */
function requirePublishableMapping(mapping, defaultMapping, widthOf, dataMappingRules) {
  const refuse = (why) => new Error(
    `This capture cannot be published: ${why}. A published default is opened on the `
      + `sample as published, in its default data mapping (${JSON.stringify(defaultMapping)}), `
      + 'with at most further representations enabled. Capture it again on the store as published.',
  );
  let canonical;
  try {
    canonical = dataMappingRules.validateDataMapping(mapping, { label: 'Captured data mapping' });
  } catch (error) {
    throw refuse(error.message);
  }
  const { enabled, ...rest } = canonical.embeddings;
  const { enabled: defaultEnabled, ...defaultRest } = defaultMapping.embeddings;
  const sameExceptEnabled = JSON.stringify({ ...canonical, embeddings: rest })
    === JSON.stringify({ ...defaultMapping, embeddings: defaultRest });
  if (!sameExceptEnabled) throw refuse('it was taken in another data mapping than the default one');
  const key = ref => JSON.stringify(ref);
  const enabledKeys = new Set(enabled.map(key));
  const missing = defaultEnabled.filter(ref => !enabledKeys.has(key(ref)));
  if (missing.length > 0) throw refuse(`it does not enable ${JSON.stringify(missing)}`);
  const defaultKeys = new Set(defaultEnabled.map(key));
  for (const ref of enabled.filter(candidate => !defaultKeys.has(key(candidate)))) {
    const width = widthOf(ref.key);
    if (width === undefined || ref.columns.length < 1 || ref.columns.length > 3
      || ref.columns.some(column => column >= width)) {
      throw refuse(`it enables ${JSON.stringify(ref)}, which the store cannot show`);
    }
  }
  return canonical;
}

/**
 * The identity the catalog serves this sample under.
 *
 * A capture may name another dataset id than the sample's own. The viewer
 * refuses a preset whose fingerprint does not match the dataset it is loaded
 * beside, so publishing has to restate the identity — and may only do so when
 * the capture really was taken against these bytes. Everything below is read
 * out of the sample itself for exactly that reason, by the viewer's own reader
 * (`openCatalogDataset`): the name, the counts, the data mapping, and the
 * cell-order digest recomputed on the basis the capture records.
 *
 * The basis is the viewer's (`getDatasetFingerprint`): the stored values of
 * the default embedding of the dimension the view shows, each cell named by
 * its original position; or, when the view shows no embedding the file stores
 * (a raw count matrix opens to the empty view), the cells' obs names.
 *
 * A published default is captured in the sample's default data mapping —
 * every dimension shows its default embedding, genes carry their default
 * names, every default vector binding is in use — and may enable further
 * representations (`requirePublishableMapping`). The viewer verifies a
 * preset's mapping against the dataset before applying anything, so a capture
 * taken in any other mapping is refused here instead of being published as a
 * view nobody sees.
 *
 * @param {string} datasetId
 * @param {object} rule - From {@link loadPublishRule}.
 * @param {object} captured - The capture's own dataset fingerprint.
 * @returns {Promise<object>} A dataset fingerprint.
 */
export async function readPublishedIdentity(datasetId, rule, captured) {
  const entry = await catalogEntry(datasetId);
  const source = await openCatalogDataset(entry, rule);
  try {
    const adapter = source.getAdapter();
    const statedId = adapter.getFileMetadata().id;
    if (statedId !== null && statedId !== datasetId) {
      throw new Error(
        `anndata/${entry.path} states the id ${JSON.stringify(statedId)} in uns['cellucid']. `
          + 'A preset is published under the id its file states, and the catalog lists the file under '
          + 'the same id, so those have to agree.',
      );
    }
    const metadata = await source.getMetadata(datasetId);
    const candidates = adapter.getMappingCandidates();
    const defaultMapping = rule.dataMapping.validateDataMapping(candidates.defaults, {
      label: `The default data mapping of ${entry.path}`,
    });
    const widthOf = key => candidates.obsm.find(item => item.key === key)?.shape?.[1];
    const dataMapping = requirePublishableMapping(captured?.dataMapping, defaultMapping, widthOf, rule.dataMapping);

    const dimension = captured?.cellOrder?.dimension;
    const embedding = captured?.cellOrder?.embedding;
    let route;
    if (embedding === null && dimension === null) {
      if (dataMapping.embeddings.enabled.length > 0) {
        throw new Error(
          'This capture records its cell order on the cells\' obs names, but its data mapping enables '
            + `${JSON.stringify(dataMapping.embeddings.enabled)}: a view of an embedding the file stores `
            + 'records its cell order on that embedding.',
        );
      }
      route = rule.CELL_ORDER_NAMES_ROUTE;
    } else {
      if (JSON.stringify(embedding) !== JSON.stringify(dataMapping.embeddings.defaults[`${dimension}d`])) {
        throw new Error(
          `This capture records its cell order on ${JSON.stringify(embedding)} `
            + `in ${dimension}-D, which is not the default ${dimension}-D embedding `
            + `of ${datasetId}, so there is no layout to reproduce its cell-order digest from.`,
        );
      }
      route = rule.mappingEmbeddingPath(candidates.obsm.findIndex(item => item.key === embedding.key), embedding.columns);
    }
    const identity = {
      datasetId,
      name: metadata.name,
      cellCount: metadata.stats.n_cells,
      varCount: metadata.stats.n_genes,
      cellOrder: {
        embedding: embedding === null ? null : { key: embedding.key, columns: [...embedding.columns] },
        dimension,
        // The viewer's digest of the file, read as an opening reads it: the
        // embedding's stored values or the obs names, each cell named by its
        // original position.
        digest: await adapter.getCellOrderDigest(route),
      },
      dataMapping,
    };
    rule.assertDatasetFingerprint(identity, 'Published dataset fingerprint');
    return identity;
  } finally {
    source.clear();
  }
}

/**
 * A starting view, read the way the application reads one before it applies
 * it: its manifest checked as a session file and as a starting view
 * (`assertPublishedDefaultProfile`), every chunk read and verified (each
 * array against its digest, each value against its hash), and its one root
 * checked (`assertPublishedDefaultRoot`).
 *
 * @param {Uint8Array} bytes - A `.cellucid-session` starting view.
 * @param {object} [rule] - From {@link loadPublishRule}.
 * @returns {Promise<{manifest: object, tracker: object, root: object,
 *   values: Record<string, unknown>}>} `values`: each domain's value at the root.
 */
export async function readStartingView(bytes, rule = null) {
  const viewer = rule ?? await loadPublishRule();
  const file = await viewer.openHistoryFile(new Blob([bytes]), { signal: null, onProgress: null });
  let eager;
  try {
    viewer.assertPublishedDefaultProfile(file.manifest);
    eager = await file.readEager();
    await file.readRest();
  } catch (error) {
    await file.cancel(error);
    throw error;
  }
  const [tracker] = eager.history.trackers;
  const [root] = tracker.steps;
  viewer.assertPublishedDefaultRoot(root);
  const values = Object.fromEntries(Object.entries(root.after).map(([id, hash]) => [id, eager.values.get(hash)]));
  return { manifest: file.manifest, tracker, root, values };
}

/**
 * The published default this capture becomes, or a refusal naming what would
 * have been lost.
 *
 * @param {Uint8Array} saveBytes - A `.cellucid-session` written by Save.
 * @param {string} datasetId - The store this is published beside.
 * @returns {Promise<{ bytes: Uint8Array, sha256: string, chunkIds: string[],
 *   identity: object }>}
 */
export async function trimSaveStateToPreset(saveBytes, datasetId) {
  const rule = await loadPublishRule();

  // The capture's own cell-order embedding decides which coordinates the
  // identity is read from, and its data mapping must be the store's default
  // with, at most, further representations enabled.
  const captured = await rule.readHistoryFileManifest(new Blob([saveBytes]));
  const identity = await readPublishedIdentity(datasetId, rule, captured.datasetFingerprint);

  const trimmed = await rule.trimToPublishedDefault(new Blob([saveBytes]), identity);
  const bytes = new Uint8Array(await trimmed.arrayBuffer());

  // Read the result back the way the application reads a starting view. A
  // publish step that emitted a file the app refuses would be worse than no
  // publish step at all.
  const { manifest } = await readStartingView(bytes, rule);

  return {
    bytes,
    identity,
    sha256: createHash('sha256').update(bytes).digest('hex'),
    chunkIds: manifest.chunks.map(chunk => chunk.id),
  };
}

/**
 * Point the catalog at the preset that was just written.
 *
 * The catalog's `session.bytes` and `session.sha256` are integrity checks the
 * application runs before it applies a published default, so a preset replaced
 * without them is refused at load — and the catalog is served straight off the
 * default branch, which means the mismatch is live the moment it is pushed.
 * Writing both here is what removes the window: the artifact and its
 * advertisement move in one step, or neither moves.
 *
 * @param {string} datasetId
 * @param {string} sha256
 * @param {number} byteLength
 * @returns {Promise<object|null>} The session the catalog previously advertised.
 */
async function repinCatalogSession(datasetId, sha256, byteLength) {
  const catalog = JSON.parse(await readFile(CATALOG_PATH, 'utf8'));
  const entry = catalog.datasets?.find(candidate => candidate.id === datasetId);
  if (entry === undefined) {
    throw new Error(
      `anndata/datasets.json lists no dataset "${datasetId}", so the preset `
        + 'just written would never be fetched.',
    );
  }
  const previous = entry.session ?? null;
  entry.session = {
    path: `${encodeURIComponent(datasetId)}.cellucid-session`,
    bytes: byteLength,
    sha256,
  };
  await writeFile(CATALOG_PATH, `${JSON.stringify(catalog, null, 2)}\n`);
  return previous;
}

/**
 * @param {{ datasetId: string, savePath: string, dryRun: boolean }} options
 */
export async function publishSessionPreset(options) {
  const entry = await catalogEntry(options.datasetId);
  const sample = path.join(ANNDATA_ROOT, decodeURIComponent(entry.path));
  const present = await stat(sample).then(found => found.isDirectory() || found.isFile(), () => false);
  if (!present) {
    throw new Error(
      `No sample at ${path.relative(REPOSITORY_ROOT, sample)}. A preset is published `
        + 'beside the sample it was captured against, so the dataset id has to be '
        + 'one this repository already ships.',
    );
  }
  const saveBytes = await readFile(options.savePath);
  const result = await trimSaveStateToPreset(saveBytes, options.datasetId);
  const target = presetPath(options.datasetId);
  let advertised = null;
  if (!options.dryRun) {
    await writeFile(target, result.bytes);
    // After the preset, so a failure to write it leaves the catalog pointing at
    // the file that is still there rather than at one that was never written.
    advertised = await repinCatalogSession(
      options.datasetId,
      result.sha256,
      result.bytes.byteLength,
    );
  }
  return { ...result, advertised, target };
}

function parseArguments(argv) {
  const options = { datasetId: null, savePath: null, dryRun: false };
  for (let index = 0; index < argv.length; index += 1) {
    const argument = argv[index];
    if (argument === '--dry-run') {
      options.dryRun = true;
    } else if (argument === '--dataset') {
      options.datasetId = argv[index += 1] ?? null;
    } else if (argument === '--from') {
      options.savePath = argv[index += 1] ?? null;
    } else {
      throw new Error(`Unrecognised argument ${JSON.stringify(argument)}.`);
    }
  }
  if (options.datasetId === null || options.savePath === null) {
    throw new Error(
      'Usage: node scripts/publish_session_preset.mjs --dataset <id> '
        + '--from <saved session file> [--dry-run]',
    );
  }
  return options;
}

async function main() {
  const options = parseArguments(process.argv.slice(2));
  const published = await publishSessionPreset({
    datasetId: options.datasetId,
    savePath: path.resolve(options.savePath),
    dryRun: options.dryRun,
  });
  const relative = path.relative(REPOSITORY_ROOT, published.target);
  const { cellOrder } = published.identity;
  process.stdout.write(
    `${options.dryRun ? 'would write' : 'wrote'} ${relative}\n`
      + `  ${published.bytes.byteLength} bytes, chunks: `
      + `${published.chunkIds.join(', ')}\n`
      + `  published as ${published.identity.datasetId}, `
      + `${published.identity.cellCount} cells, `
      + `${published.identity.varCount} genes, `
      + `cell order ${cellOrder.embedding === null ? 'on the obs names' : `in ${cellOrder.dimension}-D on ${cellOrder.embedding.key}`} `
      + `${cellOrder.digest}\n`
      + `  sha256 ${published.sha256}\n`
      + (options.dryRun
        ? '  anndata/datasets.json would be repointed at that digest\n'
        : `  anndata/datasets.json repointed at it (was ${
          published.advertised === null ? 'no session' : published.advertised.sha256})\n`)
      + '  now re-record the reviewed camera in '
      + 'tests/session-presets-contract.test.mjs, if it changed, before committing.\n',
  );
}

if (process.argv[1] !== undefined
  && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  // A refusal here is the point of the script, so it reaches the operator as a
  // sentence rather than as a module stack. The cause chain is kept, because a
  // container that failed to parse says where.
  try {
    await main();
  } catch (error) {
    process.stderr.write(`${error.message}\n`);
    for (let cause = error.cause; cause !== undefined; cause = cause.cause) {
      process.stderr.write(`  caused by: ${cause.message}\n`);
    }
    process.exitCode = 1;
  }
}
