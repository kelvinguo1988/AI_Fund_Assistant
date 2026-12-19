/**
 * ETF 量能 — 「国家队常买」宽基 ETF 的成交活跃度监控
 *
 * 定时任务在每个交易日 14:00 算一次并推飞书；这里是清单、阈值和手动预览 / 推送的入口。
 * 三个动作成本不同：
 * - 打开页面：0 上游请求（只读配置和最近一次结果）
 * - 「立即预览」：约 13 个上游请求（其中雪球最多 13 个），60s 冷却
 * - 「立即推送」：5 分钟内刚算过且清单没变时直接推那一份
 *
 * 口径：量能倍数 = 今日成交额 ÷ 时点折算系数 ÷ 近 20 个交易日全天均值。
 * 14:00 当天只走完约 3/4 的交易时间，不折算会系统性低估。
 */

import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  Alert,
  Box,
  Button,
  Card,
  CardContent,
  Chip,
  CircularProgress,
  IconButton,
  MenuItem,
  Snackbar,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  TextField,
  Tooltip,
  Typography,
} from '@mui/material';
import {
  Add as AddIcon,
  Delete as DeleteIcon,
  Restore as RestoreIcon,
  Schedule as ScheduleIcon,
  Send as SendIcon,
  Visibility as EyeIcon,
} from '@mui/icons-material';
import {
  etfVolumeApi,
  type EtfVolumeConfig,
  type EtfVolumeSchedule,
  type EtfVolumeSnapshot,
} from '../api/etfVolume';
import { pushApi } from '../api/push';
import { scheduleApi } from '../api/schedule';
import { systemApi } from '../api/system';
import type { DataQualityResult, PushChannelOut } from '../types';

const GROUPS = ['沪深300', '中证500', '中证1000', '上证50', '创业板', '科创50', '其他'];
const PREVIEW_COOLDOWN = 60;

const fmtYi = (v: number | null | undefined) =>
  v == null ? '—' : `${(v / 1e8).toLocaleString('zh-CN', { minimumFractionDigits: 1, maximumFractionDigits: 1 })} 亿`;
const fmtX = (v: number | null | undefined) => (v == null ? '—' : `${v.toFixed(2)}x`);
const fmtPct = (v: number | null | undefined) => (v == null ? '—' : `${v > 0 ? '+' : ''}${v.toFixed(2)}%`);

/** 放量标红、缩量标绿（与行情涨跌配色一致） */
const flagColor = (flag?: 'high' | 'low' | '') => (flag === 'high' ? 'error' : flag === 'low' ? 'success' : 'default');
const flagLabel = (flag?: 'high' | 'low' | '') => (flag === 'high' ? '放量' : flag === 'low' ? '缩量' : '');

const errMsg = (e: unknown, fallback: string) => {
  const err = e as { displayMessage?: string; message?: string } | null;
  return err?.displayMessage || err?.message || fallback;
};

type Snack = { open: boolean; message: string; severity: 'success' | 'error' | 'info' };

