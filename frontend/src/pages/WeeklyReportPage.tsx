/**
 * 周度复盘 — 基金池周度报告入口
 *
 * 两个动作刻意分开：
 * - 「打开」已存报告：0 上游请求
 * - 「立即生成」：约 70 个上游请求（+ 可选 LLM），1~3 分钟
 *
 * 报告本体是后端渲染的 HTML，用 iframe 呈现，不在前端重复实现一套排版。
 * 事实与口径以报告内的标注为准。
 */

import React, { useCallback, useEffect, useState } from 'react';
import {
  Alert,
  Box,
  Button,
  Card,
  CardContent,
  Chip,
  CircularProgress,
  FormControlLabel,
  Grid,
  MenuItem,
  Snackbar,
  Stack,
  Switch,
  TextField,
  Typography,
} from '@mui/material';
import { Autorenew as RefreshIcon, PictureAsPdf as ReportIcon } from '@mui/icons-material';
import {
  storedReportUrl,
  weeklyReportApi,
  type StoredReport,
  type WeeklyOverview,
  type WeeklyReportConfig,
  type WeeklyRunResult,
} from '../api/weeklyReport';

const HOURS = Array.from({ length: 24 }, (_, h) => h);

const pad = (n: number) => String(n).padStart(2, '0');

/** 本周周日（YYYY-MM-DD）——与后端 run 接口的归档口径一致 */
function currentWeekEnd(): string {
  const d = new Date();
  const add = (6 - d.getDay()) % 7;
  const end = new Date(d.getFullYear(), d.getMonth(), d.getDate() + add);
  return `${end.getFullYear()}-${pad(end.getMonth() + 1)}-${pad(end.getDate())}`;
}

const SWITCH_HINTS: Record<'policy' | 'narrate' | 'calendar' | 'save', { label: string; hint: string }> = {
  policy: {
    label: '政策信号',
    hint: '新闻联播标题里的资本市场政策信号（本周每天 1 个请求）',
  },
  narrate: {
    label: 'AI 综述',
    hint: '调用系统设置的模型；每个数字都会回查，对不上的标注「未经核实」',
  },
  calendar: {
    label: '下周事件日历',
    hint: '非农按规律推算、FOMC 按官方会议日历、解禁取数据源（1 个请求）',
  },
  save: {
    label: '并入历史',
    hint: '存一份精简事实，攒够 4 周后可对照「上一次 PB 分位最接近的一周」',
  },
};

