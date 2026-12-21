import { describe, expect, it } from 'vitest';

import type { LabMachine, LabProxyBackend, LabProxyStatus } from '@/lib/api/batches';
import {
  engineState,
  gpuLine,
  machineState,
  NOT_FIXED_STRATEGY,
  readStatus,
  routeBatch,
  shownEngines,
  waitingForMachine,
  waitingText,
  type EngineView,
  type GpuView,
} from './labMachineState';

const NOW = 1_800_000_000;
const iso = (epoch: number) => new Date(epoch * 1000).toISOString();

function backend(overrides: Partial<LabProxyBackend> = {}): LabProxyBackend {
  return {
    model: 'alia-40b',
    preemptible: true,
    state: 'ready',
    gpus: [2],
    in_flight: 0,
    last_activity: null,
    preempted: null,
    ...overrides,
  };
}

function status(overrides: Partial<LabProxyStatus> = {}): LabProxyStatus {
  return { proxy: 'box-a', preemptible_enabled: true, gpus: [], backends: [], ...overrides };
}

function machine(overrides: Partial<LabMachine> = {}): LabMachine {
  return {
    id: 'box-a',
    label: null,
    enabled: true,
    configured: true,
    status_url: 'http://box-a:8006/admin/status',
    routes: [
      {
        model_id: 'alia-40b',
        route_id: 'alia-lab',
        base_url: null,
        batch_allowed: true,
        batch_choice: null,
      },
    ],
    batch: [{ model_id: 'alia-40b', queued: 0, running: 0 }],
    status: status({ backends: [backend()] }),
    status_error: null,
    ...overrides,
  };
}

const state = (m: LabMachine, globalOn = true, ready = true) =>
  machineState(m, globalOn, ready, NOW);

function engine(overrides: Partial<EngineView> = {}): EngineView {
  return {
    model: 'alia-40b',
    preemptible: true,
    state: 'ready',
    gpus: [2],
    inFlight: 0,
    preempted: null,
    ...overrides,
  };
}

function gpu(overrides: Partial<GpuView> = {}): GpuView {
  return {
    index: 2,
    usedMib: null,
    totalMib: null,
    foreign: 0,
    held: false,
    cleanSince: null,
    ...overrides,
  };
}

