'use client';

import React, { useEffect, useMemo, useState } from 'react';
import {
  loadPlateFlowHistory,
  loadPlateHeat,
  loadPlateMembers,
  loadTradingDays,
  type PlateFlowHistoryPoint,
  type PlateHeatData,
  type PlateHeatItem,
  type PlateHeatState,
  type PlateMember,
} from '@/lib/market/api';
import { percentileRank } from '@/lib/market/percentile';
import type { MarketTrendPanelData, MarketTrendTopic } from '@/lib/market/types';
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from '@/components/ui/tooltip';
import { StockPreviewTooltip } from '@/components/StockPreviewTooltip';
import SectorFlowHeatmap from '@/components/SectorFlowHeatmap';
import { cn } from '@/lib/utils';

type SectorTrendTrajectoryProps = {
  data: MarketTrendPanelData;
  onSelectStock?: (code: string, name: string) => void;
};

type MemberSortKey = 'rank' | 'changePercent' | 'amount' | 'netFlow' | 'turnoverRate';

type TrendMember = {
  rank: number;
  code: string;
  name: string;
  lbc: number;
  changePercent: number | null;
  amount: number | null;
  netFlow: number | null;
  turnoverRate: number | null;
  status?: string;
  limitAnalysis?: string;
  limitPlate?: string;
};

/** 板块逐日资金流（只做描述：当天资金去了哪），附候选板块内的净占比排位。 */
type TopicHistoryPoint = {
  date: string;
  mainNetInflow: number;
  mainNetInflowRatio: number;
  /** 当日在候选板块中的主力净占比排位（0~100，100 为最高）；单个候选时为 null */
  flowRankPct: number | null;
  /** 兜底占位点（历史未加载）：不参与排位 */
  excluded?: boolean;
};

/** 题材热度的一天：涨停家数与集中度（后端 theme_heat） */
type HeatPoint = {
  date: string;
  count: number;
  concentration: number;
  state: PlateHeatState | null;
};

type TopicInsight = {
  topic: MarketTrendTopic;
  points: TopicHistoryPoint[];
  latest: TopicHistoryPoint;
  heat: PlateHeatItem | null;
  heatPoints: HeatPoint[];
  state: PlateHeatState | null;
  stateReason: string;
  /** 排行榜右侧展示前一交易日的状态，避免与名称旁当日状态重复。 */
  previousState: PlateHeatState | null;
  /** 近 5 个交易日涨停家次 */
  ztSum5: number | null;
  flowSum3d: number | null;
  breadthPct: number;
  ztPct: number;
};

type RankingViewMode = 'today' | 'trend';

type StructureRole = {
  role: '龙头' | '中军' | '补涨';
  name: string;
  note: string;
  code?: string;
};

type LadderRow = {
  label: string;
  count: number;
  width: number;
};

const FLOW_META = {
  in: {
    label: '净流入',
    badge: 'bg-rose-50 text-rose-600 dark:bg-rose-950/20 dark:text-rose-300',
  },
  out: {
    label: '净流出',
    badge: 'bg-emerald-50 text-emerald-600 dark:bg-emerald-950/20 dark:text-emerald-300',
  },
} as const;

const PULSE_STYLES: Record<PlateHeatState, string> = {
  加强: 'bg-rose-50 text-rose-700 dark:bg-rose-950/30 dark:text-rose-200',
  新启动: 'bg-orange-50 text-orange-700 dark:bg-orange-950/30 dark:text-orange-200',
  持续: 'bg-amber-50 text-amber-700 dark:bg-amber-950/30 dark:text-amber-200',
  退潮: 'bg-emerald-50 text-emerald-700 dark:bg-emerald-950/30 dark:text-emerald-200',
  冷却: 'bg-slate-200 text-slate-700 dark:bg-slate-800 dark:text-slate-200',
};

const PULSE_COLORS: Record<PlateHeatState, string> = {
  加强: '#e11d48',
  新启动: '#f97316',
  持续: '#f59e0b',
  退潮: '#10b981',
  冷却: '#64748b',
};

/** 状态含义（与后端 theme_heat 的判定一致）：10 日水平 + 近 3 日与前 7 日的方向 */
const STATE_REASONS: Record<PlateHeatState, string> = {
  加强: '涨停集中度已在高位且近 3 日继续抬升',
  新启动: '此前不活跃，近 3 日涨停明显集中',
  持续: '涨停集中度保持在活跃水平，方向不明显',
  退潮: '仍有热度，但近 3 日涨停集中度明显回落',
  冷却: '近 10 日涨停与随机水平相当，题材不活跃',
};

function StateBadge({ state, className }: { state: PlateHeatState | null; className?: string }) {
  if (!state) return <span className={cn('rounded-full bg-muted/40 px-2 py-0.5 text-[10px] text-muted-foreground', className)}>--</span>;
  return <span className={cn('rounded-full px-2 py-0.5 text-[10px] font-medium', PULSE_STYLES[state], className)}>{state}</span>;
}

function shortDate(value: string) {
  if (!value || value.length < 8) return value;
  return `${value.slice(5, 7)}-${value.slice(8, 10)}`;
}

function isoFromCompact(value: string) {
  return value.length === 8 ? `${value.slice(0, 4)}-${value.slice(4, 6)}-${value.slice(6, 8)}` : value;
}

function formatPercent(value: number | null, digits = 2) {
  if (value == null || !Number.isFinite(value)) return '--';
  const amount = value;
  return `${amount >= 0 ? '+' : ''}${amount.toFixed(digits)}%`;
}

function formatSignedYi(value: number | null) {
  if (value == null || !Number.isFinite(value)) return '--';
  const amount = value;
  return `${amount >= 0 ? '+' : ''}${amount.toFixed(1)}亿`;
}

function formatSignedYiOptional(value: number | null) {
  if (value == null || !Number.isFinite(value)) return '--';
  return formatSignedYi(value);
}

function formatYi(value: number | null) {
  if (value == null || !Number.isFinite(value)) return '--';
  const amount = value;
  return `${amount.toFixed(1)}亿`;
}

function formatRatio(value: number) {
  if (!Number.isFinite(value)) return '--';
  return `${Math.round(value * 100)}%`;
}

/** 集中度倍数：1 为随机水平 */
function formatTimes(value: number | null | undefined) {
  if (value == null || !Number.isFinite(value)) return '--';
  return `${value.toFixed(2)}x`;
}

/** 候选内排位：100 为最高 → “前 x%” */
function formatRankPct(value: number | null) {
  if (value == null || !Number.isFinite(value)) return '--';
  return `前 ${Math.max(1, Math.round(100 - value))}%`;
}

function boardHeightLabel(lbc: number) {
  if (lbc <= 1) return '首板';
  return `${lbc}板`;
}

