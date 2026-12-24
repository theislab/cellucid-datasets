#!/usr/bin/env node
/**
 * Turn a Save into the starting view of a dataset of a catalog: this
 * repository's (`anndata/`), or any other folder that holds a `datasets.json`
 * (`--catalog`). It writes `<id>.cellucid-session` beside the catalog and
 * names it there.
 *
 * These two are different documents, and the difference is invisible in the
 * result. A Save (session format 5) holds everything done with the dataset:
 * its histories, every step, the cells it was open on and the person's own layout.
 * A published starting view is one history of one root and no step, with no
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
 * The app makes the same file of the dataset it has open, with the entry to
 * paste (Save…, Keep: Starting view): for one's own catalog that is the
 * shorter way. This script takes a Save made anywhere, checks it against the
 * file the catalog lists, and writes the entry itself.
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
 *   node scripts/publish_session_preset.mjs --catalog ~/my-atlases \
 *       --dataset islets --from ~/Downloads/islets.cellucid-session
 *
 * `--dry-run` reports what would be written without touching the tree. The
 * reviewed camera pinned in `tests/session-presets-contract.test.mjs` is *not*
 * updated here; the script prints what it published, because repinning a view
 * nobody has looked at is exactly the step that should stay deliberate.
 */

import { createHash } from 'node:crypto';
import { openAsBlob } from 'node:fs';
import { open, readFile, stat, unlink, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { fileURLToPath, pathToFileURL } from 'node:url';

import { listStoreFiles } from './anndata_store.mjs';
import { wasStarted } from './started.mjs';

const REPOSITORY_ROOT = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  '..',
);
/** The samples' catalog, which every step below works on unless it is given another. */
const CATALOG_PATH = path.join(REPOSITORY_ROOT, 'anndata', 'datasets.json');
/** The viewer checkout: beside this repository, or where `CELLUCID_WEB_ROOT` says. */
const VIEWER_REPOSITORY_URL = process.env.CELLUCID_WEB_ROOT
  ? pathToFileURL(`${path.resolve(process.env.CELLUCID_WEB_ROOT)}/`)
  : new URL('../../cellucid/', import.meta.url);
const VIEWER_MODULES = Object.freeze({
  publishedDefault: 'assets/js/app/session/published-default.js',
  historyFile: 'assets/js/app/session/history-file.js',
  sessionContext: 'assets/js/app/session/session-context.js',
  cellOrderDigest: 'assets/js/data/cell-order-digest.js',
  mappingCandidates: 'assets/js/data/data-mapping-candidates.js',
  // The viewer's reader worker, run in this process (as its Node tests run it).
  inProcessReader: 'tests/helpers/anndata-reader-in-process.mjs',
  fileSource: 'assets/js/data/anndata-file-source.js',
});

/** A file as a message names it: from the folder the script was started in, whole when it is not below it. */
function shown(file) {
  const relative = path.relative(process.cwd(), file);
  return relative.startsWith('..') ? file : relative;
}

