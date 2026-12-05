/**
 * 市场领域数据客户端：只对接后端领域端点（/market/*，鉴权由 axios 拦截器附加）。
 * 统一三种返回契约：
 * - object: data 直接是对象
 * - list:   data.items 是数组
 * - map:    data.items 是对象字典
 */

import { api } from '../api';
import { decryptClientPayload, type EncryptedClientPayload } from '../appCipher';
import { isAxiosError, isCancel } from 'axios';
import { clearMarketRequestFailure, reportMarketDataStatus, type MarketDataStatus } from './dataStatus';

const QUOTE_CHUNK_SIZE = 100;

export const FUNDFLOW_MAX_DAYS = 10;

type ApiEnvelope<T> = { success?: boolean; data?: T; error?: string };
type ListEnvelope<T> = { items?: T[] };
type MapEnvelope<T> = { items?: Record<string, T> };

type DataHealth = { dataStatus?: MarketDataStatus[] };

async function domainRequest<T>(path: string, params?: Record<string, string | number | undefined>, body?: unknown): Promise<T> {
  const key = `request:${path}:${JSON.stringify(params ?? body ?? {})}`;
  try {
    const response = body === undefined
      ? await api.get<ApiEnvelope<T & DataHealth>>(path, { params })
      : await api.post<ApiEnvelope<T & DataHealth>>(path, body);
    clearMarketRequestFailure(key);
    reportMarketDataStatus(response.data.data?.dataStatus);
    return (response.data.data ?? {}) as T;
  } catch (error) {
    const code = isAxiosError(error) ? error.response?.status : undefined;
    if (!isCancel(error) && (code === undefined || code >= 500 || code === 408 || code === 429)) {
      const dataset = path === '/market/context/latest' ? 'context'
        : path.startsWith('/market/pool/') ? `pool_${path.split('/').pop()}`
        : path === '/market/pools/batch' ? 'pools'
        : path === '/market/plate-members' ? 'members'
        : path === '/market/plate-index' ? 'plate_index'
        : path === '/market/plate-fundflow' ? 'plate_fundflow' : path.split('/').pop()!;
      reportMarketDataStatus([{ key, dataset, source: 'unknown', state: 'unavailable' }]);
    }
    throw error;
  }
}

async function domainObjectGet<T>(path: string, params?: Record<string, string | number | undefined>): Promise<T> {
  return domainRequest<T>(path, params);
}

async function domainListGet<T>(path: string, params?: Record<string, string | number | undefined>): Promise<T[]> {
  const result = await domainRequest<ListEnvelope<T>>(path, params);
  return result.items ?? [];
}

async function domainMapGet<T>(path: string, params?: Record<string, string | number | undefined>): Promise<Record<string, T>> {
  const result = await domainRequest<MapEnvelope<T>>(path, params);
  return result.items ?? {};
}

/** 板块逐日资金流：金额单位亿，占比单位 %；来源只提供主力口径时分档为 null。 */
export type PlateFundflowPoint = {
  date: string;
  mainNetInflow: number;
  mainNetInflowRatio: number;
  superLargeNetInflow: number | null;
  superLargeNetInflowRatio: number | null;
  largeNetInflow: number | null;
  largeNetInflowRatio: number | null;
  midNetInflow: number | null;
  midNetInflowRatio: number | null;
  smallNetInflow: number | null;
  smallNetInflowRatio: number | null;
};

export type TrendingPlate = {
  plateId?: string;
  name?: string;
  description?: string;
  stocks?: Array<{ name?: string; symbol?: string }>;
};

export type IndexBar = { date: string; open: number; close: number; high: number; low: number };

export async function fetchPoolDomain(
  kind: 'zt' | 'zb' | 'dt',
  dateHyphen?: string
): Promise<Array<{ name: string; code: string; reason: string; concepts?: string[]; lbc: number; time: number | null; type: 'zt' | 'zb' | 'dt'; fund: number | null; price: number | null; turnoverRate?: number; zbc: number; firstBreak?: number; lastSealTs?: number }>> {
  return domainListGet(`/market/pool/${kind}`, dateHyphen ? { date: dateHyphen } : undefined);
}

export type TopicPoolDomainItem = Awaited<ReturnType<typeof fetchPoolDomain>>[number];

export async function fetchPoolsBatch(
  dates: string[],
  kinds?: Array<'zt' | 'zb' | 'dt'>
): Promise<{
  ztByDate: Record<string, TopicPoolDomainItem[]>;
  zbByDate: Record<string, TopicPoolDomainItem[]>;
  dtByDate: Record<string, TopicPoolDomainItem[]>;
}> {
  const result = await domainRequest<{
    ztByDate?: Record<string, TopicPoolDomainItem[]>;
    zbByDate?: Record<string, TopicPoolDomainItem[]>;
    dtByDate?: Record<string, TopicPoolDomainItem[]>;
  }>('/market/pools/batch', undefined, { dates, kinds });
  return {
    ztByDate: result.ztByDate ?? {},
    zbByDate: result.zbByDate ?? {},
    dtByDate: result.dtByDate ?? {},
  };
}

type MarketPlate = {
  code: string; name: string; change: number | null; netFlow: number | null;
  ztCount: number | null; upCount: number | null; downCount: number | null;
  flatCount: number | null; memberCount?: number | null;
};

export async function fetchUniverseDomain(): Promise<MarketPlate[]> {
  return domainListGet('/market/universe');
}

export async function fetchSurgeDomain(): Promise<Array<{ code: string; name: string; plates: string[]; analysis?: string }>> {
  return domainListGet('/market/surge');
}

