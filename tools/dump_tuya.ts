// DPS-mapping van de Tuya-driver van de hoofdrepo als JSON.
// Uitvoeren vanuit de repo-root: node --import ./tools/ts_register.mjs tools/dump_tuya.ts > build/tuya_mapping.json
import { AdlarMapping } from '../build/hoofdrepo/lib/tuya/definitions/adlar-mapping.ts';

const m = AdlarMapping as any;
process.stdout.write(`${JSON.stringify({
  capabilities: m.capabilities,
  customCapabilities: m.customCapabilities,
  adlarCapabilities: m.adlarCapabilities,
  allCapabilities: m.allCapabilities,
  allArraysSwapped: m.allArraysSwapped,
  dpsToCapabilities: m.dpsToCapabilities,
  dpsScales: m.dpsScales,
  dps: m.dps,
}, null, 1)}\n`);
