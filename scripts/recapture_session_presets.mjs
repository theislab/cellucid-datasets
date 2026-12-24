#!/usr/bin/env node
/**
 * Capture and publish every sample's starting view again, in the current
 * viewer, as the one review pass the views are.
 *
 *   node scripts/recapture_session_presets.mjs [<id>...]
 *
 * Each view is captured from the viewer's own opening
 * (`capture_session_preset.mjs --from-opening`), so it never needs the
 * published view to be readable, and restates what was reviewed: the flat map,
 * the field it is colored by, Pancreas's PCA and point size, and the log color
 * scale of Wu's clone sizes. The rest is the viewer's own. The camera with it:
 * a flat map's opening distance holds the box every map is scaled to, so a map
 * a person computes next is seen whole too, where a camera drawn nearer to this
 * one would cut it off. And the background: none is chosen, so it follows the
 * theme. Then the
 * capture is published (`publish_session_preset.mjs`), which checks it against
 * the store and writes the file and its catalog entry.
 *
 * A view that changed has to be looked at, and what was chosen for it stated
 * in `tests/session-presets-contract.test.mjs`: the failing test prints it.
 */

import { execFile } from 'node:child_process';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { promisify } from 'node:util';

import { captureSessionPreset } from './capture_session_preset.mjs';
import { REPOSITORY_ROOT } from './local_site.mjs';

/**
 * The reviewed views: the obs `field` the cells are colored by, on the
 * sample's flat map, where a person first sees its groups side by side; one
 * that has a 3D map too is one key away from it. The empty view of a sample
 * that stores no map has none.
 */
const VIEWS = Object.freeze({
  kang: { field: 'cell_type' },
  suo: { field: 'cell_type' },
  pancreas: {
    field: 'cell_type',
    // Its latent space, which the viewer does not show on its own.
    enable: [{ key: 'X_pca', columns: [0, 1] }],
    // Its map is a narrow path: at the size its count of cells gives, they cover one another.
    pointSize: 36.5,
  },
  maynard: { field: 'layer' },
  papalexi: { field: 'target' },
  // Most clones are one cell and the largest is hundreds.
  wu: { field: 'clone_size', log: true },
  pbmc10k: {},
  'pbmc10k-umap': { field: 'leiden' },
  'pbmc5k-protein': {},
  garcia: { field: 'cell_type' },
  he: { field: 'cell_type' },
  kanemaru: { field: 'cell_type' },
});

/** The viewer's actions that restate `view` on top of its opening. */
function actionsOf({ field: key, log = false, pointSize }) {
  if (key === undefined) return [];
  const field = { source: 'obs', key };
  return [
    { type: 'view.embedding.default', params: { view: 'View 1', dimension: 2 } },
    { type: 'color.by', params: { field } },
    ...(log ? [{ type: 'color.continuous.log', params: { field, enabled: true } }] : []),
    ...(pointSize === undefined ? [] : [{ type: 'setting.set', params: { setting: 'point-size', value: pointSize } }]),
  ];
}

const ids = process.argv.slice(2);
const unknown = ids.filter(id => !Object.hasOwn(VIEWS, id));
if (unknown.length > 0) {
  process.stderr.write(`No reviewed view of ${unknown.join(', ')}; there is one of ${Object.keys(VIEWS).join(', ')}.\n`);
  process.exit(2);
}
const captures = await mkdtemp(path.join(tmpdir(), 'cellucid-presets-'));
try {
  for (const id of ids.length > 0 ? ids : Object.keys(VIEWS)) {
    const view = VIEWS[id];
    const out = path.join(captures, `${id}.cellucid-session`);
    const { openedMs } = await captureSessionPreset({
      datasetId: id, out, fromOpening: true, enable: view.enable ?? [], actions: actionsOf(view),
    });
    const { stdout } = await promisify(execFile)(
      process.execPath, ['scripts/publish_session_preset.mjs', '--dataset', id, '--from', out], { cwd: REPOSITORY_ROOT },
    );
    process.stdout.write(`${id}: opened in ${openedMs} ms\n${stdout}`);
  }
} finally {
  await rm(captures, { recursive: true, force: true });
}
