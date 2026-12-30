// Buildx reads its GHA cache settings directly from the Actions runtime.
// A JavaScript action has that environment; ordinary shell steps do not.
const { spawnSync } = require('node:child_process');

function bake(...targets) {
  const args = ['buildx', 'bake', '-f', 'ops/ci/tutorial-bake.json', '--load', ...targets];
  const { error, status, signal } = spawnSync('docker', args, { stdio: 'inherit' });
  if (error) throw error;
  if (signal) throw new Error(`Docker Bake terminated by ${signal}`);
  if (status !== 0) process.exit(status ?? 1);
}

const mode = process.env.INPUT_MODE ?? 'parallel';
if (mode === 'parallel') {
  bake(); // The default group solves both targets together.
} else if (mode === 'serial') {
  bake('backend');
  bake('frontend');
} else {
  throw new Error('Tutorial Bake mode must be parallel or serial');
}
