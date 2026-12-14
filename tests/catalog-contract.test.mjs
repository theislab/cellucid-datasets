import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { lstat, readFile, readdir, stat } from 'node:fs/promises';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

import {
  GITHUB_MAX_FILE_BYTES,
  ZARR_METADATA_NAMES,
  compareCodePoints,
  describeStore,
  listStoreFiles,
  readArray,
  storeDigest,
} from '../scripts/anndata_store.mjs';

const REPOSITORY_ROOT = fileURLToPath(new URL('../', import.meta.url));
const ANNDATA_ROOT = path.join(REPOSITORY_ROOT, 'anndata');
const CATALOG_PATH = path.join(ANNDATA_ROOT, 'datasets.json');
const SOURCES_ROOT = path.join(REPOSITORY_ROOT, 'sources');
const BUILD_ENVIRONMENT_PATH = path.join(SOURCES_ROOT, 'build-environment.json');

/** The samples the picker offers, in catalog order; Suo opens by default. */
const EXPECTED_DATASET_IDS = Object.freeze(['suo', 'garcia', 'he', 'kanemaru', 'pancreas', 'pbmc10k']);
const DEFAULT_DATASET_ID = 'suo';
/**
 * Which pinned builder produces each published sample. A store builder
 * writes `anndata/<id>.zarr/`; the fetch places a sample that is its source
 * file, unchanged (a Cell Ranger `.h5` as 10x Genomics serves it), at the
 * path its build record names.
 */
const SOURCE_FILE_BUILDER = 'scripts/fetch_source_file.py';
const BUILDERS = Object.freeze({
  garcia: 'scripts/build_atlas.py',
  he: 'scripts/build_atlas.py',
  kanemaru: 'scripts/build_atlas.py',
  pancreas: 'scripts/build_pancreas.py',
  pbmc10k: SOURCE_FILE_BUILDER,
  suo: 'scripts/build_atlas.py',
});
const STORE_IDS = Object.freeze(EXPECTED_DATASET_IDS.filter((id) => BUILDERS[id] !== SOURCE_FILE_BUILDER));
const SOURCE_FILE_IDS = Object.freeze(EXPECTED_DATASET_IDS.filter((id) => BUILDERS[id] === SOURCE_FILE_BUILDER));
/**
 * `datasets.json` as the web app reads it (`anndata-catalog.js`,
 * `validateAnnDataCatalog`): these keys and no other, which the app refuses.
 */
const CATALOG_KEYS = Object.freeze(['datasets', 'default', 'schema']);
const CATALOG_SCHEMA = 2;
/**
 * A store states its name, citation and source in `uns['cellucid']`, which
 * the app prefers to anything the catalog says, so its entry says no more
 * than its name, and its version: the digest its pinned build records, which
 * names the store's content (the app keeps what it reads and computes of a
 * store folder across visits only under a version its catalog names). A
 * sample published as its source file states none of them:
 * its entry carries the citation and licence the app shows where the data is
 * shown (`citation`, `license`), as CC BY asks.
 */
const STORE_ENTRY_KEYS = Object.freeze(['id', 'name', 'path', 'session', 'version']);
const SOURCE_FILE_ENTRY_KEYS = Object.freeze(['citation', 'id', 'license', 'name', 'path', 'session']);
const CITATION_KEYS = Object.freeze(['text', 'url']);
const SESSION_KEYS = Object.freeze(['bytes', 'path', 'sha256']);
/** The app's portable dataset id rule (`isPortableDatasetId`). */
const PORTABLE_DATASET_ID = /^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,178}[A-Za-z0-9_-])?$/;
/**
 * GitHub Pages refuses to publish a site larger than 1 GB. The whole
 * repository is the site, so its published bytes are held to a budget with
 * room for a sixth sample or a rebuild that grows, instead of to the limit.
 */
const PAGES_SITE_LIMIT_BYTES = 1_000_000_000;
const PAGES_SITE_BUDGET_BYTES = 800_000_000;
/** The keys of `uns['cellucid']` read as values (the Cellucid-ready AnnData specification, §2); `outlierQuantiles` is described apart. */
const CELLUCID_KEYS = Object.freeze([
  'citation', 'defaults', 'description', 'id', 'name', 'schema', 'source', 'totalCounts',
]);
const DEFAULTS_KEYS = Object.freeze([
  'centroidMinPoints', 'embedding1d', 'embedding2d', 'embedding3d',
  'expression', 'geneIdColumn', 'knn', 'latentKey', 'normalizeEmbeddings', 'obsKeys',
  'vectorFieldDefault',
]);