/** 同花顺热度展示：名次 · 热度原值 · 上榜记录 */
function thsHotLabel(hot: NonNullable<MarketTrendTopic['thsHot']>) {
  return `同花顺热度 #${hot.rank} · ${Math.round(hot.heat)}${hot.hotTag ? ` · ${hot.hotTag}` : ''}`;
}

/** 最近 4 个交易日集中度的线性回归拟合（3 个间隔），斜率单位：倍/日。 */
function linearRegressionFit(values: number[]): { slope: number; intercept: number } | null {
  if (values.length < 4) return null;
  const window = values.slice(-4);
  const xMean = 1.5;
  const yMean = window.reduce((sum, value) => sum + value, 0) / window.length;
  const numerator = window.reduce((sum, value, index) => sum + (index - xMean) * (value - yMean), 0);
  const denominator = window.reduce((sum, _value, index) => sum + (index - xMean) ** 2, 0);
  const slope = numerator / denominator;
  return { slope, intercept: yMean - slope * xMean };
}

function sumTail(values: number[], length: number): number | null {
  if (values.length < length) return null;
  return values.slice(-length).reduce((sum, value) => sum + value, 0);
}

function fallbackHistoryPoint(topic: MarketTrendTopic): TopicHistoryPoint {
  return {
    date: topic.date,
    mainNetInflow: topic.moneyFlow,
    mainNetInflowRatio: 0,
    flowRankPct: null,
    excluded: true,
  };
}

function buildTopicHistory(flowPoints: PlateFlowHistoryPoint[], topic: MarketTrendTopic): TopicHistoryPoint[] {
  if (flowPoints.length === 0) return [fallbackHistoryPoint(topic)];
  return flowPoints.map((point) => ({
    date: isoFromCompact(point.date),
    mainNetInflow: point.mainNetInflow,
    mainNetInflowRatio: point.mainNetInflowRatio,
    flowRankPct: null,
  }));
}

function buildHeatPoints(heat: PlateHeatData | null, item: PlateHeatItem | null): HeatPoint[] {
  if (!heat || !item) return [];
  return heat.dates.map((date, index) => ({
    date: isoFromCompact(date),
    count: item.counts[index] ?? 0,
    concentration: item.concentration[index] ?? 1,
    state: item.states[index] ?? null,
  }));
}

function buildLadderRows(stockTags: Record<string, MarketTrendPanelData['stockTags'][string]>, members: TrendMember[]): LadderRow[] {
  const counts = new Map<string, number>([
    ['6板+', 0],
    ['5板', 0],
    ['4板', 0],
    ['3板', 0],
    ['2板', 0],
    ['首板', 0],
  ]);

  members.forEach((member) => {
    const lbc = stockTags[member.code]?.lbc;
    if (!lbc) return;
    if (lbc >= 6) counts.set('6板+', (counts.get('6板+') || 0) + 1);
    else if (lbc === 5) counts.set('5板', (counts.get('5板') || 0) + 1);
    else if (lbc === 4) counts.set('4板', (counts.get('4板') || 0) + 1);
    else if (lbc === 3) counts.set('3板', (counts.get('3板') || 0) + 1);
    else if (lbc === 2) counts.set('2板', (counts.get('2板') || 0) + 1);
    else counts.set('首板', (counts.get('首板') || 0) + 1);
  });

  const maxCount = Math.max(...Array.from(counts.values()), 1);
  return Array.from(counts.entries()).map(([label, count]) => ({
    label,
    count,
    width: Math.max(count > 0 ? 18 : 8, Math.round((count / maxCount) * 100)),
  }));
}

