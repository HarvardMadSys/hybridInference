// Stage a trusted set of report components in an isolated frontend build tree.
// A report module has the same authority as the console. Never load one from a URL.
import {
  copyFileSync,
  existsSync,
  mkdirSync,
  readFileSync,
  readdirSync,
  writeFileSync,
} from 'node:fs';
import { join, resolve } from 'node:path';

const [context, api] = process.argv.slice(2);
const source = resolve(context);
const target = resolve('src/report-ui/active');
const read = (path) => JSON.parse(readFileSync(path, 'utf8'));
const manifest = read(join(source, 'manifest.json'));

if (manifest.builtIn && !api) {
  if (manifest.api !== 1 || manifest.publicStats !== false)
    throw Error('Invalid neutral report UI');
} else {
  if (
    manifest.builtIn ||
    api !== '1' ||
    manifest.api !== 1 ||
    typeof manifest.publicStats !== 'boolean' ||
    !existsSync(join(source, 'index.ts'))
  ) {
    throw Error('Supply a complete report UI and REPORT_UI_API=1 together');
  }

  function stage(root, dest) {
    mkdirSync(dest, { recursive: true });
    for (const entry of readdirSync(root, { withFileTypes: true })) {
      const filename = join(root, entry.name);
      if (entry.isDirectory() && entry.name !== 'node_modules') {
        stage(filename, join(dest, entry.name));
      } else if (entry.isFile() && /\.(tsx?|json)$/.test(entry.name)) {
        copyFileSync(filename, join(dest, entry.name));
      } else {
        throw Error(`Unexpected report UI input: ${filename}`);
      }
    }
  }
  stage(source, target);

  // Catalog entries are additive. A panel cannot silently change a host message.
  const hostDir = resolve('src/lib/i18n/messages');
  for (const locale of readdirSync(hostDir).filter((name) => name.endsWith('.json'))) {
    const extra = join(target, 'messages', locale);
    if (!existsSync(extra)) continue;
    const file = join(hostDir, locale);
    const catalog = read(file);
    const entries = read(extra);
    for (const key of Object.keys(entries)) {
      if (Object.hasOwn(catalog, key)) throw Error(`Duplicate report translation: ${key}`);
    }
    writeFileSync(file, JSON.stringify({ ...catalog, ...entries }, null, 2) + '\n');
  }
}
