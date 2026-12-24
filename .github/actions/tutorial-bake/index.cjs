// Buildx reads its GHA cache settings directly from the Actions runtime.
// A JavaScript action has that environment; ordinary shell steps do not.
const { spawnSync } = require('node:child_process');

const result = spawnSync('docker', ['buildx', 'bake', '-f', 'ops/ci/tutorial-bake.json', '--load'], {
  stdio: 'inherit',
});
if (result.error) throw result.error;
process.exitCode = result.status ?? 1;
