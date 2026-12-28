// Golden-uitvoer van fase 3 (COP en energie): tests/golden/cop_input.json → tests/golden/cop.json.
// Uitvoeren vanuit de repo-root: node --no-deprecation --import ./tools/ts_register.mjs tools/golden_cop.ts
// Homey-apps draaien in UTC; de klok staat vast, zodat de Python-port hetzelfde kan narekenen.
import { readFileSync, writeFileSync } from 'node:fs';
import { COPCalculator } from '../build/hoofdrepo/lib/shared/services/cop-calculator.ts';
import { RollingCOPCalculator, toCOPSample } from '../build/hoofdrepo/lib/shared/services/rolling-cop-calculator.ts';
import { SCOPCalculator } from '../build/hoofdrepo/lib/modbus/services/scop-calculator.ts';
import { describeCOP } from '../build/hoofdrepo/lib/shared/cop-diagnostics.ts';
import { formatCopMethodDisplay } from '../build/hoofdrepo/lib/shared/utils/cop-method-display.ts';
import { selectMeasuredPower } from '../build/hoofdrepo/lib/shared/measured-power.ts';
import { ModbusCOPService } from '../build/hoofdrepo/lib/modbus/services/modbus-cop-service.ts';
import { Adlar2ModbusService } from '../build/hoofdrepo/lib/modbus/protocol/adlar2-modbus-service.ts';

process.env.TZ = 'UTC';

// ── Vaste klok (Date.now en new Date()) ──────────────────────────────────────
let now = 0;
const RealDate = Date;
class FakeDate extends RealDate {
  constructor(...args: any[]) {
    if (args.length === 0) super(now);
    else super(...(args as []));
  }

  static now(): number {
    return now;
  }
}
(globalThis as any).Date = FakeDate;

const input = JSON.parse(readFileSync('tests/golden/cop_input.json', 'utf8'));
const locales: Record<string, any> = {
  nl: JSON.parse(readFileSync('build/hoofdrepo/locales/nl.json', 'utf8')),
  en: JSON.parse(readFileSync('build/hoofdrepo/locales/en.json', 'utf8')),
};
const translator = (lang: string) => (key: string) => key.split('.')
  .reduce((node: any, part) => (node ? node[part] : undefined), locales[lang]) ?? key;
const undef = (obj: Record<string, unknown>) => Object.fromEntries(Object.entries(obj).filter(([, v]) => v !== null));

// ── COPCalculator, describeCOP en formatCopMethodDisplay ─────────────────────
now = Date.UTC(2026, 11, 10, 12);
const copCases = input.copCases.map(([name, data, config]: [string, any, any]) => {
  const result = COPCalculator.calculateCOP(undef(data) as any, config);
  return {
    name,
    result,
    describe: describeCOP(result, data),
    display: { nl: formatCopMethodDisplay(result, translator('nl')), en: formatCopMethodDisplay(result, translator('en')) },
  };
});

// ── Ontbrekende metingen: [COP als tekst, methode, uitschieter, geaccepteerde COP, meting voor het gemiddelde] ──
const missingCases = input.missingCases.map(([method, missing]: [string, string[]]) => {
  const data: any = Object.fromEntries(Object.entries(input.missingData).filter(([key]) => !missing.includes(key)));
  const result = COPCalculator.calculateCOP(data, { forceMethod: method as any });
  const cop = Number.isFinite(result.cop) ? result.cop : String(result.cop);
  return [cop, result.method, result.isOutlier, describeCOP(result, data).acceptedCOP ?? null, toCOPSample(result, data)];
});

// ── RollingCOPCalculator ─────────────────────────────────────────────────────
now = Date.UTC(2026, 11, 10, 12);
const sampleCases = input.sampleCases.map(([, data, config]: [string, any, any]) => {
  return toCOPSample(COPCalculator.calculateCOP(undef(data) as any, config), undef(data) as any);
});

function rollingRun() {
  const triggers: unknown[] = [];
  const calc = new RollingCOPCalculator({
    device: {
      triggerFlowCard: async (cardId: string, tokens: unknown, state?: unknown) => { triggers.push([cardId, tokens, state ?? null]); },
      getCapabilityValue: () => 3.456,
    },
  });
  const checks: unknown[] = [];
  now = input.rolling.start;
  const samples = input.rolling.samples.flatMap(([count, ...rest]: [number, ...unknown[]]) => Array(count).fill(rest));
  samples.forEach(([step, sample, maxGap]: [number, any, number], i: number) => {
    now += step;
    calc.addSample(sample, maxGap);
    if ((i + 1) % input.rolling.checkEvery === 0) {
      const daily = calc.getDailyCOP();
      const monthly = calc.getMonthlyCOP();
      const trend = calc.getTrendAnalysis();
      checks.push({
        index: i, daily, weekly: calc.getWeeklyCOP(), monthly, trend, shortTrend: calc.getTrendAnalysis(6), unsaved: calc.hasUnsavedData(),
      });
      calc.checkAndTriggerTrendChange(trend);
      calc.checkAndTriggerCOPChanges(daily?.averageCOP, monthly?.averageCOP);
      if (checks.length % 10 === 0) calc.exportData();
    }
  });
  const exported: any = JSON.parse(JSON.stringify(calc.exportData()));
  now += 2 * 60 * 60 * 1000;
  const restored = new RollingCOPCalculator();
  restored.importData(JSON.parse(JSON.stringify(exported)));
  return {
    checks, triggers, exported, restored: [restored.getDailyCOP(), restored.getWeeklyCOP(), restored.getMonthlyCOP(), restored.getTrendAnalysis()],
  };
}
const rolling = rollingRun();

