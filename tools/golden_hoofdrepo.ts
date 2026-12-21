// Golden-uitvoer van de hoofdrepo: tests/golden/scenarios.json → tests/golden/hoofdrepo.json, plus de
// registercatalogus van het expertdashboard → tests/golden/registers.json.
// Uitvoeren vanuit de repo-root: node --import ./tools/ts_register.mjs tools/golden_hoofdrepo.ts
import { readFileSync, writeFileSync } from 'node:fs';
import * as R from '../build/hoofdrepo/lib/modbus/protocol/adlar-modbus-registers.ts';
import * as E from '../build/hoofdrepo/lib/modbus/protocol/adlar-enum-mappers.ts';
import * as S from '../build/hoofdrepo/lib/shared/adaptive/setpoint-range.ts';
import { Adlar2ModbusService } from '../build/hoofdrepo/lib/modbus/protocol/adlar2-modbus-service.ts';
import { DashboardService } from '../build/hoofdrepo/lib/modbus/services/dashboard-service.ts';

const input = JSON.parse(readFileSync('tests/golden/scenarios.json', 'utf8'));
const fns: Record<string, (...args: any[]) => unknown> = { ...R, ...E, ...S } as any;
const curve = (R.SENSOR_REGISTERS as any).acInputCurrent.calibrationCurve;

const calls = input.calls.map(([name, args]: [string, any[]]) => {
  const fixed = name === 'interpolateCalibration' && args[1] === null ? [args[0], curve] : args;
  const result = fns[name](...fixed.map((a: unknown) => (a === null ? undefined : a)));
  return { name, args, result: result === undefined ? null : result };
});

const snapshots = input.scenarios.map((sc: any) => {
  const service = new Adlar2ModbusService({ transport: { host: '127.0.0.1' }, temperatureRegisterScale: sc.scale });
  for (const [addr, value] of Object.entries(sc.registers)) service.tcp.cache.set(Number(addr), value as number);
  if (sc.externalFlowLpm !== null) service.setExternalFlow(sc.externalFlowLpm);
  const snap: any = service.getSnapshot();
  delete snap.ts;
  if (snap.diy) {
    snap.diy = { ...snap.diy, calcSetpoint: [snap.diy.calcSetpoint(-7), snap.diy.calcSetpoint(0)] };
  }
  return { name: sc.name, snapshot: snap };
});

// Registercatalogus van het expertdashboard: GET /api/registers, per schaal en taal
async function registerCatalog(scale: string, language: string): Promise<unknown> {
  const dashboard: any = new DashboardService({ appDir: 'build/hoofdrepo', logger: () => {} });
  dashboard.setGetTemperatureScaleCallback(() => scale);
  let body = '';
  const res = { setHeader() {}, writeHead() {}, end(chunk: string) { body = chunk; } };
  await dashboard._handleRequest({ method: 'GET', url: '/api/registers', headers: { 'accept-language': language } }, res);
  return JSON.parse(body);
}
const registers = [];
for (const [scale, language] of [['x1', 'nl'], ['x10', 'en'], ['x1', 'fr-BE,fr;q=0.9']]) {
  registers.push({ scale, language, blocks: await registerCatalog(scale, language) });
}

// Wijzigingslog, registercache en antwoordstatistiek van het expertdashboard, op een vaste invoer
const entry = (over: Record<string, unknown>) => ({
  firstSeen: 1000, lastChanged: 5000, changeCount: 0, pollChangeCount: 0, actionChangeCount: 0, cacheChangeCount: 0,
  intervals: [], lastValue: 0, previousValue: null, previousChangedAt: null, lastSource: 'poll', ...over,
});
const routeInput = {
  cache: [[0x0300, 0xFFFB], [0x0313, 4], [0x004F, 385], [0x0811, 0xFFF1], [0x1001, 1], [0x0040, 50], [0x7000, 9]],
  ranges: [{ address: 0x0811, status: 'available', min: -15, max: 15 }],
  logs: {
    poll: [
      [0x0313, entry({ changeCount: 2, pollChangeCount: 1, actionChangeCount: 1, intervals: [4000, 9000, 20000],
        lastValue: 4, previousValue: 3, previousChangedAt: 1500, lastSource: 'expert-write', lastWriter: 'flow',
        lastOrigin: 'pump-adjusted' })],
      [0x0300, entry({ changeCount: 1, pollChangeCount: 1, intervals: [400000], lastValue: 0xFFFB, previousValue: 10,
        lastWriter: 'capability', lastOrigin: 'external' })],
      [0x004F, entry({ changeCount: 3, intervals: [5000, 6001], lastValue: 385, previousValue: 380 })],
      [0x7000, entry({ lastValue: 9 })],
      // Een register met factor (Unit Input Power, ×0,01): 3.16.2 schaalt ook die in het wijzigingslog
      [0x005C, entry({ changeCount: 2, intervals: [5000], lastValue: 1234, previousValue: 1200 })],
    ],
    cache: [[0x0811, entry({ changeCount: 1, cacheChangeCount: 1, intervals: [2000000], lastValue: 0xFFF1,
      previousValue: 0, lastSource: 'cache' })]],
  },
  stats: { mismatches: 2, lastMismatch: { at: 7000, fc: 3, start: 0x0810, kind: 'length', expected: 3, received: 19 },
    unconfirmed: 1, lastUnconfirmed: null },
};
async function dashboardRoute(scale: string, url: string): Promise<unknown> {
  const dashboard: any = new DashboardService({ appDir: 'build/hoofdrepo', logger: () => {} });
  dashboard.setGetTemperatureScaleCallback(() => scale);
  dashboard.setGetRegisterCacheCallback(() => new Map(routeInput.cache as [number, number][]));
  dashboard.getParameterRanges = () => routeInput.ranges;
  dashboard.setGetChangeLogCallback((mode: string = 'poll') => new Map((routeInput.logs as any)[mode]));
  dashboard.setGetResponseStatsCallback(() => routeInput.stats);
  let body = '';
  const res = { setHeader() {}, writeHead() {}, end(chunk: string) { body = chunk; } };
  await dashboard._handleRequest({ method: 'GET', url, headers: {} }, res);
  return JSON.parse(body);
}
const routes = [];
for (const scale of ['x1', 'x10']) {
  for (const url of ['/api/register-changelog', '/api/register-changelog?mode=cache', '/api/register-cache',
    '/api/modbus-stats']) {
    routes.push({ scale, url, result: await dashboardRoute(scale, url) });
  }
}
writeFileSync('tests/golden/dashboard_routes.json', `${JSON.stringify({ input: routeInput, routes }, null, 1)}\n`);

writeFileSync('tests/golden/hoofdrepo.json', `${JSON.stringify({ calls, snapshots }, null, 1)}\n`);
writeFileSync('tests/golden/registers.json', `${JSON.stringify(registers)}\n`);
console.log(`${calls.length} aanroepen, ${snapshots.length} snapshots, ${registers.length} registercatalogi`);
