/**
 * 龙虎榜机构与游资观察（2026-12-19，M1）
 *
 * 仪表盘卡片：最新交易日的机构 / 游资净额对比、上榜家数、5 日累计、净买前 10。
 * 「展开」进入三个视角（全部榜 / 机构榜 / 游资榜），点开一只股票看机构买卖明细。
 *
 * 口径（不要改成择时信号）：只反映上榜股票的席位交易。用东财数据近 68 个交易日
 * 粗算，机构净买额与沪深300 当日涨跌相关系数 +0.19、与次日 −0.30，没有稳定的
 * 领先关系；全榜一天净买额中位 9.3 亿，量级也小。它回答的是「这几天是谁在活跃」。
 */

import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Alert,
  Box,
  Button,
  Card,
  CardContent,
  Chip,
  CircularProgress,
  Dialog,
  DialogContent,
  DialogTitle,
  Divider,
  Stack,
  Tab,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Tabs,
  Typography,
} from '@mui/material';
import { Refresh as RefreshIcon } from '@mui/icons-material';
import {
  dragonTigerApi,
  type DragonTigerDay,
  type DragonTigerPayload,
  type DragonTigerStockDetail,
  type DragonTigerTopItem,
} from '../api/dragonTiger';
import { GROWTH_UP, GROWTH_DOWN } from '../utils/format';

/** 金额（元）→ 亿 / 万亿；null 保持「—」，不补 0 */
const fmtYi = (v: number | null | undefined): string => {
  if (v == null) return '—';
  const yi = v / 1e8;
  if (Math.abs(yi) >= 10000) return `${(yi / 10000).toFixed(2)} 万亿`;
  return `${yi.toLocaleString('zh-CN', { minimumFractionDigits: 1, maximumFractionDigits: 1 })} 亿`;
};
const signedYi = (v: number | null | undefined): string =>
  v == null ? '—' : `${v > 0 ? '+' : ''}${fmtYi(v)}`;
const moneyColor = (v: number | null | undefined): string =>
  v == null || v === 0 ? 'inherit' : v > 0 ? GROWTH_UP : GROWTH_DOWN;
const fmtChange = (v: number | null | undefined): string =>
  v == null ? '—' : `${v > 0 ? '+' : ''}${(v * 100).toFixed(2)}%`;

/** 北京日期（浏览器时区可能不是 +08:00，用 Intl 换算，不依赖本地时区） */
const beijingDate = (): string =>
  new Date().toLocaleDateString('sv-SE', { timeZone: 'Asia/Shanghai' });

const PERSPECTIVES = [
  { key: 'all', label: '全部榜', field: 'net_value' as const },
  { key: 'org', label: '机构榜', field: 'org_net_value' as const },
  { key: 'hot', label: '游资榜', field: 'hot_money_net_value' as const },
];
const SESSION_REFRESH_KEY = 'lhb_auto_refresh_date';

const errMsg = (e: unknown, fallback: string): string => {
  const err = e as { displayMessage?: string; message?: string } | null;
  return err?.displayMessage || err?.message || fallback;
};