/**
 * Every published store redistributes somebody else's atlas, so every one of
 * them carries a citation; a source record with a name and a URL but no
 * citation is the attribution failure this table exists to keep out.
 *
 * Each value was checked against the archive or publication it names, not
 * copied from an earlier record. Suo, Garcia and He are cited by their
 * published articles (authors, journal, year, DOI, as Crossref
 * records them) and named by the ArrayExpress accession that holds the study's
 * scRNA-seq libraries; for Suo that is E-MTAB-11343, not the study's Visium
 * accession E-MTAB-11341. Kanemaru is the fetal heart of the Developing Heart Cell Atlas
 * (every one of its ten donors is an atlas donor, and none is a donor of the
 * adult-heart study E-MTAB-12916); that study has deposited no RNA accession in
 * a public archive, so it is cited by its preprint DOI and named by its data
 * portal. The values originate in `sources/<id>.json`, which the pinned build
 * passes to `prepare()`; a citation edited into a store alone would be gone at
 * the next rebuild and fails the store digest here.
 */
const SOURCE_EXPECTATIONS = Object.freeze({
  suo: {
    source: {
      name: 'E-MTAB-11343',
      url: 'https://www.ebi.ac.uk/biostudies/arrayexpress/studies/E-MTAB-11343',
    },
    citation: {
      text: 'Suo C, Dann E, Goh I, et al. Mapping the developing human immune system across organs. Science. 2022;376(6597):eabo0510. doi:10.1126/science.abo0510.',
      url: 'https://doi.org/10.1126/science.abo0510',
    },
  },
  garcia: {
    source: {
      name: 'E-MTAB-10551',
      url: 'https://www.ebi.ac.uk/biostudies/arrayexpress/studies/E-MTAB-10551',
    },
    citation: {
      text: 'Garcia-Alonso L, Lorenzi V, Mazzeo CI, et al. Single-cell roadmap of human gonadal development. Nature. 2022;607(7919):540–547. doi:10.1038/s41586-022-04918-4.',
      url: 'https://doi.org/10.1038/s41586-022-04918-4',
    },
  },
  he: {
    source: {
      name: 'E-MTAB-11278',
      url: 'https://www.ebi.ac.uk/biostudies/arrayexpress/studies/E-MTAB-11278',
    },
    citation: {
      text: 'He P, Lim K, Sun D, et al. A human fetal lung cell atlas uncovers proximal-distal gradients of differentiation and key regulators of epithelial fates. Cell. 2022;185(25):4841–4860.e25. doi:10.1016/j.cell.2022.11.005.',
      url: 'https://doi.org/10.1016/j.cell.2022.11.005',
    },
  },
  kanemaru: {
    source: {
      name: 'Developing Heart Cell Atlas',
      url: 'https://www.heartcellatlas.org/foetal.html',
    },
    citation: {
      text: 'Cranley J, Kanemaru K, Bayraktar S, Knight-Schrijver V, et al. Developmental Dynamics of Human Cardiogenesis: A multi-omic reference and its disruption in Trisomy 21. bioRxiv. 2024. doi:10.1101/2024.04.29.591736.',
      url: 'https://doi.org/10.1101/2024.04.29.591736',
    },
  },
  pancreas: {
    source: {
      name: 'scVelo pancreas (GSE132188 E15.5)',
      url: 'https://raw.githubusercontent.com/theislab/scvelo_notebooks/f6cad69fd509be44c8453205309f4c3c3c37ba34/data/Pancreas/endocrinogenesis_day15.h5ad',
    },
    citation: {
      text: 'Bastidas-Ponce A, Tritschler S, Dony L, Scheibner K, Tarquis-Medina M, Salinno C, Schirge S, Burtscher I, Böttcher A, Theis FJ, Lickert H, Bakhti M. Comprehensive single cell mRNA profiling reveals a detailed roadmap for pancreatic endocrinogenesis. Development. 2019;146(12):dev173849. doi:10.1242/dev.173849.',
      url: 'https://doi.org/10.1242/dev.173849',
    },
  },
});

/**
 * A categorical obs field every cell shares is offered in the color menu, in
 * the filter panel and in the legend, and every one of them does nothing: the
 * embedding comes back one flat color, the filter selects all cells or none,
 * the legend prints one row. That is a published coloring that cannot answer a
 * question, and it costs a user a click to find out.
 *
 * It is not, however, a defect on its own, which is why this is a named list
 * and not a rule. Suo's `LVL0` is the published lineage subset: a constant
 * `LVL0` is the evidence that the documented selection held. The others are
 * sources that genuinely carry one value -- a single-organ study publishing
 * `organ`, or a cross-study integration covariate that does not vary inside one
 * study. A column something upstream collapsed would be a defect, and nothing
 * here is in that state. The list fails the moment a new flat coloring is
 * published or an old one starts to carry information.
 */
