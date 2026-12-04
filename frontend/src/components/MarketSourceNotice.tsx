'use client';
import { useEffect, useState, useSyncExternalStore } from 'react';
import { getMarketSourceInfo } from '@/lib/market/client';
import {
  getMarketDataIssues, getServerMarketDataIssues, marketDataIssueMessages, subscribeMarketDataStatus,
} from '@/lib/market/dataStatus';

export default function MarketSourceNotice() {
  const [notice, setNotice] = useState<string | null>(null);
  const issues = useSyncExternalStore(subscribeMarketDataStatus, getMarketDataIssues, getServerMarketDataIssues);
  useEffect(() => {
    let active = true;
    void getMarketSourceInfo().then(info => {
      if (active) setNotice(info.notice || null);
    }).catch(() => { if (active) setNotice('数据源状态暂不可用，请稍后重试。'); });
    return () => { active = false; };
  }, []);
  const messages = marketDataIssueMessages(issues);
  if (!notice && messages.length === 0) return null;
  return <div role="status" aria-live="polite" className="order-1 space-y-2 rounded-lg border border-border bg-muted/30 px-4 py-3 text-xs text-muted-foreground">
    {notice && <p>{notice} 缺失数值显示为“--”，完整样本才参与板块及成分评分。</p>}
    {messages.map((message) => <p key={message}>{message}</p>)}
  </div>;
}
