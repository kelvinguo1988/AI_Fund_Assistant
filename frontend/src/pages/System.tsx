/**
 * 系统设置页面 — AI 配置 + 数据源连通性测试
 */
import React, { useState, useEffect } from 'react';
import {
  Autocomplete,
  Box,
  Typography,
  Button,
  Card,
  CardContent,
  LinearProgress,
  Chip,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Paper,
  Alert,
  Snackbar,
  TextField,
  MenuItem,
  Switch,
  FormControlLabel,
  Grid,
  IconButton,
  Tooltip,
  Dialog,
  DialogTitle,
  DialogContent,
  DialogActions,
} from '@mui/material';
import {
  Refresh as RefreshIcon,
  Delete as DeleteIcon,
  Add as AddIcon,
  Upload as UploadIcon,
  CheckCircle,
  Error as ErrorIcon,
  Save as SaveIcon,
} from '@mui/icons-material';
import { systemApi } from '../api/system';
import { errorLogApi, CATEGORY_META, type ErrorLogItem } from '../api/errorLog';
import { conceptMapApi, type ConceptMapProgress } from '../api/fund';
import { aiSkillApi, SKILL_EXAMPLE, type AISkillPayload } from '../api/aiSkill';
import ConfirmDialog from '../components/ConfirmDialog';
import type { AISkill } from '../types';
import type { ConnectivityResult, AIConfigOut, DataSourceHealth, DataSourceCache, CredentialStatus, HithinkTestResult } from '../types';

/** 秒 → 人话时长 */
const fmtSpan = (s: number): string =>
  s < 90 ? `${Math.round(s)} 秒` : s < 5400 ? `${Math.round(s / 60)} 分钟` : `${(s / 3600).toFixed(1)} 小时`;

/**
 * 数据源运行时健康 —— 只读后端进程内的冷却/降级/缓存状态（2026-09-29 审查 P3）
 *
 * 与下方「连通性测试」的分工：连通性测试会真的去请求各个源（有触发风控的代价），
 * 这里零请求。"仪表盘一片空 / 数据不更新"时应先看这里，确认是不是某源正在冷却，
 * 而不是立刻点连通性测试去捅它。
 */
const DataSourceHealthPanel: React.FC = () => {
  const [health, setHealth] = useState<DataSourceHealth | null>(null);
  const [loading, setLoading] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  const load = async () => {
    setLoading(true);
    setErr(null);
    try {
      const res = await systemApi.getDataSourceHealth();
      if (res.data) setHealth(res.data);
      else setErr('后端返回空快照');
    } catch (e: any) {
      setErr(e?.message || '健康快照读取失败');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => { load(); }, []);

  const cacheLabel = (c: DataSourceCache) =>
    `${c.name}：${c.age_seconds == null ? '从未加载' : `${fmtSpan(c.age_seconds)}前`} / 有效 ${fmtSpan(c.ttl_seconds)}`;

  return (
    <Card sx={{ mb: 3 }}>
      <CardContent>
        <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', gap: 1, mb: 1.5 }}>
          <Box>
            <Typography variant="h6">数据源运行时健康</Typography>
            <Typography variant="caption" color="text.secondary">
              后端进程内的冷却 / 熔断 / 缓存新鲜度快照，不发起任何外部请求
              {health ? ` · 生成于 ${health.generated_at}` : ''}
            </Typography>
          </Box>
          <Button size="small" startIcon={<RefreshIcon />} onClick={load} disabled={loading}>
            {loading ? '读取中…' : '刷新'}
          </Button>
        </Box>
        {loading && !health && <LinearProgress sx={{ mb: 1.5 }} />}
        {err && <Alert severity="error" sx={{ mb: 1.5 }}>{err}</Alert>}
        {health && (
          <>
            {/* 数据末点新鲜度（2026-11-21）：最容易被忽略的一类故障——
                缓存"有值"、TTL 也"新鲜"，但数据本身是几天前的。
                温度计停摆 6 天时这里会直接亮红。 */}
            <Typography variant="subtitle2" sx={{ mb: 0.5 }}>数据末点新鲜度</Typography>
            <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 0.5, mb: 1.5 }}>
              {(health.freshness || []).length === 0 && (
                <Chip size="small" color="default" label="无可检查的数据源" />
              )}
              {(health.freshness || []).map((f) => (
                <Tooltip
                  key={f.name}
                  title={
                    f.data_date
                      ? `数据末点 ${f.data_date}，距今天 ${f.lag_days} 天（阈值 ${f.max_lag_days} 天）${f.fail_count ? `；连续失败 ${f.fail_count} 次` : ''}${f.note ? `｜${f.note}` : ''}`
                      : f.note || '尚无数据'
                  }
                >
                  <Chip
                    size="small"
                    color={f.stale ? 'error' : 'success'}
                    label={
                      f.data_date
                        ? `${f.name} ${f.data_date}${f.stale ? `（滞后 ${f.lag_days} 天）` : ''}`
                        : `${f.name} 无数据`
                    }
                  />
                </Tooltip>
              ))}
            </Box>

            {(health.schedule_freshness || []).length > 0 && (
              <>
                <Typography variant="subtitle2" sx={{ mb: 0.5 }}>定时计划</Typography>
                <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 0.5, mb: 1.5 }}>
                  {(health.schedule_freshness || []).map((f) => (
                    <Tooltip
                      key={f.name}
                      title={`上次运行 ${f.last_run_at || '从未'}${f.lag_days != null ? `，距今 ${f.lag_days} 天` : ''}（阈值 ${f.max_lag_days} 天）`}
                    >
                      <Chip
                        size="small"
                        color={f.stale ? 'error' : 'success'}
                        label={
                          f.last_run_at
                            ? `${f.label} ${f.lag_days != null ? `${f.lag_days} 天前` : ''}`
                            : `${f.label} 从未运行`
                        }
                      />
                    </Tooltip>
                  ))}
                </Box>
              </>
            )}

            <Typography variant="subtitle2" sx={{ mb: 0.5 }}>冷却 / 熔断</Typography>
            <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 0.5, mb: 1.5 }}>
              {health.cooldowns.length === 0 && (
                <Chip size="small" color="success" label="无数据源处于冷却" />
              )}
              {health.cooldowns.map((c) => (
                <Tooltip key={c.name} title={c.note}>
                  <Chip size="small" color="error" label={`${c.name} 剩 ${Math.round(c.remaining_seconds)} 秒`} />
                </Tooltip>
              ))}
            </Box>

            {health.scheduler.tripped_today.length > 0 && (
              <>
                <Typography variant="subtitle2" sx={{ mb: 0.5 }}>调度器当日熔断</Typography>
                <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 0.5, mb: 1.5 }}>
                  {health.scheduler.tripped_today.map((t) => (
                    <Chip
                      key={t.schedule_id} size="small" color="warning"
                      label={`计划 #${t.schedule_id} 当日已连续失败 ${t.consecutive_failures} 次（达 ${health.scheduler.daily_fail_limit} 次当日不再重跑）`}
                    />
                  ))}
                </Box>
              </>
            )}

            <Typography variant="subtitle2" sx={{ mb: 0.5 }}>缓存新鲜度</Typography>
            <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 0.5 }}>
              {health.caches.map((c) => (
                <Chip
                  key={c.name} size="small" variant="outlined"
                  color={c.stale ? 'default' : 'success'}
                  label={cacheLabel(c)}
                />
              ))}
            </Box>
          </>
        )}
      </CardContent>
    </Card>
  );
};