const CONSTANT_OBS_FIELDS = Object.freeze({
  'garcia/organ': 'Gonad',
  'garcia/integration_biological_unit': 'Cell',
  'garcia/integration_library_platform_coarse': '5GEX',
  'he/organ': 'Lung',
  'he/integration_biological_unit': 'Cell',
  'he/integration_sample_status': 'Fresh',
  'he/integration_library_platform_coarse': '5GEX',
  'kanemaru/organ': 'Heart',
  'suo/integration_biological_unit': 'Cell',
  'suo/integration_sample_status': 'Fresh',
  'suo/LVL0': 'Haematopoeitic_lineage',
});
const PRODUCER_MODULE_PATH = /^src\/cellucid\/(?:[A-Za-z0-9_]+\/)*[A-Za-z0-9_]+\.py$/;
/** cellucid-python's checkout, which holds the documentation site: beside this one, or where the variable names it. */
const PYTHON_REPOSITORY = process.env.CELLUCID_PYTHON_ROOT
  ? path.resolve(process.env.CELLUCID_PYTHON_ROOT)
  : path.resolve(REPOSITORY_ROOT, '..', 'cellucid-python');

/**
 * Whether what a contract reads of a sibling repository is absent and the
 * contract may go without it. Where siblings are required
 * (`CELLUCID_REQUIRE_SIBLINGS=1`) it is a failure: a contract that skips in the
 * job that is the gate holds nothing.
 */
function absentSibling(present, what, env = process.env) {
  if (present) return false;
  assert.notEqual(env.CELLUCID_REQUIRE_SIBLINGS, '1', `${what}, and CELLUCID_REQUIRE_SIBLINGS=1 asks for it`);
  return true;
}

const sha256 = (bytes) => createHash('sha256').update(bytes).digest('hex');
const readJson = async (file) => JSON.parse(await readFile(file, 'utf8'));
const catalog = await readJson(CATALOG_PATH);

function assertExactKeys(value, keys, label, optional = []) {
  assert.ok(
    value !== null && typeof value === 'object' && !Array.isArray(value),
    `${label} must be an object`
  );
  const required = keys.filter((key) => !optional.includes(key));
  for (const key of required) {
    assert.ok(Object.hasOwn(value, key), `${label} is missing '${key}'`);
  }
  for (const key of Object.keys(value)) {
    assert.ok(keys.includes(key), `${label} has the unknown key '${key}'`);
  }
}

function storeDirectory(datasetId) {
  return path.join(ANNDATA_ROOT, `${datasetId}.zarr`);
}

test('anndata/datasets.json is the exact schema-2 catalog of the published samples', async () => {
  assertExactKeys(catalog, CATALOG_KEYS, 'datasets.json');
  assert.equal(catalog.schema, CATALOG_SCHEMA);
  assert.equal(catalog.default, DEFAULT_DATASET_ID, 'Suo must remain the catalog default');
  assert.ok(Array.isArray(catalog.datasets), 'datasets must be a list');
  assert.deepEqual(
    catalog.datasets.map((entry) => entry.id),
    [...EXPECTED_DATASET_IDS],
    'datasets.json must list exactly the published samples, in picker order'
  );
  for (const [index, entry] of catalog.datasets.entries()) {
    const label = `datasets[${index}]`;
    assert.match(entry.id, PORTABLE_DATASET_ID, `${label}.id must be a portable dataset id`);
    const provenance = await readJson(path.join(SOURCES_ROOT, `${entry.id}.json`));
    if (STORE_IDS.includes(entry.id)) {
      assertExactKeys(entry, STORE_ENTRY_KEYS, label, ['session']);
      // The picker and the opening name a sample from the catalog before its store is read, so the
      // catalog carries the name its store gives itself, word for word (never its id).
      assert.equal(
        entry.name,
        provenance.anndata_contract.uns_cellucid.name,
        `${label}.name must be the store's own uns['cellucid']['name']`
      );
      assert.equal(
        entry.path,
        `${encodeURIComponent(entry.id)}.zarr/`,
        `${label}.path must name the store folder <id>.zarr/, canonically encoded`
      );
      // The store's digest as its build recorded it (which the store's own test measures it against): written by
      // the recording build, never by hand.
      assert.equal(
        entry.version,
        provenance.anndata_contract.recorded.store.sha256,
        `${label}.version must be the store digest sources/${entry.id}.json records; a build with --record writes it`
      );
    } else {
      assertExactKeys(entry, SOURCE_FILE_ENTRY_KEYS, label, ['session']);
      // The file names itself nowhere: the catalog's name is its name, before and after it is read.
      const published = provenance.published_file;
      assert.equal(entry.name, published.name, `${label}.name must be the name sources/${entry.id}.json records`);
      assert.equal(
        published.path,
        `anndata/${decodeURIComponent(entry.path)}`,
        `${label}.path must name the file sources/${entry.id}.json publishes`
      );
      assert.equal(
        entry.path,
        encodeURIComponent(path.posix.basename(published.path)),
        `${label}.path must name the file directly in anndata/, canonically encoded`
      );
      assertExactKeys(entry.citation, CITATION_KEYS, `${label}.citation`);
      assert.deepEqual(entry.citation, provenance.citation, `${label}.citation must be the one sources/${entry.id}.json records`);
      assert.equal(entry.license, provenance.license.spdx, `${label}.license must be the licence sources/${entry.id}.json records`);
    }
    assert.ok(Object.hasOwn(entry, 'session'), `${label} must publish its starting view`);
    assertExactKeys(entry.session, SESSION_KEYS, `${label}.session`);
    assert.equal(entry.session.path, `${encodeURIComponent(entry.id)}.cellucid-session`);
    const bytes = await readFile(path.join(ANNDATA_ROOT, decodeURIComponent(entry.session.path)));
    assert.equal(entry.session.bytes, bytes.length, `${label}.session.bytes must be the file's exact length`);
    assert.equal(entry.session.sha256, sha256(bytes), `${label}.session.sha256 must be the file's digest`);
  }
  assert.equal(
    `${JSON.stringify(catalog, null, 2)}\n`,
    await readFile(CATALOG_PATH, 'utf8'),
    'datasets.json must be written as two-space JSON with one trailing newline'
  );
});

