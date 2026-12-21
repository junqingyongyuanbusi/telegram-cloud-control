/**
 * 私信导出弹窗：
 *  - 支持导出范围切换（已勾选私信 / 当前筛选全部私信 / 右侧单会话快捷导出）；
 *  - 支持 3 种产物：私聊记录汇总 CSV / 私聊对象清单 CSV / 按会话分文件 ZIP；
 *  - 支持「仅导出有 @username」与「消息时间范围（全部 / 近 7 天 / 近 30 天 / 自定义）」；
 *  - 实时统计命中会话数、含 @username 数、已入库消息数，并提示本地 0 消息的用户号私信，
 *    支持一键批量排队同步历史后再导出。
 */
import { useEffect, useMemo, useState, type ReactNode } from 'react';
import {
  Alert,
  Button,
  Checkbox,
  DatePicker,
  Modal,
  Radio,
  Segmented,
  Space,
  Spin,
  Typography,
} from 'antd';
import {
  CloudSyncOutlined,
  DownloadOutlined,
  FileExcelOutlined,
  FileZipOutlined,
  ReloadOutlined,
  UnorderedListOutlined,
} from '@ant-design/icons';
import dayjs, { type Dayjs } from 'dayjs';
import { useTranslation } from 'react-i18next';
import { dialogApi, exportApi } from '../../api/endpoints';
import type {
  DialogOut,
  PrivateDialogExportFilter,
  PrivateDialogExportMode,
  PrivateDialogExportPreview,
} from '../../api/types';
import { downloadBlob } from '../../utils/download';
import { toast } from '../../utils/feedback';
import type { DialogListFilters } from './useDialogList';

type ExportScope = 'selected' | 'filtered';
type TimePreset = 'all' | '7d' | '30d' | 'custom';

export interface PrivateExportModalProps {
  open: boolean;
  onClose: () => void;
  /** 单会话快捷导出（来自右侧聊天头）；传入时锁定导出该私信 */
  singleDialog?: DialogOut | null;
  /** 左栏批量勾选的私信会话 ID */
  selectedIds: string[];
  /** 当前左栏筛选条件 */
  filters: DialogListFilters;
  /** 当前左栏排序方向 */
  sortOrder: 'desc' | 'asc';
  /** 当前筛选条件下命中的私信总数 */
  filteredTotal: number;
}

const { Text } = Typography;

