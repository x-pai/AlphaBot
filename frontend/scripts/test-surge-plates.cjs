const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const ts = require('typescript');

function load(name, dependencies = {}, { loose = false } = {}) {
  const filename = path.join(__dirname, '../src/lib/market', name + '.ts');
  const source = ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
  }).outputText;
  const module = { exports: {} };
  new Function('require', 'module', 'exports', source)((dependency) => {
    if (dependency in dependencies) return dependencies[dependency];
    assert.ok(loose, `Unexpected dependency: ${dependency}`);
    return {};
  }, module, module.exports);
  return module.exports;
}

// strategy.ts 依赖浏览器缓存模块；这里只取真实的公开 plateFilter 配置
const { plateFilter } = load('strategy', {}, { loose: true }).PUBLIC_STRATEGY;
const { normalizePlateName } = load('format', {}, { loose: true });
const { relevantSurgePlates } = load('plateFilter', {
  './format': { normalizePlateName },
  './strategy': { getStrategy: () => ({ plateFilter }) },
});

test('keeps backend relevance order, drops excluded and duplicate boards, and caps at three', () => {
  const ranked = ['昨日高换手', '量子通信', '沪股通', '量子通信', '数据安全', '高价股', '华为鲲鹏', '网络安全'];
  assert.deepEqual(relevantSurgePlates(ranked), ['量子通信', '数据安全', '华为鲲鹏']);
});

test('broad Tencent boards are excluded while 大消费 and 龙头股 stay', () => {
  const broad = ['政府控股', '国企改革', 'TMT', '专精特新', '科创企业同股同权', '创投', '高送转',
    '微盘股概念', '小盘股', '央企央资', '股权转让'];
  assert.deepEqual(relevantSurgePlates([...broad, '大消费', '龙头股', '光刻机'], 5), ['大消费', '龙头股', '光刻机']);
});
