/**
 * 全市场趋势研究（市场宽度与流动性分层）API
 *
 * 数据来自本地 DuckDB 面板（data/market_panel.duckdb），由同花顺导出文件导入：
 * - 读序列（get）/ 状态（status）：0 上游请求，只读本地库
 * - 增量（refresh）：每交易日 4–8 个上游请求，后端 60 秒冷却
 * - 首次全量导入（import）：后台任务，下载 10 年日 K，耗时较长
 *
 * 定位：市场环境的描述，不是择时信号；不构成投资建议。
 */

import apiClient from './client';
import type { ApiResponse } from '../types';

export interface BreadthRow {
  trade_date: string;
  /** 以下占比均为百分数（56.67 = 56.67%） */
  up_1d_pct: number | null;
  up_20d_pct: number | null;
  above_ma20_pct: number | null;
  above_ma60_pct: number | null;
  new_high_20: number | null;
  new_low_20: number | null;
  strong_trend_n: number | null;
  /** 成交额前 10% 的股票占全市场成交额的比例（百分数） */
  liq_top10_share: number | null;
  n_turnover_ge_1y: number | null;
  n_turnover_ge_10y: number | null;
  /** 全市场成交额（元） */
  total_turnover: number | null;
  stock_n: number | null;
}

export interface BreadthIndexRow {
  thscode: string;
  name: string;
  date: string;
  close: number;
  pct_1d: number | null;
  series: { date: string; close: number }[];
}

export interface BreadthDivergence {
  breadth_now: number | null;
  breadth_5ago: number | null;
  index_now: number | null;
  note: string;
}

export interface BreadthPayload {
  available: boolean;
  reason?: string;
  data_date?: string | null;
  lag_days?: number | null;
  importing?: boolean;
  latest: BreadthRow | null;
  series: BreadthRow[];
  indexes: BreadthIndexRow[];
  divergence: BreadthDivergence | null;
  disclaimer: string;
}

export interface QualityResult {
  check: string;
  severity: 'error' | 'warn' | 'info';
  ok: boolean;
  scope: string;
  detail: string;
}

export interface BreadthStatus {
  available: boolean;
  reason?: string;
  data_date?: string | null;
  lag_days?: number | null;
  last_batch?: Record<string, unknown> | null;
  last_full_import?: string | null;
  importing?: boolean;
  duckdb_available?: boolean;
  quality?: QualityResult[];
  /** quality 里 severity=error 且未通过的子集 */
  errors?: QualityResult[];
}

export interface BreadthRefreshResult {
  ok?: boolean;
  reason?: string;
  /** 其余字段随增量实现，前端只展示 ok/reason */
  [key: string]: unknown;
}

const BASE = '/api/market/breadth';

export const marketBreadthApi = {
  get: (days = 120) =>
    apiClient.get<ApiResponse<BreadthPayload>>(BASE, { params: { days } }).then((r) => r.data),

  getStatus: () =>
    apiClient.get<ApiResponse<BreadthStatus>>(`${BASE}/status`).then((r) => r.data),

  startImport: () =>
    apiClient.post<ApiResponse<{ started: boolean; message: string }>>(`${BASE}/import`, {}).then((r) => r.data),

  refresh: () =>
    apiClient.post<ApiResponse<BreadthRefreshResult>>(`${BASE}/refresh`, {}, { timeout: 180000 })
      .then((r) => r.data),
};