const EtfVolumePage: React.FC = () => {
  const navigate = useNavigate();
  const [cfg, setCfg] = useState<EtfVolumeConfig | null>(null);
  const [latest, setLatest] = useState<{ snapshot: EtfVolumeSnapshot | null; updated_at: string | null }>({ snapshot: null, updated_at: null });
  const [schedules, setSchedules] = useState<EtfVolumeSchedule[]>([]);
  const [channels, setChannels] = useState<PushChannelOut[]>([]);
  const [channelId, setChannelId] = useState<number | null>(null);
  const [busy, setBusy] = useState<'preview' | 'run' | null>(null);
  const [cooldown, setCooldown] = useState(0);
  const [newCode, setNewCode] = useState('');
  const [adding, setAdding] = useState(false);
  const [creating, setCreating] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [drafts, setDrafts] = useState({ high_x: '', low_x: '', surge_x: '', notable_x: '', extreme_x: '' });
  const [snack, setSnack] = useState<Snack>({ open: false, message: '', severity: 'success' });
  /** 值级数据质量检查（2026-12-19，M6）：只取 error 级，warn/info 留给健康面板 */
  const [qualityErrors, setQualityErrors] = useState<DataQualityResult[]>([]);

  const show = (message: string, severity: Snack['severity'] = 'success') => setSnack({ open: true, message, severity });

  const load = useCallback(async () => {
    setLoadError(null);
    try {
      const [cf, lt, sc, ch] = await Promise.all([
        etfVolumeApi.getConfig(), etfVolumeApi.getLatest(), etfVolumeApi.getSchedules(), pushApi.list(),
      ]);
      if (!cf.data) throw new Error('配置接口未返回数据');
      setCfg(cf.data);
      setLatest({ snapshot: lt.data?.snapshot ?? null, updated_at: lt.data?.updated_at ?? null });
      setCooldown(lt.data?.preview_cooldown_left ?? 0);
      setSchedules(sc.data ?? []);
      setChannels(ch.data ?? []);
    } catch (e) {
      setLoadError(errMsg(e, '加载失败'));
    }
    // 质量检查是附加信息：取不到不影响页面主体
    try {
      const health = await systemApi.getDataSourceHealth();
      const checks = health.data?.quality?.checks ?? [];
      setQualityErrors(checks.filter((c) => !c.ok && c.severity === 'error'
        && c.check.startsWith('etf_volume.')));
    } catch {
      setQualityErrors([]);
    }
  }, []);

  useEffect(() => { void load(); }, [load]);

  // 预览冷却倒计时：只在冷却期内每秒动一次
  useEffect(() => {
    if (cooldown <= 0) return undefined;
    const t = setTimeout(() => setCooldown((c) => Math.max(0, c - 1)), 1000);
    return () => clearTimeout(t);
  }, [cooldown]);

  // 阈值输入框的草稿跟着已保存的值走（保存成功 / 失败回滚后都回到服务端的值）
  useEffect(() => {
    if (cfg) setDrafts({ high_x: String(cfg.high_x), low_x: String(cfg.low_x), surge_x: String(cfg.surge_x), notable_x: String(cfg.notable_x), extreme_x: String(cfg.extreme_x) });
  }, [cfg]);

  const feishuChannels = useMemo(
    () => channels.filter((c) => c.channel_type === 'feishu' && c.enabled && c.webhook_url),
    [channels],
  );
  // 推送渠道默认沿用定时任务里配的那个，其次第一个启用的飞书渠道
  const selectedChannelId = channelId
    ?? schedules.find((s) => s.channel_id != null)?.channel_id
    ?? feishuChannels[0]?.id
    ?? null;
  const channelName = (id: number | null) => {
    const ch = channels.find((c) => c.id === id);
    return ch ? ch.name : null;
  };

  const doPreview = async () => {
    setBusy('preview');
    try {
      const res = await etfVolumeApi.preview();
      if (res.data) setLatest({ snapshot: res.data, updated_at: res.data.sampled_at });
      setCooldown(PREVIEW_COOLDOWN);
    } catch (e) {
      show(errMsg(e, '预览失败'), 'info');
    } finally {
      setBusy(null);
    }
  };

  const doPush = async () => {
    if (selectedChannelId == null) {
      show('没有可用的飞书渠道：请先在「推送配置」里添加并启用一个飞书机器人', 'error');
      return;
    }
    setBusy('run');
    try {
      const snap = (await etfVolumeApi.run(selectedChannelId)).data;
      if (!snap) throw new Error('推送接口未返回数据');
      setLatest({ snapshot: snap, updated_at: snap.sampled_at });
      if (snap.pushed) {
        show(`已推送到「${snap.push_channel}」${snap.reused ? '（用的是 5 分钟内刚算的那一份）' : ''}`);
      } else {
        show(snap.push_skipped || '未推送', 'error');
      }
    } catch (e) {
      show(errMsg(e, '推送失败'), 'error');
    } finally {
      setBusy(null);
    }
  };

  const saveWatchlist = async (next: EtfVolumeConfig['watchlist']) => {
    const prev = cfg;
    if (!prev) return false;
    setCfg({ ...prev, watchlist: next }); // 乐观更新，失败回滚
    try {
      const saved = await etfVolumeApi.updateConfig({ watchlist: next });
      if (saved.data) setCfg(saved.data);
      return true;
    } catch (e) {
      setCfg(prev);
      show(errMsg(e, '保存失败'), 'error');
      return false;
    }
  };

  const addCode = async () => {
    const code = newCode.trim();
    if (!/^\d{6}$/.test(code)) { show('代码必须是 6 位数字', 'error'); return; }
    if (!cfg) return;
    if (cfg.watchlist.some((w) => w.code === code)) { show(`${code} 已经在监控清单里`, 'info'); setNewCode(''); return; }
    setAdding(true);
    try {
      const hit = (await etfVolumeApi.resolve(code)).data;
      if (!hit) throw new Error('接口未返回数据');
      if (hit.is_etf === false) { show(`${hit.name || code} 不是场内基金，没有加入`, 'error'); return; }
      if (await saveWatchlist([...cfg.watchlist, { code: hit.code, name: hit.name, group: hit.group }])) {
        setNewCode('');
        show(`已加入 ${hit.name || hit.code}`);
      }
    } catch (e) {
      show(errMsg(e, '添加失败'), 'error');
    } finally {
      setAdding(false);
    }
  };

  const saveThreshold = async (field: 'high_x' | 'low_x' | 'surge_x' | 'notable_x' | 'extreme_x') => {
    const prev = cfg;
    if (!prev) return;
    const raw = drafts[field].trim();
    const value = Number(raw);
    const valid = raw !== '' && Number.isFinite(value) && value > 0 && value <= 10;
    if (!valid || value === prev[field]) {
      setDrafts({ high_x: String(prev.high_x), low_x: String(prev.low_x), surge_x: String(prev.surge_x), notable_x: String(prev.notable_x), extreme_x: String(prev.extreme_x) }); // 不合法或没变：回到已保存的值
      if (!valid) show('阈值必须是 0~10 之间的数字', 'error');
      return;
    }
    setCfg({ ...prev, [field]: value });
    try {
      const saved = await etfVolumeApi.updateConfig({ [field]: value });
      if (saved.data) setCfg(saved.data);
    } catch (e) {
      setCfg(prev);
      show(errMsg(e, '保存失败'), 'error');
    }
  };

  const createSchedule = async () => {
    setCreating(true);
    try {
      await scheduleApi.create({
        name: 'ETF 量能', task_type: 'etf_volume_brief', time_point: '14:00', cron_expr: null,
        channel_id: selectedChannelId, enabled: false,
      });
      setSchedules((await etfVolumeApi.getSchedules()).data ?? []);
      show('已创建 14:00 的定时任务（未启用）。确认卡片内容后，到「调度计划」里打开开关');
    } catch (e) {
      show(errMsg(e, '创建失败'), 'error');
    } finally {
      setCreating(false);
    }
  };

  const snap = latest.snapshot;
  const rows = useMemo(() => {
    if (!snap) return [];
    const ok = snap.items.filter((i) => i.status === 'ok');
    const noQuote = snap.items.filter((i) => i.status !== 'ok');
    return [...ok.sort((a, b) => (b.amount ?? -1) - (a.amount ?? -1)), ...noQuote];
  }, [snap]);
  const enabledSchedule = schedules.find((s) => s.enabled);

  return (
    <Box sx={{ p: 3, maxWidth: 1180 }}>
      <Typography variant="h5" sx={{ mb: 0.5 }}>ETF 量能</Typography>
      <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
        盯「国家队常买」的宽基 ETF 今天是否放量。定时任务在每个交易日 14:00 推送飞书。
      </Typography>

      {loadError && <Alert severity="error" sx={{ mb: 2 }}>{loadError}</Alert>}

      {/* 值级数据质量检查：只有 error 级才在页面上提示（warn/info 见系统设置的健康面板） */}
      {qualityErrors.length > 0 && (
        <Alert severity="error" sx={{ mb: 2 }}>
          历史数据有 {qualityErrors.length} 项检查未通过，量能倍数可能不可信：
          {qualityErrors.map((c) => `${c.check}${c.detail ? `（${c.detail}）` : ''}`).join('；')}
        </Alert>
      )}

      {/* ── 操作区：预览 / 推送 / 定时任务 ── */}
      <Card sx={{ mb: 3 }}>
        <CardContent>
          <Stack direction="row" spacing={1.5} alignItems="center" flexWrap="wrap" useFlexGap>
            <Tooltip title="现在算一次，不推送。会请求行情源（约 13 个请求），所以有 60 秒冷却">
              <span>
                <Button
                  variant="outlined" startIcon={busy === 'preview' ? <CircularProgress size={16} /> : <EyeIcon />}
                  disabled={busy !== null || cooldown > 0} onClick={() => void doPreview()}
                >
                  {busy === 'preview' ? '计算中…' : cooldown > 0 ? `${cooldown} 秒后可预览` : '立即预览（不推送）'}
                </Button>
              </span>
            </Tooltip>
            <Button
              variant="contained" color="warning" startIcon={busy === 'run' ? <CircularProgress size={16} color="inherit" /> : <SendIcon />}
              disabled={busy !== null} onClick={() => void doPush()}
            >
              {busy === 'run' ? '推送中…' : '立即推送'}
            </Button>
            <TextField
              select size="small" label="飞书渠道" sx={{ minWidth: 170 }}
              value={selectedChannelId ?? ''} onChange={(e) => setChannelId(e.target.value ? Number(e.target.value) : null)}
            >
              {feishuChannels.length === 0 && <MenuItem value="">没有启用的飞书渠道</MenuItem>}
              {feishuChannels.map((c) => <MenuItem key={c.id} value={c.id}>{c.name}</MenuItem>)}
            </TextField>
            <Box sx={{ flexGrow: 1 }} />
            <Stack direction="row" spacing={1} alignItems="center">
              <ScheduleIcon fontSize="small" color="action" />
              {schedules.length === 0 ? (
                <>
                  <Typography variant="body2" color="text.secondary">定时任务：未创建</Typography>
                  <Button size="small" disabled={creating || busy !== null} onClick={() => void createSchedule()}>
                    {creating ? '创建中…' : '创建 14:00 定时任务'}
                  </Button>
                </>
              ) : (
                <>
                  <Typography variant="body2" color="text.secondary">
                    {enabledSchedule
                      ? `定时任务：每个交易日 ${enabledSchedule.time_point || enabledSchedule.cron_expr || '—'} 推送`
                        + (enabledSchedule.channel_id == null
                          ? '（未配置渠道，不会推送）'
                          : `到「${channelName(enabledSchedule.channel_id) ?? `渠道 #${enabledSchedule.channel_id}`}」`)
                        + (enabledSchedule.next_run ? `，下次 ${enabledSchedule.next_run.slice(0, 16)}` : '')
                      : '定时任务：已创建，未启用'}
                  </Typography>
                  <Button size="small" onClick={() => navigate('/schedule')}>去「调度计划」</Button>
                </>
              )}
            </Stack>
          </Stack>
        </CardContent>
      </Card>

      {/* ── 最近一次结果 ── */}
      <Card sx={{ mb: 3 }}>
        <CardContent>
          <Typography variant="h6" sx={{ mb: 1 }}>
            最近一次结果
            {snap && (
              <Typography component="span" variant="body2" color="text.secondary" sx={{ ml: 1.5 }}>
                {snap.sampled_at} · {snap.is_live ? '盘中数据，已按时点折算' : '非交易时段，为上一交易日全天数据，未折算'}
                {snap.quote_source && ` · 行情 ${snap.quote_source}`}
                {snap.kline_source && ` · 日线基准 ${snap.kline_source}`}
              </Typography>
            )}
          </Typography>
          {!snap ? (
            <Typography variant="body2" color="text.secondary">还没有算过。点「立即预览」看一次（不推送）。</Typography>
          ) : (
            <>
              {snap.total && (
                <Box sx={{ mb: 1.5, fontSize: 15 }}>
                  <Typography component="span" variant="body1" sx={{ fontWeight: 600 }}>
                    {snap.is_live
                      ? `${snap.total.count} 只截至 ${snap.label} 成交 ${fmtYi(snap.total.amount)}，折算全天 ${fmtYi(snap.total.proj)}`
                      : `${snap.total.count} 只（${snap.quote_date}）全天成交 ${fmtYi(snap.total.amount)}`}
                  </Typography>
                  <Typography component="span" variant="body1" sx={{ ml: 1 }}>
                    为近 20 个交易日均值的{' '}
                    <Chip size="small" color={flagColor(snap.total.flag)} label={fmtX(snap.total.mult)} />
                    {snap.is_live && (
                      <Tooltip title="不做时点折算直接比会低估：盘中只走完了全天的一部分成交">
                        <Typography component="span" variant="body2" color="text.secondary" sx={{ ml: 1 }}>
                          （不折算是 {fmtX(snap.total.raw)}）
                        </Typography>
                      </Tooltip>
                    )}
                  </Typography>
                </Box>
              )}
              <Stack direction="row" spacing={1} flexWrap="wrap" useFlexGap sx={{ mb: 1.5 }}>
                {snap.groups.map((g) => (
                  <Chip key={g.group} size="small" variant="outlined" color={flagColor(g.flag)}
                    label={`${g.group} ${fmtYi(g.amount)} · ${fmtX(g.mult)}${flagLabel(g.flag) ? ` ${flagLabel(g.flag)}` : ''}`} />
                ))}
              </Stack>
              <TableContainer sx={{ mb: 1.5 }}>
                <Table size="small">
                  <TableHead>
                    <TableRow>
                      <TableCell>名称</TableCell>
                      <TableCell>代码</TableCell>
                      <TableCell>分组</TableCell>
                      <TableCell align="right">成交额</TableCell>
                      <TableCell align="right">折算全天</TableCell>
                      <TableCell align="right">近 20 日均值</TableCell>
                      <TableCell align="right">量能倍数</TableCell>
                      <TableCell align="right">涨跌幅</TableCell>
                      <TableCell align="right">已走完</TableCell>
                    </TableRow>
                  </TableHead>
                  <TableBody>
                    {rows.map((i) => (
                      <TableRow key={i.code} hover>
                        <TableCell>{i.name}</TableCell>
                        <TableCell>{i.code}</TableCell>
                        <TableCell>{i.group}</TableCell>
                        <TableCell align="right">{fmtYi(i.amount)}</TableCell>
                        <TableCell align="right">{fmtYi(i.proj)}</TableCell>
                        <TableCell align="right">{i.base == null ? '—' : fmtYi(i.base)}</TableCell>
                        <TableCell align="right">
                          <Chip size="small" color={flagColor(i.flag)} variant={i.flag ? 'filled' : 'outlined'} label={fmtX(i.mult)} />
                          {/* 基准缺交易日：保留数字并标注（带标注的数字比没有数字有用） */}
                          {(i.base_gap_days ?? 0) >= 1 && (
                            <Tooltip title={`近 20 个交易日均值的最后一天是 ${i.base_end ?? '—'}，其后还有 ${i.base_gap_days} 个交易日没有日线。倍数照常算，但基准整体偏旧。`}>
                              <Typography variant="caption" sx={{ display: 'block', color: 'warning.dark', fontSize: '0.68rem' }}>
                                基准缺 {i.base_gap_days} 日
                              </Typography>
                            </Tooltip>
                          )}
                        </TableCell>
                        <TableCell align="right" sx={{ color: (i.pct ?? 0) >= 0 ? 'error.main' : 'success.main' }}>{fmtPct(i.pct)}</TableCell>
                        <TableCell align="right">{i.share == null ? '—' : `${(i.share * 100).toFixed(0)}%`}</TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </TableContainer>
              {rows.some((i) => i.status !== 'ok' || i.mult == null) && (
                <Alert severity="info" sx={{ mb: 1.5 }}>
                  没出倍数的标的：
                  {snap.missing.no_quote.length > 0 && ` 未取到行情：${snap.missing.no_quote.join('、')}。`}
                  {snap.missing.no_base.length > 0 && ` 日线不足 10 个交易日：${snap.missing.no_base.join('、')}。`}
                  {snap.missing.no_share.length > 0 && ` 尚未开盘：${snap.missing.no_share.join('、')}。`}
                </Alert>
              )}
              {/* 基准末点缺交易日：日线源停摆时倍数照常算得出来，只是基准偏旧 */}
              {(snap.missing.stale_base?.length ?? 0) > 0 && (
                <Alert severity="warning" sx={{ mb: 1.5 }}>
                  基准偏旧（日线源最近几天没有数据，倍数保留但请对照看）：
                  {snap.missing.stale_base!.map((s) => `${s.name} 截至 ${s.base_end ?? '—'}（缺 ${s.gap_days} 个交易日）`).join('；')}。
                </Alert>
              )}
              {snap.card && (
                <>
                  <Typography variant="subtitle2" color="text.secondary" sx={{ mb: 0.5 }}>
                    将推送的卡片原文{snap.is_live ? '' : '（定时任务在盘中跑，届时会按时点折算）'}
                  </Typography>
                  <Box component="pre" sx={{ m: 0, p: 2, fontSize: 13, lineHeight: 1.8, whiteSpace: 'pre-wrap', wordBreak: 'break-word', border: '1px dashed', borderColor: 'divider', borderRadius: 1, bgcolor: 'background.default', fontFamily: 'inherit' }}>
                    {snap.card}
                  </Box>
                </>
              )}
            </>
          )}
        </CardContent>
      </Card>

      {/* ── 监控标的 与 阈值 ── */}
      <Card>
        <CardContent>
          <Stack direction="row" alignItems="center" spacing={1} sx={{ mb: 1 }}>
            <Typography variant="h6">监控标的</Typography>
            <Typography variant="body2" color="text.secondary">共 {cfg?.watchlist.length ?? 0} 只，上限 {cfg?.max_watchlist ?? 40} 只</Typography>
            <Box sx={{ flexGrow: 1 }} />
            <TextField
              size="small" label="代码" placeholder="6 位代码" sx={{ width: 130 }}
              value={newCode} onChange={(e) => setNewCode(e.target.value.replace(/\D/g, '').slice(0, 6))}
              onKeyDown={(e) => { if (e.key === 'Enter') void addCode(); }}
            />
            <Button variant="outlined" startIcon={adding ? <CircularProgress size={16} /> : <AddIcon />} disabled={adding || !cfg} onClick={() => void addCode()}>
              添加
            </Button>
            <Button
              size="small" startIcon={<RestoreIcon />} disabled={!cfg
                || JSON.stringify(cfg.watchlist.map((w) => w.code)) === JSON.stringify(cfg.default_watchlist.map((w) => w.code))}
              onClick={() => cfg && void saveWatchlist(cfg.default_watchlist)}
            >
              恢复默认 {cfg?.default_watchlist.length ?? 12} 只
            </Button>
          </Stack>
          {cfg && (
            <TableContainer>
              <Table size="small">
                <TableHead>
                  <TableRow>
                    <TableCell>代码</TableCell>
                    <TableCell>名称</TableCell>
                    <TableCell>分组</TableCell>
                    <TableCell align="right">操作</TableCell>
                  </TableRow>
                </TableHead>
                <TableBody>
                  {cfg.watchlist.map((w) => (
                    <TableRow key={w.code} hover>
                      <TableCell>{w.code}</TableCell>
                      <TableCell>{w.name || <Typography component="span" variant="body2" color="text.secondary">（取行情源的名字）</Typography>}</TableCell>
                      <TableCell>
                        <TextField
                          select size="small" value={GROUPS.includes(w.group) ? w.group : '__custom__'}
                          sx={{ minWidth: 130 }}
                          onChange={(e) => {
                            const group = e.target.value === '__custom__' ? '其他' : e.target.value;
                            void saveWatchlist(cfg.watchlist.map((x) => (x.code === w.code ? { ...x, group } : x)));
                          }}
                        >
                          {GROUPS.map((g) => <MenuItem key={g} value={g}>{g}</MenuItem>)}
                          {!GROUPS.includes(w.group) && <MenuItem value="__custom__">{w.group}</MenuItem>}
                        </TextField>
                      </TableCell>
                      <TableCell align="right">
                        <Tooltip title="从监控清单移除">
                          <IconButton size="small" color="error" aria-label={`移除 ${w.name || w.code}`} onClick={() => void saveWatchlist(cfg.watchlist.filter((x) => x.code !== w.code))}>
                            <DeleteIcon fontSize="small" />
                          </IconButton>
                        </Tooltip>
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </TableContainer>
          )}
          <Stack direction="row" spacing={2} alignItems="center" flexWrap="wrap" useFlexGap sx={{ mt: 2.5 }}>
            <Typography variant="subtitle2">阈值（改完失焦即保存）</Typography>
            <TextField
              size="small" type="number" label="放量 ≥" sx={{ width: 120 }} value={drafts.high_x}
              onChange={(e) => setDrafts((d) => ({ ...d, high_x: e.target.value }))}
              onBlur={() => void saveThreshold('high_x')}
            />
            <TextField
              size="small" type="number" label="缩量 ≤" sx={{ width: 120 }} value={drafts.low_x}
              onChange={(e) => setDrafts((d) => ({ ...d, low_x: e.target.value }))}
              onBlur={() => void saveThreshold('low_x')}
            />
            <TextField
              size="small" type="number" label="🟡 关注 ≥" sx={{ width: 120 }} value={drafts.surge_x}
              onChange={(e) => setDrafts((d) => ({ ...d, surge_x: e.target.value }))}
              onBlur={() => void saveThreshold('surge_x')}
            />
            <TextField
              size="small" type="number" label="🟠 明显异动 ≥" sx={{ width: 130 }} value={drafts.notable_x}
              onChange={(e) => setDrafts((d) => ({ ...d, notable_x: e.target.value }))}
              onBlur={() => void saveThreshold('notable_x')}
            />
            <TextField
              size="small" type="number" label="🔴 极端放量 ≥" sx={{ width: 130 }} value={drafts.extreme_x}
              onChange={(e) => setDrafts((d) => ({ ...d, extreme_x: e.target.value }))}
              onBlur={() => void saveThreshold('extreme_x')}
            />
            <Typography variant="body2" color="text.secondary">
              量能分三档（倍数需满足 关注 ≤ 明显异动 ≤ 极端放量）：🟡 关注 / 🟠 明显异动（疑似国家队）/
              🔴 极端放量（数倍到十倍，可能新一轮行情起点）。命中档位的标的会在卡片顶部<b>分色置顶</b>，标题也带对应颜色。
            </Typography>
          </Stack>
          <Box sx={{ mt: 2.5, p: 1.5, bgcolor: 'background.default', borderRadius: 1 }}>
            <Typography variant="body2" color="text.secondary">
              口径：量能倍数 = 今日成交额 ÷ 时点折算系数 ÷ 近 20 个交易日全天均值。折算系数取自 12 只标的
              近 11 个交易日的 5 分钟线实测（14:00 约走完全天的 70%~81%，按标的微调），收盘后恒为 1。
              行情依次取腾讯、东财、雪球；日线基准依次取东财、雪球，都不通时用系统自存的历史。
            </Typography>
            <Typography variant="body2" color="text.secondary" sx={{ mt: 0.5 }}>
              成交额分不出交易主体：这里只反映交易活跃度，不代表任何机构动向。
            </Typography>
          </Box>
        </CardContent>
      </Card>

      <Snackbar open={snack.open} autoHideDuration={4000} onClose={() => setSnack((s) => ({ ...s, open: false }))} anchorOrigin={{ vertical: 'bottom', horizontal: 'center' }}>
        <Alert severity={snack.severity} variant="filled">{snack.message}</Alert>
      </Snackbar>
    </Box>
  );
};

export default EtfVolumePage;