export default function SectorTrendTrajectory({ data, onSelectStock }: SectorTrendTrajectoryProps) {
  const topics = useMemo(() => data.topics || [], [data.topics]);
  const [selectedId, setSelectedId] = useState<string | null>(topics[0]?.id ?? null);
  const [viewMode, setViewMode] = useState<RankingViewMode>('today');
  const [histories, setHistories] = useState<Record<string, TopicHistoryPoint[]>>({});
  const [membersById, setMembersById] = useState<Record<string, TrendMember[]>>({});
  const [sortBy, setSortBy] = useState<{ key: MemberSortKey; dir: 'asc' | 'desc' }>({ key: 'changePercent', dir: 'desc' });
  const [historyLoading, setHistoryLoading] = useState(true);
  const [historyDates, setHistoryDates] = useState<string[]>([]);
  const [heat, setHeat] = useState<PlateHeatData | null>(null);
  const [heatLoading, setHeatLoading] = useState(true);
  const [detailHoverIndex, setDetailHoverIndex] = useState<number | null>(null);

  useEffect(() => {
    if (topics.length === 0) {
      setSelectedId(null);
      return;
    }
    if (!selectedId || !topics.some((topic) => topic.id === selectedId)) {
      setSelectedId(topics[0].id);
    }
  }, [selectedId, topics]);

  useEffect(() => {
    setDetailHoverIndex(null);
  }, [selectedId, viewMode]);

  useEffect(() => {
    if (!selectedId) return;
    let active = true;
    loadPlateMembers(selectedId)
      .then((members) => {
        if (!active) return;
        setMembersById((current) => ({
          ...current,
          [selectedId]: members.map((item: PlateMember, index) => ({
            rank: index + 1,
            code: item.code,
            name: item.name,
            lbc: data.stockTags[item.code]?.lbc || 0,
            changePercent: item.change,
            amount: item.amount,
            netFlow: item.netFlow,
            turnoverRate: item.turnoverRate,
            status: data.stockTags[item.code]?.status,
            limitAnalysis: data.stockTags[item.code]?.analysis,
            limitPlate: data.stockTags[item.code]?.plate,
          })),
        }));
      })
      .catch(() => undefined);
    return () => {
      active = false;
    };
  }, [data.stockTags, selectedId]);

  const historiesWithRank = useMemo(() => {
    // 资金只做描述：每天在候选板块中的主力净占比排位（不同日期、不同板块可比，不受大盘整体流向影响）
    const ratiosByDate = new Map<string, number[]>();
    topics.forEach((topic) => {
      (histories[topic.id] || []).forEach((point) => {
        if (point.excluded) return;
        const values = ratiosByDate.get(point.date) || [];
        values.push(point.mainNetInflowRatio);
        ratiosByDate.set(point.date, values);
      });
    });
    return Object.fromEntries(
      topics.map((topic) => {
        const points = histories[topic.id]?.length ? histories[topic.id] : [fallbackHistoryPoint(topic)];
        return [
          topic.id,
          points.map((point) => {
            const values = ratiosByDate.get(point.date) || [];
            return { ...point, flowRankPct: point.excluded || values.length < 2 ? null : percentileRank(values, point.mainNetInflowRatio) };
          }),
        ];
      })
    ) as Record<string, TopicHistoryPoint[]>;
  }, [histories, topics]);

  const topicInsights = useMemo(() => {
    const heatById = new Map((heat?.items || []).map((item) => [item.plateId, item]));
    return topics.map((topic) => {
      const points = historiesWithRank[topic.id] || [fallbackHistoryPoint(topic)];
      const latest = points[points.length - 1] || points[0];
      const item = heatById.get(topic.id) ?? null;
      const heatPoints = buildHeatPoints(heat, item);
      const state = item?.state ?? (heat ? '冷却' : null); // 后端只返回近期有涨停的板块，缺席即不活跃
      const validFlows = points.filter((point) => !point.excluded).map((point) => point.mainNetInflow);
      return {
        topic,
        points,
        latest,
        heat: item,
        heatPoints,
        state,
        stateReason: state ? STATE_REASONS[state] : '题材热度加载中或暂不可用',
        previousState: item ? item.states[item.states.length - 2] ?? null : state,
        ztSum5: item ? sumTail(item.counts, 5) : heat ? 0 : null,
        flowSum3d: sumTail(validFlows, 3),
        breadthPct: topic.breadth * 100,
        ztPct: topic.ztRatio * 100,
      } satisfies TopicInsight;
    });
  }, [heat, historiesWithRank, topics]);

  const todayTopicInsights = useMemo(
    () =>
      [...topicInsights]
        .sort((a, b) => b.topic.score - a.topic.score || b.topic.moneyFlow - a.topic.moneyFlow)
        .slice(0, 10),
    [topicInsights]
  );

  // 趋势最强 = 近 10 日涨停集中度最高（回测中对未来几日题材活跃度最有区分度的指标）
  const trendTopicInsights = useMemo(
    () =>
      [...topicInsights]
        .sort((a, b) => (b.heat?.level ?? 0) - (a.heat?.level ?? 0) || (b.heat?.recent ?? 0) - (a.heat?.recent ?? 0))
        .slice(0, 10),
    [topicInsights]
  );

  const activeTopicInsights = viewMode === 'today' ? todayTopicInsights : trendTopicInsights;
  const selectedInsight = topicInsights.find((item) => item.topic.id === selectedId) || activeTopicInsights[0] || null;
  const selectedTopic = selectedInsight?.topic || null;

  useEffect(() => {
    let active = true;
    setHistoryLoading(true);
    setHistories({});
    setHistoryDates([]);
    (async () => {
      // Fetch the whole snapshot in bounded batches, independently of selection/view mode.
      // Commit once so partially loaded candidates cannot change historical rankings.
      const next: Record<string, TopicHistoryPoint[]> = {};
      const calendar = await loadTradingDays(10);
      for (let index = 0; index < topics.length; index += 3) {
        if (!active) return;
        const batch = topics.slice(index, index + 3);
        const results = await Promise.allSettled(batch.map((topic) => loadPlateFlowHistory(topic.id, 10)));
        if (!active) return;
        batch.forEach((topic, offset) => {
          const result = results[offset];
          next[topic.id] = buildTopicHistory(result.status === 'fulfilled' ? result.value : [], topic);
        });
      }
      if (!active) return;
      const dates = calendar.length > 0
        ? calendar.map((date) => `${date.slice(0, 4)}-${date.slice(4, 6)}-${date.slice(6, 8)}`)
        : Object.values(next).flatMap((points) => points.filter((point) => !point.excluded).map((point) => point.date));
      setHistories(next);
      setHistoryDates([...new Set(dates)].sort().slice(-10));
      setHistoryLoading(false);
    })().catch(() => {
      if (active) setHistoryLoading(false);
    });
    return () => { active = false; };
  }, [topics]);

  useEffect(() => {
    let active = true;
    setHeatLoading(true);
    loadPlateHeat(topics.map((topic) => topic.id))
      .then((result) => { if (active) setHeat(result); })
      .finally(() => { if (active) setHeatLoading(false); });
    return () => { active = false; };
  }, [topics]);

  const pulseSummary = useMemo(() => {
    const count = (state: PlateHeatState) => topicInsights.filter((item) => item.state === state).length;
    return [
      { label: '加强', value: count('加强') },
      { label: '新启动', value: count('新启动') },
      { label: '持续', value: count('持续') },
      { label: '退潮', value: count('退潮') },
    ];
  }, [topicInsights]);

  const heatmapRows = useMemo(() => topics.map((topic) => ({
    id: topic.id,
    name: topic.name,
    points: historiesWithRank[topic.id] || [],
  })), [topics, historiesWithRank]);

  const sortedMembers = useMemo(() => {
    const values = [...(membersById[selectedId || ''] || [])];
    values.sort((a, b) => {
      if (sortBy.key === 'changePercent' && sortBy.dir === 'desc') {
        const lbcDelta = b.lbc - a.lbc;
        if (lbcDelta !== 0) return lbcDelta;
      }
      const left = a[sortBy.key];
      const right = b[sortBy.key];
      if (left == null) return right == null ? 0 : 1;
      if (right == null) return -1;
      const delta = Number(left) - Number(right);
      if (delta !== 0) return sortBy.dir === 'asc' ? delta : -delta;
      return (b.netFlow ?? -Infinity) - (a.netFlow ?? -Infinity) || (b.amount ?? -Infinity) - (a.amount ?? -Infinity) || a.rank - b.rank;
    });
    return values;
  }, [membersById, selectedId, sortBy]);

  const selectedMembers = useMemo(
    () => (selectedTopic ? membersById[selectedTopic.id] || [] : []),
    [membersById, selectedTopic]
  );

  const expansionMetrics = useMemo(() => {
    // 只要求涨跌幅与成交额；资金可能缺失（东财限频冷却时），缺失不应让整只股票从统计里消失
    const availableMembers = selectedMembers.filter((m): m is TrendMember & {changePercent: number; amount: number} =>
      m.changePercent != null && m.amount != null);
    const total = availableMembers.length;
    if (total === 0) {
      return {
        advancers: 0,
        advPct: 0,
        strongCount: 0,
        positiveFlowCount: 0,
        flowTotal: 0,
        coreAmountShare: 0,
      };
    }
    const advancers = availableMembers.filter((member) => member.changePercent > 0).length;
    const strongCount = availableMembers.filter((member) => member.changePercent >= 3).length;
    const flowMembers = availableMembers.filter((member) => member.netFlow != null);
    const positiveFlowCount = flowMembers.filter((member) => (member.netFlow ?? 0) > 0).length;
    const totalAmount = availableMembers.reduce((sum, member) => sum + member.amount, 0) || 1;
    const coreAmountShare =
      availableMembers
        .slice()
        .sort((a, b) => (b.amount ?? -Infinity) - (a.amount ?? -Infinity))
        .slice(0, 3)
        .reduce((sum, member) => sum + member.amount, 0) / totalAmount;
    return {
      advancers,
      advPct: (advancers / total) * 100,
      strongCount,
      positiveFlowCount,
      flowTotal: flowMembers.length,
      coreAmountShare: coreAmountShare * 100,
    };
  }, [selectedMembers]);

  const structureRoles = useMemo(() => {
    // 只要求涨跌幅与成交额；资金可能缺失（东财限频冷却时），缺失不应让整只股票从统计里消失
    const availableMembers = selectedMembers.filter((m): m is TrendMember & {changePercent: number; amount: number} =>
      m.changePercent != null && m.amount != null);
    if (!selectedTopic) return [] as StructureRole[];
    const topAmountMember = [...availableMembers].sort((a, b) => (b.amount ?? -Infinity) - (a.amount ?? -Infinity) || (b.netFlow ?? -Infinity) - (a.netFlow ?? -Infinity))[0];
    const topMomentumMember = [...availableMembers].sort((a, b) => (b.changePercent ?? -Infinity) - (a.changePercent ?? -Infinity) || (b.netFlow ?? -Infinity) - (a.netFlow ?? -Infinity))[0];
    const highlighted = [...selectedTopic.highlightedStocks].sort((a, b) => b.lbc - a.lbc);
    const leader = highlighted[0];
    const follower = highlighted.find((item) => item.code !== leader?.code) || topMomentumMember;

    const roles: StructureRole[] = [];
    if (leader) {
      roles.push({
        role: '龙头',
        name: leader.name,
        code: leader.code,
        note: `${boardHeightLabel(leader.lbc)}，打开板块高度，情绪锚点最明确`,
      });
    }
    if (topAmountMember) {
      roles.push({
        role: '中军',
        name: topAmountMember.name,
        code: topAmountMember.code,
        note: topAmountMember.netFlow == null
          ? `成交额 ${formatYi(topAmountMember.amount)}，暂无主力资金数据`
          : `成交额 ${formatYi(topAmountMember.amount)}，主力 ${formatSignedYi(topAmountMember.netFlow)}`,
      });
    }
    if (follower) {
      const followerNote =
        highlighted.some((item) => item.code === follower.code)
          ? `${boardHeightLabel((follower as (typeof highlighted)[number]).lbc)}，处于扩散补位阶段`
          : `${formatPercent((follower as TrendMember).changePercent, 1)}，低位资金开始跟随`;
      roles.push({
        role: '补涨',
        name: follower.name,
        code: follower.code,
        note: followerNote,
      });
    }
    return roles;
  }, [selectedMembers, selectedTopic]);

  const ladderRows = useMemo(
    () => buildLadderRows(data.stockTags, selectedMembers),
    [data.stockTags, selectedMembers]
  );

  function toggleSort(key: MemberSortKey) {
    setSortBy((current) => (current.key === key ? { key, dir: current.dir === 'asc' ? 'desc' : 'asc' } : { key, dir: 'desc' }));
  }

  if (topics.length === 0) {
    return (
      <div className="rounded-[24px] border border-dashed border-border/70 bg-background/35 px-5 py-10 text-center text-sm text-muted-foreground">
        暂无趋势题材数据
      </div>
    );
  }

  return (
    <section className="overflow-hidden rounded-[28px] border border-border/70 bg-background/80 shadow-[0_18px_40px_rgba(15,23,42,0.06)]">
      <div className="border-b border-border/60 px-5 py-3.5">
        <div className="grid gap-3 xl:grid-cols-[minmax(0,1fr),auto] xl:items-start">
          <div>
            <div className="text-base font-semibold text-foreground">题材趋势</div>
            <div className="mt-1 max-w-[760px] text-xs leading-5 text-muted-foreground">
              今日截面看当天谁最强；趋势视角看近 10 日涨停集中度，回答“题材还有没有人炒”（不预测涨跌）。下方热力图逐日记录资金去向。
            </div>
            <div className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-muted-foreground">
              <span>基础样本 {data.sampleStats.baseCount}</span>
              <span className="h-3 w-px bg-border/60" />
              <span>事件补入 {data.sampleStats.eventAddedCount}</span>
              <span className="h-3 w-px bg-border/60" />
              <span>最终候选 {data.sampleStats.finalCount}</span>
            </div>
            {data.droppedBoards && data.droppedBoards.length > 0 ? (
              <div className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-amber-700/90 dark:text-amber-300/80">
                <span>近5日跌出候选:</span>
                {data.droppedBoards.map((board) => (
                  <span key={board.name}>
                    {board.name}
                    <span className="text-muted-foreground">（{board.lastSeen}）</span>
                  </span>
                ))}
              </div>
            ) : null}
          </div>
          <div className="grid grid-cols-2 gap-2 xl:grid-cols-4">
            {pulseSummary.map((item) => (
              <div key={item.label} className="rounded-[18px] border border-border/60 bg-background px-3 py-2.5">
                <div className="text-[11px] text-muted-foreground">{item.label}</div>
                <div className="mt-1 text-lg font-semibold leading-none text-foreground">{item.value}</div>
              </div>
            ))}
          </div>
        </div>
      </div>

      <div className="p-4 pt-3">
        <div className="mb-4 grid gap-4 xl:grid-cols-[1.08fr,0.92fr] xl:items-stretch">
          <div className="flex h-full flex-col overflow-hidden rounded-[26px] border border-border/70 bg-background shadow-[0_12px_28px_rgba(15,23,42,0.04)]">
            <div className="border-b border-border/60 px-4 py-3.5">
              <div className="flex items-center justify-between gap-3">
                <div>
                  <div className="text-sm font-semibold text-foreground">活跃板块排行榜</div>
                  <div className="mt-1 text-xs text-muted-foreground">
                    {viewMode === 'today'
                      ? '按当日涨幅、资金、上涨家数、涨停与同花顺热度综合排序，回答“今天谁最强”。'
                      : `按近 10 日涨停集中度排序，回答“哪些题材在持续”${heat?.intraday ? '（含盘中数据）' : ''}。`}
                  </div>
                </div>
                <div className="inline-flex rounded-full border border-border/60 bg-background p-1 shadow-sm">
                  {([
                    ['today', '今日截面'],
                    ['trend', '趋势视角'],
                  ] as const).map(([mode, label]) => (
                    <button
                      key={mode}
                      type="button"
                      onClick={() => setViewMode(mode)}
                      className={cn(
                        'rounded-full px-3 py-1.5 text-[11px] transition-all',
                        viewMode === mode
                        ? 'bg-foreground text-background shadow-[0_8px_20px_rgba(15,23,42,0.16)]'
                          : 'text-muted-foreground hover:text-foreground'
                      )}
                    >
                      {label}
                    </button>
                  ))}
                </div>
              </div>
            </div>
            <div className="flex-1 overflow-auto divide-y divide-border/50">
              {activeTopicInsights.map((item, index) => {
                const active = item.topic.id === selectedTopic?.id;
                return (
                  <button
                    key={`insight-${item.topic.id}`}
                    type="button"
                    onClick={() => setSelectedId(item.topic.id)}
                    className={cn(
                      'grid w-full gap-3 px-4 py-2.5 text-left transition-all sm:grid-cols-[minmax(0,1.85fr),repeat(4,minmax(0,0.72fr)),auto]',
                      index === 0 && !active && 'bg-rose-50/55',
                      index === 1 && !active && 'bg-orange-50/45',
                      index === 2 && !active && 'bg-amber-50/40',
                      active
                        ? 'bg-muted/30 shadow-[inset_3px_0_0_rgb(249_115_22)]'
                        : 'hover:bg-muted/16'
                    )}
                  >
                    <div className="min-w-0">
                      <div className="flex items-center gap-2">
                        <span className="h-2.5 w-2.5 rounded-full" style={{ backgroundColor: item.topic.color }} />
                        <span className="truncate text-sm font-semibold text-foreground">{item.topic.name}</span>
                        {item.topic.relatedPlates && item.topic.relatedPlates.length > 0 ? (
                          <span className="shrink-0 rounded-full bg-muted/40 px-1.5 py-0.5 text-[10px] text-muted-foreground">
                            同题材 {item.topic.relatedPlates.length}
                          </span>
                        ) : null}
                        <StateBadge state={item.state} className="shadow-sm" />
                      </div>
                      <div className="mt-1 line-clamp-1 text-xs leading-5 text-muted-foreground">
                        {viewMode === 'today'
                          ? `上涨占比 ${item.breadthPct.toFixed(0)}% · 涨停占比 ${item.ztPct.toFixed(1)}%${item.topic.thsHot ? ` · ${thsHotLabel(item.topic.thsHot)}` : ''}`
                          : item.stateReason}
                      </div>
                    </div>
                    {viewMode === 'today' ? (
                      <>
                        <div>
                          <div className="text-xs text-muted-foreground">综合强度</div>
                          <div className="mt-1 text-sm font-semibold text-foreground">{item.topic.score.toFixed(1)}</div>
                        </div>
                        <div>
                          <div className="text-xs text-muted-foreground">今日资金</div>
                          <div className={cn('mt-1 text-sm font-semibold', item.topic.moneyFlow >= 0 ? 'text-rose-600' : 'text-emerald-600')}>
                            {formatSignedYi(item.topic.moneyFlow)}
                          </div>
                        </div>
                        <div>
                          <div className="text-xs text-muted-foreground">今日涨跌</div>
                          <div className={cn('mt-1 text-sm font-semibold', item.topic.changePct >= 0 ? 'text-rose-600' : 'text-emerald-600')}>
                            {formatPercent(item.topic.changePct, 1)}
                          </div>
                        </div>
                        <div>
                          <div className="text-xs text-muted-foreground">涨停家数</div>
                          <div className="mt-1 text-sm font-semibold text-foreground">{item.topic.ztCount}家</div>
                        </div>
                        <div className="text-right">
                          <div className="text-xs text-muted-foreground">昨日状态</div>
                          <StateBadge state={item.previousState} className="mt-1 inline-flex" />
                        </div>
                      </>
                    ) : (
                      <>
                        <div>
                          <div className="text-xs text-muted-foreground">10日集中度</div>
                          <div className="mt-1 text-sm font-semibold text-foreground">{formatTimes(item.heat?.level)}</div>
                        </div>
                        <div>
                          <div className="text-xs text-muted-foreground">近3日</div>
                          <div className={cn('mt-1 text-sm font-semibold', (item.heat?.recent ?? 0) >= (item.heat?.prior ?? 0) ? 'text-rose-600' : 'text-emerald-600')}>
                            {formatTimes(item.heat?.recent)}
                          </div>
                        </div>
                        <div>
                          <div className="text-xs text-muted-foreground">前7日</div>
                          <div className="mt-1 text-sm font-semibold text-foreground">{formatTimes(item.heat?.prior)}</div>
                        </div>
                        <div>
                          <div className="text-xs text-muted-foreground">近5日涨停</div>
                          <div className="mt-1 text-sm font-semibold text-foreground">{item.ztSum5 == null ? '--' : `${item.ztSum5}家次`}</div>
                        </div>
                        <div className="text-right">
                          <div className="text-xs text-muted-foreground">昨日状态</div>
                          <StateBadge state={item.previousState} className="mt-1 inline-flex" />
                        </div>
                      </>
                    )}
                  </button>
                );
              })}
            </div>
          </div>

          {selectedInsight ? (
          <div className="h-full overflow-hidden rounded-[26px] border border-border/70 bg-background shadow-[0_12px_28px_rgba(15,23,42,0.04)]">
            <div className="border-b border-border/60 px-4 py-3.5">
              <div className="flex flex-wrap items-center gap-2">
                <div className="text-sm font-semibold text-foreground">板块轨迹详情 · {selectedInsight.topic.name}</div>
                  <StateBadge state={selectedInsight.state} className="shadow-sm" />
                </div>
                <div className="mt-1 text-xs leading-5 text-muted-foreground">{selectedInsight.stateReason}</div>
              </div>
              <div className="p-4">
                <div className="grid gap-3 sm:grid-cols-3">
                  <div className="rounded-[18px] border border-border/60 px-3.5 py-3">
                    <div className="text-xs text-muted-foreground">题材热度（10日集中度）</div>
                    <strong className="mt-1.5 block text-xl font-semibold text-foreground">{formatTimes(selectedInsight.heat?.level)}</strong>
                    <div className="mt-2 flex items-center justify-between text-[11px] text-muted-foreground">
                      <span>近3日 / 前7日</span>
                      <span className="text-foreground">{formatTimes(selectedInsight.heat?.recent)} / {formatTimes(selectedInsight.heat?.prior)}</span>
                    </div>
                    <div className="mt-1 flex items-center justify-between text-[11px] text-muted-foreground">
                      <span>近5日涨停</span>
                      <span className="text-foreground">{selectedInsight.ztSum5 == null ? '--' : `${selectedInsight.ztSum5}家次`}</span>
                    </div>
                  </div>
                  <div className="rounded-[18px] border border-border/60 px-3.5 py-3">
                    <div className="text-xs text-muted-foreground">今日资金</div>
                    <strong className={cn('mt-1.5 block text-xl font-semibold', selectedInsight.topic.moneyFlow >= 0 ? 'text-rose-600' : 'text-emerald-600')}>
                      {formatSignedYi(selectedInsight.topic.moneyFlow)}
                    </strong>
                    <div className="mt-2 flex items-center justify-between text-[11px] text-muted-foreground">
                      <span>净占比 · 候选内</span>
                      <span className="text-foreground">
                        {selectedInsight.latest.excluded ? '--' : formatPercent(selectedInsight.latest.mainNetInflowRatio, 1)} · {formatRankPct(selectedInsight.latest.flowRankPct)}
                      </span>
                    </div>
                    <div className="mt-1 flex items-center justify-between text-[11px] text-muted-foreground">
                      <span>近3日净流入</span>
                      <span className={cn(selectedInsight.flowSum3d == null || selectedInsight.flowSum3d >= 0 ? 'text-rose-600' : 'text-emerald-600')}>
                        {formatSignedYiOptional(selectedInsight.flowSum3d)}
                      </span>
                    </div>
                  </div>
                  <div className="rounded-[18px] border border-border/60 px-3.5 py-3">
                    <div className="text-xs text-muted-foreground">扩散指标</div>
                    <strong className="mt-1.5 block text-xl font-semibold text-foreground">{selectedInsight.breadthPct.toFixed(0)}%</strong>
                    <div className="mt-2 flex items-center justify-between text-[11px] text-muted-foreground">
                      <span>涨停占比</span>
                      <span className="text-foreground">{selectedInsight.ztPct.toFixed(1)}%</span>
                    </div>
                    <div className="mt-1 flex items-center justify-between text-[11px] text-muted-foreground">
                      <span>今日涨跌</span>
                      <span className={selectedInsight.topic.changePct >= 0 ? 'text-rose-600' : 'text-emerald-600'}>{formatPercent(selectedInsight.topic.changePct, 1)}</span>
                    </div>
                  </div>
                </div>
                <div className="mt-4 space-y-4">
                  <div className="text-xs text-muted-foreground">
                    近 {selectedInsight.heatPoints.length || 10} 个交易日涨停集中度（点线 1x 为随机水平）
                  </div>
                  {selectedInsight.heatPoints.length === 0 ? (
                    <div className="rounded-[18px] border border-dashed border-border/70 px-3 py-6 text-center text-xs text-muted-foreground">
                      {heatLoading ? '正在加载题材热度…' : heat ? '近 20 个交易日该板块没有涨停' : '题材热度暂不可用'}
                    </div>
                  ) : (() => {
                    const sparkPoints = selectedInsight.heatPoints;
                    const flowByDate = new Map(selectedInsight.points.filter((point) => !point.excluded).map((point) => [point.date, point]));
                    const values = sparkPoints.map((point) => point.concentration);
                    const yMin = Math.min(0.8, ...values);
                    const yMax = Math.max(2, ...values);
                    const yRange = yMax - yMin || 1;
                    const previewIndex = detailHoverIndex ?? Math.max(0, sparkPoints.length - 1);
                    const activePoint = detailHoverIndex !== null ? sparkPoints[detailHoverIndex] ?? null : null;
                    const activeFlow = activePoint ? flowByDate.get(activePoint.date) ?? null : null;
                    const scoreY = (value: number) => 108 - ((value - yMin) / yRange) * 94;
                    const sparkX = (index: number) => (sparkPoints.length <= 1 ? 160 : (320 * index) / (sparkPoints.length - 1));
                    const regression = linearRegressionFit(values);
                    const regressionStart = sparkPoints.length - 4;
                    const regressionLine = regression
                      ? {
                          x1: sparkX(regressionStart),
                          y1: scoreY(regression.intercept),
                          x2: sparkX(regressionStart + 3),
                          y2: scoreY(regression.intercept + regression.slope * 3),
                        }
                      : null;

                    return (
                      <>
                        <div className="relative" onMouseLeave={() => setDetailHoverIndex(null)}>
                          <svg viewBox="0 0 320 132" className="h-[136px] w-full">
                            <text x="2" y="10" fontSize="8" fill="currentColor" opacity="0.5">涨停集中度</text>
                            <line x1="0" x2="320" y1={scoreY(1)} y2={scoreY(1)} stroke="#64748b" strokeWidth="1" strokeDasharray="2 4" opacity="0.45" />
                            {regressionLine ? (
                              <line
                                x1={regressionLine.x1}
                                y1={regressionLine.y1}
                                x2={regressionLine.x2}
                                y2={regressionLine.y2}
                                stroke="#64748b"
                                strokeWidth="1.5"
                                strokeDasharray="5 4"
                                opacity="0.85"
                              />
                            ) : null}
                            <path
                              d={sparkPoints
                                .map((point, index) => `${index === 0 ? 'M' : 'L'} ${sparkX(index).toFixed(1)} ${scoreY(point.concentration).toFixed(1)}`)
                                .join(' ')}
                              fill="none"
                              stroke={selectedInsight.topic.color}
                              strokeWidth="3"
                              strokeLinecap="round"
                            />
                            {sparkPoints.map((point, index, arr) => {
                              const x = sparkX(index);
                              const y = scoreY(point.concentration);
                              const isRecent = index >= Math.max(0, arr.length - 5);
                              const isActive = index === previewIndex;
                              const ring = point.state ? PULSE_COLORS[point.state] : selectedInsight.topic.color;
                              return (
                                <g key={`spark-${point.date}`}>
                                  {isRecent ? <line x1={x} y1="14" x2={x} y2="110" stroke="currentColor" opacity={isActive ? 0.12 : 0.06} strokeDasharray="3 5" /> : null}
                                  <circle
                                    cx={x}
                                    cy={y}
                                    r={isRecent ? (isActive ? 5.6 : 4.6) : 3.4}
                                    fill={isRecent ? '#ffffff' : selectedInsight.topic.color}
                                    stroke={ring}
                                    strokeWidth={isRecent ? (isActive ? 3 : 2.2) : 0}
                                    onMouseEnter={() => setDetailHoverIndex(index)}
                                  />
                                  {(index === 0 || index === arr.length - 1 || index % 3 === 0) && (
                                    <text x={x} y="126" textAnchor="middle" fontSize="9" fill="currentColor" opacity="0.55">
                                      {shortDate(point.date)}
                                    </text>
                                  )}
                                  {isRecent && isActive && point.state ? (
                                    <text x={x} y={Math.max(14, y - 10)} textAnchor="middle" fontSize="9" fill="currentColor" opacity="0.82">
                                      {point.state}
                                    </text>
                                  ) : null}
                                </g>
                              );
                            })}
                          </svg>
                          {activePoint ? (
                            <div className="pointer-events-none absolute right-2 top-2 rounded-[16px] border border-border/70 bg-background/95 px-3 py-2 text-[11px] shadow-[0_16px_30px_rgba(15,23,42,0.12)] backdrop-blur-sm">
                              <div className="flex items-center gap-2">
                                <StateBadge state={activePoint.state} />
                                <span className="text-muted-foreground">{shortDate(activePoint.date)}</span>
                              </div>
                              <div className="mt-1 text-foreground">
                                涨停 {activePoint.count} 家 · 集中度 {formatTimes(activePoint.concentration)}
                              </div>
                              <div className="mt-1 text-muted-foreground">
                                {activeFlow
                                  ? `主力 ${formatSignedYi(activeFlow.mainNetInflow)} · 净占比 ${formatPercent(activeFlow.mainNetInflowRatio, 1)} · 候选内${formatRankPct(activeFlow.flowRankPct)}`
                                  : '当日无资金数据'}
                              </div>
                            </div>
                          ) : null}
                        </div>
                        <div className="flex flex-wrap gap-3 text-[11px] text-muted-foreground">
                          <span>彩环点: 近5日状态</span>
                          {regression ? (
                            <span>
                              虚线: 近4日斜率{' '}
                              <span className={regression.slope >= 0 ? 'text-rose-600' : 'text-emerald-600'}>
                                {regression.slope >= 0 ? '+' : ''}{regression.slope.toFixed(2)}x/日
                              </span>
                            </span>
                          ) : null}
                          <span>集中度 = (涨停家数+1)/(按板块大小与当日全市场涨停率应有家数+1)</span>
                        </div>
                      </>
                    );
                  })()}
                  <div className="border-t border-border/60 pt-4">
                    <div className="text-xs text-muted-foreground">内部梯队与扩散</div>
                    <div className="mt-3 grid gap-4 xl:grid-cols-2">
                      <div className="space-y-2.5">
                        {ladderRows.map((row) => (
                          <div key={row.label} className="grid items-center gap-2.5 grid-cols-[56px,1fr,48px]">
                            <div className="text-[11px] text-muted-foreground">{row.label}</div>
                            <div className="h-2.5 overflow-hidden rounded-full bg-muted/35">
                              <div className="h-full rounded-full bg-[linear-gradient(90deg,#fb923c,#f97316)] shadow-[0_6px_18px_rgba(249,115,22,0.18)]" style={{ width: `${row.width}%` }} />
                            </div>
                            <div className="text-xs font-medium text-foreground">{row.count} 家</div>
                          </div>
                        ))}
                        <div className="space-y-1 border-t border-border/50 pt-3 text-[11px] text-muted-foreground">
                          <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
                            <span>上涨家数 {expansionMetrics.advancers} / {selectedMembers.length || '--'}</span>
                            <span className="h-3 w-px bg-border/60" />
                            <span>净流入为正 {expansionMetrics.flowTotal > 0 ? `${expansionMetrics.positiveFlowCount} / ${expansionMetrics.flowTotal}` : '--'}</span>
                          </div>
                          <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
                            <span>涨幅超 3% {expansionMetrics.strongCount} 家</span>
                            <span className="h-3 w-px bg-border/60" />
                            <span>前三成交占比 {expansionMetrics.coreAmountShare.toFixed(0)}%</span>
                          </div>
                        </div>
                      </div>
                      <div className="max-h-[236px] overflow-y-auto pr-1">
                        <div className="grid gap-2">
                        {structureRoles.map((role) => (
                          <StockPreviewTooltip key={`${role.role}-${role.name}`} code={role.code} name={role.name} summary={role.note}>
                            <button
                              type="button"
                              onClick={() => role.code && onSelectStock?.(role.code, role.name)}
                              className="rounded-[14px] border border-border/60 bg-muted/10 px-2.5 py-2 text-left transition-all hover:-translate-y-[1px] hover:border-orange-300/70 hover:shadow-[0_12px_28px_rgba(249,115,22,0.08)]"
                            >
                              <div className="flex items-center justify-between gap-2">
                                <div className="flex min-w-0 items-center gap-1.5">
                                  <div className="truncate text-sm font-semibold text-foreground">{role.name}</div>
                                  <span className="shrink-0 rounded-full bg-muted/60 px-1.5 py-0.5 text-[10px] text-muted-foreground">{role.role}</span>
                                </div>
                                {role.code ? <div className="shrink-0 text-[10px] text-muted-foreground">{role.code}</div> : null}
                              </div>
                              <div className="mt-1 line-clamp-1 text-[11px] leading-4 text-muted-foreground">{role.note}</div>
                            </button>
                          </StockPreviewTooltip>
                        ))}
                        </div>
                      </div>
                    </div>
                  </div>
                </div>
              </div>
            </div>
          ) : null}
        </div>

        <SectorFlowHeatmap
          rows={heatmapRows}
          dates={historyDates}
          loading={historyLoading}
          selectedId={selectedTopic?.id ?? null}
          onSelect={setSelectedId}
        />
      </div>

      {selectedTopic ? (
        <div className="border-t border-border/60 px-5 py-4">
          <div className="flex flex-col gap-4 xl:flex-row xl:items-start xl:justify-between">
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-3">
                <span className="h-3.5 w-3.5 rounded-full" style={{ backgroundColor: selectedTopic.color }} />
                <div className="text-lg font-semibold text-foreground">
                  {selectedTopic.name} · {selectedTopic.date}
                </div>
              </div>
              <div className="mt-3 flex flex-wrap gap-2 text-sm">
                <span className={cn('rounded-full px-2.5 py-0.5 font-medium', FLOW_META[selectedTopic.flow].badge)}>
                  {FLOW_META[selectedTopic.flow].label}
                </span>
                {selectedInsight?.state ? <span className={cn('rounded-full px-2.5 py-0.5 font-medium', PULSE_STYLES[selectedInsight.state])}>{selectedInsight.state}</span> : null}
                <span className="rounded-full bg-muted/30 px-2.5 py-0.5 text-muted-foreground">综合强度 {selectedTopic.score.toFixed(1)}</span>
                {selectedTopic.thsHot ? <span className="rounded-full bg-violet-50 px-2.5 py-0.5 text-violet-700 dark:bg-violet-950/30 dark:text-violet-200">{thsHotLabel(selectedTopic.thsHot)}</span> : null}
                <span className={cn('rounded-full px-2.5 py-0.5', selectedTopic.changePct >= 0 ? 'bg-rose-50 text-rose-600 dark:bg-rose-950/30 dark:text-rose-300' : 'bg-emerald-50 text-emerald-600 dark:bg-emerald-950/30 dark:text-emerald-300')}>
                  今日涨跌 {formatPercent(selectedTopic.changePct)}
                </span>
              </div>
              {selectedTopic.relatedPlates && selectedTopic.relatedPlates.length > 0 ? (
                <div className="mt-2 flex flex-wrap items-center gap-1.5 text-xs text-muted-foreground">
                  <span>同题材板块</span>
                  {selectedTopic.relatedPlates.map((name) => (
                    <span key={name} className="rounded-full bg-muted/40 px-2 py-0.5">{name}</span>
                  ))}
                </div>
              ) : null}
            </div>

            <div className="grid w-full gap-3 text-sm sm:grid-cols-3 xl:max-w-[380px]">
              <div>
                <div className="text-muted-foreground">涨停家数</div>
                <div className="mt-1 text-sm font-semibold text-foreground">{selectedTopic.ztCount}家</div>
              </div>
              <div>
                <div className="text-muted-foreground">资金流</div>
                <div className={cn('mt-1 text-sm font-semibold', selectedTopic.moneyFlow >= 0 ? 'text-rose-600' : 'text-emerald-600')}>
                  {formatSignedYi(selectedTopic.moneyFlow)}
                </div>
              </div>
              <div>
                <div className="text-muted-foreground">上涨占比</div>
                <div className="mt-1 text-sm font-semibold text-foreground">{formatRatio(selectedTopic.breadth)}</div>
              </div>
            </div>
          </div>

          <div className="mt-4 overflow-hidden rounded-[22px] border border-border/60 bg-background/60">
            <div className="max-h-[500px] overflow-auto">
              <table className="w-full text-left">
                <thead className="sticky top-0 bg-muted/20 text-muted-foreground backdrop-blur">
                  <tr className="text-sm">
                    <th className="px-5 py-3.5 font-medium">
                      <button type="button" className="hover:text-foreground" onClick={() => toggleSort('rank')}>
                        排名
                      </button>
                    </th>
                    <th className="px-5 py-3.5 font-medium">代码</th>
                    <th className="px-5 py-3.5 font-medium">名称</th>
                    <th className="px-5 py-3.5 font-medium">
                      <button type="button" className="hover:text-foreground" onClick={() => toggleSort('changePercent')}>
                        涨跌幅
                      </button>
                    </th>
                    <th className="px-5 py-3.5 font-medium">
                      <button type="button" className="hover:text-foreground" onClick={() => toggleSort('amount')}>
                        成交额
                      </button>
                    </th>
                    <th className="px-5 py-3.5 font-medium">
                      <button type="button" className="hover:text-foreground" onClick={() => toggleSort('netFlow')}>
                        资金净流入
                      </button>
                    </th>
                    <th className="px-5 py-3.5 font-medium">
                      <button type="button" className="hover:text-foreground" onClick={() => toggleSort('turnoverRate')}>
                        换手率
                      </button>
                    </th>
                  </tr>
                </thead>
                <tbody>
                  {sortedMembers.length === 0 ? (
                    <tr>
                      <td colSpan={7} className="px-5 py-7 text-center text-sm text-muted-foreground">
                        加载成分股中…
                      </td>
                    </tr>
                  ) : (
                    sortedMembers.map((member, index) => (
                      <tr key={`${selectedTopic.id}-${member.code}`} className="border-t border-border/50 text-sm hover:bg-muted/20">
                        <td className="px-5 py-3 text-foreground">{index + 1}</td>
                        <td className="px-5 py-3 text-muted-foreground">{member.code}</td>
                        <td className="px-5 py-3 font-medium text-foreground">
                          <StockPreviewTooltip code={member.code} name={member.name}>
                            <button
                              type="button"
                              onClick={() => onSelectStock?.(member.code, member.name)}
                              className="cursor-pointer text-left text-foreground hover:text-orange-600"
                            >
                              {member.name}
                            </button>
                          </StockPreviewTooltip>
                          {member.status ? (
                            <TooltipProvider>
                              <Tooltip>
                                <TooltipTrigger asChild>
                                  <span className="ml-2 inline-flex rounded-full bg-orange-100 px-2 py-0.5 text-[10px] text-orange-700 dark:bg-orange-950/30 dark:text-orange-300">
                                    {member.status}
                                  </span>
                                </TooltipTrigger>
                                <TooltipContent
                                  side="top"
                                  align="start"
                                  sideOffset={8}
                                  className="max-w-[280px] rounded-2xl border border-orange-200/55 bg-white/88 px-3 py-2.5 text-[12px] leading-5 text-slate-700 shadow-[0_14px_28px_rgba(15,23,42,0.10)] backdrop-blur-sm dark:border-orange-900/40 dark:bg-slate-950/84 dark:text-slate-200"
                                >
                                  <div className="flex items-center gap-2">
                                    <span className="inline-flex rounded-full bg-orange-100/80 px-2 py-0.5 text-[10px] font-semibold text-orange-700 dark:bg-orange-950/30 dark:text-orange-200">
                                      {member.status}
                                    </span>
                                    {member.limitPlate ? (
                                      <span className="text-[11px] text-slate-500/90 dark:text-slate-400">{member.limitPlate}</span>
                                    ) : null}
                                  </div>
                                  <div className="mt-2 text-[10px] font-medium uppercase tracking-[0.14em] text-slate-400/90 dark:text-slate-500">
                                    涨停分析
                                  </div>
                                  <div className="mt-1 whitespace-pre-wrap text-[12px] leading-5 text-slate-700/95 dark:text-slate-200">
                                    {member.limitAnalysis || member.limitPlate || '暂无涨停分析'}
                                  </div>
                                </TooltipContent>
                              </Tooltip>
                            </TooltipProvider>
                          ) : null}
                        </td>
                        <td className={cn('px-5 py-3 font-medium', member.changePercent != null && member.changePercent >= 0 ? 'text-rose-600' : 'text-emerald-600')}>
                          {formatPercent(member.changePercent)}
                        </td>
                        <td className="px-5 py-3 text-foreground">{formatYi(member.amount)}</td>
                        <td className={cn('px-5 py-3 font-medium', member.netFlow != null && member.netFlow >= 0 ? 'text-rose-600' : 'text-emerald-600')}>
                          {formatSignedYi(member.netFlow)}
                        </td>
                        <td className="px-5 py-3 text-foreground">{member.turnoverRate == null ? '--' : `${member.turnoverRate.toFixed(1)}%`}</td>
                      </tr>
                    ))
                  )}
                </tbody>
              </table>
            </div>
          </div>
        </div>
      ) : null}
    </section>
  );
}
