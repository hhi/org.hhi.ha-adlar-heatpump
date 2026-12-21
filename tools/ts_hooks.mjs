// Laadhaken om TypeScript van de hoofdrepo in Node te draaien zonder build:
// - imports zonder extensie krijgen .ts;
// - jsmodbus (niet uitgepakt) wordt een stub zonder verbinding;
// - .ts wordt met typescript.transpileModule omgezet (Node strip-types kent geen parameter properties);
// - .json wordt een module met de inhoud als default export (de hoofdrepo importeert zonder import attribute).
// Gebruik: node --import ./tools/ts_register.mjs <script.ts>
import { readFile } from 'node:fs/promises';
import ts from 'typescript';

export async function resolve(specifier, context, nextResolve) {
  if (specifier === 'jsmodbus') {
    const stub = 'export const client = { TCP: class { constructor() { this.socket = null; } } }; export default { client };';
    return { url: `data:text/javascript,${encodeURIComponent(stub)}`, shortCircuit: true };
  }
  try {
    return await nextResolve(specifier, context);
  } catch (err) {
    if (err?.code === 'ERR_MODULE_NOT_FOUND' && (specifier.startsWith('.') || specifier.startsWith('/'))) {
      for (const suffix of ['.ts', '/index.ts']) {
        try {
          return await nextResolve(specifier + suffix, context);
        } catch {
          // volgende proberen
        }
      }
    }
    throw err;
  }
}

export async function load(url, context, nextLoad) {
  if (url.startsWith('file:') && url.endsWith('.json')) {
    const json = await readFile(new URL(url), 'utf8');
    return { format: 'module', source: `export default ${json};`, shortCircuit: true };
  }
  if (!url.endsWith('.ts')) return nextLoad(url, context);
  const source = await readFile(new URL(url), 'utf8');
  const { outputText } = ts.transpileModule(source, {
    compilerOptions: {
      module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022, esModuleInterop: true, resolveJsonModule: true,
    },
    fileName: url,
  });
  return { format: 'module', source: outputText, shortCircuit: true };
}
