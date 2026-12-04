const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const ts = require('typescript');

function load(name, dependencies = {}) {
  const filename = path.join(__dirname, '../src/lib/market', name + '.ts');
  const source = ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
  }).outputText;
  const module = { exports: {} };
  new Function('require', 'module', 'exports', source)((dependency) => {
    assert.ok(dependency in dependencies, `Unexpected dependency: ${dependency}`);
    return dependencies[dependency];
  }, module, module.exports);
  return module.exports;
}

const weights = { amount: 10, ratio: 20, bigOrder: 15, defensive: 5, ratioClamp: 5, bigClamp: 5, defClamp: 5 };
const { flowStrengthScore } = load('flowStrength', {
  './strategy': { getStrategy: () => ({ flowStrength: weights }) },
});

const mainOnly = {
  mainNetInflowRatio: 2.5,
  superLargeNetInflowRatio: null,
  largeNetInflowRatio: null,
  midNetInflowRatio: null,
  smallNetInflowRatio: null,
};

test('main-only plate flow substitutes big orders with main and defensive with retail (= -main)', () => {
  // 50 + 0（金额百分位 50）+ 2.5/5×20 + 2.5/5×15 − (−2.5/5)×5 = 50 + 10 + 7.5 + 2.5 = 70
  assert.equal(flowStrengthScore(mainOnly, 50), 70);
  const outflow = { ...mainOnly, mainNetInflowRatio: -2.5 };
  assert.equal(flowStrengthScore(outflow, 50), 30);
});

test('tiered plate flow still applies big-order and defensive components', () => {
  const tiered = { ...mainOnly, superLargeNetInflowRatio: 1, largeNetInflowRatio: 1.5, midNetInflowRatio: -1, smallNetInflowRatio: -1.5 };
  // 60 + 2.5/5×15 − (−2.5/5)×5 = 60 + 7.5 + 2.5 = 70
  assert.equal(flowStrengthScore(tiered, 50), 70);
});