describe('machineState', () => {
  it('says first what the switches keep off', () => {
    expect(state(machine(), true, false)).toMatchObject({
      kind: 'unread',
      label: 'Settings not read',
    });
    expect(state(machine(), false)).toMatchObject({
      kind: 'all_off',
      label: 'Off for all machines',
    });
    expect(state(machine({ configured: false, enabled: false }))).toMatchObject({
      kind: 'not_configured',
      label: 'Not configured',
    });
    expect(state(machine({ enabled: false }))).toMatchObject({ kind: 'off', label: 'Off' });
    expect(state(machine({ enabled: false })).detail).toBeUndefined();
  });

  it('says what waits for its models when a switch keeps it off', () => {
    const waiting = { batch: [{ model_id: 'alia-40b', queued: 240, running: 0 }] };
    const off = state(machine({ ...waiting, enabled: false }));
    expect(off).toMatchObject({
      kind: 'off',
      label: 'Off',
      detail: '240 batch requests wait for alia-40b',
    });
    // The headline says it, so the line under it does not.
    expect(off.waiting).toBeUndefined();
    expect(state(machine(waiting), false)).toMatchObject({
      kind: 'all_off',
      detail: '240 batch requests wait for alia-40b',
    });
    // A route refused for its own reason never brings its model's requests here.
    const refused = machine({
      ...waiting,
      enabled: false,
      routes: [{ ...machine().routes[0], batch_allowed: false, batch_choice: false }],
    });
    expect(state(refused).detail).toBeUndefined();
  });

  it('puts what waits for its models under any other headline', () => {
    const waiting = { batch: [{ model_id: 'alia-40b', queued: 4603, running: 0 }] };
    expect(
      state(machine({ ...waiting, status: status({ backends: [backend({ in_flight: 22 })] }) })),
    ).toMatchObject({
      kind: 'running',
      waiting: '4,603 batch requests wait for alia-40b (on all its routes)',
    });
    expect(
      state(machine({ ...waiting, configured: false, enabled: false, status: null })),
    ).toMatchObject({
      kind: 'not_configured',
      waiting: '4,603 batch requests wait for alia-40b (on all its routes)',
    });
    expect(state(machine()).waiting).toBeUndefined();
  });

  it('says when the proxy’s status is not there to say more', () => {
    expect(state(machine({ status: null, status_error: 'timed out' }))).toMatchObject({
      kind: 'no_status',
      label: 'Status unavailable',
      detail: "Could not read its proxy's status: timed out",
      tone: 'blocked',
    });
    expect(state(machine({ status: null, status_url: null })).detail).toBe(
      'It has no status URL, so what it runs is not shown',
    );
    expect(state(machine({ status: null })).detail).toBe('Its proxy sent no status');
    expect(state(machine({ status: 'ok' as unknown as LabProxyStatus })).detail).toBe(
      'Its proxy answered with a status this page cannot read',
    );
  });

  it('says when the proxy refuses batch engines although the machine is on', () => {
    expect(state(machine({ status: status({ preemptible_enabled: false }) }))).toMatchObject({
      kind: 'refusing',
      tone: 'blocked',
    });
  });

  it('counts only the batch engines’ requests as running here', () => {
    const running = state(
      machine({
        status: status({
          backends: [
            backend({ in_flight: 12 }),
            backend({ model: 'sarvam', in_flight: 3, gpus: [3] }),
            backend({ model: 'llama', preemptible: false, in_flight: 40, gpus: [0] }),
          ],
        }),
      }),
    );
    expect(running).toMatchObject({
      kind: 'running',
      label: 'Running 15 batch requests',
      detail: 'for alia-40b 12, sarvam 3',
      tone: 'running',
    });
    expect(
      state(machine({ status: status({ backends: [backend({ in_flight: 1 })] }) })),
    ).toMatchObject({ label: 'Running 1 batch request', detail: 'for alia-40b' });
  });

  it('says when a batch engine is starting', () => {
    expect(
      state(machine({ status: status({ backends: [backend({ state: 'starting' })] }) })),
    ).toMatchObject({ kind: 'starting', label: 'Starting its engine', tone: 'waiting' });
  });

  it('says when no route may take batch work', () => {
    const refused = machine({
      routes: [{ ...machine().routes[0], batch_allowed: false, batch_choice: false }],
    });
    expect(state(refused)).toMatchObject({
      kind: 'no_route',
      label: 'No route takes batch work',
      tone: 'blocked',
    });
    expect(state(machine({ routes: [] }))).toMatchObject({ kind: 'no_route', label: 'No route' });
  });

  it('is idle when nothing waits for its models, however old a preemption', () => {
    const preempted = backend({
      state: 'stopped',
      gpus: [],
      preempted: { reason: 'foreign_process', at: iso(NOW - 600) },
    });
    expect(state(machine({ status: status({ backends: [preempted] }) }))).toMatchObject({
      kind: 'idle',
      label: 'Idle',
      detail: 'No batch request waits for its models',
    });
  });

  it('says it gave its GPUs back while requests wait for it', () => {
    const preempted = backend({
      state: 'stopped',
      gpus: [],
      preempted: { reason: 'foreign_process', at: iso(NOW - 600) },
    });
    expect(
      state(
        machine({
          batch: [{ model_id: 'alia-40b', queued: 40, running: 0 }],
          status: status({ backends: [preempted] }),
        }),
      ),
    ).toMatchObject({
      kind: 'preempted',
      label: 'Gave its GPUs back',
      detail: 'Preempted 10 min ago: another process started on its GPUs',
      tone: 'waiting',
    });
  });

  it('says requests wait but none runs here, and where to see why', () => {
    const waiting = state(machine({ batch: [{ model_id: 'alia-40b', queued: 1192, running: 3 }] }));
    expect(waiting).toMatchObject({
      kind: 'not_running',
      label: 'No batch request running',
      detail: '1,192 batch requests wait for alia-40b (on all its routes)',
      link: { href: '/dashboard/admin/batches/models', label: 'Models' },
    });
    expect(waiting.waiting).toBeUndefined();
    expect(
      state(machine({ batch: [{ model_id: 'alia-40b', queued: null, running: null }] })).detail,
    ).toBe('The gateway could not count the batch requests waiting for alia-40b just now');
  });
});

