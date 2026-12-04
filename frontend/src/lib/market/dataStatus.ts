export type MarketDataStatus = {
  key: string;
  dataset: string;
  source: string;
  state: 'fresh' | 'stale' | 'unavailable';
  tradeDate?: string;
  lastSuccessAt?: number | null;
  reason?: string | null;
};

const issues = new Map<string, MarketDataStatus>();
const listeners = new Set<() => void>();
let snapshot: MarketDataStatus[] = [];
let failureVersion = 0;
const emptySnapshot: MarketDataStatus[] = [];

function publish() {
  snapshot = Array.from(issues.values());
  listeners.forEach((listener) => listener());
}

export function reportMarketDataStatus(statuses: MarketDataStatus[] = []) {
  if (statuses.length === 0) return;
  statuses.forEach((status) => {
    if (status.state === 'fresh') issues.delete(status.key);
    else {
      issues.set(status.key, status);
      failureVersion += 1;
    }
  });
  publish();
}

export function clearMarketRequestFailure(key: string) {
  if (issues.delete(key)) publish();
}

export function subscribeMarketDataStatus(listener: () => void) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

export const getMarketDataIssues = () => snapshot;
export const getServerMarketDataIssues = () => emptySnapshot;
export const getMarketDataFailureVersion = () => failureVersion;

const labels: Record<string, string> = {
  pool_zt: '涨停池', pool_zb: '炸板池', pool_dt: '跌停池',
  universe: '板块行情', surge: '异动名单', fundflow: '资金流',
  trending: '趋势推荐', members: '板块成分', plate_index: '板块日线', plate_fundflow: '板块资金流',
  context: '市场数据', pools: '股票池',
};

export function marketDataIssueMessages(statuses: MarketDataStatus[]): string[] {
  const grouped = new Map<string, MarketDataStatus>();
  statuses.forEach((status) => {
    const key = `${status.dataset}:${status.source}:${status.state}`;
    const previous = grouped.get(key);
    if (!previous || (status.lastSuccessAt ?? 0) < (previous.lastSuccessAt ?? 0)) grouped.set(key, status);
  });
  return Array.from(grouped.values()).map((status) => {
    const label = labels[status.dataset] || '市场数据';
    if (status.source === 'unknown') return `${label}请求失败，暂时无法确认数据是否最新。`;
    if (status.state === 'unavailable') return `${label}暂不可用，暂无可用缓存。`;
    const updated = status.lastSuccessAt
      ? new Date(status.lastSuccessAt * 1000).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false })
      : null;
    return `${label}刷新失败，正在展示旧数据${updated ? `，最后成功更新于 ${updated}（北京时间）` : '，最后更新时间未知'}。`;
  });
}
