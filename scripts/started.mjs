/**
 * Whether Node was started on a script, or another module imported it.
 *
 * Node names a module by its real path and `process.argv[1]` by the path that
 * was typed: compared as they are, a script started through a link would do
 * nothing and exit 0. Both are made real paths here.
 *
 * @module scripts/started
 */

import { existsSync, realpathSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

/**
 * @param {ImportMeta} meta - the asking script's `import.meta`.
 * @returns {boolean}
 */
export function wasStarted(meta) {
  const typed = process.argv[1];
  return typed !== undefined && existsSync(typed) && realpathSync(typed) === realpathSync(fileURLToPath(meta.url));
}