export function PrivateExportModal({
  open,
  onClose,
  singleDialog = null,
  selectedIds,
  filters,
  sortOrder,
  filteredTotal,
}: PrivateExportModalProps) {
  const { t } = useTranslation(['dialogs', 'common']);

  const [scope, setScope] = useState<ExportScope>('filtered');
  const [mode, setMode] = useState<PrivateDialogExportMode>('messages_csv');
  const [onlyWithUsername, setOnlyWithUsername] = useState(false);
  const [timePreset, setTimePreset] = useState<TimePreset>('all');
  const [customRange, setCustomRange] = useState<[Dayjs | null, Dayjs | null] | null>(null);

  const [preview, setPreview] = useState<PrivateDialogExportPreview | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewError, setPreviewError] = useState(false);
  const [refreshTick, setRefreshTick] = useState(0);

  const [exporting, setExporting] = useState(false);
  const [syncing, setSyncing] = useState(false);

  // 打开弹窗时按当前入口重置默认范围与时间预设
  useEffect(() => {
    if (!open) return;
    setScope(selectedIds.length > 0 ? 'selected' : 'filtered');
    setPreviewError(false);
    setRefreshTick((n) => n + 1);
  }, [open, selectedIds.length, singleDialog?.id]);

  const showTimeRange = mode !== 'contacts_csv';

  const resolvedTimeBounds = useMemo(() => {
    if (!showTimeRange || timePreset === 'all') {
      return { from: undefined as string | undefined, to: undefined as string | undefined };
    }
    if (timePreset === '7d') {
      return { from: dayjs().subtract(7, 'day').toISOString(), to: undefined };
    }
    if (timePreset === '30d') {
      return { from: dayjs().subtract(30, 'day').toISOString(), to: undefined };
    }
    return {
      from: customRange?.[0] ? customRange[0].toISOString() : undefined,
      to: customRange?.[1] ? customRange[1].toISOString() : undefined,
    };
  }, [showTimeRange, timePreset, customRange]);

  const filterPayload = useMemo<PrivateDialogExportFilter>(() => {
    const base: PrivateDialogExportFilter = {
      only_with_username: onlyWithUsername || undefined,
      from: resolvedTimeBounds.from,
      to: resolvedTimeBounds.to,
    };
    if (singleDialog) {
      return { ...base, dialog_ids: [singleDialog.id] };
    }
    if (scope === 'selected' && selectedIds.length > 0) {
      return { ...base, dialog_ids: selectedIds };
    }
    return {
      ...base,
      channel: filters.channel || undefined,
      account_id: filters.account_id ?? undefined,
      bot_id: filters.bot_id ?? undefined,
      keyword: filters.keyword.trim() || undefined,
      only_unread: filters.only_unread || undefined,
    };
  }, [singleDialog, scope, selectedIds, filters, onlyWithUsername, resolvedTimeBounds]);

  // 实时加载导出范围统计预览
  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    setPreviewLoading(true);
    setPreviewError(false);
    exportApi
      .privateDialogsPreview(filterPayload, { silent: true, signal: controller.signal })
      .then((res) => {
        if (controller.signal.aborted) return;
        setPreview(res);
        setPreviewError(false);
      })
      .catch(() => {
        if (controller.signal.aborted) return;
        setPreview(null);
        setPreviewError(true);
      })
      .finally(() => {
        if (!controller.signal.aborted) setPreviewLoading(false);
      });
    return () => controller.abort();
  }, [open, filterPayload, refreshTick]);

  const handleExport = async () => {
    setExporting(true);
    try {
      const res = await exportApi.privateDialogs({
        ...filterPayload,
        mode,
        sort: 'last_message_at',
        order: sortOrder,
      });
      downloadBlob(res.blob, res.filename);
      if (res.truncated) {
        toast.warning(
          t('dialogs:exportModal.successTruncated', {
            filename: res.filename,
            count: res.total ?? 50000,
          }),
        );
      } else if (res.total !== null) {
        toast.success(
          t('dialogs:exportModal.successWithCount', {
            filename: res.filename,
            count: res.total,
          }),
        );
      } else {
        toast.success(t('dialogs:exportModal.success', { filename: res.filename }));
      }
      onClose();
    } catch {
      /* client 已统一弹错误提示 */
    } finally {
      setExporting(false);
    }
  };

  const handleBatchSync = async () => {
    const ids = preview?.unsynced_user_dialog_ids ?? [];
    if (!ids.length) return;
    setSyncing(true);
    try {
      const res = await dialogApi.batchSync(ids, 100);
      toast.success(t('dialogs:exportModal.batchSyncDone', { message: res.message }));
    } catch {
      /* client 已统一提示 */
    } finally {
      setSyncing(false);
    }
  };

  const modeCards: Array<{
    value: PrivateDialogExportMode;
    icon: ReactNode;
    title: string;
    desc: string;
  }> = [
    {
      value: 'messages_csv',
      icon: <FileExcelOutlined />,
      title: t('dialogs:exportModal.modeMessagesCsvTitle'),
      desc: t('dialogs:exportModal.modeMessagesCsvDesc'),
    },
    {
      value: 'contacts_csv',
      icon: <UnorderedListOutlined />,
      title: t('dialogs:exportModal.modeContactsCsvTitle'),
      desc: t('dialogs:exportModal.modeContactsCsvDesc'),
    },
    {
      value: 'messages_zip',
      icon: <FileZipOutlined />,
      title: t('dialogs:exportModal.modeMessagesZipTitle'),
      desc: t('dialogs:exportModal.modeMessagesZipDesc'),
    },
  ];

  const singleSummary = singleDialog
    ? t('dialogs:exportModal.singleTargetSummary', {
        peer: singleDialog.title || singleDialog.peer_display || String(singleDialog.tg_chat_id),
        username: singleDialog.username ? ` (@${singleDialog.username.replace(/^@/, '')})` : '',
        owner:
          singleDialog.account_label ||
          (singleDialog.bot_label ? `Bot ${singleDialog.bot_label}` : '—'),
      })
    : '';

  const noMatchedDialogs = !previewLoading && preview !== null && preview.dialog_count === 0;

  return (
    <Modal
      open={open}
      onCancel={onClose}
      title={singleDialog ? t('dialogs:exportModal.singleTitle') : t('dialogs:exportModal.title')}
      width={600}
      destroyOnClose
      footer={
        <Space>
          <Button onClick={onClose} disabled={exporting}>
            {t('dialogs:exportModal.cancel')}
          </Button>
          <Button
            type="primary"
            icon={<DownloadOutlined />}
            loading={exporting}
            disabled={noMatchedDialogs}
            onClick={() => void handleExport()}
          >
            {exporting ? t('dialogs:exportModal.exporting') : t('dialogs:exportModal.confirm')}
          </Button>
        </Space>
      }
    >
      <div className="im-export-modal-body">
        {/* ---------- 1. 导出范围 ---------- */}
        <div className="im-export-section">
          <div className="im-export-section-title">{t('dialogs:exportModal.scopeLabel')}</div>
          {singleDialog ? (
            <div className="im-export-scope-banner">{singleSummary}</div>
          ) : selectedIds.length > 0 ? (
            <Radio.Group
              value={scope}
              onChange={(event) => setScope(event.target.value as ExportScope)}
              style={{ display: 'flex', flexDirection: 'column', gap: 6 }}
            >
              <Radio value="selected">
                {t('dialogs:exportModal.scopeSelected', { count: selectedIds.length })}
              </Radio>
              <Radio value="filtered">
                {t('dialogs:exportModal.scopeFiltered', { count: filteredTotal })}
              </Radio>
            </Radio.Group>
          ) : (
            <div className="im-export-scope-banner">
              {t('dialogs:exportModal.scopeFilteredHint')}
            </div>
          )}
        </div>

        {/* ---------- 2. 导出内容与格式 ---------- */}
        <div className="im-export-section">
          <div className="im-export-section-title">{t('dialogs:exportModal.modeLabel')}</div>
          <div className="im-export-mode-list">
            {modeCards.map((item) => {
              const active = mode === item.value;
              return (
                <div
                  key={item.value}
                  role="radio"
                  aria-checked={active}
                  tabIndex={0}
                  className={['im-export-mode-card', active ? 'is-active' : ''].filter(Boolean).join(' ')}
                  onClick={() => setMode(item.value)}
                  onKeyDown={(event) => {
                    if (event.key === 'Enter' || event.key === ' ') {
                      event.preventDefault();
                      setMode(item.value);
                    }
                  }}
                >
                  <Radio checked={active} style={{ marginTop: 2 }} />
                  <div className="im-export-mode-main">
                    <div className="im-export-mode-title">
                      {item.icon}
                      <span>{item.title}</span>
                    </div>
                    <div className="im-export-mode-desc">{item.desc}</div>
                  </div>
                </div>
              );
            })}
          </div>
        </div>

        {/* ---------- 3. 可选筛选 ---------- */}
        <div className="im-export-section">
          <div className="im-export-section-title">{t('dialogs:exportModal.optionsLabel')}</div>
          {!singleDialog ? (
            <Checkbox
              checked={onlyWithUsername}
              onChange={(event) => setOnlyWithUsername(event.target.checked)}
            >
              {t('dialogs:exportModal.onlyWithUsername')}
            </Checkbox>
          ) : null}

          {showTimeRange ? (
            <div className="im-export-time-row">
              <Text type="secondary" style={{ fontSize: 'var(--tg-font-size-sm)' }}>
                {t('dialogs:exportModal.timeRangeLabel')}
              </Text>
              <Segmented<TimePreset>
                size="small"
                value={timePreset}
                onChange={(val) => setTimePreset(val)}
                options={[
                  { value: 'all', label: t('dialogs:exportModal.timePresetAll') },
                  { value: '7d', label: t('dialogs:exportModal.timePreset7d') },
                  { value: '30d', label: t('dialogs:exportModal.timePreset30d') },
                  { value: 'custom', label: t('dialogs:exportModal.timePresetCustom') },
                ]}
              />
              {timePreset === 'custom' ? (
                <DatePicker.RangePicker
                  size="small"
                  showTime
                  style={{ width: '100%' }}
                  value={customRange}
                  onChange={(values) => setCustomRange(values)}
                />
              ) : null}
            </div>
          ) : null}
        </div>

        {/* ---------- 4. 实时统计预览 ---------- */}
        <div className="im-export-preview">
          <div className="im-export-preview-head">
            <div className="im-export-preview-stats">
              {previewLoading ? (
                <Space size={8}>
                  <Spin size="small" />
                  <Text type="secondary" style={{ fontSize: 'var(--tg-font-size-sm)' }}>
                    {t('dialogs:exportModal.previewLoading')}
                  </Text>
                </Space>
              ) : preview ? (
                <>
                  <div className="im-export-stat">
                    <span className="im-export-stat-label">{t('dialogs:exportModal.previewDialogs')}</span>
                    <span className="im-export-stat-val">{preview.dialog_count}</span>
                  </div>
                  <div className="im-export-stat">
                    <span className="im-export-stat-label">{t('dialogs:exportModal.previewWithUsername')}</span>
                    <span className="im-export-stat-val">{preview.with_username_count}</span>
                  </div>
                  <div className="im-export-stat">
                    <span className="im-export-stat-label">{t('dialogs:exportModal.previewMessages')}</span>
                    <span className="im-export-stat-val">{preview.message_count}</span>
                  </div>
                </>
              ) : previewError ? (
                <Text type="secondary" style={{ fontSize: 'var(--tg-font-size-sm)' }}>
                  {t('dialogs:exportModal.previewError')}
                </Text>
              ) : null}
            </div>
            <Button
              size="small"
              type="text"
              icon={<ReloadOutlined />}
              loading={previewLoading}
              onClick={() => setRefreshTick((n) => n + 1)}
            >
              {t('dialogs:exportModal.previewRefresh')}
            </Button>
          </div>

          {noMatchedDialogs ? (
            <Alert type="warning" showIcon message={t('dialogs:exportModal.emptyDialogsWarning')} />
          ) : null}

          {preview?.truncated ? (
            <Alert type="warning" showIcon message={t('dialogs:exportModal.truncatedWarning')} />
          ) : null}

          {preview && preview.unsynced_user_dialog_count > 0 ? (
            <Alert
              type="info"
              showIcon
              message={t('dialogs:exportModal.unsyncedTitle', {
                count: preview.unsynced_user_dialog_count,
              })}
              description={
                <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                  <span>{t('dialogs:exportModal.unsyncedDesc')}</span>
                  <div>
                    <Button
                      size="small"
                      icon={<CloudSyncOutlined />}
                      loading={syncing}
                      disabled={!preview.unsynced_user_dialog_ids.length}
                      onClick={() => void handleBatchSync()}
                    >
                      {t('dialogs:exportModal.batchSyncBtn', {
                        count: preview.unsynced_user_dialog_ids.length,
                      })}
                    </Button>
                  </div>
                </div>
              }
            />
          ) : null}
        </div>
      </div>
    </Modal>
  );
}