const DragonTigerCard: React.FC = () => {
  const [payload, setPayload] = useState<DragonTigerPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [open, setOpen] = useState(false);
  const [tab, setTab] = useState(0);
  const [detail, setDetail] = useState<DragonTigerStockDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const autoTried = useRef(false);

  const load = useCallback(async () => {
    try {
      const res = await dragonTigerApi.get(20, false);
      setPayload(res.data ?? null);
      setError(null);
      return res.data ?? null;
    } catch (e) {
      setError(errMsg(e, '龙虎榜读取失败'));
      return null;
    } finally {
      setLoading(false);
    }
  }, []);

  const doRefresh = useCallback(async (silent: boolean) => {
    setRefreshing(true);
    if (!silent) setNotice(null);
    try {
      const res = await dragonTigerApi.refresh();
      const d = res.data;
      if (d && !d.hithink_available) {
        setNotice(d.skipped || '同花顺当前不可用');
      } else if (d && (d.updated.length > 0 || d.failed.length > 0)) {
        const parts = [];
        if (d.updated.length) parts.push(`补到 ${d.updated.join('、')}`);
        if (d.failed.length) parts.push(`未取到 ${d.failed.map((f) => f.date).join('、')}`);
        setNotice(parts.join('；'));
      } else if (!silent) {
        setNotice('没有需要补的交易日');
      }
      await load();
    } catch (e) {
      setNotice(errMsg(e, '补数失败'));
    } finally {
      setRefreshing(false);
    }
  }, [load]);

  // 首次打开：只读 KV（0 上游请求）；若最近一个交易日还没取到，本会话自动补一次
  useEffect(() => {
    let cancelled = false;
    void (async () => {
      const data = await load();
      if (cancelled || autoTried.current) return;
      autoTried.current = true;
      const latestDate = data?.latest?.trade_date ?? '';
      const today = beijingDate();
      if (latestDate >= today) return;              // 今天已有数据：不打上游
      if (sessionStorage.getItem(SESSION_REFRESH_KEY) === today) return;
      sessionStorage.setItem(SESSION_REFRESH_KEY, today);
      void doRefresh(true);
    })();
    return () => { cancelled = true; };
  }, [load, doRefresh]);

  const latest: DragonTigerDay | null = payload?.latest ?? null;
  const stale = !!latest && latest.trade_date < beijingDate();
  const missing = payload?.missing_dates ?? [];

  const rows = useMemo(() => {
    if (!latest) return [] as DragonTigerTopItem[];
    const field = PERSPECTIVES[tab].field;
    // 机构榜 / 游资榜由后端按各自净额排好（口径不同，不在前端重排）；
    // 旧缓存里没有这两个列表时退回用「净买前 10」按本视角字段排
    const src = tab === 1 ? latest.top_org ?? latest.top : tab === 2 ? latest.top_hot_money ?? latest.top : latest.top;
    return [...(src ?? [])]
      .filter((t) => t[field] != null)
      .sort((a, b) => (b[field] ?? -Infinity) - (a[field] ?? -Infinity));
  }, [latest, tab]);

  const openDetail = async (item: DragonTigerTopItem) => {
    if (!latest || !item.thscode) return;
    setDetailLoading(true);
    setDetail({ thscode: item.thscode, trade_date: null, item: [] });
    try {
      const res = await dragonTigerApi.getStock(item.thscode, latest.trade_date);
      setDetail(res.data ?? null);
    } catch (e) {
      setDetail({ thscode: item.thscode, trade_date: null, item: [], unavailable: errMsg(e, '下钻失败') });
    } finally {
      setDetailLoading(false);
    }
  };

  if (loading) {
    return (
      <Card variant="outlined" sx={{ mb: 2 }}>
        <CardContent sx={{ p: 1.5, '&:last-child': { pb: 1.5 }, display: 'flex', gap: 1, alignItems: 'center' }}>
          <CircularProgress size={16} />
          <Typography variant="body2" color="text.secondary">龙虎榜读取中…</Typography>
        </CardContent>
      </Card>
    );
  }

  return (
    <Card variant="outlined" sx={{ mb: 2, ...(error ? { borderStyle: 'dashed' as const } : {}) }}>
      <CardContent sx={{ p: 1.5, '&:last-child': { pb: 1.5 } }}>
        <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, mb: 0.5 }}>
          <Typography variant="subtitle2">
            龙虎榜
            {latest && (
              <Typography component="span" variant="caption" color="text.secondary" sx={{ ml: 1 }}>
                {latest.trade_date}
                {stale ? ` · 今日榜单未取到，显示最近一日${missing.length ? `（最近缺 ${missing.length} 个交易日）` : ''}` : ''}
                {payload?.updated_at ? ` · 更新 ${payload.updated_at.slice(5, 16)}` : ''}
              </Typography>
            )}
          </Typography>
          <Box sx={{ flexGrow: 1 }} />
          {latest && (
            <Button size="small" onClick={() => setOpen(true)}>展开三个视角</Button>
          )}
          <Button
            size="small"
            startIcon={refreshing ? <CircularProgress size={14} /> : <RefreshIcon />}
            disabled={refreshing}
            onClick={() => void doRefresh(false)}
          >
            补数
          </Button>
        </Box>

        {error && (
          <Typography variant="caption" color="text.secondary">{error}</Typography>
        )}
        {!error && !latest && (
          <Typography variant="body2" color="text.secondary">
            暂无数据。同花顺 Key 配好之后，18:00 后第一次打开会补当天的榜单。
          </Typography>
        )}

        {latest && (
          <>
            <Box sx={{ display: 'flex', gap: 3, flexWrap: 'wrap', alignItems: 'flex-start' }}>
              <Box sx={{ minWidth: 120 }}>
                <Typography variant="caption" color="text.secondary">上榜股票</Typography>
                <Typography variant="h5">{latest.stock_n ?? 0}<Typography component="span" variant="caption" sx={{ ml: 0.5 }}>只</Typography></Typography>
                <Typography variant="caption" color="text.secondary">
                  净买 {signedYi(latest.net_total)}
                </Typography>
              </Box>
              <Box sx={{ minWidth: 150 }}>
                <Typography variant="caption" color="text.secondary">机构</Typography>
                <Typography variant="h5" sx={{ color: moneyColor(latest.org_net_total) }}>
                  {signedYi(latest.org_net_total)}
                </Typography>
                <Typography variant="caption" color="text.secondary">
                  {latest.org_buy_n ?? 0} 只净买 / {latest.org_sell_n ?? 0} 只净卖
                  {latest.org_three_plus_n ? ` · ${latest.org_three_plus_n} 只买方≥3 家` : ''}
                </Typography>
              </Box>
              <Box sx={{ minWidth: 150 }}>
                <Typography variant="caption" color="text.secondary">活跃游资</Typography>
                <Typography variant="h5">{latest.hot_money_active_n ?? 0}<Typography component="span" variant="caption" sx={{ ml: 0.5 }}>个</Typography></Typography>
                <Typography variant="caption" color="text.secondary">
                  净买 {signedYi(latest.hot_money_net_total)}
                  {latest.hot_money_stock_n ? ` · ${latest.hot_money_stock_n} 只被净买` : ''}
                </Typography>
              </Box>
              <Box sx={{ minWidth: 140 }}>
                <Typography variant="caption" color="text.secondary">5 日累计</Typography>
                <Typography variant="h5" sx={{ color: moneyColor(latest.net_5d) }}>
                  {latest.net_5d == null ? '—' : signedYi(latest.net_5d)}
                </Typography>
                <Typography variant="caption" color="text.secondary">
                  其中机构 {latest.org_net_5d == null ? '—' : signedYi(latest.org_net_5d)}
                  {latest.net_5d == null ? '（5 个交易日未补齐）' : ''}
                </Typography>
              </Box>
            </Box>

            {latest.hot_money_top && latest.hot_money_top.length > 0 && (
              <Stack direction="row" spacing={1} flexWrap="wrap" useFlexGap sx={{ mt: 1 }}>
                <Typography variant="caption" color="text.secondary" sx={{ alignSelf: 'center' }}>
                  游资净买前五
                </Typography>
                {latest.hot_money_top.map((h) => (
                  <Chip
                    key={h.name}
                    size="small"
                    variant="outlined"
                    label={`${h.name} ${fmtYi(h.buying)}${h.stock_count ? ` · ${h.stock_count} 只` : ''}`}
                    sx={{ height: 22, fontSize: '0.7rem' }}
                  />
                ))}
              </Stack>
            )}

            {latest.top && latest.top.length > 0 && (
              <Box sx={{ mt: 1 }}>
                <Typography variant="caption" color="text.secondary">
                  当日净买额前 {latest.top.length}
                </Typography>
                <Table size="small" sx={{ mt: 0.25 }}>
                  <TableHead>
                    <TableRow>
                      <TableCell sx={{ p: 0.5, fontSize: '0.72rem' }}>股票</TableCell>
                      <TableCell sx={{ p: 0.5, fontSize: '0.72rem' }} align="right">涨跌</TableCell>
                      <TableCell sx={{ p: 0.5, fontSize: '0.72rem' }} align="right">净买额</TableCell>
                      <TableCell sx={{ p: 0.5, fontSize: '0.72rem' }} align="right">机构净买</TableCell>
                      <TableCell sx={{ p: 0.5, fontSize: '0.72rem' }} align="right">游资净买</TableCell>
                      <TableCell sx={{ p: 0.5, fontSize: '0.72rem' }}>上榜原因</TableCell>
                    </TableRow>
                  </TableHead>
                  <TableBody>
                    {latest.top.map((t) => (
                      <TableRow
                        key={t.thscode || t.ticker}
                        hover
                        sx={{ cursor: 'pointer' }}
                        onClick={() => void openDetail(t)}
                      >
                        <TableCell sx={{ p: 0.5 }}>
                          {t.name}
                          <Typography component="span" variant="caption" color="text.secondary" sx={{ ml: 0.5 }}>
                            {t.ticker}
                          </Typography>
                        </TableCell>
                        <TableCell sx={{ p: 0.5 }} align="right" style={{ color: moneyColor(t.change) }}>
                          {fmtChange(t.change)}
                        </TableCell>
                        <TableCell sx={{ p: 0.5 }} align="right" style={{ color: moneyColor(t.net_value) }}>
                          {signedYi(t.net_value)}
                        </TableCell>
                        <TableCell sx={{ p: 0.5 }} align="right" style={{ color: moneyColor(t.org_net_value) }}>
                          {t.org_net_value == null ? '—' : signedYi(t.org_net_value)}
                        </TableCell>
                        <TableCell sx={{ p: 0.5 }} align="right" style={{ color: moneyColor(t.hot_money_net_value) }}>
                          {t.hot_money_net_value == null ? '—' : signedYi(t.hot_money_net_value)}
                        </TableCell>
                        <TableCell sx={{ p: 0.5, fontSize: '0.72rem', color: 'text.secondary', maxWidth: 180 }}>
                          {t.limit_reason || '—'}
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </Box>
            )}

            {latest.warnings && latest.warnings.length > 0 && (
              <Alert severity="warning" sx={{ mt: 1, py: 0, fontSize: '0.72rem' }}>
                {latest.warnings.slice(0, 3).join('；')}
              </Alert>
            )}
          </>
        )}

        {notice && (
          <Typography variant="caption" color="text.secondary" sx={{ display: 'block', mt: 1 }}>
            {notice}
          </Typography>
        )}
        <Typography variant="caption" color="text.secondary" sx={{ display: 'block', mt: 1, opacity: 0.85 }}>
          {payload?.disclaimer || '龙虎榜只反映上榜股票的席位交易，不代表机构整体动向，不构成投资建议。'}
        </Typography>
      </CardContent>

      {/* ── 三个视角 + 下钻 ── */}
      <Dialog open={open} onClose={() => setOpen(false)} maxWidth="md" fullWidth>
        <DialogTitle sx={{ pb: 0.5 }}>
          龙虎榜 {latest?.trade_date}
          <Typography component="span" variant="caption" color="text.secondary" sx={{ ml: 1 }}>
            三个视角各取净额前 10；点一行看机构买卖明细
          </Typography>
        </DialogTitle>
        <DialogContent dividers>
          <Tabs value={tab} onChange={(_e, v) => { setTab(v); setDetail(null); }} sx={{ mb: 1 }}>
            {PERSPECTIVES.map((p) => (
              <Tab key={p.key} label={p.label} sx={{ minHeight: 36, py: 0 }} />
            ))}
          </Tabs>
          <Typography variant="caption" color="text.secondary" sx={{ display: 'block', mb: 0.5 }}>
            {PERSPECTIVES[tab].key === 'all'
              ? '全部榜：当日上榜股票，按龙虎榜净买额排序（买卖合计）'
              : PERSPECTIVES[tab].key === 'org'
                ? '机构榜：当日上榜股票里有机构专用席位参与的，按机构净买额排序'
                : '游资榜：当日上榜股票里有活跃游资营业部参与的，按游资净买额排序'}
          </Typography>
          <Table size="small">
            <TableHead>
              <TableRow>
                <TableCell>股票</TableCell>
                <TableCell align="right">涨跌</TableCell>
                <TableCell align="right">净买额</TableCell>
                <TableCell align="right">机构净买</TableCell>
                <TableCell align="right">游资净买</TableCell>
                <TableCell align="right">人气</TableCell>
                <TableCell>上榜原因</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {rows.map((t) => (
                <TableRow
                  key={t.thscode || t.ticker}
                  hover
                  sx={{ cursor: 'pointer' }}
                  selected={detail?.thscode === t.thscode}
                  onClick={() => void openDetail(t)}
                >
                  <TableCell>
                    {t.name}
                    <Typography component="span" variant="caption" color="text.secondary" sx={{ ml: 0.5 }}>
                      {t.ticker}
                    </Typography>
                  </TableCell>
                  <TableCell align="right" style={{ color: moneyColor(t.change) }}>{fmtChange(t.change)}</TableCell>
                  <TableCell align="right" style={{ color: moneyColor(t.net_value) }}>{signedYi(t.net_value)}</TableCell>
                  <TableCell align="right" style={{ color: moneyColor(t.org_net_value) }}>
                    {t.org_net_value == null ? '—' : signedYi(t.org_net_value)}
                  </TableCell>
                  <TableCell align="right" style={{ color: moneyColor(t.hot_money_net_value) }}>
                    {t.hot_money_net_value == null ? '—' : signedYi(t.hot_money_net_value)}
                  </TableCell>
                  <TableCell align="right">{t.hot_rank ?? '—'}</TableCell>
                  <TableCell sx={{ fontSize: '0.75rem', color: 'text.secondary' }}>{t.limit_reason || '—'}</TableCell>
                </TableRow>
              ))}
              {rows.length === 0 && (
                <TableRow>
                  <TableCell colSpan={7} align="center" sx={{ color: 'text.secondary' }}>
                    这一视角当日没有记录
                  </TableCell>
                </TableRow>
              )}
            </TableBody>
          </Table>

          {detail && (
            <>
              <Divider sx={{ my: 1.5 }} />
              <Typography variant="subtitle2" sx={{ mb: 0.5 }}>
                机构买卖明细 · {detail.thscode}
                {detail.trade_date ? ` · ${detail.trade_date}` : ''}
                {detailLoading && <CircularProgress size={12} sx={{ ml: 1 }} />}
              </Typography>
              {detail.unavailable && (
                <Alert severity="info" sx={{ py: 0, fontSize: '0.75rem' }}>
                  {detail.unavailable}
                </Alert>
              )}
              {!detail.unavailable && !detailLoading && detail.item.length === 0 && (
                <Typography variant="body2" color="text.secondary">该股票当日没有机构席位明细。</Typography>
              )}
              {detail.item.length > 0 && (
                <Table size="small">
                  <TableHead>
                    <TableRow>
                      <TableCell>区间</TableCell>
                      <TableCell align="right">机构买入</TableCell>
                      <TableCell align="right">机构卖出</TableCell>
                      <TableCell align="right">机构净额</TableCell>
                      <TableCell align="right">买/卖方家数</TableCell>
                      <TableCell>买方营业部</TableCell>
                    </TableRow>
                  </TableHead>
                  <TableBody>
                    {detail.item.map((r, i) => (
                      <TableRow key={`${r.start_date}-${r.end_date}-${i}`}>
                        <TableCell>
                          {r.range_days ? `${r.range_days} 日榜` : '当日'}
                          <Typography component="span" variant="caption" color="text.secondary" sx={{ ml: 0.5 }}>
                            {r.start_date}{r.end_date && r.end_date !== r.start_date ? ` ~ ${r.end_date}` : ''}
                          </Typography>
                        </TableCell>
                        <TableCell align="right">{fmtYi(r.org_buy_value)}</TableCell>
                        <TableCell align="right">{fmtYi(r.org_sell_value)}</TableCell>
                        <TableCell align="right" style={{ color: moneyColor(r.org_net_value) }}>
                          {signedYi(r.org_net_value)}
                        </TableCell>
                        <TableCell align="right">{r.org_buy_num ?? '—'} / {r.org_sell_num ?? '—'}</TableCell>
                        <TableCell sx={{ fontSize: '0.72rem', color: 'text.secondary', maxWidth: 220 }}>
                          {r.buy_departments.length
                            ? r.buy_departments.map((d) => d.name).filter(Boolean).join('、')
                            : '—'}
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              )}
              <Typography variant="caption" color="text.secondary" sx={{ display: 'block', mt: 1 }}>
                {detail.disclaimer || '只反映上榜股票的席位交易，不代表机构整体动向，不构成投资建议。'}
              </Typography>
            </>
          )}
        </DialogContent>
      </Dialog>
    </Card>
  );
};

export default DragonTigerCard;