test('anndata/ holds the catalog, the listed samples and their starting views, and nothing else', async () => {
  const expected = ['datasets.json'];
  for (const entry of catalog.datasets) {
    expected.push(decodeURIComponent(entry.path.replace(/\/$/, '')), `${entry.id}.cellucid-session`);
  }
  const present = [];
  for (const entry of await readdir(ANNDATA_ROOT, { withFileTypes: true })) {
    // A hidden entry is a build's working state (a stage, a set-aside store,
    // a publication lock), which .gitignore keeps out of the repository.
    if (entry.name.startsWith('.')) continue;
    present.push(entry.name);
    if (entry.name.endsWith('.zarr')) {
      assert.ok(entry.isDirectory(), `anndata/${entry.name} must be a store folder`);
    } else {
      assert.ok(entry.isFile(), `anndata/${entry.name} must be a regular file`);
    }
  }
  assert.deepEqual(present.sort(compareCodePoints), expected.sort(compareCodePoints));
  const gitignore = await readFile(path.join(REPOSITORY_ROOT, '.gitignore'), 'utf8');
  assert.match(
    gitignore,
    /^\/anndata\/\.\*$/m,
    '.gitignore must keep every hidden entry beside the stores out of the repository'
  );
});

test('GitHub Pages serves the dot-files of the stores (.nojekyll at the site root)', async () => {
  // Jekyll hides every path that starts with "." or "_": without .nojekyll a
  // store's .zarray, .zattrs, .zgroup and .zmetadata are not published, and
  // the web app cannot open a single array.
  const marker = await lstat(path.join(REPOSITORY_ROOT, '.nojekyll'));
  assert.ok(marker.isFile(), '.nojekyll must be a regular file at the repository root');
});

