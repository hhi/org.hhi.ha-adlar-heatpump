// Registerkaart van de hoofdrepo als JSON (alle niet-functie-exports).
// Uitvoeren vanuit de repo-root na tools/hoofdrepo.sh:
//   node tools/dump_registers.ts > build/registers.json            (Aurora II, lib/modbus)
//   node --import ./tools/ts_register.mjs tools/dump_registers.ts aurora3 > build/registers3.json
//     (Aurora III, lib/aurora3; die kaart gebruikt TypeScript-enums)
const R = process.argv[2] === 'aurora3'
  ? await import('../build/hoofdrepo/lib/aurora3/protocol/adlar3-modbus-registers.ts')
  : await import('../build/hoofdrepo/lib/modbus/protocol/adlar-modbus-registers.ts');
const out: Record<string, unknown> = {};
for (const [k, v] of Object.entries(R)) {
  if (typeof v === 'function') continue;
  out[k] = v instanceof Set ? { __set__: [...v] } : v;
}
console.log(JSON.stringify(out, null, 1));