/** The preset of one dataset, beside its catalog. */
function presetPath(datasetId, catalogPath) {
  return path.join(path.dirname(catalogPath), `${datasetId}.cellucid-session`);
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
async function catalogEntry(datasetId, catalogPath) {
  const catalog = JSON.parse(await readFile(catalogPath, 'utf8'));
  const entry = catalog.datasets?.find(candidate => candidate.id === datasetId);
  if (entry === undefined) {
    throw new Error(`${shown(catalogPath)} lists no dataset "${datasetId}", so no preset is published for it.`);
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
 * @param {string} [catalogPath] - The catalog the entry is of.
 * @returns {Promise<object>} The viewer's AnnData file source, opened.
 */
export async function openCatalogDataset(entry, rule, catalogPath = CATALOG_PATH) {
  const location = path.join(path.dirname(catalogPath), decodeURIComponent(entry.path));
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
    // The page opens a first part of the cells when reading them all is slow, or a share when they do not fit, and
    // grows it while it is looked at. What is asked of a sample here is asked of every cell.
    const subset = source.getCellSubset();
    if (subset !== null && (subset.kept !== null || (subset.growth ?? null) !== null)) await source.reopenCells({ cellSubset: { mode: 'all' } });
    return source;
  } catch (error) {
    source.clear();
    throw error;
  } finally {
    console.log = log;
  }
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
 * representations (the viewer's `requireStartingViewMapping`). The viewer verifies a
 * preset's mapping against the dataset before applying anything, so a capture
 * taken in any other mapping is refused here instead of being published as a
 * view nobody sees.
 *
 * @param {string} datasetId
 * @param {object} rule - From {@link loadPublishRule}.
 * @param {object} captured - The capture's own dataset fingerprint.
 * @param {string} [catalogPath]
 * @returns {Promise<object>} A dataset fingerprint.
 */
export async function readPublishedIdentity(datasetId, rule, captured, catalogPath = CATALOG_PATH) {
  const entry = await catalogEntry(datasetId, catalogPath);
  const source = await openCatalogDataset(entry, rule, catalogPath);
  try {
    const adapter = source.getAdapter();
    const statedId = adapter.getFileMetadata().id;
    if (statedId !== null && statedId !== datasetId) {
      throw new Error(
        `${entry.path} states the id ${JSON.stringify(statedId)} in uns['cellucid']. `
          + 'A preset is published under the id its file states, and the catalog lists the file under '
          + 'the same id, so those have to agree.',
      );
    }
    const metadata = await source.getMetadata(datasetId);
    const candidates = adapter.getMappingCandidates();
    const widthOf = key => candidates.obsm.find(item => item.key === key)?.shape?.[1];
    const dataMapping = rule.requireStartingViewMapping(captured?.dataMapping, { defaults: candidates.defaults, widthOf });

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
 * @returns {Promise<{manifest: object, history: object, root: object,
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
  const [history] = eager.history.histories;
  const [root] = history.steps;
  viewer.assertPublishedDefaultRoot(root);
  const values = Object.fromEntries(Object.entries(root.after).map(([id, hash]) => [id, eager.values.get(hash)]));
  return { manifest: file.manifest, history, root, values };
}

/**
 * The published default this capture becomes, or a refusal naming what would
 * have been lost.
 *
 * @param {Uint8Array} saveBytes - A `.cellucid-session` written by Save.
 * @param {string} datasetId - The store this is published beside.
 * @param {string} [catalogPath]
 * @returns {Promise<{ bytes: Uint8Array, sha256: string, chunkIds: string[],
 *   identity: object }>}
 */
export async function trimSaveStateToPreset(saveBytes, datasetId, catalogPath = CATALOG_PATH) {
  const rule = await loadPublishRule();

  // The capture's own cell-order embedding decides which coordinates the
  // identity is read from, and its data mapping must be the store's default
  // with, at most, further representations enabled.
  const captured = await rule.readHistoryFileManifest(new Blob([saveBytes]));
  const identity = await readPublishedIdentity(datasetId, rule, captured.datasetFingerprint, catalogPath);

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
 * Hold the catalog for one read and one write, as the builds do
 * (`catalog_lock` in `pinned_build.py`): a file created exclusively beside it
 * (`.datasets.json.lock`). A build names its store's version in the catalog
 * whenever it ends, and a write between its read and its write would drop it.
 *
 * @param {string} catalogPath
 * @param {number} waitSeconds How long to wait for another writer, which holds
 *   it for one read and one write of a few kilobytes.
 * @param {() => Promise<T>} write
 * @returns {Promise<T>}
 * @template T
 */
async function holdingCatalog(catalogPath, waitSeconds, write) {
  const lockPath = path.join(path.dirname(catalogPath), `.${path.basename(catalogPath)}.lock`);
  const deadline = performance.now() + waitSeconds * 1000;
  for (;;) {
    try {
      await (await open(lockPath, 'wx', 0o600)).close();
      break;
    } catch (error) {
      if (error.code !== 'EEXIST') throw error;
      if (performance.now() > deadline) {
        throw new Error(
          `${lockPath} has been held for ${waitSeconds} s. A writer that died left it: `
            + 'remove it once no build or preset publication is running.',
        );
      }
      await delay(200);
    }
  }
  try {
    return await write();
  } finally {
    await unlink(lockPath);
  }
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
 * @param {{ catalogPath?: string, waitSeconds?: number }} [options]
 * @returns {Promise<object|null>} The session the catalog previously advertised.
 */
export function repinCatalogSession(
  datasetId,
  sha256,
  byteLength,
  { catalogPath = CATALOG_PATH, waitSeconds = 60 } = {},
) {
  return holdingCatalog(catalogPath, waitSeconds, async () => {
    const catalog = JSON.parse(await readFile(catalogPath, 'utf8'));
    const entry = catalog.datasets?.find(candidate => candidate.id === datasetId);
    if (entry === undefined) {
      throw new Error(
        `${shown(catalogPath)} lists no dataset "${datasetId}", so the preset `
          + 'just written would never be fetched.',
      );
    }
    const previous = entry.session ?? null;
    entry.session = {
      path: `${encodeURIComponent(datasetId)}.cellucid-session`,
      bytes: byteLength,
      sha256,
    };
    await writeFile(catalogPath, `${JSON.stringify(catalog, null, 2)}\n`);
    return previous;
  });
}

/**
 * @param {{ datasetId: string, savePath: string, dryRun: boolean, catalogPath?: string }} options
 */
export async function publishSessionPreset({ catalogPath = CATALOG_PATH, ...options }) {
  const entry = await catalogEntry(options.datasetId, catalogPath);
  const sample = path.join(path.dirname(catalogPath), decodeURIComponent(entry.path));
  const present = await stat(sample).then(found => found.isDirectory() || found.isFile(), () => false);
  if (!present) {
    throw new Error(
      `No dataset at ${shown(sample)}. A preset is published beside the dataset it `
        + 'was captured against, so its file or store has to be where the catalog says.',
    );
  }
  const saveBytes = await readFile(options.savePath);
  const result = await trimSaveStateToPreset(saveBytes, options.datasetId, catalogPath);
  const target = presetPath(options.datasetId, catalogPath);
  let advertised = null;
  if (!options.dryRun) {
    await writeFile(target, result.bytes);
    // After the preset, so a failure to write it leaves the catalog pointing at
    // the file that is still there rather than at one that was never written.
    advertised = await repinCatalogSession(
      options.datasetId,
      result.sha256,
      result.bytes.byteLength,
      { catalogPath },
    );
  }
  return { ...result, advertised, target };
}

function parseArguments(argv) {
  const options = { datasetId: null, savePath: null, catalogPath: CATALOG_PATH, dryRun: false };
  for (let index = 0; index < argv.length; index += 1) {
    const argument = argv[index];
    if (argument === '--dry-run') {
      options.dryRun = true;
    } else if (argument === '--dataset') {
      options.datasetId = argv[index += 1] ?? null;
    } else if (argument === '--from') {
      options.savePath = argv[index += 1] ?? null;
    } else if (argument === '--catalog' && argv[index + 1] !== undefined) {
      options.catalogPath = path.resolve(argv[index += 1], 'datasets.json');
    } else {
      throw new Error(`Unrecognised argument ${JSON.stringify(argument)}.`);
    }
  }
  if (options.datasetId === null || options.savePath === null) {
    throw new Error(
      'Usage: node scripts/publish_session_preset.mjs --dataset <id> '
        + '--from <saved session file> [--catalog <folder with a datasets.json>] [--dry-run]',
    );
  }
  return options;
}

async function main() {
  const options = parseArguments(process.argv.slice(2));
  const published = await publishSessionPreset({
    datasetId: options.datasetId,
    savePath: path.resolve(options.savePath),
    catalogPath: options.catalogPath,
    dryRun: options.dryRun,
  });
  const { cellOrder } = published.identity;
  process.stdout.write(
    `${options.dryRun ? 'would write' : 'wrote'} ${shown(published.target)}\n`
      + `  ${published.bytes.byteLength} bytes, chunks: `
      + `${published.chunkIds.join(', ')}\n`
      + `  published as ${published.identity.datasetId}, `
      + `${published.identity.cellCount} cells, `
      + `${published.identity.varCount} genes, `
      + `cell order ${cellOrder.embedding === null ? 'on the obs names' : `in ${cellOrder.dimension}-D on ${cellOrder.embedding.key}`} `
      + `${cellOrder.digest}\n`
      + `  sha256 ${published.sha256}\n`
      + (options.dryRun
        ? `  ${shown(options.catalogPath)} would be repointed at that digest\n`
        : `  ${shown(options.catalogPath)} repointed at it (was ${
          published.advertised === null ? 'no session' : published.advertised.sha256})\n`)
      + (options.catalogPath === CATALOG_PATH
        ? '  now re-record the reviewed camera in tests/session-presets-contract.test.mjs, if it changed, before committing.\n'
        : '  publish both files beside the dataset.\n'),
  );
}

if (wasStarted(import.meta)) {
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
