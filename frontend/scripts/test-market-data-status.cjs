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

function status(key, state = 'stale', lastSuccessAt = 1796356800) {
  return { key, dataset: 'surge', source: 'tencent', state, lastSuccessAt };
}

test('recovery clears only its own resource and retains other failures', () => {
  const state = load('dataStatus');
  let notifications = 0;
  const unsubscribe = state.subscribeMarketDataStatus(() => { notifications += 1; });
  state.reportMarketDataStatus([status('a'), status('b', 'unavailable', null)]);
  state.reportMarketDataStatus([status('a', 'fresh')]);
  assert.deepEqual(state.getMarketDataIssues().map((issue) => issue.key), ['b']);
  unsubscribe();
  state.reportMarketDataStatus([status('b', 'fresh')]);
  assert.equal(state.getMarketDataIssues().length, 0);
  assert.equal(notifications, 2);
});

test('notices distinguish stale data, unavailable data, and a failed request', () => {
  const state = load('dataStatus');
  const messages = state.marketDataIssueMessages([
    status('old'), status('duplicate'), status('missing', 'unavailable', null),
    { ...status('network'), source: 'unknown' },
  ]);
  assert.equal(messages.length, 3);
  assert.match(messages[0], /正在展示旧数据.*最后成功更新于.*北京时间/);
  assert.match(messages[1], /暂不可用，暂无可用缓存/);
  assert.match(messages[2], /请求失败，暂时无法确认数据是否最新/);
});

test('degraded loader results are neither kept in memory nor persisted', async () => {
  const state = load('dataStatus');
  let writes = 0;
  let loads = 0;
  const client = load('client', {
    './dataStatus': state,
    '../api': { api: { get: async () => ({ data: { data: { source: 'tencent', cacheNamespace: 'test', unavailable: [] } } }) } },
    '../indexedDBCache': { indexedDBCache: { get: async () => null, set: async () => { writes += 1; } } },
    './plateFilterConfig': { setServerPlateFilter: () => {} },
  });
  const originalWindow = global.window;
  global.window = {};
  try {
    const loader = async () => {
      loads += 1;
      state.reportMarketDataStatus([status('surge', loads === 1 ? 'stale' : 'fresh')]);
      return loads === 1 ? ['old'] : ['new'];
    };
    assert.deepEqual(await client.cached('surge', 60000, true, loader), ['old']);
    assert.equal(writes, 0);
    assert.deepEqual(await client.cached('surge', 60000, true, loader), ['new']);
    assert.deepEqual(await client.cached('surge', 60000, true, loader), ['new']);
    assert.equal(loads, 2);
    assert.equal(writes, 1);
    assert.equal(state.getMarketDataIssues().length, 0);
  } finally {
    if (originalWindow === undefined) delete global.window;
    else global.window = originalWindow;
  }
});

test('domain responses publish status and clear it after provider recovery', async () => {
  const state = load('dataStatus');
  let recovered = false;
  const domain = load('domain', {
    './dataStatus': state,
    '../appCipher': {},
    axios: { isAxiosError: () => false, isCancel: () => false },
    '../api': { api: { get: async () => ({ data: { data: {
      items: [{ name: recovered ? 'new' : 'old' }],
      dataStatus: [status('trending', recovered ? 'fresh' : 'stale')],
    } } }) } },
  });
  assert.deepEqual(await domain.fetchTrendingPlates(), [{ name: 'old' }]);
  assert.equal(state.getMarketDataIssues().length, 1);
  recovered = true;
  assert.deepEqual(await domain.fetchTrendingPlates(), [{ name: 'new' }]);
  assert.equal(state.getMarketDataIssues().length, 0);
});

test('HTTP failures remain visible without treating login errors as provider failures', async () => {
  const state = load('dataStatus');
  let code = 503;
  const domain = load('domain', {
    './dataStatus': state,
    '../appCipher': {},
    axios: { isAxiosError: () => true, isCancel: () => false },
    '../api': { api: { get: async () => {
      if (code) throw { response: { status: code } };
      return { data: { data: { items: [] } } };
    } } },
  });
  await assert.rejects(domain.fetchTrendingPlates());
  assert.equal(state.getMarketDataIssues().length, 1);
  code = 0;
  await domain.fetchTrendingPlates();
  assert.equal(state.getMarketDataIssues().length, 0);
  code = 401;
  await assert.rejects(domain.fetchTrendingPlates());
  assert.equal(state.getMarketDataIssues().length, 0);
});
