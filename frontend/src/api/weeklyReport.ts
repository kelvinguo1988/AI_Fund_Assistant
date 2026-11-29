/**
 * 周度复盘 API
 *
 * 两种打开方式成本不同，接口刻意分开：
 * - 读已存报告（reports/*）：0 上游请求
 * - 现场生成（run）：约 70 个上游请求 + 可选 LLM
 */

import apiClient from './client';
import type { ApiResponse } from '../types';

export interface WeeklyReportConfig {
  enabled: boolean;
  /** HH:MM，北京时间，周六 */
  time: string;
  policy: boolean;
  narrate: boolean;
  calendar: boolean;
  save: boolean;
  day: string;
}

export interface WeeklyRunStatus {
  ran_at: string;
  week_end: string;
  /** 报告已生成且所有步骤都成功 */
  ok: boolean;
  has_report: boolean;
  errors: string[];
  pool_count?: number | null;
  pool_unavailable?: number | null;
  narrated: boolean;
  narrative_model?: string;
  narrative_audit?: {
    checked: number;
    verified: number;
    unverified: string[];
    coverage: number;
  } | null;
}

export interface WeeklyOverview {
  last_run: WeeklyRunStatus | null;
  job_registered: boolean;
  next_run: string | null;
  stored_reports: number;
  latest_week: string | null;
}

export interface StoredReport {
  week_end: string;
  size: number;
  mtime: string;
}

export interface WeeklyRunResult {
  week_end: string;
  has_report: boolean;
  errors: string[];
  pool_count?: number | null;
  pool_unavailable?: number | null;
  narrated: boolean;
  narrative_audit?: WeeklyRunStatus['narrative_audit'];
  switches: Pick<WeeklyReportConfig, 'policy' | 'narrate' | 'calendar' | 'save'>;
}

/** 已存报告的直链（浏览器直接打开，不走 axios） */
export function storedReportUrl(weekEnd: string): string {
  return `/api/weekly-report/reports/${weekEnd}`;
}

export const weeklyReportApi = {
  getConfig: () =>
    apiClient.get<ApiResponse<WeeklyReportConfig>>('/api/weekly-report/config').then((r) => r.data),

  updateConfig: (changes: Partial<WeeklyReportConfig>) =>
    apiClient.put<ApiResponse<WeeklyReportConfig>>('/api/weekly-report/config', changes).then((r) => r.data),

  getStatus: () =>
    apiClient.get<ApiResponse<WeeklyOverview>>('/api/weekly-report/status').then((r) => r.data),

  getReports: () =>
    apiClient.get<ApiResponse<StoredReport[]>>('/api/weekly-report/reports').then((r) => r.data),

  /**
   * 同步生成。实测全开关约 8 分钟（东财全市场快照的超时重试是主要耗时），
   * 放宽到 12 分钟。即便前端断开，后端也会跑完并落盘——刷新页面即见。
   */
  runNow: () =>
    apiClient
      .post<ApiResponse<WeeklyRunResult>>('/api/weekly-report/run', undefined, { timeout: 720_000 })
      .then((r) => r.data),
};