// ── SCOPCalculator ───────────────────────────────────────────────────────────
now = input.scop.now;
const scopLogs: string[] = [];
const scopLogger = { log: (...args: unknown[]) => scopLogs.push(args.join(' ')), error: () => {} };
const scopCalc = new SCOPCalculator(scopLogger);
const added = input.scop.measurements.map((m: any) => scopCalc.addCOPMeasurement({ ...m }));
const scopExport = JSON.parse(JSON.stringify(scopCalc.exportData()));
const scopRestored = new SCOPCalculator(scopLogger);
scopRestored.importData(JSON.parse(JSON.stringify(scopExport)));
const scop = {
  added,
  result: scopCalc.calculateSCOP(),
  summary: scopCalc.getSeasonalSummary(),
  exported: scopExport,
  restored: scopRestored.calculateSCOP(),
  logs: scopLogs,
};

// ── selectMeasuredPower ──────────────────────────────────────────────────────
const measuredPower = input.measuredPower.map((args: any[]) => selectMeasuredPower(
  args[0] === null ? undefined : args[0], args[1], args[2], args[3], args[4], args[5],
) ?? null);

// ── ModbusCOPService.processSnapshot op de snapshotscenario's ────────────────
const scenarios = JSON.parse(readFileSync('tests/golden/scenarios.json', 'utf8')).scenarios;
function snapshotOf(name: string): any {
  const sc = scenarios.find((s: any) => s.name === name);
  const service = new Adlar2ModbusService({ transport: { host: '127.0.0.1' }, temperatureRegisterScale: sc.scale });
  for (const [addr, value] of Object.entries(sc.registers)) service.tcp.cache.set(Number(addr), value as number);
  if (sc.externalFlowLpm !== null) service.setExternalFlow(sc.externalFlowLpm);
  return service.getSnapshot();
}
async function copServiceRun(run: any) {
  const values: Record<string, unknown> = {};
  const store: Record<string, unknown> = {};
  const triggers: unknown[] = [];
  for (const [cap, [value]] of Object.entries(run.external) as [string, [number, boolean]][]) values[cap] = value;
  const device: any = {
    homey: { __: translator('nl') },
    hasCapability: (cap: string) => !cap.startsWith('adlar_external_') || cap in run.external,
    getCapabilityValue: (cap: string) => values[cap] ?? null,
    getStoreValue: (key: string) => store[key],
    getSetting: (key: string) => run.settings?.[key],
    setStoreValue: async (key: string, value: unknown) => { store[key] = JSON.parse(JSON.stringify(value)); },
    log: () => {},
    error: () => {},
    triggerFlowCard: async (cardId: string, tokens: unknown, state?: unknown) => { triggers.push([cardId, tokens, state ?? null]); },
  };
  now = input.copService.start;
  const service = new ModbusCOPService({
    device,
    isExternalCapabilityFresh: (cap: string) => run.external[cap]?.[1] ?? false,
  });
  const snap = snapshotOf(run.scenario);
  const steps: unknown[] = [];
  for (let i = 0; i < input.copService.steps; i += 1) {
    now = input.copService.start + i * input.copService.stepMs;
    const sets: unknown[] = [];
    service.processSnapshot(snap, (cap, value) => {
      sets.push([cap, value ?? null]);
      values[cap] = value;
    });
    steps.push(sets);
  }
  await service.save();
  return { ...run, steps, diagnostic: service.getCOPDiagnostic(), triggers, store };
}
const copService = [];
for (const run of input.copService.runs) copService.push(await copServiceRun(run));

writeFileSync('tests/golden/cop.json', `${JSON.stringify({
  copCases, missingCases, sampleCases, rolling, scop, measuredPower, copService,
}, null, 1)}\n`);
console.log(`${copCases.length} COP-gevallen, ${sampleCases.length} bijdragen, ${rolling.checks.length} controles van het gemiddelde, ${scop.added.length} SCOP-metingen, `
  + `${measuredPower.length} vermogenskeuzes, ${copService.length} COP-service-runs`);