for (const datasetId of STORE_IDS) {
  test(`${datasetId} is a Cellucid-ready AnnData Zarr store that names itself`, async () => {
    const directory = storeDirectory(datasetId);
    const provenance = await readJson(path.join(SOURCES_ROOT, `${datasetId}.json`));
    const contract = provenance.anndata_contract;
    const described = await describeStore(directory);
    const { metadata } = described;

    assert.deepEqual(metadata['.zgroup'], { zarr_format: 2 }, 'the store must be a Zarr v2 group');
    assert.deepEqual(
      metadata['.zattrs'],
      { 'encoding-type': 'anndata', 'encoding-version': '0.1.0' },
      'the root must carry the AnnData encoding'
    );
    // The web app learns every group and array from .zmetadata alone, since a
    // browser cannot list a folder: every metadata document on disk must be
    // in it, exactly as the file beside it states it.
    const onDisk = (await listStoreFiles(directory)).filter((relative) =>
      ZARR_METADATA_NAMES.includes(path.posix.basename(relative))
    );
    assert.deepEqual(Object.keys(metadata).sort(compareCodePoints), onDisk);
    for (const relative of onDisk) {
      const stated = { ...metadata[relative] };
      if (relative.endsWith('.zgroup')) delete stated.consolidated_metadata;
      assert.deepEqual(stated, await readJson(path.join(directory, relative)), `.zmetadata states ${relative}`);
    }

    assert.equal(described.x?.encoding, 'csc_matrix', 'X must be stored gene-major');
    const [nObs, nVars] = described.x.shape;
    assert.deepEqual(
      [nObs, nVars],
      contract.recorded.expression.shape,
      'X must have the shape the pinned build recorded'
    );
    const graph = metadata['obsp/connectivities/.zattrs'];
    assert.equal(graph?.['encoding-type'], 'csr_matrix', 'obsp/connectivities must be a csr_matrix');
    assert.deepEqual(graph.shape, [nObs, nObs]);
    for (const [key, { shape, dtype }] of Object.entries(described.obsm)) {
      assert.equal(dtype, '<f4', `obsm/${key} must be float32`);
      assert.equal(shape[0], nObs, `obsm/${key} must hold one row per cell`);
    }

    // The cells in priority order (seed 0), as prepare() writes them
    // (tests/test_anndata_stores.py checks the order itself).
    const { priority, ...cellucid } = described.cellucid;
    assert.deepEqual(cellucid, contract.uns_cellucid, "uns['cellucid'] must be the one sources/ records");
    assert.equal(Number(priority?.seed), 0, "uns['cellucid']['priority'] must name seed 0");
    assert.equal(Number(priority?.specVersion), 1, "uns['cellucid']['priority'] must follow version 1 of the subsampling specification");
    assert.equal(Number(priority?.nObs), nObs, "uns['cellucid']['priority'] must record the file's cell count (nObs)");
    assert.ok(Array.isArray(priority.levels) && priority.levels.length > 0, "uns['cellucid']['priority'] must list its prefix levels");
    // The latent space's outlier quantiles: one float32 vector per cell for
    // every categorical field prepare() scores (the specification, §2).
    if (cellucid.defaults?.latentKey !== undefined) {
      const fields = Object.entries(described.outlierQuantiles?.fields ?? {});
      assert.ok(fields.length > 0, `${datasetId} must store outlier quantiles in its latent space`);
      for (const [key, { shape, dtype }] of fields) {
        assert.deepEqual([shape, dtype], [[nObs], '<f4'], `outlierQuantiles/fields/${key}`);
      }
    }
    assertExactKeys(cellucid, CELLUCID_KEYS, "uns['cellucid']", ['citation', 'defaults', 'description', 'source']);
    assert.equal(cellucid.schema, 1);
    assert.equal(cellucid.id, datasetId, "uns['cellucid']['id'] must be the catalog id");
    assert.equal(described.title, cellucid.name, "uns['title'] must be the dataset name");
    assert.deepEqual(
      { source: cellucid.source, citation: cellucid.citation },
      SOURCE_EXPECTATIONS[datasetId],
      `${datasetId} must credit the study it redistributes`
    );
    const defaults = cellucid.defaults;
    assertExactKeys(defaults, DEFAULTS_KEYS, "uns['cellucid']['defaults']", DEFAULTS_KEYS);
    for (const slot of ['embedding1d', 'embedding2d', 'embedding3d']) {
      const key = defaults[slot];
      const dimension = Number(slot[9]);
      assert.ok(
        Object.hasOwn(described.obsm, key) && described.obsm[key].shape[1] >= dimension,
        `defaults.${slot} must name an obsm array at least ${dimension} wide`
      );
    }
    assert.ok(Object.hasOwn(described.obsm, defaults.latentKey), 'defaults.latentKey must name an obsm array');
    if (Object.hasOwn(defaults, 'vectorFieldDefault')) {
      // scVelo's naming: the field <field> on X_<basis> is obsm['<field>_<basis>'].
      const fields = Object.keys(described.obsm).filter(
        (key) =>
          key.startsWith(`${defaults.vectorFieldDefault}_`)
          && Object.hasOwn(described.obsm, `X_${key.slice(defaults.vectorFieldDefault.length + 1)}`)
      );
      assert.ok(fields.length > 0, 'defaults.vectorFieldDefault must name a field the store holds');
    }
  });

  test(`${datasetId} is byte for byte the store its pinned build recorded`, async () => {
    const provenance = await readJson(path.join(SOURCES_ROOT, `${datasetId}.json`));
    assert.equal(provenance.schema_version, 4);
    assert.equal(provenance.dataset_id, datasetId);
    assert.equal(provenance.builder, BUILDERS[datasetId]);
    await stat(path.join(REPOSITORY_ROOT, provenance.builder));
    const contract = provenance.anndata_contract;
    assert.equal(contract.store, `anndata/${datasetId}.zarr`);
    assert.equal(contract.zarr_format, 2);
    const { largest_file: largest, ...measured } = await storeDigest(storeDirectory(datasetId));
    assert.deepEqual(
      measured,
      contract.recorded.store,
      `anndata/${datasetId}.zarr differs from the store sources/${datasetId}.json records; `
        + 'a store is rebuilt by its pinned build, never edited'
    );
    assert.ok(
      largest.bytes <= GITHUB_MAX_FILE_BYTES,
      `${largest.path} is ${largest.bytes} bytes, more than GitHub accepts in one file`
    );
  });

  test(`${datasetId} names every constant categorical field it publishes`, async () => {
    const directory = storeDirectory(datasetId);
    const { metadata } = await describeStore(directory);
    const constant = {};
    for (const name of Object.keys(metadata)) {
      const match = /^obs\/([^/]+)\/\.zattrs$/.exec(name);
      if (match === null || metadata[name]['encoding-type'] !== 'categorical') continue;
      const column = match[1];
      const { values: codes } = await readArray(directory, metadata, `obs/${column}/codes`);
      const { values: categories } = await readArray(directory, metadata, `obs/${column}/categories`);
      const used = new Set(codes);
      if (used.size === 1 && !used.has(-1)) {
        constant[`${datasetId}/${column}`] = categories[codes[0]];
      }
    }
    const expected = Object.fromEntries(
      Object.entries(CONSTANT_OBS_FIELDS).filter(([key]) => key.startsWith(`${datasetId}/`))
    );
    assert.deepEqual(constant, expected);
  });
}

