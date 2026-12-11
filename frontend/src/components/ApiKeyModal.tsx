/**
 * ApiKeyModal —— AI 助手与 CLI 接入弹窗（参考 Postiz Agents 面板设计）。
 *
 * 包含两块：
 *  1. API Key 卡片：默认脱敏模糊只露末 5 位，支持 Reveal / Hide、Copy、Rotate Key（二次确认）；
 *  2. CLI & AI Skills 卡片：支持「Locally / CI & Remote servers」切换、3 步接入命令与一键 Copy All。
 */
import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  Button,
  Modal,
  Popconfirm,
  Segmented,
  Skeleton,
  Space,
  Typography,
} from 'antd';
import {
  CheckOutlined,
  CopyOutlined,
  EyeInvisibleOutlined,
  EyeOutlined,
  KeyOutlined,
  ReloadOutlined,
} from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import { authApi } from '../api/endpoints';
import type { ApiKeyMetaOut } from '../api/types';
import { toast } from '../utils/feedback';
import { formatTime } from '../utils/format';

export interface ApiKeyModalProps {
  open: boolean;
  onClose: () => void;
}

type SetupMode = 'local' | 'remote';

async function copyText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // 降级走 textarea 复制
  }
  try {
    const el = document.createElement('textarea');
    el.value = text;
    el.style.position = 'fixed';
    el.style.opacity = '0';
    document.body.appendChild(el);
    el.select();
    const ok = document.execCommand('copy');
    document.body.removeChild(el);
    return ok;
  } catch {
    return false;
  }
}

