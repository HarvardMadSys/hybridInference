import { execFileSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { arch, cpus, platform, release } from 'node:os';

// Cores are numbered within a socket. The runner's cpuset may be smaller than
// the machine. Only touch this process and its threads, before spawning tools.
export function machine(cpuList) {
  const info = { os: platform(), release: release(), arch: arch(), cpu: cpus()[0]?.model };
  if (platform() !== 'linux') {
    if (cpuList !== undefined) throw new Error('--cpus requires Linux');
    return info;
  }
  const affinity = () =>
    readFileSync('/proc/self/status', 'utf8').match(/^Cpus_allowed_list:\s*(.+)$/m)[1];
  if (cpuList !== undefined) {
    if (!/^\d+(,\d+)*$/.test(cpuList)) throw new Error('Use --cpus with comma-separated CPU ids');
    const rows = execFileSync('lscpu', ['-p=CPU,CORE,SOCKET'], { encoding: 'utf8' });
    const cores = new Map(
      rows
        .split('\n')
        .filter((r) => /^\d/.test(r))
        .map((r) => {
          const [id, core, socket] = r.split(',');
          return [id, socket + '/' + core];
        }),
    );
    const ids = cpuList.split(',');
    if (
      ids.some((id) => !cores.has(id)) ||
      new Set(ids.map((id) => cores.get(id))).size !== ids.length
    ) {
      throw new Error('Choose online CPUs on distinct physical cores with lscpu -e');
    }
    execFileSync('taskset', ['-apc', cpuList, String(process.pid)]);
    // The kernel may silently narrow the request to the cgroup's allowed set.
    const ranges = affinity()
      .split(',')
      .map((r) => r.split('-').map(Number));
    if (ids.some((id) => !ranges.some(([lo, hi = lo]) => lo <= Number(id) && Number(id) <= hi))) {
      throw new Error('Requested CPUs are outside the allowed cpuset');
    }
  }
  return { ...info, affinity: affinity() };
}