for (const datasetId of SOURCE_FILE_IDS) {
  test(`${datasetId} is its source file, byte for byte, as its build record pins it`, async () => {
    const provenance = await readJson(path.join(SOURCES_ROOT, `${datasetId}.json`));
    assert.equal(provenance.schema_version, 4);
    assert.equal(provenance.dataset_id, datasetId);
    assert.equal(provenance.builder, BUILDERS[datasetId]);
    await stat(path.join(REPOSITORY_ROOT, provenance.builder));
    const file = path.join(REPOSITORY_ROOT, ...provenance.published_file.path.split('/'));
    const bytes = await readFile(file);
    // What fetch_source_file.py checks before it places the file: the
    // publisher's bytes, unchanged.
    assert.deepEqual(
      { size_bytes: bytes.length, sha256: sha256(bytes) },
      { size_bytes: provenance.source.size_bytes, sha256: provenance.source.sha256 },
      `${provenance.published_file.path} must be the source sources/${datasetId}.json pins; `
        + `it is placed by ${provenance.builder}, never edited`
    );
    assert.ok(bytes.length <= GITHUB_MAX_FILE_BYTES, `${provenance.published_file.path} is larger than GitHub accepts in one file`);
    assert.match(provenance.source.url, /^https:\/\//, 'the source is fetched over https');
  });
}

test('every published file fits GitHub, and the site fits GitHub Pages with room to spare', async (t) => {
  let siteBytes = 0;
  const walk = async (directory) => {
    for (const entry of await readdir(directory, { withFileTypes: true })) {
      if (entry.name === '.git') continue;
      const absolute = path.join(directory, entry.name);
      if (entry.isDirectory()) {
        await walk(absolute);
      } else if (entry.isFile()) {
        const { size } = await stat(absolute);
        assert.ok(size <= GITHUB_MAX_FILE_BYTES, `${absolute} is larger than GitHub accepts in one file`);
        siteBytes += size;
      }
    }
  };
  const sizes = [];
  for (const datasetId of STORE_IDS) {
    const { total_bytes: bytes, file_count: files } = await storeDigest(storeDirectory(datasetId));
    sizes.push(`${datasetId}: ${(bytes / 1e6).toFixed(1)} MB in ${files} files`);
  }
  for (const datasetId of SOURCE_FILE_IDS) {
    const { published_file: published } = await readJson(path.join(SOURCES_ROOT, `${datasetId}.json`));
    const { size } = await stat(path.join(REPOSITORY_ROOT, ...published.path.split('/')));
    sizes.push(`${datasetId}: ${(size / 1e6).toFixed(1)} MB in 1 file`);
  }
  await walk(ANNDATA_ROOT);
  t.diagnostic(`${sizes.join('; ')}; anndata/ ${(siteBytes / 1e6).toFixed(1)} MB`);
  assert.ok(
    siteBytes <= PAGES_SITE_BUDGET_BYTES,
    `anndata/ is ${siteBytes} bytes, over the ${PAGES_SITE_BUDGET_BYTES}-byte budget kept below `
      + `the ${PAGES_SITE_LIMIT_BYTES}-byte GitHub Pages site limit`
  );
});

test('the pinned producer manifest agrees with the files it enumerates', async () => {
  const environment = await readJson(BUILD_ENVIRONMENT_PATH);
  assert.equal(environment.schema_version, 2);
  const producer = environment.cellucid_producer;
  const sourceFiles = producer.source_files;
  assert.ok(
    Array.isArray(sourceFiles) && sourceFiles.length > 0,
    'the producer manifest must enumerate the pinned modules by path, because '
      + 'a directory pattern lets a removed file leave the pin without a trace'
  );
  const paths = sourceFiles.map((entry) => entry.path);
  assert.deepEqual(paths, [...paths].sort(), 'producer source_files must be in LC_ALL=C path order');
  assert.equal(new Set(paths).size, paths.length, 'producer source_files must name each path once');
  for (const relative of paths) assert.match(relative, PRODUCER_MODULE_PATH);
  assert.ok(
    paths.includes('src/cellucid/prepare_data/_store.py'),
    'the pin must reach the module that writes the store'
  );
  const manifest = sourceFiles.map((entry) => `${entry.sha256}  ${entry.path}\n`).join('');
  assert.equal(
    sha256(Buffer.from(manifest, 'utf8')),
    producer.source_tree_manifest_sha256,
    'the recorded producer manifest digest must be the digest of exactly the source_files list'
  );
});

/**
 * The documentation site lists every sample's upstream study in one table, and
 * a reader cites from it. Each row must link exactly the upstream study that
 * `sources/<id>.json` records: `upstream_url` for the four atlases, which is
 * also the `source.url` their stores publish, and `geo_url` for Pancreas,
 * whose `source.url` is the commit-pinned file rather than the study.
 */
const PROVENANCE_DOCS_PATH = 'docs/user_guide/web_app/b_data_loading/12_sample_dataset_provenance.md';

async function isDirectory(directory) {
  try {
    return (await stat(directory)).isDirectory();
  } catch {
    return false;
  }
}

test('a required sibling that is absent fails, and an optional one skips', () => {
  assert.equal(absentSibling(true, 'present', { CELLUCID_REQUIRE_SIBLINGS: '1' }), false);
  assert.equal(absentSibling(false, 'absent', {}), true);
  assert.equal(absentSibling(false, 'absent', { CELLUCID_REQUIRE_SIBLINGS: '0' }), true);
  assert.throws(() => absentSibling(false, 'absent', { CELLUCID_REQUIRE_SIBLINGS: '1' }), /asks for it/);
});

test('the documented upstream study of every sample is the one it declares', async (t) => {
  const what = 'the cellucid-python repository, which holds the documentation, is not checked out beside this one';
  if (absentSibling(await isDirectory(PYTHON_REPOSITORY), what)) {
    t.skip(what);
    return;
  }
  const page = await readFile(path.join(PYTHON_REPOSITORY, PROVENANCE_DOCS_PATH), 'utf8');
  for (const datasetId of EXPECTED_DATASET_IDS) {
    const provenance = await readJson(path.join(SOURCES_ROOT, `${datasetId}.json`));
    const studyUrl = provenance.source.upstream_url ?? provenance.source.geo_url;
    assert.equal(typeof studyUrl, 'string', `sources/${datasetId}.json must record the upstream study's URL`);
    if (provenance.source.upstream_url !== undefined) {
      // Where the sample is shown: a store's own uns['cellucid']['source'],
      // or the catalog's citation of a file that states none.
      const declared = STORE_IDS.includes(datasetId)
        ? provenance.anndata_contract.uns_cellucid.source.url
        : catalog.datasets.find((entry) => entry.id === datasetId).citation.url;
      assert.equal(
        provenance.source.upstream_url,
        declared,
        `${datasetId}: the sample must publish the upstream study its build record names`
      );
    }
    const rows = page
      .split('\n')
      .filter((line) => line.startsWith('|') && line.includes(`| \`${datasetId}\` |`));
    assert.equal(rows.length, 1, `${PROVENANCE_DOCS_PATH} must list ${datasetId} in exactly one row`);
    const link = rows[0].split('|').at(-2).trim().match(/^\[[^\]]+\]\(([^)]+)\)/);
    assert.ok(link, `${datasetId}: the upstream-study cell must open with a Markdown link`);
    assert.equal(link[1], studyUrl, `${datasetId}: the documented upstream study must be the recorded one`);
  }
});

