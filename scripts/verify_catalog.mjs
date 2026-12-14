#!/usr/bin/env node
/**
 * Open every sample of this repository's catalog in the viewer, end to end.
 *
 * Serves the viewer checkout beside this repository and this repository on
 * loopback (`local_site.mjs`), points the app at the local catalog with
 * `?sampleCatalog=`, and walks the sample picker in headless Chromium the way
 * a reader does. For each sample, in catalog order, it checks that:
 *
 * - the dataset opens under the name the catalog gives it (its store's own,
 *   or the catalog's for a file that names itself nowhere), with every cell,
 *   and its opening ends as the web suite waits for one
 *   (`tests/browser/helpers/dataset-ready.mjs`): its gene list is read and its
 *   history has begun, which it does only once the starting view is applied;
 * - its starting view is applied: the page read the published
 *   `.cellucid-session` the catalog names, said no failure, and its history
 *   begins at that file's one root, every part of the state the file holds
 *   the file's value (the one proof for the empty view, whose values are
 *   those a page shows anyway); the camera and the data mapping are the
 *   root's, with the buttons its page chrome names pressed (the selection
 *   tool); a view of an embedding draws every cell, colored by the field it
 *   names, and the empty view of a sample that stores no embedding draws none
 *   and says so;
 * - another categorical field colors the cells (the first one of the sample
 *   with more than one category, other than the starting view's), where the
 *   sample has one;
 * - a gene colors the cells (the sample's first gene);
 *
 * and that no notification reports a failure and the page logs no error. What
 * each sample should show is read out of it by the viewer's own reader
 * (`openCatalogDataset`). It prints how long each step took and exits non-zero
 * on the first failure.
 *
 *   node scripts/verify_catalog.mjs [--dataset <id>]... [--screenshots <dir>]
 */

import { mkdir, readFile } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import { loadPublishRule, openCatalogDataset, readStartingView } from './publish_session_preset.mjs';
import {
  REPOSITORY_ROOT,
  launchBrowser,
  notifications,
  recordNotifications,
  startLocalSite,
} from './local_site.mjs';

const ANNDATA_ROOT = path.join(REPOSITORY_ROOT, 'anndata');
const PROBLEM = /fail|error|unavailable|could not|refus/i;

/** What one sample should show, read out of it by the viewer's reader and from its published view. */
async function planFor(entry, rule) {
  const bytes = await readFile(path.join(ANNDATA_ROOT, decodeURIComponent(entry.session.path)));
  // The starting view as the application reads it: its one root's values.
  const { manifest, root, values } = await readStartingView(bytes, rule);
  const startingField = values['active-field'].views[0];
  if (startingField !== null && (startingField.source !== 'obs' || typeof startingField.key !== 'string')) {
    throw new Error(`${entry.id}: the starting view colors the live view by ${JSON.stringify(startingField)}; it colors by an obs field or by nothing.`);
  }
  const source = await openCatalogDataset(entry, rule);
  try {
    const adapter = source.getAdapter();
    const metadata = await source.getMetadata(entry.id);
    // The first categorical field, in the sample's order, with more than one
    // category, other than the one the view starts colored by.
    const field = adapter.getObsFields().fields.find(candidate => candidate.kind === 'category'
      && candidate.key !== startingField?.key
      && (candidate.categories?.length ?? candidate.categoryCount ?? 0) > 1)?.key ?? null;
    const [gene] = (await adapter.getGeneList()).fields;
    return {
      id: entry.id,
      name: metadata.name,
      cells: metadata.stats.n_cells,
      // The published file the page reads, and its one root's value of each part of the state, by hash.
      session: entry.session.path,
      rootValues: root.after,
      startingField: startingField?.key ?? null,
      // Whether the view draws an embedding, or is the empty view of a sample that stores none.
      drawn: values.views.views[0].embedding !== null,
      orbit: values.camera.views[0].orbit,
      pressed: manifest.chrome.pressed,
      enabled: values.mapping.embeddings.enabled,
      field,
      gene: gene.key,
    };
  } finally {
    source.clear();
  }
}