export function ApiKeyModal({ open, onClose }: ApiKeyModalProps) {
  const { t } = useTranslation('shell');
  const [loading, setLoading] = useState(false);
  const [revealing, setRevealing] = useState(false);
  const [rotating, setRotating] = useState(false);
  const [meta, setMeta] = useState<ApiKeyMetaOut | null>(null);
  const [plainKey, setPlainKey] = useState<string | null>(null);
  const [revealed, setRevealed] = useState(false);
  const [setupMode, setSetupMode] = useState<SetupMode>('remote');
  const [copiedWhich, setCopiedWhich] = useState<'key' | 'all' | null>(null);

  const loadMeta = useCallback(async () => {
    setLoading(true);
    try {
      const data = await authApi.getApiKey();
      setMeta(data);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (open) {
      void loadMeta();
    } else {
      // 关闭弹窗时清除内存中的明文，确保下次打开仍处于安全脱敏状态
      setRevealed(false);
      setPlainKey(null);
      setCopiedWhich(null);
    }
  }, [open, loadMeta]);

  const ensurePlainKey = useCallback(async (): Promise<string | null> => {
    if (plainKey) return plainKey;
    setRevealing(true);
    try {
      const data = await authApi.revealApiKey();
      setMeta(data);
      setPlainKey(data.api_key);
      return data.api_key;
    } catch {
      return null;
    } finally {
      setRevealing(false);
    }
  }, [plainKey]);

  const handleToggleReveal = async () => {
    if (revealed) {
      setRevealed(false);
      return;
    }
    const key = await ensurePlainKey();
    if (key) setRevealed(true);
  };

  const handleCopyKey = async () => {
    const key = await ensurePlainKey();
    if (!key) return;
    const ok = await copyText(key);
    if (ok) {
      setCopiedWhich('key');
      toast.success(t('apiKeyModal.copiedKey'));
      window.setTimeout(() => setCopiedWhich((cur) => (cur === 'key' ? null : cur)), 2000);
    } else {
      toast.error(t('apiKeyModal.copyFailed'));
    }
  };

  const handleRotateKey = async () => {
    setRotating(true);
    try {
      const res = await authApi.rotateApiKey(true);
      setMeta(res);
      if ('api_key' in res && res.api_key) {
        setPlainKey(res.api_key);
      } else {
        setPlainKey(null);
      }
      toast.success(t('apiKeyModal.rotated'));
    } finally {
      setRotating(false);
    }
  };

  const baseUrl = useMemo(() => {
    const fromServer = (meta?.api_base_url || '').trim().replace(/\/+$/, '');
    if (fromServer && !fromServer.startsWith('http://localhost') && !fromServer.startsWith('http://127.0.0.1')) {
      return fromServer;
    }
    if (typeof window !== 'undefined' && window.location?.origin) {
      return window.location.origin;
    }
    return fromServer || 'https://tgcc.nexory.top';
  }, [meta?.api_base_url]);

  const packageUrl = `${baseUrl}/api/cli/package.tgz`;
  const displayedKeyValue = revealed && plainKey ? plainKey : meta?.masked || 'tgcc_••••••••••••••••••••••••';

  const buildSteps = useCallback(
    (keyText: string) => {
      const step1 = `npm install -g ${packageUrl}`;
      const step2 =
        setupMode === 'remote'
          ? `export TGCC_API_URL="${baseUrl}"\nexport TGCC_API_KEY="${keyText}"`
          : `tgcc auth:login --url "${baseUrl}" --key "${keyText}"`;
      const step3 = 'tgcc skill:install';
      return { step1, step2, step3 };
    },
    [baseUrl, packageUrl, setupMode],
  );

  const visibleSteps = useMemo(() => buildSteps(displayedKeyValue), [buildSteps, displayedKeyValue]);

  const handleCopyAll = async () => {
    const key = await ensurePlainKey();
    if (!key) return;
    const { step1, step2, step3 } = buildSteps(key);
    const full = `${step1}\n\n${step2}\n\n${step3}`;
    const ok = await copyText(full);
    if (ok) {
      setCopiedWhich('all');
      toast.success(t('apiKeyModal.copiedAll'));
      window.setTimeout(() => setCopiedWhich((cur) => (cur === 'all' ? null : cur)), 2000);
    } else {
      toast.error(t('apiKeyModal.copyFailed'));
    }
  };

  const cardStyle: React.CSSProperties = {
    border: '1px solid var(--tg-color-border)',
    borderRadius: 'var(--tg-radius-lg)',
    padding: '18px 20px',
    background: 'var(--tg-color-bg-elevated, var(--tg-color-bg-container))',
  };

  const codeBoxStyle: React.CSSProperties = {
    margin: 0,
    padding: '12px 14px',
    borderRadius: 'var(--tg-radius-md)',
    border: '1px solid var(--tg-color-border)',
    background: 'var(--tg-color-bg-layout)',
    fontFamily: 'var(--tg-font-mono, ui-monospace, SFMono-Regular, Menlo, monospace)',
    fontSize: 13,
    lineHeight: 1.55,
    overflowX: 'auto',
    whiteSpace: 'pre-wrap',
    wordBreak: 'break-all',
  };

  return (
    <Modal
      open={open}
      onCancel={onClose}
      footer={null}
      width={680}
      title={
        <Space size={8}>
          <KeyOutlined />
          <span>{t('apiKeyModal.title')}</span>
        </Space>
      }
    >
      <Space direction="vertical" size={16} style={{ width: '100%' }}>
        <Typography.Paragraph type="secondary" style={{ marginBottom: 0 }}>
          {t('apiKeyModal.subtitle')}
        </Typography.Paragraph>

        {loading && !meta ? (
          <Skeleton active paragraph={{ rows: 6 }} />
        ) : (
          <>
            {/* 区块一：API Key（Reveal / Copy / Rotate Key） */}
            <div style={cardStyle}>
              <Typography.Text strong style={{ fontSize: 15, display: 'block' }}>
                {t('apiKeyModal.keyCardTitle')}
              </Typography.Text>
              <Typography.Text type="secondary" style={{ fontSize: 13, display: 'block', marginTop: 2, marginBottom: 14 }}>
                {t('apiKeyModal.keyCardDesc')}
              </Typography.Text>

              <div
                style={{
                  ...codeBoxStyle,
                  display: 'flex',
                  alignItems: 'center',
                  minHeight: 44,
                  marginBottom: 12,
                }}
              >
                {revealed && plainKey ? (
                  <span style={{ userSelect: 'all' }}>{plainKey}</span>
                ) : (
                  <span style={{ display: 'inline-flex', alignItems: 'center', gap: 2 }}>
                    <span
                      aria-hidden="true"
                      style={{
                        filter: 'blur(4.5px)',
                        userSelect: 'none',
                        opacity: 0.72,
                      }}
                    >
                      tgcc_9f4b2c8e1d7a6053c84e2a1b9d7f0c3a4e6b8d2f
                    </span>
                    <span style={{ fontWeight: 600 }}>{meta?.tail || '•••••'}</span>
                  </span>
                )}
              </div>

              <Space wrap size={8}>
                <Button
                  icon={revealed ? <EyeInvisibleOutlined /> : <EyeOutlined />}
                  loading={revealing}
                  onClick={() => void handleToggleReveal()}
                >
                  {revealed ? t('apiKeyModal.hide') : t('apiKeyModal.reveal')}
                </Button>
                <Button
                  icon={copiedWhich === 'key' ? <CheckOutlined /> : <CopyOutlined />}
                  loading={revealing && copiedWhich === 'key'}
                  onClick={() => void handleCopyKey()}
                >
                  {copiedWhich === 'key' ? t('apiKeyModal.copied') : t('apiKeyModal.copy')}
                </Button>
                <Popconfirm
                  title={t('apiKeyModal.rotateConfirmTitle')}
                  description={t('apiKeyModal.rotateConfirmDesc')}
                  okText={t('apiKeyModal.rotateOk')}
                  cancelText={t('apiKeyModal.cancel')}
                  okButtonProps={{ danger: true }}
                  onConfirm={() => void handleRotateKey()}
                >
                  <Button icon={<ReloadOutlined />} loading={rotating}>
                    {t('apiKeyModal.rotate')}
                  </Button>
                </Popconfirm>
              </Space>

              {meta ? (
                <Typography.Text
                  type="secondary"
                  style={{ display: 'block', fontSize: 12, marginTop: 12 }}
                >
                  {t('apiKeyModal.metaLine', {
                    rotated: formatTime(meta.rotated_at),
                    used: meta.last_used_at ? formatTime(meta.last_used_at) : t('apiKeyModal.neverUsed'),
                  })}
                </Typography.Text>
              ) : null}
            </div>

            {/* 区块二：CLI & AI Skills 三步接入 */}
            <div style={cardStyle}>
              <Typography.Text strong style={{ fontSize: 15, display: 'block' }}>
                {t('apiKeyModal.cliCardTitle')}
              </Typography.Text>
              <Typography.Text type="secondary" style={{ fontSize: 13, display: 'block', marginTop: 2, marginBottom: 14 }}>
                {t('apiKeyModal.cliCardDesc')}
              </Typography.Text>

              <Segmented
                value={setupMode}
                onChange={(val) => setSetupMode(val as SetupMode)}
                options={[
                  { label: t('apiKeyModal.modeLocal'), value: 'local' },
                  { label: t('apiKeyModal.modeRemote'), value: 'remote' },
                ]}
                style={{ marginBottom: 16 }}
              />

              <Space direction="vertical" size={12} style={{ width: '100%' }}>
                <div>
                  <Typography.Text type="secondary" style={{ fontSize: 12, display: 'block', marginBottom: 6 }}>
                    {t('apiKeyModal.step1')}
                  </Typography.Text>
                  <pre style={codeBoxStyle}>{visibleSteps.step1}</pre>
                </div>

                <div>
                  <Typography.Text type="secondary" style={{ fontSize: 12, display: 'block', marginBottom: 6 }}>
                    {setupMode === 'remote' ? t('apiKeyModal.step2Remote') : t('apiKeyModal.step2Local')}
                  </Typography.Text>
                  <pre style={codeBoxStyle}>{visibleSteps.step2}</pre>
                </div>

                <div>
                  <Typography.Text type="secondary" style={{ fontSize: 12, display: 'block', marginBottom: 6 }}>
                    {t('apiKeyModal.step3')}
                  </Typography.Text>
                  <pre style={codeBoxStyle}>{visibleSteps.step3}</pre>
                </div>
              </Space>

              <Space wrap size={8} style={{ marginTop: 14 }}>
                <Button
                  icon={revealed ? <EyeInvisibleOutlined /> : <EyeOutlined />}
                  loading={revealing}
                  onClick={() => void handleToggleReveal()}
                >
                  {revealed ? t('apiKeyModal.hide') : t('apiKeyModal.reveal')}
                </Button>
                <Button
                  icon={copiedWhich === 'all' ? <CheckOutlined /> : <CopyOutlined />}
                  onClick={() => void handleCopyAll()}
                >
                  {copiedWhich === 'all' ? t('apiKeyModal.copied') : t('apiKeyModal.copyAll')}
                </Button>
              </Space>
            </div>
          </>
        )}
      </Space>
    </Modal>
  );
}

export default ApiKeyModal;