export async function fetchQuoteSnapshots(codes: string[]): Promise<Record<string, { name: string; price: number | null; change: number }>> {
  const cleanCodes = codes.filter(Boolean);
  if (cleanCodes.length === 0) return {};
  const parts: string[][] = [];
  for (let index = 0; index < cleanCodes.length; index += QUOTE_CHUNK_SIZE) {
    parts.push(cleanCodes.slice(index, index + QUOTE_CHUNK_SIZE));
  }
  const merged: Record<string, { name: string; price: number | null; change: number }> = {};
  await Promise.all(
    parts.map(async (part) => {
      Object.assign(
        merged,
        await domainMapGet<{ name: string; price: number | null; change: number }>('/market/quotes', {
          symbols: part.join(','),
        })
      );
    })
  );
  return merged;
}

export async function fetchPlateFundflow(plateId: string, days: number): Promise<PlateFundflowPoint[]> {
  return domainListGet<PlateFundflowPoint>('/market/plate-fundflow', {
    plateId,
    days: Math.max(1, Math.min(days, FUNDFLOW_MAX_DAYS)),
  });
}

/** 同花顺概念热榜一项（前 20）。heat 为同花顺「热度」原值，衡量关注度；plateId 为对应的板块目录代码，对不上为 null */
export type ThsPlateHotItem = {
  code: string;
  name: string;
  rank: number;
  heat: number;
  change: number | null;
  hotTag: string;
  tag: string;
  plateId: string | null;
};

export async function fetchThsPlateHot(): Promise<ThsPlateHotItem[]> {
  return domainListGet<ThsPlateHotItem>('/market/ths-plate-hot');
}

/** 题材状态（后端 theme_heat 按 10 日涨停集中度水平与近 3 日方向判断） */
export type PlateHeatState = '加强' | '新启动' | '持续' | '退潮' | '冷却';

/** 板块题材热度：counts/concentration/states 与 dates 逐日对齐 */
export type PlateHeatItem = {
  plateId: string;
  size: number;
  counts: number[];
  /** 涨停集中度：(涨停家数+1)/(按板块大小与当日全市场涨停率应有家数+1)，1 为随机水平 */
  concentration: number[];
  states: Array<PlateHeatState | null>;
  state: PlateHeatState | null;
  /** 10 日平均集中度 */
  level: number | null;
  /** 近 3 日平均集中度 */
  recent: number | null;
  /** 前 7 日平均集中度 */
  prior: number | null;
};

export type PlateHeatData = {
  date: string | null;
  intraday: boolean;
  dates: string[];
  totals: number[];
  items: PlateHeatItem[];
};

export async function fetchPlateHeat(plateIds: string[]): Promise<PlateHeatData> {
  const data = await domainObjectGet<Partial<PlateHeatData>>('/market/plate-heat', { plateIds: plateIds.join(',') });
  return {
    date: data.date ?? null,
    intraday: Boolean(data.intraday),
    dates: data.dates ?? [],
    totals: data.totals ?? [],
    items: data.items ?? [],
  };
}

export async function fetchTrendingPlates(): Promise<TrendingPlate[]> {
  return domainListGet('/market/trending');
}

export type PlateMemberDomain = {
  code: string;
  name: string;
  price: number | null;
  change: number | null;
  amount: number | null;
  netFlow: number | null;
  turnoverRate: number | null;
};

export async function fetchPlateMembers(plateId: string): Promise<PlateMemberDomain[]> {
  return domainListGet('/market/plate-members', { plateId });
}

export async function fetchPlateIndexHistory(plateId: string, count: number): Promise<IndexBar[]> {
  return domainListGet('/market/plate-index', { plateId, count });
}

export async function fetchTurnoverDomain(): Promise<{
  current: number | null;
  predict: number | null;
  previous: number | null;
  change: number | null;
  points: Array<{ time: string; today: number | null; yesterday: number | null }>;
}> {
  return domainObjectGet('/market/turnover');
}

export async function fetchStrategyPrivateOverrides(): Promise<{ version?: string; private?: unknown }> {
  const encrypted = await domainObjectGet<EncryptedClientPayload>('/market/strategy');
  return decryptClientPayload(encrypted, 'alphabot:market-strategy:v1');
}

export async function updateStrategyPrivateOverrides(payload: { version?: string; private: Record<string, unknown> }): Promise<{ version?: string; private?: unknown }> {
  const result = await api.put<ApiEnvelope<{ version?: string; private?: unknown }>>('/market/strategy', payload);
  return result.data.data ?? {};
}

export async function fetchLatestMarketContext(): Promise<{
  latestDay: string;
  pools: {
    ztByDate: Record<string, TopicPoolDomainItem[]>;
    zbByDate: Record<string, TopicPoolDomainItem[]>;
    dtByDate: Record<string, TopicPoolDomainItem[]>;
  };
  latestZt: TopicPoolDomainItem[];
  latestZb: TopicPoolDomainItem[];
  latestDt: TopicPoolDomainItem[];
  surge: Array<{ code: string; name: string; plates: string[]; analysis?: string }>;
  conceptIndex: Record<string, string[]>;
  baseUniverse: MarketPlate[];
  trendUniverse: MarketPlate[];
}> {
  return domainObjectGet('/market/context/latest');
}

export async function fetchPayoffList<T>(kind: 'strong' | 'hot' | 'drawdown', params?: Record<string, string | number | undefined>): Promise<T[]> {
  return domainListGet(`/market/payoff/${kind}`, params);
}