describe('waitingForMachine', () => {
  it('counts only the models of routes that may take batch work', () => {
    const m = machine({
      routes: [
        { ...machine().routes[0] },
        {
          model_id: 'sarvam',
          route_id: 'sarvam-lab',
          base_url: null,
          batch_allowed: false,
          batch_choice: false,
        },
      ],
      batch: [
        { model_id: 'alia-40b', queued: 5, running: 0 },
        { model_id: 'sarvam', queued: null, running: null },
      ],
    });
    expect(waitingForMachine(m, true, true)).toBe(5);
  });
});

describe('waitingText', () => {
  const route = machine().routes[0];
  const twoModels = (batch: LabMachine['batch']) =>
    machine({
      routes: [route, { ...route, model_id: 'sarvam', route_id: 'sarvam-lab' }],
      batch,
    });

  it('says how many batch requests wait for each model, on all its routes', () => {
    expect(
      waitingText(
        machine({ batch: [{ model_id: 'alia-40b', queued: 1, running: 0 }] }),
        true,
        true,
      ),
    ).toBe('1 batch request waits for alia-40b (on all its routes)');
    expect(
      waitingText(
        twoModels([
          { model_id: 'sarvam', queued: 30, running: 0 },
          { model_id: 'alia-40b', queued: 55_000, running: 12 },
        ]),
        true,
        true,
      ),
    ).toBe('55,000 batch requests wait for alia-40b, 30 for sarvam (on all their routes)');
    expect(
      waitingText(
        twoModels([
          { model_id: 'alia-40b', queued: 240, running: 0 },
          { model_id: 'sarvam', queued: 0, running: 0 },
        ]),
        true,
        true,
        false,
      ),
    ).toBe('240 batch requests wait for alia-40b');
  });

  it('is null when none waits, and says which models could not be counted', () => {
    expect(waitingText(machine(), true, true)).toBeNull();
    expect(
      waitingText(
        twoModels([
          { model_id: 'alia-40b', queued: 5, running: 0 },
          { model_id: 'sarvam', queued: null, running: null },
        ]),
        true,
        true,
      ),
    ).toBe(
      '5 batch requests wait for alia-40b (on all its routes); the gateway could not count the batch requests waiting for sarvam just now',
    );
  });

  it('leaves out the models of routes refused for a reason of their own', () => {
    const m = machine({
      routes: [route, { ...route, model_id: 'sarvam', batch_allowed: false, batch_choice: false }],
      batch: [
        { model_id: 'alia-40b', queued: 0, running: 0 },
        { model_id: 'sarvam', queued: 30_000, running: 0 },
      ],
    });
    expect(waitingText(m, true, true)).toBeNull();
    expect(waitingText(m, false, true)).toBeNull();
  });
});

describe('routeBatch', () => {
  const route = machine().routes[0];

  it('names only the route’s own reasons', () => {
    expect(routeBatch(route, machine(), true, true)).toEqual({ state: 'allowed', reasons: [] });
    const off = { ...route, batch_allowed: false };
    expect(routeBatch(off, machine(), false, true)).toEqual({
      state: 'machine_off',
      reasons: [],
    });
    expect(routeBatch(off, machine({ enabled: false }), true, true).state).toBe('machine_off');
    expect(routeBatch(off, machine(), true, false).state).toBe('machine_off');
    expect(routeBatch({ ...off, batch_choice: false }, machine(), false, true)).toEqual({
      state: 'refused',
      reasons: ['batch work is stopped on it under Routing'],
    });
  });

  it('blames the strategy only when the machine is on and nothing else explains it', () => {
    expect(routeBatch({ ...route, batch_allowed: false }, machine(), true, true)).toEqual({
      state: 'refused',
      reasons: [NOT_FIXED_STRATEGY],
    });
  });
});

