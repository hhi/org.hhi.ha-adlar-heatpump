// DeviceConstants van de hoofdrepo als JSON (modbus, tuya en aurora3; cop-calculator gebruikt die van tuya).
// Uitvoeren vanuit de repo-root: node --import ./tools/ts_register.mjs tools/dump_constants.ts > build/constants.json
import { DeviceConstants as Modbus } from '../build/hoofdrepo/lib/modbus/constants.ts';
import { DeviceConstants as Tuya } from '../build/hoofdrepo/lib/tuya/constants.ts';
import { DeviceConstants as Aurora3 } from '../build/hoofdrepo/lib/aurora3/constants.ts';

// DeviceConstants is een klasse met statische velden: die lezen we als eigen eigenschappen uit.
const fields = (cls: any) => Object.fromEntries(Object.getOwnPropertyNames(cls)
  .filter((k) => !['length', 'name', 'prototype'].includes(k) && typeof cls[k] !== 'function')
  .map((k) => [k, cls[k]]));
const functions = (cls: any) => Object.getOwnPropertyNames(cls).filter((k) => typeof cls[k] === 'function');
process.stdout.write(`${JSON.stringify({
  modbus: fields(Modbus),
  tuya: fields(Tuya),
  aurora3: fields(Aurora3),
  functions: { modbus: functions(Modbus), tuya: functions(Tuya), aurora3: functions(Aurora3) },
}, null, 1)}\n`);