/** 待确认的破坏性操作（清空/删除）：项目内其余页面（基金池/排程/因子/推送）
 *  统一用 ConfirmDialog，这几处仍是 window.confirm —— 原生阻塞弹窗、与整体 UI 不一致。 */
interface PendingConfirm {
  title: string;
  message: string;
  run: () => Promise<void>;
}

const SystemPage: React.FC = () => {
  const [testing, setTesting] = useState(false);
  const [result, setResult] = useState<ConnectivityResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [pending, setPending] = useState<PendingConfirm | null>(null);

  // AI 配置状态
  const [aiConfig, setAiConfig] = useState<AIConfigOut | null>(null);
  const [aiLoading, setAiLoading] = useState(false);
  const [aiSaving, setAiSaving] = useState(false);
  // AI 凭证过期预警（2026-12-13）
  const [credStatus, setCredStatus] = useState<CredentialStatus | null>(null);
  const [selectedPreset, setSelectedPreset] = useState('');
  const [aiModel, setAiModel] = useState('');
  const [aiApiKey, setAiApiKey] = useState('');
  const [aiBaseUrl, setAiBaseUrl] = useState('');
  const [aiEnabled, setAiEnabled] = useState(true);
  const [aiModelId, setAiModelId] = useState('');

  // 功能开关状态
  const [etfHintsOn, setEtfHintsOn] = useState(true);
  const [otcHintsOn, setOtcHintsOn] = useState(true);

  // 同花顺金融数据（2026-12-19）：Key 页面填写、存 system_config，读取只回布尔
  const [hithinkKey, setHithinkKey] = useState('');
  const [hithinkKeySet, setHithinkKeySet] = useState(false);
  const [hithinkSaving, setHithinkSaving] = useState(false);
  const [hithinkTesting, setHithinkTesting] = useState(false);
  const [hithinkResult, setHithinkResult] = useState<HithinkTestResult | null>(null);

  const saveHithinkKey = async () => {
    // 空串在后端语义是「清除」。输入框为空时点保存不能当成删除 —— 与输入框下方的
    // 「留空 = 不改」一致，删除只走「清除」按钮（否则手滑一下就丢 Key）
    const value = hithinkKey.trim();
    if (!value) {
      setNotice(hithinkKeySet
        ? '输入框为空，Key 未改动；要删除请点「清除」'
        : '请先粘贴同花顺 API Key');
      return;
    }
    setHithinkSaving(true);
    try {
      const res = await systemApi.updateConfig({ hithink_api_key: value });
      if (res.data) {
        setAiConfig(res.data);
        setHithinkKeySet(!!res.data.hithink_key_set);
        setHithinkKey('');
        setHithinkResult(null);
        setNotice('同花顺 Key 已保存');
      }
      setError(null);
    } catch (err: any) {
      setError(err?.response?.data?.detail || err?.message || '保存同花顺 Key 失败');
    } finally {
      setHithinkSaving(false);
    }
  };

  const testHithink = async () => {
    setHithinkTesting(true);
    try {
      const res = await systemApi.testHithink();
      setHithinkResult(res.data || null);
      setError(null);
    } catch (err: any) {
      setError(err?.response?.data?.detail || err?.message || '测试连接失败');
    } finally {
      setHithinkTesting(false);
    }
  };

  const saveFlags = async (patch: { etf_hints_enabled?: boolean; otc_hints_enabled?: boolean }) => {
    try {
      const res = await systemApi.updateFeatureFlags(patch);
      if (res.data) {
        setEtfHintsOn(res.data.etf_hints_enabled);
        setOtcHintsOn(res.data.otc_hints_enabled);
      }
      setError(null);
    } catch (err: any) {
      setError(err?.message || '保存开关失败');
    }
  };

  // 概念映射状态
  const [cmProgress, setCmProgress] = useState<ConceptMapProgress | null>(null);
  const [cmFetching, setCmFetching] = useState(false);

  const loadCmProgress = async () => {
    try {
      const res = await conceptMapApi.progress();
      setCmProgress(res.data || null);
    } catch { /* 静默 */ }
  };

  const fetchCmBatch = async () => {
    setCmFetching(true);
    try {
      await conceptMapApi.fetchBatch();
      await loadCmProgress();
      setError(null);
    } catch (err: any) {
      setError(err?.message || '概念抓取失败');
    } finally {
      setCmFetching(false);
    }
  };

  // 错误日志状态
  const [errLogs, setErrLogs] = useState<ErrorLogItem[]>([]);
  const [errCategory, setErrCategory] = useState<string>('');
  const [errLoading, setErrLoading] = useState(false);

  const loadErrLogs = async (category = errCategory) => {
    setErrLoading(true);
    try {
      const res = await errorLogApi.list(200, category || undefined);
      setErrLogs(res.data || []);
    } catch {
      setErrLogs([]);
    } finally {
      setErrLoading(false);
    }
  };

  useEffect(() => {
    loadCmProgress();
    loadErrLogs();
    systemApi.getFeatureFlags()
      .then((r) => {
        if (r.data) {
          setEtfHintsOn(r.data.etf_hints_enabled);
          setOtcHintsOn(r.data.otc_hints_enabled);
        }
      })
      .catch(() => { /* 开关加载失败保持默认 */ });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // AI Skills 状态
  const [skills, setSkills] = useState<AISkill[]>([]);
  const [skillsLoading, setSkillsLoading] = useState(false);
  const [skillDialogOpen, setSkillDialogOpen] = useState(false);
  const [skillJson, setSkillJson] = useState('');
  const [skillSaving, setSkillSaving] = useState(false);

  // 加载 AI 配置
  useEffect(() => {
    setAiLoading(true);
    systemApi.getConfig()
      .then((res) => {
        const cfg = res.data;
        if (cfg) {
          setAiConfig(cfg);
          setAiEnabled(cfg.ai_enabled);
          setAiModel(cfg.ai_model);
          setAiBaseUrl(cfg.ai_base_url);
          setAiModelId(cfg.ai_model_id || '');
          setHithinkKeySet(!!cfg.hithink_key_set);
          // 凭证过期状态（失败静默，不影响主配置）
          systemApi.getCredentialStatus()
            .then((cs) => setCredStatus(cs.data || null))
            .catch(() => {});
          // 匹配预设
          const matched = cfg.presets?.find((p) => p.key === cfg.ai_model);
          if (matched) setSelectedPreset(matched.key);
        }
      })
      .catch(() => setError('加载 AI 配置失败'))
      .finally(() => setAiLoading(false));
  }, []);

  // 加载 Skill 列表
  const loadSkills = async () => {
    setSkillsLoading(true);
    try {
      const res = await aiSkillApi.list();
      setSkills(res.data || []);
    } catch {
      // 静默（Skill 区块失败不影响主配置）
    } finally {
      setSkillsLoading(false);
    }
  };

  useEffect(() => {
    loadSkills();
  }, []);

  // 选择预设模型时自动填充
  const handlePresetChange = (key: string) => {
    setSelectedPreset(key);
    const preset = aiConfig?.presets?.find((p) => p.key === key);
    if (preset) {
      // ai_model 存的是**预设 key**（后端据此选 Provider），不是模型 ID；
      // 模型 ID 走 ai_model_id。旧代码把 model_name 写进 ai_model，
      // 会让后端按 Provider 名找不到实现。
      setAiModel(preset.key);
      setAiBaseUrl(preset.base_url);
      setAiModelId(preset.model_name);
    }
  };

  // 当前预设可选的模型清单（空 = 自由输入）
  const currentModelChoices =
    aiConfig?.presets?.find((p) => p.key === selectedPreset)?.model_choices ?? [];

  // 保存 AI 配置
  const handleSaveAI = async () => {
    setAiSaving(true);
    try {
      const res = await systemApi.updateConfig({
        ai_enabled: aiEnabled,
        ai_model: aiModel,
        ai_api_key: aiApiKey || undefined,
        ai_base_url: aiBaseUrl,
        ai_model_id: aiModelId || '',
      });
      if (res.data) {
        setAiConfig(res.data);
        setError(null);
      }
    } catch (err: any) {
      setError(err?.response?.data?.detail || err?.message || '保存 AI 配置失败');
    } finally {
      setAiSaving(false);
    }
  };

  const runTest = async () => {
    setTesting(true);
    setError(null);
    try {
      const res = await systemApi.testConnectivity();
      if (res.data) {
        setResult(res.data);
      } else {
        setError('服务器返回了空数据');
      }
    } catch (err: any) {
      setError(err?.response?.data?.detail || err?.message || '连通性测试失败');
      setResult(null);
    } finally {
      setTesting(false);
    }
  };

  return (
    <Box sx={{ p: 3 }}>
      <Typography variant="h5" sx={{ mb: 3 }}>系统设置</Typography>

      {/* ── AI 凭证过期预警横幅（2026-12-13）── */}
      {credStatus && (credStatus.status === 'expired' || credStatus.status === 'warning') && (
        <Alert
          severity={credStatus.status === 'expired' ? 'error' : 'warning'}
          sx={{ mb: 3 }}
          action={
            <Button
              color="inherit"
              size="small"
              onClick={() => {
                // 滚动到 AI 配置卡片（凭证就在那里改）
                document.getElementById('ai-config-card')?.scrollIntoView({ behavior: 'smooth' });
              }}
            >
              去配置
            </Button>
          }
        >
          <strong>
            AI 模型凭证{credStatus.status === 'expired' ? '已过期' : '即将过期'}
          </strong>
          （通道 {credStatus.channel}）：
          {credStatus.message}
          {credStatus.expires_at && <>，到期时间 {new Date(credStatus.expires_at).toLocaleString('zh-CN')}</>}
          <br />
          <Typography variant="body2" component="span">
            周报 AI 综述及其它 AI 点评会受影响。请重新登录对应账号后，把凭证 JSON
            粘贴到下方「API Key」位置。系统每天 08:30 自动检查，剩余 ≤{credStatus.warn_days} 天时还会推送飞书提醒。
          </Typography>
        </Alert>
      )}

      {/* ── AI 配置卡片 ── */}
      <Card id="ai-config-card" sx={{ mb: 3 }}>
        <CardContent>
          <Typography variant="h6" sx={{ mb: 2 }}>AI 模型配置</Typography>

          {aiLoading && <LinearProgress sx={{ mb: 2 }} />}

          <Box sx={{ mb: 2 }}>
            <FormControlLabel
              control={
                <Switch
                  checked={aiEnabled}
                  onChange={(e) => setAiEnabled(e.target.checked)}
                  color="primary"
                />
              }
              label={aiEnabled ? 'AI 功能已启用' : 'AI 功能已停用'}
            />
          </Box>

          <Grid container spacing={2} sx={{ mb: 2 }}>
            <Grid item xs={12} sm={6} md={3}>
              <TextField
                select
                label="模型供应商"
                value={selectedPreset}
                onChange={(e) => handlePresetChange(e.target.value)}
                fullWidth
                size="small"
              >
                {aiConfig?.presets?.map((p) => (
                  <MenuItem key={p.key} value={p.key}>
                    {p.label}
                  </MenuItem>
                ))}
                <MenuItem value="">自定义</MenuItem>
              </TextField>
            </Grid>
            <Grid item xs={12} sm={6} md={3}>
              <TextField
                label="模型名称"
                value={aiModel}
                onChange={(e) => setAiModel(e.target.value)}
                placeholder="预设名，如 deepseek / glm"
                fullWidth
                size="small"
              />
            </Grid>
            <Grid item xs={12} sm={6} md={3}>
              <TextField
                label="API Key"
                type="password"
                value={aiApiKey}
                onChange={(e) => setAiApiKey(e.target.value)}
                placeholder={
                  selectedPreset === 'zen-free'
                    ? '无需填写（使用公开凭证）'
                    : selectedPreset.startsWith('workbuddy')
                      ? '填 WorkBuddy 的 refresh token'
                      : '留空表示不修改'
                }
                fullWidth
                size="small"
                helperText={
                  selectedPreset === 'zen-free'
                    ? 'OpenCode 免费模型用公开凭证，不需要 Key'
                    : selectedPreset.startsWith('workbuddy')
                      ? 'access token 由后端自动换取与续期，只需 refresh token'
                      : undefined
                }
              />
            </Grid>
            <Grid item xs={12} sm={6} md={3}>
              {/* 可下拉选、也可手填（combo box）。2026-11-07 审查：原实现
                  有清单就变**纯下拉**，而清单是刻意不穷尽的（如 magpie 的
                  模型随 provider 变化），用户就填不进未列出的模型 ID 了。 */}
              <Autocomplete
                freeSolo
                options={currentModelChoices}
                value={aiModelId}
                onInputChange={(_, v) => setAiModelId(v)}
                renderInput={(params) => (
                  <TextField
                    {...params}
                    label="模型 ID 覆盖（可选）"
                    placeholder="如 deepseek-v4-pro / glm-4-plus，空=用预设默认"
                    fullWidth
                    size="small"
                    helperText={
                      currentModelChoices.length > 0
                        ? `可从 ${currentModelChoices.length} 个建议里选，也可直接输入`
                        : '留空用供应商默认；须填端点接受的 API 名（DeepSeek 当前为 deepseek-flash / deepseek-v4-pro，官网宣传名会报 400）'
                    }
                  />
                )}
              />
            </Grid>
            <Grid item xs={12} sm={6} md={3}>
              <TextField
                label="Base URL"
                value={aiBaseUrl}
                onChange={(e) => setAiBaseUrl(e.target.value)}
                placeholder="https://api.example.com/v1"
                fullWidth
                size="small"
              />
            </Grid>
          </Grid>

          <Button
            variant="contained"
            startIcon={aiSaving ? <LinearProgress sx={{ width: 18 }} /> : <SaveIcon />}
            onClick={handleSaveAI}
            disabled={aiSaving || aiLoading}
          >
            {aiSaving ? '保存中...' : '保存配置'}
          </Button>
        </CardContent>
      </Card>

      {/* ── 数据源 · 同花顺金融数据（2026-12-19）── */}
      <Card sx={{ mb: 3 }}>
        <CardContent>
          <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, mb: 1 }}>
            <Typography variant="h6">数据源 · 同花顺金融数据</Typography>
            <Chip
              size="small"
              color={hithinkKeySet ? 'success' : 'default'}
              label={hithinkKeySet ? '已配置' : '未配置'}
            />
          </Box>
          <Typography variant="body2" color="text.secondary" sx={{ mb: 1.5 }}>
            用于龙虎榜机构与游资观察、全市场趋势研究。Key 只发往 fuyao.aicubes.cn，
            保存后不再回显；未配置时相关功能自动停用，不影响其他数据源。
          </Typography>
          <Grid container spacing={2} alignItems="flex-start">
            <Grid item xs={12} sm={6} md={4}>
              <TextField
                label="同花顺 API Key"
                type="password"
                value={hithinkKey}
                onChange={(e) => setHithinkKey(e.target.value)}
                placeholder={hithinkKeySet ? '已配置，留空表示不修改' : '粘贴 API Key'}
                fullWidth
                size="small"
                helperText="留空保存 = 不改；清空后点「清除」可删除"
              />
            </Grid>
            <Grid item xs={12} sm={6} md={8}>
              <Box sx={{ display: 'flex', gap: 1, flexWrap: 'wrap', alignItems: 'center' }}>
                <Button
                  variant="contained"
                  size="small"
                  disabled={hithinkSaving}
                  onClick={saveHithinkKey}
                >
                  {hithinkSaving ? '保存中…' : '保存 Key'}
                </Button>
                <Button
                  variant="outlined"
                  size="small"
                  disabled={hithinkTesting || !hithinkKeySet}
                  onClick={testHithink}
                >
                  {hithinkTesting ? '测试中…' : '测试连接'}
                </Button>
                <Button
                  size="small"
                  color="inherit"
                  disabled={hithinkSaving || !hithinkKeySet}
                  onClick={async () => {
                    setHithinkSaving(true);
                    try {
                      const res = await systemApi.updateConfig({ hithink_api_key: '' });
                      if (res.data) {
                        setAiConfig(res.data);
                        setHithinkKeySet(!!res.data.hithink_key_set);
                      }
                      setHithinkKey('');
                      setHithinkResult(null);
                      setNotice('同花顺 Key 已清除');
                      setError(null);
                    } catch (err: any) {
                      setError(err?.response?.data?.detail || err?.message || '清除同花顺 Key 失败');
                    } finally {
                      setHithinkSaving(false);
                    }
                  }}
                >
                  清除
                </Button>
              </Box>
              {hithinkResult && (
                <Alert
                  severity={hithinkResult.ok ? 'success' : 'error'}
                  sx={{ mt: 1.5 }}
                >
                  {hithinkResult.ok
                    ? `连接成功 · ${hithinkResult.latency_ms ?? '-'} ms · request_id ${hithinkResult.request_id || '-'}`
                    : `连接失败 · code=${hithinkResult.code ?? '-'} · ${hithinkResult.message || '未知原因'}`}
                </Alert>
              )}
            </Grid>
          </Grid>
        </CardContent>
      </Card>

      {/* ── 提示功能开关 ── */}
      <Card sx={{ mb: 3 }}>
        <CardContent>
          <Typography variant="h6" sx={{ mb: 1 }}>提示功能开关</Typography>
          <Typography variant="body2" color="text.secondary" sx={{ mb: 1.5 }}>
            关闭后对应模块不再生成提示且不再发起其数据源请求（省资源）；关闭立即生效。
          </Typography>
          <FormControlLabel
            control={
              <Switch
                checked={etfHintsOn}
                onChange={async (e) => {
                  setEtfHintsOn(e.target.checked);
                  await saveFlags({ etf_hints_enabled: e.target.checked });
                }}
              />
            }
            label={etfHintsOn ? '场内提示与扫描：已开启（ETF 溢价/流动性/量价提示 + 潜力 ETF 扫描）' : '场内提示与扫描：已关闭'}
            sx={{ display: 'block', mb: 1 }}
          />
          <FormControlLabel
            control={
              <Switch
                checked={otcHintsOn}
                onChange={async (e) => {
                  setOtcHintsOn(e.target.checked);
                  await saveFlags({ otc_hints_enabled: e.target.checked });
                }}
              />
            }
            label={otcHintsOn ? '场外提示与高低估：已开启（申购状态/费率/高低估区间/15 点择时）' : '场外提示与高低估：已关闭'}
            sx={{ display: 'block' }}
          />
        </CardContent>
      </Card>

      {/* ── 概念板块映射（THS 渐进获取）── */}
      <Card sx={{ mb: 3 }}>
        <CardContent>
          <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', mb: 1, flexWrap: 'wrap', gap: 1 }}>
            <Typography variant="h6">概念板块映射</Typography>
            <Button
              size="small" variant="contained"
              disabled={cmFetching}
              onClick={fetchCmBatch}
            >
              {cmFetching ? '抓取中…' : '抓取一批（20 个板块）'}
            </Button>
            <Button size="small" onClick={async () => {
              try { await conceptMapApi.export(); } catch (err: any) {
                setError(err?.message || '导出失败');
              }
            }}>
              导出映射
            </Button>
            <Button size="small" color="error" onClick={() => setPending({
              title: '清空概念板块映射',
              message: '清空全部概念映射？（建议先导出备份）',
              run: async () => {
                try {
                  await conceptMapApi.clear();
                  await loadCmProgress();
                } catch (err: any) {
                  setError(err?.message || '清空失败');
                }
              },
            })}>
              清空
            </Button>
          </Box>
          <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
            同花顺概念板块成分映射（基金副标签的真概念来源）。渐进获取：每轮抓 20 个最久未更新的板块（防封禁），
            也可启动时自动导入种子数据。映射越多，副标签的概念覆盖越全。
          </Typography>
          {cmProgress && (
            <Box sx={{ display: 'flex', gap: 3, flexWrap: 'wrap' }}>
              <Typography variant="body2">
                已映射概念：<strong>{cmProgress.concepts_mapped}</strong> / {cmProgress.concepts_total}
              </Typography>
              <Typography variant="body2">
                已映射股票：<strong>{cmProgress.stocks_mapped}</strong>
              </Typography>
              <Typography variant="body2" color="text.secondary">
                最近更新: {cmProgress.latest_update ?? '—'}
              </Typography>
            </Box>
          )}
        </CardContent>
      </Card>

      {/* ── 错误日志 ── */}
      <Card sx={{ mb: 3 }}>
        <CardContent>
          <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', mb: 1, flexWrap: 'wrap', gap: 1 }}>
            <Typography variant="h6">错误日志</Typography>
            <Box sx={{ display: 'flex', gap: 1, alignItems: 'center', flexWrap: 'wrap' }}>
              <TextField
                select size="small" label="分类" sx={{ minWidth: 120 }}
                value={errCategory}
                onChange={(e) => { setErrCategory(e.target.value); loadErrLogs(e.target.value); }}
              >
                <MenuItem value="">全部</MenuItem>
                {Object.entries(CATEGORY_META).map(([k, v]) => (
                  <MenuItem key={k} value={k}>{v.label}</MenuItem>
                ))}
              </TextField>
              <Button size="small" onClick={() => loadErrLogs()}>刷新</Button>
              <Button size="small" variant="contained" onClick={async () => {
                try { await errorLogApi.download(); } catch (err: any) {
                  setError(err?.message || '下载失败');
                }
              }}>
                下载日志
              </Button>
              <Button size="small" color="error" onClick={() => setPending({
                title: '清空错误日志',
                message: '清空全部错误日志？',
                run: async () => {
                  try {
                    await errorLogApi.clear();
                    loadErrLogs();
                  } catch (err: any) {
                    setError(err?.message || '清空失败');
                  }
                },
              })}>
                清空
              </Button>
            </Box>
          </Box>
          <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
            系统功能报错自动记录（最多保留 2000 条）。<strong style={{ color: '#d32f2f' }}>限流/封禁</strong>类错误标识数据源被限制，
            可据此排查是哪个模块触发限制；右上角铃铛会实时告警。
          </Typography>
          {errLoading && <LinearProgress sx={{ mb: 1 }} />}
          <TableContainer component={Paper} variant="outlined" sx={{ maxHeight: 400 }}>
            <Table size="small" stickyHeader>
              <TableHead>
                <TableRow>
                  <TableCell sx={{ width: 150 }}>时间</TableCell>
                  <TableCell sx={{ width: 90 }}>分类</TableCell>
                  <TableCell sx={{ width: 130 }}>模块</TableCell>
                  <TableCell>消息</TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {errLogs.map((it) => {
                  const meta = CATEGORY_META[it.category] || CATEGORY_META.other;
                  return (
                    <TableRow key={it.id} hover>
                      <TableCell>{it.ts}</TableCell>
                      <TableCell>
                        <Chip size="small" label={meta.label} color={meta.color}
                          sx={{ height: 20, fontSize: '0.7rem' }} />
                      </TableCell>
                      <TableCell>{it.module}</TableCell>
                      <TableCell sx={{ fontSize: '0.78rem' }}>
                        {it.message}
                        {it.detail && (
                          <Typography variant="caption" color="text.secondary" sx={{ display: 'block' }}>
                            {it.detail.length > 80 ? it.detail.slice(0, 80) + '…' : it.detail}
                          </Typography>
                        )}
                      </TableCell>
                    </TableRow>
                  );
                })}
                {errLogs.length === 0 && !errLoading && (
                  <TableRow>
                    <TableCell colSpan={4} align="center">暂无错误记录 — 系统运行正常</TableCell>
                  </TableRow>
                )}
              </TableBody>
            </Table>
          </TableContainer>
        </CardContent>
      </Card>

      {/* ── AI Skills 分析技能管理 ── */}
      <Card sx={{ mb: 3 }}>
        <CardContent>
          <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', mb: 1 }}>
            <Typography variant="h6">AI 分析技能（Skill）</Typography>
            <Box>
              <Button
                size="small"
                startIcon={<UploadIcon />}
                onClick={() => { setSkillJson(''); setSkillDialogOpen(true); }}
                sx={{ mr: 1 }}
              >
                导入 JSON
              </Button>
              <Button
                size="small"
                startIcon={<AddIcon />}
                onClick={() => { setSkillJson(SKILL_EXAMPLE); setSkillDialogOpen(true); }}
              >
                新建（填入示例）
              </Button>
            </Box>
          </Box>
          <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
            启用的 Skill 会注入 AI 对话的系统提示词，占位符 {'{{fund_pool}}'} / {'{{market_regime}}'} / {'{{fund:<id>}}'} 自动渲染数据上下文。
            另填 tool_spec（JSON：{'{"description": "...", "parameters": {...}}'}）即注册为 Agent 可调用工具（skill-&#123;id&#125;，按需拉取本技能指导，不再全量注入）。
          </Typography>
          {skillsLoading && <LinearProgress sx={{ mb: 2 }} />}
          <TableContainer component={Paper} variant="outlined">
            <Table size="small">
              <TableHead>
                <TableRow>
                  <TableCell>名称</TableCell>
                  <TableCell>描述</TableCell>
                  <TableCell>状态</TableCell>
                  <TableCell align="right">操作</TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {skills.map((sk) => (
                  <TableRow key={sk.id}>
                    <TableCell>
                      {sk.name}
                      {sk.tool_spec?.trim() && (
                        <Chip size="small" label={`工具化 skill_${sk.id}`} color="secondary" variant="outlined" sx={{ ml: 1 }} />
                      )}
                    </TableCell>
                    <TableCell sx={{ maxWidth: 380, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                      {sk.description || '-'}
                    </TableCell>
                    <TableCell>
                      <Switch
                        checked={sk.enabled}
                        onChange={async (e) => {
                          try {
                            const res = await aiSkillApi.toggle(sk.id, e.target.checked);
                            setSkills((prev) => prev.map((x) => (x.id === sk.id && res.data ? res.data : x)));
                          } catch (err: any) {
                            setError(err?.message || '切换失败');
                          }
                        }}
                        size="small"
                      />
                    </TableCell>
                    <TableCell align="right">
                      <IconButton
                        size="small"
                        aria-label={`删除 Skill ${sk.name}`}
                        onClick={() => setPending({
                          title: '删除 Skill',
                          message: `确认删除 Skill「${sk.name}」？`,
                          run: async () => {
                            try {
                              await aiSkillApi.remove(sk.id);
                              setSkills((prev) => prev.filter((x) => x.id !== sk.id));
                            } catch (err: any) {
                              setError(err?.message || '删除失败');
                            }
                          },
                        })}
                      >
                        <DeleteIcon fontSize="small" />
                      </IconButton>
                    </TableCell>
                  </TableRow>
                ))}
                {skills.length === 0 && !skillsLoading && (
                  <TableRow>
                    <TableCell colSpan={4} align="center">
                      暂无 Skill — 点击「新建（填入示例）」快速创建，或导入 JSON
                    </TableCell>
                  </TableRow>
                )}
              </TableBody>
            </Table>
          </TableContainer>
        </CardContent>
      </Card>

      {/* ── Skill 新建/导入对话框 ── */}
      <Dialog open={skillDialogOpen} onClose={() => setSkillDialogOpen(false)} maxWidth="md" fullWidth>
        <DialogTitle>导入 / 新建 AI Skill</DialogTitle>
        <DialogContent>
          <Typography variant="body2" color="text.secondary" sx={{ mt: 1, mb: 1 }}>
            粘贴 JSON 数组（按名称 upsert：已存在则更新，不存在则创建）。占位符支持 {'{{fund_pool}}'} / {'{{market_regime}}'} / {'{{fund:<id>}}'}。
          </Typography>
          <TextField
            label="Skill JSON"
            value={skillJson}
            onChange={(e) => setSkillJson(e.target.value)}
            multiline
            rows={14}
            fullWidth
            sx={{ fontFamily: 'monospace' }}
            InputProps={{ style: { fontFamily: 'monospace', fontSize: 13 } }}
          />
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setSkillJson(SKILL_EXAMPLE)}>填入示例</Button>
          <Button onClick={() => setSkillDialogOpen(false)}>取消</Button>
          <Button
            variant="contained"
            disabled={skillSaving}
            onClick={async () => {
              setSkillSaving(true);
              try {
                const parsed = JSON.parse(skillJson);
                const items: AISkillPayload[] = Array.isArray(parsed) ? parsed : [parsed];
                const res = await aiSkillApi.import(items);
                const r = res.data!;
                setError(null);
                setSkillDialogOpen(false);
                await loadSkills();
                setNotice(`导入完成：新建 ${r.created}，更新 ${r.updated}${r.errors.length ? '，错误 ' + r.errors.length : ''}`);
              } catch (err: any) {
                setError(err?.response?.data?.detail || err?.message || '导入失败（JSON 格式错误？）');
              } finally {
                setSkillSaving(false);
              }
            }}
          >
            导入
          </Button>
        </DialogActions>
      </Dialog>

      <DataSourceHealthPanel />

      {/* ── 连通性测试 ── */}
      <Card sx={{ mb: 3 }}>
        <CardContent>
          <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', mb: 2 }}>
            <Typography variant="h6">数据源连通性测试</Typography>
            <Button
              variant="contained"
              startIcon={<RefreshIcon />}
              onClick={runTest}
              disabled={testing}
            >
              {testing ? '测试中...' : '开始测试'}
            </Button>
          </Box>

          {testing && <LinearProgress sx={{ mb: 2 }} />}

          {result && (
            <>
              <Alert
                severity={result.status === 'ok' ? 'success' : result.status === 'partial' ? 'warning' : 'error'}
                sx={{ mb: 2 }}
              >
                测试完成：{result.summary.reachable}/{result.summary.total} 项可达
                {result.summary.unreachable > 0 && `，${result.summary.unreachable} 项不可达`}
              </Alert>

              <TableContainer component={Paper} variant="outlined">
                <Table size="small">
                  <TableHead>
                    <TableRow>
                      <TableCell>数据源</TableCell>
                      <TableCell>状态</TableCell>
                      <TableCell>延迟</TableCell>
                      <TableCell>错误信息</TableCell>
                    </TableRow>
                  </TableHead>
                  <TableBody>
                    {result.results.length === 0 && (
                      <TableRow>
                        <TableCell colSpan={4} align="center">暂无数据源配置</TableCell>
                      </TableRow>
                    )}
                    {result.results.map((item) => (
                      <TableRow key={item.name}>
                        <TableCell>{item.name}</TableCell>
                        <TableCell>
                          <Chip
                            size="small"
                            icon={item.reachable ? <CheckCircle /> : <ErrorIcon />}
                            label={item.reachable ? '可达' : '不可达'}
                            color={item.reachable ? 'success' : 'error'}
                          />
                        </TableCell>
                        <TableCell>
                          {item.latency_ms != null ? `${item.latency_ms} ms` : '-'}
                        </TableCell>
                        <TableCell sx={{ color: item.error ? 'error.main' : 'text.secondary' }}>
                          {item.error || '-'}
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </TableContainer>
            </>
          )}

          {!result && !testing && (
            <Typography variant="body2" color="text.secondary">
              点击"开始测试"检测各数据源的网络连通状态
            </Typography>
          )}
        </CardContent>
      </Card>

      <ConfirmDialog
        open={!!pending}
        title={pending?.title ?? ''}
        message={pending?.message ?? ''}
        confirmLabel="确认"
        confirmColor="error"
        onConfirm={() => {
          const run = pending?.run;
          setPending(null);
          run?.();
        }}
        onCancel={() => setPending(null)}
      />

      <Snackbar open={!!notice} autoHideDuration={5000} onClose={() => setNotice(null)} anchorOrigin={{ vertical: 'bottom', horizontal: 'center' }}>
        <Alert severity="success" onClose={() => setNotice(null)}>{notice}</Alert>
      </Snackbar>
      <Snackbar open={!!error} autoHideDuration={5000} onClose={() => setError(null)}>
        <Alert severity="error" onClose={() => setError(null)}>{error}</Alert>
      </Snackbar>
    </Box>
  );
};

export default SystemPage;
