/**
 * 市场宽度与流动性（2026-12-19，M2）
 *
 * 三个横截面维度：市场宽度（上涨占比、站上 20/60 日线）、趋势结构（强势股、
 * 新高新低、指数与宽度背离）、流动性分层（前 10% 集中度、≥10 亿 / ≥1 亿家数）。
 *
 * 数据来自本地 DuckDB 面板（同花顺导出文件），不是实时行情：
 * - 打开页面 0 上游请求；首次全量导入要下载 10 年日 K，由「导入」按钮触发
 * - 数据日期和落后交易日数始终显示在标题旁 —— 这块面板最常见的误读是
 *   把陈旧数据当成今天的
 * 定位：市场环境的描述，不构成投资建议，不进买卖信号。
 */

import React, { useCallback, useEffect, useMemo, useState } from 'react';
import ReactECharts from 'echarts-for-react';
import {
  Alert,
  Box,
  Button,
  Card,
  CardContent,
  Chip,
  CircularProgress,
  Stack,
  Tooltip,
  Typography,
} from '@mui/material';
import { Refresh as RefreshIcon, CloudDownload as ImportIcon } from '@mui/icons-material';
import {
  marketBreadthApi,
  type BreadthPayload,
  type BreadthRow,
  type BreadthStatus,
} from '../api/marketBreadth';
import { GROWTH_UP, GROWTH_DOWN } from '../utils/format';

/** 数据日期落后超过这个交易日数 → 标题旁标黄 */
const STALE_LAG = 3;

const fmtPct = (v: number | null | undefined): string =>
  v == null ? '—' : `${v.toFixed(2)}%`;
const fmtPp = (v: number | null | undefined): string =>
  v == null ? '—' : `${v > 0 ? '+' : ''}${v.toFixed(2)}pp`;

const errMsg = (e: unknown, fallback: string): string => {
  const err = e as { displayMessage?: string; message?: string } | null;
  return err?.displayMessage || err?.message || fallback;
};

