// Golden-uitvoer van fase 4 (adaptieve regeling): tests/golden/adaptive_input.json → tests/golden/adaptive.json.
// Uitvoeren vanuit de repo-root: node --no-deprecation --import ./tools/ts_register.mjs tools/golden_adaptive.ts
// Elk scenario maakt een object en voert bewerkingen uit; de uitkomst van elke bewerking komt in de uitvoer.
// De klok (Date.now) is vast en wordt gezet met de bewerking ["@now", ms].
import { readFileSync, writeFileSync } from 'node:fs';
import * as Learner from '../build/hoofdrepo/lib/shared/adaptive/building-model-learner.ts';
import * as Emitter from '../build/hoofdrepo/lib/shared/adaptive/emitter-delay.ts';
import * as ModelHistory from '../build/hoofdrepo/lib/shared/adaptive/model-history.ts';
import * as PowerHistory from '../build/hoofdrepo/lib/shared/adaptive/heating-power-history.ts';
import * as Positional from '../build/hoofdrepo/lib/shared/adaptive/positional-pi-controller.ts';
import * as Staleness from '../build/hoofdrepo/lib/shared/adaptive/indoor-staleness.ts';
import * as OptimizerSettings from '../build/hoofdrepo/lib/shared/adaptive/optimizer-settings.ts';
import * as PiSettings from '../build/hoofdrepo/lib/shared/adaptive/pi-controller-settings.ts';
import * as Blocking from '../build/hoofdrepo/lib/shared/adaptive/building-model-blocking.ts';
import * as Defrost from '../build/hoofdrepo/lib/shared/adaptive/defrost-learner.ts';
import * as Preheat from '../build/hoofdrepo/lib/shared/utils/preheat-calculator.ts';
import * as IndoorTarget from '../build/hoofdrepo/lib/shared/utils/indoor-target.ts';
import * as ExternalAge from '../build/hoofdrepo/lib/shared/utils/external-value-age.ts';
import * as ClearSky from '../build/hoofdrepo/lib/shared/utils/clear-sky.ts';
import * as DayAdvantage from '../build/hoofdrepo/lib/shared/adaptive/price-day-advantage.ts';
import * as TimeFormat from '../build/hoofdrepo/lib/shared/utils/time-format.ts';
import * as HeatingCtl from '../build/hoofdrepo/lib/modbus/adaptive/heating-controller.ts';
import * as Decision from '../build/hoofdrepo/lib/modbus/adaptive/weighted-decision-maker.ts';
import * as CopOpt from '../build/hoofdrepo/lib/modbus/adaptive/cop-optimizer.ts';
import * as PriceOpt from '../build/hoofdrepo/lib/modbus/adaptive/energy-price-optimizer.ts';
import * as Weather from '../build/hoofdrepo/lib/shared/services/weather-forecast-service.ts';

process.env.TZ = 'UTC';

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

const modules: any[] = [Learner, Emitter, ModelHistory, PowerHistory, Positional, Staleness, OptimizerSettings,
  PiSettings, Blocking, Defrost, Preheat, IndoorTarget, ExternalAge, TimeFormat, HeatingCtl, Decision, CopOpt,
  PriceOpt, Weather, ClearSky, DayAdvantage];
const registry: Record<string, any> = Object.assign({}, ...modules);

function resolve(name: string): (...args: any[]) => any {
  const [owner, member] = name.includes('.') ? name.split('.') : [null, name];
  if (owner) return registry[owner][member].bind(registry[owner]);
  return registry[member];
}

function arg(value: any): any {
  if (value && typeof value === 'object' && !Array.isArray(value) && Object.keys(value).length === 1 && 'date' in value) {
    return new Date(value.date);
  }
  return value;
}

function plain(value: any): any {
  if (value instanceof RealDate) return { date: value.getTime() };
  if (value instanceof Map) return Array.from(value.entries());
  return value === undefined ? null : value;
}

async function run(scenario: any): Promise<any[]> {
  const results: any[] = [];
  if (scenario.functions) {
    for (const [name, ...args] of scenario.functions) {
      try {
        results.push(plain(await resolve(name)(...args.map(arg))));
      } catch (err: any) {
        results.push({ error: err.message });
      }
    }
    return results;
  }
  const Cls = registry[scenario.class];
  let device: any = null;
  let object: any;
  if (scenario.device) {
    // Nep-device voor de weerservice: instellingen, capabilities en vaste antwoorden van Open-Meteo
    const spec = scenario.device;
    const values: Record<string, any> = { ...spec.values };
    const responses = [...spec.responses];
    (globalThis as any).fetch = async () => {
      const body = responses.shift();
      if (!body) throw new Error('network down');
      return { ok: true, status: 200, statusText: 'OK', json: async () => body };
    };
    device = {
      homey: {
        setTimeout: () => 0, clearTimeout: () => {}, setInterval: () => 0, clearInterval: () => {},
        clock: { getTimezone: () => 'Europe/Amsterdam' },
      },
      getSettings: () => spec.settings,
      hasCapability: (c: string) => spec.capabilities.includes(c),
      getCapabilityValue: (c: string) => (c in values ? values[c] : null),
      setCapabilityValue: async (c: string, v: any) => { values[c] = v; },
      getCapability: (c: string) => values[c] ?? null,
    };
    let defrostLearner = null;
    if (scenario.defrostEvents) {
      defrostLearner = new Defrost.DefrostLearner({});
      scenario.defrostEvents.forEach(([t, d, h]: number[], i: number) => {
        now = 1000000 + i * 3600000;
        defrostLearner!.recordEvent(t, d, h);
      });
    }
    const table: [number, number][] | undefined = scenario.copLookup;
    object = new Cls({
      device,
      copLookup: table ? (t: number) => table.find(([k]) => k === Math.round(t))?.[1] ?? null : undefined,
      defrostLearner,
    });
  } else {
    object = scenario.config ? new Cls(scenario.config) : new Cls(...(scenario.args ?? []));
  }
  for (const [name, ...args] of scenario.ops) {
    if (name === '@now') {
      [now] = args;
      results.push(null);
      continue;
    }
    try {
      const member = name === 'getCapability' ? device.getCapability : object[name];
      const result = typeof member === 'function' ? await member.apply(object, args.map(arg)) : member;
      results.push(JSON.parse(JSON.stringify(plain(result)) ?? 'null'));
    } catch (err: any) {
      results.push({ error: err.message });
    }
  }
  return results;
}

const input = JSON.parse(readFileSync('tests/golden/adaptive_input.json', 'utf8'));
const output: Record<string, any[]> = {};
for (const scenario of input.scenarios) output[scenario.name] = await run(scenario);
writeFileSync('tests/golden/adaptive.json', `${JSON.stringify(output)}\n`);
console.log(`${Object.keys(output).length} scenario's`);