describe('engineState', () => {
  it('words the proxy’s states, and shows a preemption only while it keeps the engine stopped', () => {
    expect(engineState(engine(), NOW)).toMatchObject({ label: 'Ready', tone: 'running' });
    expect(engineState(engine({ state: 'starting' }), NOW)).toMatchObject({
      label: 'Starting',
      tone: 'waiting',
    });
    const preempted = { reason: 'interactive_demand', at: NOW - 120 };
    expect(engineState(engine({ state: 'stopped', preempted }), NOW)).toMatchObject({
      label: 'Stopped',
      detail: 'Gave its GPUs back 2 min ago: an interactive model needed its GPUs',
    });
    expect(engineState(engine({ preempted }), NOW).detail).toBeUndefined();
    expect(engineState(engine({ state: 'draining' }), NOW)).toMatchObject({
      label: 'draining',
      tone: 'neutral',
      title: 'draining',
    });
  });

  it('leaves out interactive engines that are stopped', () => {
    const engines = [
      engine(),
      engine({ model: 'llama', preemptible: false, state: 'stopped' }),
      engine({ model: 'qwen', preemptible: false, state: 'ready' }),
    ];
    expect(shownEngines(engines).map((e) => e.model)).toEqual(['alia-40b', 'qwen']);
  });
});

describe('gpuLine', () => {
  it('gives memory in whole GiB', () => {
    expect(gpuLine(gpu({ usedMib: 3, totalMib: 81_559 }), [], NOW).memory).toBe('0 of 80 GiB');
  });

  it('names the batch engine on a GPU, with its memory', () => {
    expect(
      gpuLine(gpu({ usedMib: 38 * 1024, totalMib: 80 * 1024 }), [engine()], NOW),
    ).toMatchObject({
      text: 'Batch engine alia-40b',
      use: 'batch',
      memory: '38 of 80 GiB',
      share: 0.475,
    });
  });

  it('says who else holds a GPU', () => {
    expect(gpuLine(gpu({ index: 3, held: true, foreign: 2 }), [engine()], NOW)).toMatchObject({
      text: 'Held by a lab member · used by 2 other processes',
      use: 'taken',
    });
    expect(gpuLine(gpu({ foreign: 1 }), [], NOW).text).toBe('Used by another process');
    expect(gpuLine(gpu(), [engine({ model: 'llama', preemptible: false })], NOW)).toMatchObject({
      text: 'Interactive model llama',
      use: 'interactive',
    });
  });

  it('calls a GPU free when its engines are stopped, and says for how long', () => {
    const line = gpuLine(
      gpu({ cleanSince: NOW - 1200, usedMib: 512 }),
      [engine({ state: 'stopped' })],
      NOW,
    );
    expect(line).toMatchObject({ text: 'Free for 20 min', use: 'free', memory: '1 GiB used' });
    expect(line.share).toBeNull();
    expect(gpuLine(gpu({ foreign: null }), [], NOW).text).toBe('Free');
  });
});

describe('readStatus', () => {
  it('reads only an object as a status', () => {
    expect(readStatus(null)).toBeNull();
    expect(readStatus([1, 2])).toBeNull();
    expect(readStatus('ok')).toBeNull();
    expect(readStatus({})).toEqual({ preemptibleEnabled: null, gpus: [], engines: [] });
  });

  it('drops fields of the wrong type', () => {
    const read = readStatus({
      gpus: 'none',
      backends: [null, 7, { model: 'ok-model', gpus: ['x', 1], state: 3 }],
    });
    expect(read?.gpus).toEqual([]);
    expect(read?.engines).toEqual([
      {
        model: 'ok-model',
        preemptible: false,
        state: 'unknown',
        gpus: [1],
        inFlight: null,
        preempted: null,
      },
    ]);
  });
});