const MarketBreadthCard: React.FC = () => {
  const [payload, setPayload] = useState<BreadthPayload | null>(null);
  const [status, setStatus] = useState<BreadthStatus | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState<'refresh' | 'import' | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      const [res, st] = await Promise.all([
        marketBreadthApi.get(120),
        marketBreadthApi.getStatus().catch(() => null),
      ]);
      setPayload(res.data ?? null);
      setStatus(st?.data ?? null);
      setError(null);
    } catch (e) {
      setError(errMsg(e, '市场宽度读取失败'));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { void load(); }, [load]);

  // 全量导入是后台任务：导入中每 5 秒刷一次状态（只读本地库，不打上游）
  const importing = !!status?.importing;
  useEffect(() => {
    if (!importing) return undefined;
    const t = setInterval(() => { void load(); }, 5000);
    return () => clearInterval(t);
  }, [importing, load]);

  const doRefresh = async () => {
    setBusy('refresh');
    setNotice(null);
    try {
      const res = await marketBreadthApi.refresh();
      const d = res.data;
      if (d && d.ok === false) {
        // 没有本地数据时增量无从谈起：提示走全量导入（按钮就在下面）
        setNotice(d.reason || '增量失败');
      } else {
        setNotice('增量已完成');
      }
      await load();
    } catch (e) {
      setNotice(errMsg(e, '增量失败'));
    } finally {
      setBusy(null);
    }
  };

  const doImport = async () => {
    setBusy('import');
    setNotice(null);
    try {
      const res = await marketBreadthApi.startImport();
      setNotice(res.data?.message || '已开始全量导入');
      await load();
    } catch (e) {
      setNotice(errMsg(e, '启动导入失败'));
    } finally {
      setBusy(null);
    }
  };

  const series = payload?.series ?? [];
  const latest: BreadthRow | null = payload?.latest ?? series[series.length - 1] ?? null;
  const dataDate = payload?.data_date ?? latest?.trade_date ?? null;
  const lag = payload?.lag_days ?? status?.lag_days ?? null;
  const stale = lag != null && lag > STALE_LAG;

  const chartOption = useMemo(() => {
    if (series.length === 0) return null;
    const dates = series.map((r) => r.trade_date.slice(5));
    const line = (name: string, key: keyof BreadthRow, color: string) => ({
      name, type: 'line', smooth: true, showSymbol: false, lineStyle: { width: 1.5, color },
      itemStyle: { color },
      data: series.map((r) => (typeof r[key] === 'number' ? r[key] : null)),
    });
    return {
      tooltip: { trigger: 'axis', valueFormatter: (v: number | null) => (v == null ? '—' : `${Number(v).toFixed(2)}%`) },
      legend: { top: 0, textStyle: { fontSize: 11 } },
      grid: { left: 36, right: 16, top: 32, bottom: 24 },
      xAxis: { type: 'category', data: dates, axisLabel: { fontSize: 10 } },
      yAxis: {
        type: 'value', max: 100, min: 0, axisLabel: { fontSize: 10, formatter: '{value}%' },
        splitLine: { lineStyle: { type: 'dashed' } },
      },
      series: [
        line('上涨占比', 'up_1d_pct', GROWTH_UP),
        line('站上 20 日线', 'above_ma20_pct', '#1976D2'),
        line('站上 60 日线', 'above_ma60_pct', '#7B1FA2'),
      ],
    };
  }, [series]);

  /** 20 日变化：与 20 个交易日前那一天比（序列不足 21 天返回 null） */
  const chg20 = (key: keyof BreadthRow): number | null => {
    if (series.length < 21) return null;
    const now = series[series.length - 1][key];
    const ago = series[series.length - 21][key];
    return typeof now === 'number' && typeof ago === 'number' ? now - ago : null;
  };

  if (loading) {
    return (
      <Card variant="outlined" sx={{ mb: 2 }}>
        <CardContent sx={{ p: 1.5, '&:last-child': { pb: 1.5 }, display: 'flex', gap: 1, alignItems: 'center' }}>
          <CircularProgress size={16} />
          <Typography variant="body2" color="text.secondary">市场宽度读取中…</Typography>
        </CardContent>
      </Card>
    );
  }

  // 没装 duckdb / 库损坏 / 还没导入：给出可操作的下一步，而不是整块消失。
  // 「还没导入」必须走这里：接口在空库上仍返回 available=true（读得到库，只是没数据），
  // 若按可用渲染，空态文案会让用户「做一次全量导入」，而导入按钮只在这个分支里。
  if (error || !payload?.available || (!payload?.data_date && !importing)) {
    return (
      <Card variant="outlined" sx={{ mb: 2, borderStyle: 'dashed' }}>
        <CardContent sx={{ p: 1.5, '&:last-child': { pb: 1.5 } }}>
          <Typography variant="subtitle2" color="text.secondary">市场宽度与流动性</Typography>
          <Typography variant="caption" color="text.secondary" sx={{ display: 'block' }}>
            {error || payload?.reason || '本地面板还没有数据'}
            {status?.duckdb_available === false && '（后端未安装 duckdb，检查 requirements 与镜像）'}
          </Typography>
          {status?.duckdb_available !== false && (
            <Button
              size="small" sx={{ mt: 0.5 }}
              startIcon={busy === 'import' ? <CircularProgress size={14} /> : <ImportIcon />}
              disabled={busy !== null || importing}
              onClick={() => void doImport()}
            >
              {importing ? '全量导入中…' : '首次全量导入（下载 10 年日 K，较慢）'}
            </Button>
          )}
          {notice && (
            <Typography variant="caption" color="text.secondary" sx={{ display: 'block', mt: 0.5 }}>{notice}</Typography>
          )}
        </CardContent>
      </Card>
    );
  }

  const indexes = payload?.indexes ?? [];
  const divergence = payload?.divergence ?? null;

  return (
    <Card variant="outlined" sx={{ mb: 2 }}>
      <CardContent sx={{ p: 1.5, '&:last-child': { pb: 1.5 } }}>
        <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, flexWrap: 'wrap' }}>
          <Typography variant="subtitle2">
            市场宽度与流动性
            <Typography component="span" variant="caption" color="text.secondary" sx={{ ml: 1 }}>
              数据 {dataDate ?? '—'}
              {lag != null ? ` · 落后 ${lag} 个交易日` : ''}
              {latest?.stock_n != null ? ` · 样本 ${latest.stock_n} 只` : ''}
              {' · 前复权 · 默认不含北交所'}
            </Typography>
          </Typography>
          {stale && <Chip size="small" color="warning" label="数据滞后" sx={{ height: 20, fontSize: '0.7rem' }} />}
          {importing && <Chip size="small" color="info" label="导入中" sx={{ height: 20, fontSize: '0.7rem' }} />}
          <Box sx={{ flexGrow: 1 }} />
          <Button
            size="small"
            startIcon={busy === 'refresh' ? <CircularProgress size={14} /> : <RefreshIcon />}
            disabled={busy !== null || importing}
            onClick={() => void doRefresh()}
          >
            增量
          </Button>
        </Box>

        {notice && (
          <Typography variant="caption" color="text.secondary" sx={{ display: 'block', mt: 0.5 }}>{notice}</Typography>
        )}

        {latest && (
          <Box sx={{ display: 'flex', gap: 3, flexWrap: 'wrap', mt: 1 }}>
            <Box sx={{ minWidth: 130 }}>
              <Typography variant="caption" color="text.secondary">上涨占比</Typography>
              <Typography variant="h5" sx={{ color: GROWTH_UP }}>{fmtPct(latest.up_1d_pct)}</Typography>
            </Box>
            <Box sx={{ minWidth: 150 }}>
              <Typography variant="caption" color="text.secondary">站上 20 日线</Typography>
              <Typography variant="h5" sx={{ color: '#1976D2' }}>{fmtPct(latest.above_ma20_pct)}</Typography>
              <Typography variant="caption" color="text.secondary">
                20 日变化 {fmtPp(chg20('above_ma20_pct'))}
              </Typography>
            </Box>
            <Box sx={{ minWidth: 150 }}>
              <Typography variant="caption" color="text.secondary">站上 60 日线</Typography>
              <Typography variant="h5" sx={{ color: '#7B1FA2' }}>{fmtPct(latest.above_ma60_pct)}</Typography>
            </Box>
            <Box sx={{ minWidth: 170 }}>
              <Typography variant="caption" color="text.secondary">趋势结构</Typography>
              <Typography variant="body1" sx={{ fontWeight: 600, mt: 0.5 }}>
                强势股 {latest.strong_trend_n ?? '—'} 只
              </Typography>
              <Typography variant="caption" color="text.secondary">
                创 20 日新高 {latest.new_high_20 ?? '—'} / 新低 {latest.new_low_20 ?? '—'}
              </Typography>
            </Box>
            <Box sx={{ minWidth: 180 }}>
              <Typography variant="caption" color="text.secondary">流动性分层</Typography>
              <Typography variant="body1" sx={{ fontWeight: 600, mt: 0.5 }}>
                前 10% 成交占 {fmtPct(latest.liq_top10_share)}
              </Typography>
              <Typography variant="caption" color="text.secondary">
                ≥10 亿 {latest.n_turnover_ge_10y ?? '—'} 只 · ≥1 亿 {latest.n_turnover_ge_1y ?? '—'} 只
              </Typography>
            </Box>
          </Box>
        )}

        {chartOption ? (
          <Box sx={{ mt: 1 }}>
            <ReactECharts option={chartOption} style={{ height: 190, width: '100%' }} notMerge />
          </Box>
        ) : (
          <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
            还没有宽度序列。点「增量」取最近几个交易日，或做一次全量导入。
          </Typography>
        )}

        {/* 指数与宽度的对照：只列 1 日涨跌，背离时给一句话 */}
        {indexes.length > 0 && (
          <Stack direction="row" spacing={1} flexWrap="wrap" useFlexGap sx={{ mt: 0.5 }}>
            {indexes.map((i) => (
              <Chip
                key={i.thscode}
                size="small"
                variant="outlined"
                label={`${i.name} ${i.pct_1d == null ? '—' : `${i.pct_1d > 0 ? '+' : ''}${i.pct_1d.toFixed(2)}%`}`}
                sx={{
                  height: 22, fontSize: '0.7rem',
                  color: i.pct_1d == null ? 'inherit' : i.pct_1d > 0 ? GROWTH_UP : i.pct_1d < 0 ? GROWTH_DOWN : 'inherit',
                }}
              />
            ))}
          </Stack>
        )}
        {divergence?.note && (
          <Typography variant="caption" sx={{ display: 'block', mt: 0.5, color: 'warning.dark' }}>
            {divergence.note}（指数 {divergence.index_now}%，上涨占比 {divergence.breadth_5ago}% → {divergence.breadth_now}%）
          </Typography>
        )}

        {/* 质量检查的 error 级问题：有才显示 */}
        {(status?.errors?.length ?? 0) > 0 && (
          <Alert severity="error" sx={{ mt: 1, py: 0, fontSize: '0.72rem' }}>
            {status!.errors!.slice(0, 3).map((c) => `${c.check}: ${c.detail || '未通过'}`).join('；')}
          </Alert>
        )}

        <Tooltip title="宽度指标按当日有成交的 A 股计算（默认不含北交所），价格为前复权；上市不满 20/60 个交易日的股票不计入对应占比的分母。">
          <Typography variant="caption" color="text.secondary" sx={{ display: 'block', mt: 1 }}>
            {payload?.disclaimer || '市场宽度与流动性分层是对市场环境的描述，不构成投资建议。'}
          </Typography>
        </Tooltip>
      </CardContent>
    </Card>
  );
};

export default MarketBreadthCard;