/**
 * What each sample's cell totals cover (the specification's `totalCounts`
 * `over`): the four atlases' sources hold their 8,192-gene integration panels
 * and no whole-transcriptome totals, so their totals are over that panel
 * (`"source panel"`); Pancreas's are over all 27,998 source genes,
 * before the public gene selection (`"all genes"`). The build passes the
 * record's `over` to `prepare(total_counts_over=)`.
 */
const TOTAL_COUNTS_OVER = Object.freeze({
  garcia: 'source panel', he: 'source panel', kanemaru: 'source panel', pancreas: 'all genes', suo: 'source panel',
});

test('every store records what its cell totals cover, and the build passes it to prepare()', async () => {
  assert.deepEqual(Object.keys(TOTAL_COUNTS_OVER).sort(), [...STORE_IDS].sort());
  for (const datasetId of STORE_IDS) {
    const provenance = await readJson(path.join(SOURCES_ROOT, `${datasetId}.json`));
    assert.deepEqual(
      provenance.anndata_contract.uns_cellucid.totalCounts,
      { field: 'total_counts', over: TOTAL_COUNTS_OVER[datasetId] },
      `sources/${datasetId}.json: uns['cellucid']['totalCounts']`
    );
  }
  for (const script of new Set(STORE_IDS.map((datasetId) => BUILDERS[datasetId]))) {
    const source = await readFile(path.join(REPOSITORY_ROOT, script), 'utf8');
    assert.match(source, /total_counts_over=uns\["totalCounts"\]\["over"\]/, `${script} passes what the totals cover`);
  }
});

