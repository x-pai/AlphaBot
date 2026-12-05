/** 组内百分位（0~100，最高 100）：跨板块可比的统一口径，趋势候选、主线打分与资金排位共用。 */
export function percentileRank(values: number[], value: number): number {
  if (values.length <= 1) return 100;
  const ranked = [...values].sort((a, b) => b - a);
  const index = ranked.findIndex((item) => item === value);
  const rank = index === -1 ? ranked.length : index + 1;
  return Math.max(0, Math.min(100, ((ranked.length - rank) / (ranked.length - 1)) * 100));
}
