/**
 * 龙虎榜机构与游资观察 API
 *
 * 三个动作成本不同：
 * - 读序列（get）：0 上游请求，只读 KV
 * - 刷新（refresh）：每交易日 2 个上游请求，后端 60 秒冷却
 * - 个股下钻（getStock）：按需 1 个上游请求，当天缓存
 *
 * 定位：只读观察面板，不是择时信号。机构净买额与指数涨跌没有稳定的领先关系。
 */

import apiClient from './client';
import type { ApiResponse } from '../types';

export interface DragonTigerTopItem {
  /** 完整代码（下钻用），如 002407.SZ */
  thscode: string;
  ticker: string;
  name: string;
  /** 涨跌幅，小数（0.0999 = 9.99%） */
  change: number | null;
  net_value: number | null;
  buy_value: number | null;
  sell_value: number | null;
  org_net_value: number | null;
  hot_money_net_value: number | null;
  limit_reason: string;
  hot_rank: number | null;
}

export interface DragonTigerDay {
  trade_date: string;
  status?: 'ok' | 'missing';
  /** status=missing 时上游不可用的原因 */
  reason?: string;
  stock_n?: number;
  buy_total?: number | null;
  sell_total?: number | null;
  net_total?: number | null;
  org_net_total?: number | null;
  org_buy_n?: number;
  org_sell_n?: number;
  org_three_plus_n?: number;
  hot_money_active_n?: number;
  hot_money_net_total?: number | null;
  hot_money_stock_n?: number;
  hot_money_top?: { name: string; buying: number | null; stock_count: number | null }[];
  top?: DragonTigerTopItem[];
  /** 机构榜视角：按机构净买额排序的前 10（后端排好，前端不再重排） */
  top_org?: DragonTigerTopItem[];
  /** 游资榜视角：按游资净买额排序的前 10 */
  top_hot_money?: DragonTigerTopItem[];
  warnings?: string[];
  /** 滚动合计；窗口不满时 null */
  net_5d?: number | null;
  net_20d?: number | null;
  org_net_5d?: number | null;
  org_net_20d?: number | null;
}

export interface DragonTigerPayload {
  latest: DragonTigerDay | null;
  /** 升序 */
  series: DragonTigerDay[];
  updated_at: string | null;
  /** 最近 10 个交易日里没取到的日期（升序） */
  missing_dates: string[];
  disclaimer: string;
}

export interface DragonTigerRefreshResult {
  updated: string[];
  failed: { date: string; reason: string }[];
  skipped: string;
  hithink_available: boolean;
}

export interface DragonTigerInstitutionRow {
  range_days: number | null;
  start_date: string;
  end_date: string;
  org_buy_value: number | null;
  org_sell_value: number | null;
  org_net_value: number | null;
  org_buy_num: number | null;
  org_sell_num: number | null;
  org_net_rate: number | null;
  buy_departments: { department_id: string; name: string }[];
  sell_departments: { department_id: string; name: string }[];
}

export interface DragonTigerStockDetail {
  thscode: string;
  trade_date: string | null;
  item: DragonTigerInstitutionRow[];
  /** 没取到时的原因（没配 Key / 冷却 / 上游失败） */
  unavailable?: string;
  disclaimer?: string;
}

const BASE = '/api/market/dragon-tiger';

export const dragonTigerApi = {
  get: (days = 20, refresh = false) =>
    apiClient
      .get<ApiResponse<DragonTigerPayload>>(BASE, { params: { days, refresh } })
      .then((r) => r.data),

  refresh: () =>
    apiClient.post<ApiResponse<DragonTigerRefreshResult>>(`${BASE}/refresh`, {}).then((r) => r.data),

  getStock: (thscode: string, day?: string) =>
    apiClient
      .get<ApiResponse<DragonTigerStockDetail>>(`${BASE}/stock`, { params: { thscode, day } })
      .then((r) => r.data),
};