/**
 * A citation a researcher can cite from the dataset card: authors, a year,
 * and a DOI or a link (a title and an accession
 * alone). Read from `sources/<id>.json`, which the pinned build passes to
 * `prepare()`, and from the store it published.
 */
test('every store cites a reference with its authors, a year and a DOI or link', async () => {
  for (const datasetId of STORE_IDS) {
    const provenance = await readJson(path.join(SOURCES_ROOT, `${datasetId}.json`));
    // What the store publishes (uns['cellucid']['citation']) and the card shows.
    const citation = provenance.anndata_contract.uns_cellucid.citation;
    const label = `sources/${datasetId}.json anndata_contract.uns_cellucid.citation`;
    assert.equal(typeof citation?.text, 'string', `${label} has no text`);
    assert.match(citation.text, /^[A-Z][\p{L}'-]+(?: [\p{L}'-]+)* [A-Z]{1,3}, /u, `${label} names no authors (Surname AB, …)`);
    assert.match(citation.text, /\b(19|20)\d{2}\b/, `${label} has no year`);
    assert.match(citation.text, /doi:10\.\d{4,9}\//, `${label} has no DOI`);
    assert.match(citation.url ?? '', /^https:\/\/doi\.org\/10\.\d{4,9}\//, `${label} links no DOI`);
    assert.equal(citation.url, `https://doi.org/${citation.text.match(/doi:(\S+?)\.?$/)[1]}`, `${label}: the link is its DOI`);
    // The build record's own citation says the same reference.
    assert.equal(provenance.citation.text, citation.text, `sources/${datasetId}.json: one citation`);
    assert.deepEqual(citation, SOURCE_EXPECTATIONS[datasetId].citation, `${datasetId}: the citation this test was checked against`);
  }
});

/**
 * A sample published as its source file is a vendor's public dataset, cited
 * as its publisher asks: its title, the publisher, the year, and the page it
 * is published on. Its licence names the attribution the catalog shows with
 * the citation. Read from `sources/<id>.json`; the catalog entry carries the
 * same (`anndata/datasets.json is the exact schema-2 catalog`).
 */
const SOURCE_FILE_EXPECTATIONS = Object.freeze({
  pbmc10k: {
    citation: {
      text: '10k PBMCs from a Healthy Donor (v3 chemistry), Single Cell Gene Expression Dataset by Cell Ranger 3.0.0. 10x Genomics. 2018.',
      url: 'https://www.10xgenomics.com/datasets/10-k-pbm-cs-from-a-healthy-donor-v-3-chemistry-3-standard-3-0-0',
    },
    license: {
      spdx: 'CC-BY-4.0',
      url: 'https://creativecommons.org/licenses/by/4.0/',
      attribution: '10x Genomics, licensed under CC BY 4.0. Unmodified.',
    },
  },
});

test('every sample published as its source file is cited and licensed as its publisher asks', async () => {
  assert.deepEqual(Object.keys(SOURCE_FILE_EXPECTATIONS).sort(), [...SOURCE_FILE_IDS].sort());
  for (const datasetId of SOURCE_FILE_IDS) {
    const provenance = await readJson(path.join(SOURCES_ROOT, `${datasetId}.json`));
    const label = `sources/${datasetId}.json`;
    assert.match(provenance.citation.text, /\b(19|20)\d{2}\b/, `${label} citation has no year`);
    assert.match(provenance.citation.url, /^https:\/\//, `${label} citation links no page`);
    assert.equal(provenance.citation.url, provenance.source.upstream_url, `${label}: the citation links the page the file is published on`);
    assert.deepEqual(
      { citation: provenance.citation, license: provenance.license },
      SOURCE_FILE_EXPECTATIONS[datasetId],
      `${datasetId}: the citation and licence this test was checked against`
    );
  }
});