/**
 * Wait until the live view is colored by `key` of `source` with its values
 * read. A field the app read before it was chosen (one it reads on opening)
 * shows no loading notice of its own, so the state is what is waited on.
 */
function coloredBy(page, source, key) {
  return page.waitForFunction(({ source: wantedSource, key: wantedKey }) => {
    const state = window._cellucidState;
    if (state.activeFieldSource !== wantedSource) return false;
    const field = wantedSource === 'var'
      ? state.varData?.fields?.[state.activeVarFieldIndex]
      : state.obsData?.fields?.[state.activeFieldIndex];
    return field?.key === wantedKey && field.loaded === true;
  }, { source, key }, { timeout: 300_000 });
}

function parseArguments(argv) {
  const options = { datasets: [], screenshots: null };
  for (let index = 0; index < argv.length; index += 1) {
    const argument = argv[index];
    if (argument === '--dataset') options.datasets.push(argv[index += 1]);
    else if (argument === '--screenshots') options.screenshots = argv[index += 1];
    else throw new Error(`Unrecognised argument ${JSON.stringify(argument)}.`);
  }
  return options;
}

/**
 * @param {{datasets: string[], screenshots: string|null}} options
 * @returns {Promise<object[]>} One timing record per sample.
 */
export async function verifyCatalog(options) {
  const catalog = JSON.parse(await readFile(path.join(ANNDATA_ROOT, 'datasets.json'), 'utf8'));
  const entries = catalog.datasets.filter(
    entry => options.datasets.length === 0 || options.datasets.includes(entry.id)
  );
  const rule = await loadPublishRule();
  const plans = [];
  for (const entry of entries) plans.push(await planFor(entry, rule));
  if (options.screenshots !== null) await mkdir(options.screenshots, { recursive: true });

  const site = await startLocalSite();
  const browser = await launchBrowser();
  const results = [];
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    page.on('console', message => {
      if (message.type() === 'error') errors.push(message.text());
    });
    await recordNotifications(page);
    // Each starting view the page read: its file's name in this repository and the status it was answered with.
    const presetReads = [];
    page.on('response', response => {
      const name = decodeURIComponent(new URL(response.url()).pathname.split('/').at(-1));
      if (plans.some(plan => plan.session === name)) presetReads.push({ name, status: response.status() });
    });
    const shoot = async (name) => {
      if (options.screenshots !== null) {
        await page.screenshot({ path: path.join(options.screenshots, `${name}.png`) });
      }
    };

    let started = Date.now();
    await page.goto(site.sampleUrl(plans[0].id), { waitUntil: 'domcontentloaded' });
    try {
      await page.locator('#welcome-modal').waitFor({ state: 'visible', timeout: 15_000 });
      await page.keyboard.press('Escape');
    } catch {
      // The welcome overlay is not shown on every start.
    }
    for (const [index, plan] of plans.entries()) {
      if (index > 0) {
        started = Date.now();
        await page.locator('#dataset-select').selectOption(`dataset:local-demo:${plan.id}`);
      }
      // Open: named as the catalog names it, with every cell.
      await page.waitForFunction(
        ({ name, cells }) => {
          try {
            return document.querySelector('#dataset-name')?.textContent.trim() === name
              && window._cellucidViewer.getPointCount() === cells;
          } catch {
            return false;
          }
        },
        { name: plan.name, cells: plan.cells },
        { timeout: 600_000 },
      );
      const openMs = Date.now() - started;
      // Its opening has ended: its gene list is read and its history has begun, which happens only once its
      // starting view is applied (`tests/browser/helpers/dataset-ready.mjs` waits for the same).
      await page.evaluate(() => window._cellucidState.whenGenesListed());
      await page.waitForFunction(
        name => {
          const history = window._cellucidHistories?.current();
          return history?.active != null && history.dataset?.name === name;
        },
        plan.name,
        { timeout: 300_000 },
      );
      const reads = presetReads.filter(read => read.name === plan.session);
      if (reads.length !== 1 || reads[0].status !== 200) {
        throw new Error(`${plan.id}: the page read its starting view ${plan.session} as ${JSON.stringify(reads)}, not once with 200.`);
      }
      const failed = (await notifications(page)).filter(note => PROBLEM.test(note.text));
      if (failed.length > 0) {
        throw new Error(`${plan.id}: the viewer reported problems while it opened:\n${failed.map(note => note.text).join('\n')}`);
      }
      // The history begins at the starting view: every part of the state the file holds is the file's value.
      const rootValues = await page.evaluate(() => {
        const tracker = window._cellucidHistories.current().active;
        return tracker.steps.get(tracker.rootId).after;
      });
      const differing = Object.keys(plan.rootValues).filter(part => rootValues[part] !== plan.rootValues[part]);
      if (differing.length > 0) {
        throw new Error(`${plan.id}: the history begins with ${differing.join(', ')} other than its starting view holds.`);
      }

      await page.waitForFunction(
        ({ orbit, field, drawn }) => {
          const viewer = window._cellucidViewer;
          const camera = viewer.getCameraState().orbit;
          if (!['radius', 'theta', 'phi'].every(key => camera[key] === orbit[key])) return false;
          // The empty view: no layout, colored by nothing, and it says why.
          if (!drawn) {
            return !viewer.hasLayout('live')
              && window._cellucidState.activeFieldSource === null
              && document.querySelector('#empty-view')?.checkVisibility() === true;
          }
          return viewer.hasLayout('live')
            && document.querySelector('#categorical-field option:checked')?.textContent.trim() === field;
        },
        { orbit: plan.orbit, field: plan.startingField, drawn: plan.drawn },
        { timeout: 120_000 },
      );
      // The page chrome is put back once the view is shown.
      await page.waitForFunction(
        pressed => Object.entries(pressed).every(([group, button]) => (
          document.querySelector(`#${CSS.escape(group)} #${CSS.escape(button)}`)?.getAttribute('aria-pressed') === 'true'
        )),
        plan.pressed,
        { timeout: 120_000 },
      );
      const startingViewMs = Date.now() - started;
      const enabled = await page.evaluate(() => window._cellucidState.getDataMapping().embeddings.enabled);
      if (JSON.stringify(enabled) !== JSON.stringify(plan.enabled)) {
        throw new Error(`${plan.id}: the starting view enables ${JSON.stringify(enabled)}, not ${JSON.stringify(plan.enabled)}.`);
      }
      await shoot(`${plan.id}-1-starting-view`);

      let stepStarted = Date.now();
      let fieldMs = null;
      if (plan.field !== null) {
        await page.locator('#categorical-field').selectOption({ label: plan.field });
        await coloredBy(page, 'obs', plan.field);
        fieldMs = Date.now() - stepStarted;
        await shoot(`${plan.id}-2-field`);
      }

      stepStarted = Date.now();
      await page.locator('#gene-expression-search').click();
      await page.locator('#gene-expression-search').fill(plan.gene);
      await page.locator('#gene-expression-dropdown .dropdown-item', { hasText: plan.gene }).first().click();
      await coloredBy(page, 'var', plan.gene);
      const geneMs = Date.now() - stepStarted;
      await shoot(`${plan.id}-3-gene`);

      results.push({ id: plan.id, cells: plan.cells, openMs, startingViewMs, field: plan.field, fieldMs, gene: plan.gene, geneMs });
    }
    const problems = (await notifications(page)).filter(note => PROBLEM.test(note.text));
    if (problems.length > 0 || errors.length > 0) {
      throw new Error(`The viewer reported problems:\n${[...problems.map(note => note.text), ...errors].join('\n')}`);
    }
  } finally {
    await browser.close();
    await site.close();
  }
  return results;
}

if (process.argv[1] !== undefined
  && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  try {
    for (const result of await verifyCatalog(parseArguments(process.argv.slice(2)))) {
      process.stdout.write(
        `${result.id}: ${result.cells} cells, opened in ${result.openMs} ms, starting view at `
          + `${result.startingViewMs} ms, `
          + `${result.field === null ? 'no categorical field of more than one category' : `field ${result.field} in ${result.fieldMs} ms`}, `
          + `gene ${result.gene} in ${result.geneMs} ms\n`,
      );
    }
  } catch (error) {
    process.stderr.write(`${error.message}\n`);
    process.exitCode = 1;
  }
}
