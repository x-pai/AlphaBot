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

// 过滤规则的唯一真相源在后端；这里与线上一致，经 plateFilterConfig 注入后端配置文件中的规则
const backendPlates = JSON.parse(
  fs.readFileSync(path.join(__dirname, '../../backend/app/config/market_filter.json'), 'utf8'),
).plates;
// 后端按类别存放规则，经 /market/source-info 下发时展开为扁平结构；这里做同样的展开
const backendRules = {
  excludeExact: backendPlates.categories.flatMap((category) => category.exact),
  excludePatterns: backendPlates.categories.flatMap((category) => category.patterns),
  deweightPatterns: backendPlates.deweightPatterns,
  whitelist: backendPlates.whitelist,
  deweight: backendPlates.deweight,
};
const plateFilterConfig = load('plateFilterConfig');
plateFilterConfig.setServerPlateFilter(backendRules);
const { plateFilter: emptyDefaults } = load('strategy', {}, { loose: true }).PUBLIC_STRATEGY;
const { normalizePlateName } = load('format', {}, { loose: true });
const { relevantSurgePlates, withRelevantConcepts } = load('plateFilter', {
  './format': { normalizePlateName },
  './strategy': { getStrategy: () => ({ plateFilter: emptyDefaults }) },
  './plateFilterConfig': plateFilterConfig,
});

test('keeps backend relevance order, drops excluded and duplicate boards, and caps at three', () => {
  const ranked = ['昨日高换手', '量子通信', '沪股通', '量子通信', '数据安全', '高价股', '华为鲲鹏', '网络安全'];
  assert.deepEqual(relevantSurgePlates(ranked), ['量子通信', '数据安全', '华为鲲鹏']);
});

test('broad, regional, vague and outdated Tencent boards are excluded while real themes stay', () => {
  const excluded = ['政府控股', '国企改革', 'TMT', '专精特新', '科创企业同股同权', '创投', '高送转',
    '微盘股概念', '小盘股', '央企央资', '股权转让', '龙头股', 'IPV6', 'ST概念', '26三季报业绩反转',
    '上海自贸区', '京津冀一体化', '一带一路', '乡村振兴', '中航系', '军工央企', '电力改革', '新质生产力',
    '数字经济', '物联网', '云计算', '5G概念', '区块链'];
  const kept = ['大消费', '光刻机', '国资云概念', '汽车压铸一体化', '券商概念'];
  assert.deepEqual(relevantSurgePlates([...excluded, ...kept], 10), kept);
});

test('frontend defaults are empty so the backend file stays the only source of rules', () => {
  assert.deepEqual(
    [emptyDefaults.excludeExact, emptyDefaults.excludePatterns, emptyDefaults.whitelist],
    [[], [], []],
  );
});

test('pool stocks take top three relevant concepts and lead with the first as reason', () => {
  const stock = { code: '000001', reason: 'IT服务Ⅱ', concepts: ['昨日涨停', '量子通信', '沪股通', '数据安全', '华为鲲鹏', '网络安全'] };
  assert.deepEqual(withRelevantConcepts(stock), { ...stock, reason: '量子通信', concepts: ['量子通信', '数据安全', '华为鲲鹏'] });
});

test('pool stocks fall back to the original industry when no concept survives', () => {
  const allExcluded = { code: '000002', reason: '纺织制造', concepts: ['昨日高振幅', '融资融券'] };
  assert.deepEqual(withRelevantConcepts(allExcluded), { ...allExcluded, concepts: ['纺织制造'] });
  // 未补到概念（concepts 仍是原行业）时保持不变
  const industryOnly = { code: '000003', reason: '白酒Ⅱ', concepts: ['白酒Ⅱ'] };
  assert.deepEqual(withRelevantConcepts(industryOnly), { ...industryOnly, reason: '白酒Ⅱ', concepts: ['白酒Ⅱ'] });
});