const WeeklyReportPage: React.FC = () => {
  const [overview, setOverview] = useState<WeeklyOverview | null>(null);
  const [reports, setReports] = useState<StoredReport[]>([]);
  const [cfg, setCfg] = useState<WeeklyReportConfig | null>(null);
  const [selectedWeek, setSelectedWeek] = useState<string>('');
  const [loading, setLoading] = useState(true);
  const [running, setRunning] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [runResult, setRunResult] = useState<WeeklyRunResult | null>(null);
  const [iframeKey, setIframeKey] = useState(0);
  const [snack, setSnack] = useState<{ open: boolean; message: string; severity: 'success' | 'error' }>({
    open: false, message: '', severity: 'success',
  });

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [ov, rp, cf] = await Promise.all([
        weeklyReportApi.getStatus(),
        weeklyReportApi.getReports(),
        weeklyReportApi.getConfig(),
      ]);
      if (!ov.data || rp.data === null || !cf.data) {
        throw new Error('接口未返回数据');
      }
      setOverview(ov.data);
      setReports(rp.data);
      setCfg(cf.data);
      setSelectedWeek((prev) => {
        const weeks = rp.data!.map((x) => x.week_end);
        if (prev && weeks.includes(prev)) return prev;
        return ov.data!.latest_week ?? '';
      });
    } catch (e) {
      setError((e as Error)?.message || '加载失败');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const updateCfg = async (changes: Partial<WeeklyReportConfig>) => {
    if (!cfg) return;
    const next = { ...cfg, ...changes };
    setCfg(next); // 乐观更新，失败回滚
    try {
      const saved = await weeklyReportApi.updateConfig(changes);
      if (saved.data) setCfg(saved.data);
      const ov = await weeklyReportApi.getStatus();
      if (ov.data) setOverview(ov.data);
    } catch (e) {
      setCfg(cfg);
      setSnack({ open: true, message: `保存失败：${(e as Error)?.message || '未知错误'}`, severity: 'error' });
    }
  };

  const runNow = async () => {
    setRunning(true);
    setRunResult(null);
    try {
      const res = await weeklyReportApi.runNow();
      if (!res.data) throw new Error('生成接口未返回数据');
      const result = res.data;
      setRunResult(result);
      setSelectedWeek(result.week_end);
      // 重新生成后 iframe 需要重新加载同一周的文件
      setIframeKey((k) => k + 1);
      const partial = result.errors.length > 0;
      setSnack({
        open: true,
        severity: partial ? 'error' : 'success',
        message: partial
          ? `报告已生成，但有 ${result.errors.length} 个步骤失败`
          : '周报已生成',
      });
      await load();
    } catch (e) {
      setSnack({ open: true, message: `生成失败：${(e as Error)?.message || '未知错误'}`, severity: 'error' });
    } finally {
      setRunning(false);
    }
  };

  const openStored = async (week: string) => {
    setSelectedWeek(week);
    setRunResult(null);
    setIframeKey((k) => k + 1);
  };

  const lastRun = overview?.last_run ?? null;
  const thisWeek = currentWeekEnd();
  const hasCurrentWeek = reports.some((r) => r.week_end === selectedWeek);

  if (loading) {
    return (
      <Box sx={{ display: 'flex', justifyContent: 'center', py: 10 }}>
        <CircularProgress />
      </Box>
    );
  }

  return (
    <Box>
      <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', mb: 2, flexWrap: 'wrap', gap: 2 }}>
        <Box>
          <Typography variant="h5" sx={{ fontWeight: 700 }}>周度复盘</Typography>
          <Typography variant="body2" color="text.secondary">
            我的基金池本周表现 + 指数、成交、海外与利率 + 行业资金 + 下周事件日历。只陈述事实，不预测、不推荐方向。
          </Typography>
        </Box>
        <Stack direction="row" spacing={1}>
          <Button startIcon={<RefreshIcon />} onClick={() => void load()} disabled={running}>
            刷新
          </Button>
          <Button variant="contained" onClick={() => void runNow()} disabled={running}>
            {running ? <CircularProgress size={18} sx={{ mr: 1 }} /> : <ReportIcon sx={{ mr: 1 }} />}
            {running ? '生成中（约 1~3 分钟）…' : '立即生成本周'}
          </Button>
        </Stack>
      </Box>

      {running && (
        <Alert severity="info" sx={{ mb: 2 }}>
          正在生成第 {thisWeek} 周报告（约 3~8 分钟）。可以离开本页——后端会跑完并存档，
          完成后从「已存报告」下拉选择打开。
        </Alert>
      )}

      {error && (
        <Alert severity="error" sx={{ mb: 2 }} action={<Button color="inherit" onClick={() => void load()}>重试</Button>}>
          {error}
        </Alert>
      )}

      {runResult && runResult.errors.length > 0 && (
        <Alert severity="warning" sx={{ mb: 2 }}>
          报告已生成，但以下步骤失败（对应区块会显示为不可用）：
          {runResult.errors.map((e) => (
            <Chip key={e} label={e} size="small" color="warning" sx={{ ml: 1 }} />
          ))}
        </Alert>
      )}

      {runResult?.narrated && runResult.narrative_audit && (
        <Alert
          severity={runResult.narrative_audit.coverage >= 0.999 ? 'success' : 'warning'}
          sx={{ mb: 2 }}
        >
          AI 综述数字回查：{runResult.narrative_audit.verified}/{runResult.narrative_audit.checked} 个数字可在事实数据中对账
          {runResult.narrative_audit.unverified.length > 0 &&
            `，${runResult.narrative_audit.unverified.length} 个已标注「未经核实」`}
          。
        </Alert>
      )}

      <Grid container spacing={2} sx={{ mb: 2 }}>
        <Grid item xs={12} md={4}>
          <Card variant="outlined">
            <CardContent>
              <Typography variant="subtitle2" color="text.secondary">最近一次生成</Typography>
              {!lastRun ? (
                <Typography variant="body1" sx={{ mt: 1 }}>还没有生成过</Typography>
              ) : (
                <Stack spacing={1} sx={{ mt: 1 }}>
                  <Typography variant="body1">
                    {lastRun.ran_at} · 第 {lastRun.week_end} 周
                  </Typography>
                  <Chip
                    size="small"
                    color={lastRun.ok ? 'success' : lastRun.has_report ? 'warning' : 'error'}
                    label={
                      lastRun.ok
                        ? '成功'
                        : lastRun.has_report
                          ? `报告已出，${lastRun.errors.length} 个步骤失败`
                          : '失败，未生成报告'
                    }
                  />
                  {lastRun.pool_count != null && (
                    <Typography variant="body2" color="text.secondary">
                      池内 {lastRun.pool_count} 只基金
                      {lastRun.pool_unavailable ? `，${lastRun.pool_unavailable} 只净值不足未计入` : ''}
                    </Typography>
                  )}
                  {lastRun.errors.length > 0 && (
                    <Typography variant="body2" color="text.secondary">
                      {lastRun.errors.join('；')}
                    </Typography>
                  )}
                </Stack>
              )}
            </CardContent>
          </Card>
        </Grid>

        <Grid item xs={12} md={4}>
          <Card variant="outlined">
            <CardContent>
              <Typography variant="subtitle2" color="text.secondary">定时生成</Typography>
              {!cfg ? (
                <Typography variant="body1" sx={{ mt: 1 }}>配置未加载</Typography>
              ) : (
                <Stack spacing={1.5} sx={{ mt: 1 }}>
                  <FormControlLabel
                    control={
                      <Switch
                        checked={cfg.enabled}
                        disabled={saving}
                        onChange={async (_, checked) => {
                          setSaving(true);
                          await updateCfg({ enabled: checked });
                          setSaving(false);
                        }}
                      />
                    }
                    label={`每周六 ${cfg.time} 自动生成`}
                  />
                  <TextField
                    select
                    size="small"
                    label="时间（北京时间）"
                    value={cfg.time}
                    disabled={saving}
                    sx={{ width: 180 }}
                    onChange={async (e) => {
                      setSaving(true);
                      await updateCfg({ time: e.target.value });
                      setSaving(false);
                    }}
                  >
                    {HOURS.map((h) => (
                      <MenuItem key={h} value={`${pad(h)}:00`}>{pad(h)}:00</MenuItem>
                    ))}
                  </TextField>
                  <Typography variant="body2" color="text.secondary">
                    {overview?.job_registered
                      ? `下次运行：${overview.next_run ?? '—'}`
                      : cfg.enabled
                        ? '已开启，任务注册中…'
                        : '已关闭'}
                  </Typography>
                </Stack>
              )}
            </CardContent>
          </Card>
        </Grid>

        <Grid item xs={12} md={4}>
          <Card variant="outlined">
            <CardContent>
              <Typography variant="subtitle2" color="text.secondary">生成内容</Typography>
              {!cfg ? (
                <Typography variant="body1" sx={{ mt: 1 }}>配置未加载</Typography>
              ) : (
                <Stack spacing={0.5} sx={{ mt: 1 }}>
                  {(Object.keys(SWITCH_HINTS) as (keyof typeof SWITCH_HINTS)[]).map((key) => (
                    <FormControlLabel
                      key={key}
                      sx={{ alignItems: 'flex-start', m: 0 }}
                      control={
                        <Switch
                          size="small"
                          checked={cfg[key]}
                          disabled={saving}
                          sx={{ mt: 0.5 }}
                          onChange={async (_, checked) => {
                            setSaving(true);
                            await updateCfg({ [key]: checked });
                            setSaving(false);
                          }}
                        />
                      }
                      label={
                        <Box>
                          <Typography variant="body2">{SWITCH_HINTS[key].label}</Typography>
                          <Typography variant="caption" color="text.secondary">
                            {SWITCH_HINTS[key].hint}
                          </Typography>
                        </Box>
                      }
                    />
                  ))}
                </Stack>
              )}
            </CardContent>
          </Card>
        </Grid>
      </Grid>

      <Card variant="outlined">
        <CardContent sx={{ pb: '16px !important' }}>
          <Box sx={{ display: 'flex', alignItems: 'center', gap: 2, flexWrap: 'wrap', mb: 1.5 }}>
            <TextField
              select
              size="small"
              label="已存报告"
              value={selectedWeek}
              sx={{ minWidth: 200 }}
              onChange={(e) => void openStored(e.target.value)}
              InputLabelProps={{ shrink: true }}
            >
              {reports.length === 0 && <MenuItem value="">暂无</MenuItem>}
              {reports.map((r) => (
                <MenuItem key={r.week_end} value={r.week_end}>
                  第 {r.week_end} 周（{(r.size / 1024).toFixed(0)} KB）
                </MenuItem>
              ))}
            </TextField>
            <Typography variant="body2" color="text.secondary">
              共 {reports.length} 份，保留最近 60 份
            </Typography>
            {selectedWeek && (
              <Button href={storedReportUrl(selectedWeek)} target="_blank" rel="noopener">
                新窗口打开
              </Button>
            )}
            {selectedWeek && !hasCurrentWeek && (
              <Typography variant="body2" color="text.secondary">
                第 {selectedWeek} 周还没有生成过，点「立即生成本周」
              </Typography>
            )}
          </Box>

          {!selectedWeek ? (
            <Box sx={{ py: 8, textAlign: 'center', color: 'text.secondary' }}>
              <Typography variant="body1">
                还没有周报。点右上角「立即生成本周」生成第 {thisWeek} 周的报告。
              </Typography>
              <Typography variant="body2" sx={{ mt: 1 }}>
                会访问约 70 个数据源请求，实测约 3~8 分钟（开着 AI 综述会更久）。
                即使页面关闭，后端也会跑完并存档，之后在这里打开即可。
              </Typography>
            </Box>
          ) : hasCurrentWeek ? (
            <Box
              component="iframe"
              key={`${selectedWeek}-${iframeKey}`}
              src={storedReportUrl(selectedWeek)}
              title={`周报 ${selectedWeek}`}
              sx={{ width: '100%', height: '78vh', border: 0, borderRadius: 1 }}
            />
          ) : (
            <Box sx={{ py: 8, textAlign: 'center', color: 'text.secondary' }}>
              <Typography variant="body1">第 {selectedWeek} 周尚未生成。</Typography>
            </Box>
          )}
        </CardContent>
      </Card>

      <Snackbar
        open={snack.open}
        autoHideDuration={6000}
        onClose={() => setSnack((s) => ({ ...s, open: false }))}
        message={snack.message}
        anchorOrigin={{ vertical: 'bottom', horizontal: 'center' }}
      />
    </Box>
  );
};

export default WeeklyReportPage;
