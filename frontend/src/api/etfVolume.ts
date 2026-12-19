/**
 * 宽基 ETF 量能 API
 *
 * 三个动作成本不同，接口刻意分开：
 * - 读配置 / 最近结果（config、latest）：0 上游请求
 * - 预览（preview）：约 13 个上游请求（其中雪球最多 13 个），后端 60s 冷却
 * - 推送（run）：5 分钟内刚算过且清单没变时直接推那一份，不再打行情源
 */

import apiClient from './client';
import type { ApiResponse } from '../types';

export interface EtfVolumeWatchItem {
  code: string;
  /** 展示名；留空时用行情源给的名字 */
  name: string;
  /** 指数族（沪深300 / 中证500 / …），卡片按它分组 */
  group: string;
}

export interface EtfVolumeConfig {
  watchlist: EtfVolumeWatchItem[];
  /** 折算倍数 ≥ 它 → 放量 */
  high_x: number;
  /** 折算倍数 ≤ 它 → 缩量 */
  low_x: number;
  /** 折算倍数 ≥ 它 → 温和放量/关注（默认 3.0） */
  surge_x: number;
  /** 折算倍数 ≥ 它 → 明显异动（疑似国家队，默认 5.0） */
  notable_x: number;
  /** 折算倍数 ≥ 它 → 极端放量（牛熊转折候选，默认 8.0） */
  extreme_x: number;
  default_watchlist: EtfVolumeWatchItem[];
  max_watchlist: number;
}

export interface EtfVolumeResolve {
  code: string;
  name: string;
  group: string;
  price: number | null;
  pct: number | null;
  amount?: number | null;
  /** null = 行情源没说明是不是场内基金 */
  is_etf: boolean | null;
  source: string;
}

interface EtfVolumeAgg {
  count: number;
  /** 成交额（元） */
  amount: number | null;
  /** 折算全天成交额（元） */
  proj: number | null;
  /** 近 20 个交易日全天成交额均值（元） */
  base: number | null;
  /** 量能倍数 = proj / base */
  mult: number | null;
  /** 不做时点折算的倍数（用来对照折算的影响） */
  raw: number | null;
  flag: 'high' | 'low' | '';
}

export interface EtfVolumeItem {
  code: string;
  name: string;
  group: string;
  status: 'ok' | 'no_quote';
  live?: boolean;
  quote_date?: string;
  quote_time?: string;
  price?: number | null;
  pct?: number | null;
  amount?: number | null;
  /** 截至采样时刻全天成交已走完的比例；盘中才有 */
  share?: number | null;
  proj?: number | null;
  base?: number | null;
  base_days?: number;
  /** 基准末点日期（近 20 个交易日均值的最后一天） */
  base_end?: string | null;
  /** 基准末点到最后一个交易日之间缺的交易日数；≥1 时页面要标注 */
  base_gap_days?: number;
  mult?: number | null;
  flag?: 'high' | 'low' | '';
}

export interface EtfVolumeGroup extends EtfVolumeAgg {
  group: string;
}

export interface EtfVolumeSnapshot {
  sampled_at: string;
  /** 行情所属交易日（多数标的的那一天） */
  quote_date: string;
  /** 行情是采样当天的盘中数据 */
  is_live: boolean;
  /** 「14:00」或「12-11 全天」 */
  label: string;
  high_x: number;
  low_x: number;
  quote_source: string;
  kline_source: string;
  share_range: [number, number] | null;
  total: EtfVolumeAgg | null;
  groups: EtfVolumeGroup[];
  items: EtfVolumeItem[];
  missing: {
    no_quote: string[];
    no_base: string[];
    no_share: string[];
    /** 基准末点缺交易日的标的（保留数字并标注，不拒绝计算） */
    stale_base?: { code: string; name: string; base_end: string | null; gap_days: number }[];
  };
  watch_key: string;
  card?: string;
  title?: string;
  /** 只有预览 / 推送的返回体带下面几个字段 */
  reused?: boolean;
  pushed?: boolean | null;
  push_skipped?: string;
  push_channel?: string;
}

export interface EtfVolumeLatest {
  snapshot: EtfVolumeSnapshot | null;
  updated_at: string | null;
  /** 距可以再次预览还有几秒 */
  preview_cooldown_left: number;
}

export interface EtfVolumeSchedule {
  id: number;
  name: string;
  time_point: string | null;
  cron_expr: string | null;
  channel_id: number | null;
  enabled: boolean;
  last_run_at: string | null;
  next_run: string | null;
}

const BASE = '/api/etf-volume';

export const etfVolumeApi = {
  getConfig: () =>
    apiClient.get<ApiResponse<EtfVolumeConfig>>(`${BASE}/config`).then((r) => r.data),

  updateConfig: (changes: { watchlist?: EtfVolumeWatchItem[]; high_x?: number; low_x?: number; surge_x?: number; notable_x?: number; extreme_x?: number }) =>
    apiClient.put<ApiResponse<EtfVolumeConfig>>(`${BASE}/config`, changes).then((r) => r.data),

  resolve: (code: string) =>
    apiClient.get<ApiResponse<EtfVolumeResolve>>(`${BASE}/resolve`, { params: { code } }).then((r) => r.data),

  getLatest: () =>
    apiClient.get<ApiResponse<EtfVolumeLatest>>(`${BASE}/latest`).then((r) => r.data),

  preview: () =>
    apiClient.post<ApiResponse<EtfVolumeSnapshot>>(`${BASE}/preview`).then((r) => r.data),

  run: (channelId?: number | null) =>
    apiClient
      .post<ApiResponse<EtfVolumeSnapshot>>(`${BASE}/run`, { channel_id: channelId ?? null })
      .then((r) => r.data),

  getSchedules: () =>
    apiClient.get<ApiResponse<EtfVolumeSchedule[]>>(`${BASE}/schedules`).then((r) => r.data),
};
