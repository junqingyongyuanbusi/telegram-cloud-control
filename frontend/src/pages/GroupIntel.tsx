/**
 * 群情报：关键词检索公开讨论组，结果沉淀为群档案。
 *
 * 搜索全程只读：不加群、不发言、不回应。
 */
import { useEffect, useState } from 'react';
import {
  Alert,
  Button,
  Input,
  InputNumber,
  Modal,
  Segmented,
  Space,
  Switch,
  Table,
  Tabs,
  Tag,
  Tooltip,
  Select,
  Typography,
} from 'antd';
import type { ColumnsType } from 'antd/es/table';
import {
  CloudUploadOutlined,
  DownloadOutlined,
  ReloadOutlined,
  SearchOutlined,
} from '@ant-design/icons';
import { useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { CopyableText, DataTable, FilterBar, PageContainer, RelativeTime, SoftTag } from '../components';
import { isEnglish } from '../i18n';
import { downloadBlob } from '../utils/download';
import { toast } from '../utils/feedback';
import { formatNumber } from '../utils/format';
import { languageLabel, languageOptions } from '../utils/region';
import { exportApi, groupIntelApi } from '../api/endpoints';
import GroupCollectPanel from './GroupCollectPanel';
import { useAsyncData } from '../hooks/useAsyncData';
import { buildActiveFilters, useTableQuery } from '../hooks/useTableQuery';
import type {
  GroupProfileOut,
  GroupSearchMatchOut,
  PreciseBatchOut,
  UnverifiedCandidateOut,
} from '../api/types';

const SEND_COLOR: Record<string, string | undefined> = {
  open: 'green',
  restricted: 'red',
  pending: 'gold',
  unknown: undefined,
};

/** 结果表只列讨论组：频道/讨论区在搜索阶段已排除。 */
const isDiscussionRow = (row: GroupSearchMatchOut) => {
  const reason = String(row.raw?.type_reason ?? '');
  return reason ? reason === 'ok' : row.status !== 'rejected';
};

const KNOWN_PROFILE_KINDS = ['megagroup', 'group', 'chat', 'channel'] as const;

/** 群档案筛选字段：与账号 / 任务列表共用 useTableQuery 的口径。 */
interface ProfileFilters extends Record<string, unknown> {
  q: string;
  kind: string;
  speakable: boolean;
  language: string;
}

export default function GroupIntel() {
  const { t } = useTranslation(['groupIntel', 'common']);
  const navigate = useNavigate();
  const [view, setView] = useState<'profiles' | 'collect'>('profiles');

  const kindLabel = (value: string) => t(`groupIntel:kind.${value}`, { defaultValue: value });
  const kindOptions = (facets: { value: string; count: number }[] | undefined, selected: string) => {
    const counts = new Map((facets ?? []).map((item) => [item.value, item.count]));
    const keys: string[] = [...KNOWN_PROFILE_KINDS];
    for (const key of counts.keys()) {
      if (!keys.includes(key)) keys.push(key);
    }
    if (selected && !keys.includes(selected)) keys.push(selected);
    return keys.map((value) => {
      const count = counts.get(value) ?? 0;
      return {
        value,
        label: count ? `${kindLabel(value)} (${count})` : kindLabel(value),
      };
    });
  };
  const discoverySourceLabel = (value: string) =>
    t(`groupIntel:discoverySource.${value}`, { defaultValue: value });

  /** 近 3 个月活跃度与发言权限都来自候选核验结果（matches.raw）。 */
  const activityLabel = (row: GroupSearchMatchOut) => {
    const act = row.raw?.activity as { recent_90d?: number } | undefined;
    if (!act) return { text: t('groupIntel:activity.unconfirmed'), color: undefined };
    const recent = Number(act.recent_90d ?? 0);
    return recent > 0
      ? { text: t('groupIntel:activity.hasMessages', { count: recent }), color: 'green' }
      : { text: t('groupIntel:activity.noMessages'), color: 'red' };
  };

  const speakLabel = (row: GroupSearchMatchOut) => {
    const perm = String(row.raw?.send_permission ?? 'unknown');
    if (perm === 'restricted' || row.raw?.readonly === true) {
      return { text: t('groupIntel:sendPermission.restricted'), color: 'red' };
    }
    if (perm === 'open') {
      return { text: t('groupIntel:sendPermission.open'), color: 'green' };
    }
    return { text: t('groupIntel:sendPermission.unknown'), color: undefined };
  };
  // 群档案筛选：与账号 / 任务列表同一套 useTableQuery，分页、排序、重置口径一致。
  const q = useTableQuery<ProfileFilters>({
    filters: { q: '', kind: '', speakable: false, language: '' },
    pageSize: 20,
    sort: 'member_count',
    order: 'desc',
  });
  const [draftKeyword, setDraftKeyword] = useState('');
  const commitKeyword = () => q.setFilter('q', draftKeyword.trim());
  // 讨论组检索：多源免费召回 + 近 3 个月活跃/可发言校验
  const [preciseOpen, setPreciseOpen] = useState(false);
  const [preciseBusy, setPreciseBusy] = useState(false);
  const [preciseKeywords, setPreciseKeywords] = useState('');
  const [preciseMinMembers, setPreciseMinMembers] = useState(0);
  const [preciseActiveOnly, setPreciseActiveOnly] = useState(true);
  const [preciseResultTab, setPreciseResultTab] = useState<'verified' | 'pending'>('verified');
  const [preciseTaskId, setPreciseTaskId] = useState<string | null>(null);
  const [preciseBatchId, setPreciseBatchId] = useState<string | null>(null);
  const [preciseBatch, setPreciseBatch] = useState<PreciseBatchOut | null>(null);
  const [preciseRows, setPreciseRows] = useState<GroupSearchMatchOut[]>([]);
  const [preciseLoading, setPreciseLoading] = useState(false);
  const [savingMatchId, setSavingMatchId] = useState<string | null>(null);

  const handleSaveMatch = async (row: GroupSearchMatchOut) => {
    setSavingMatchId(row.id);
    try {
      const res = await groupIntelApi.saveSearchMatch(row.id);
      setPreciseRows((prev) =>
        prev.map((item) =>
          item.tg_chat_id === row.tg_chat_id
            ? { ...item, status: res.status, profile_id: res.profile_id }
            : item,
        ),
      );
      toast.success(
        t('groupIntel:preciseModal.actions.savedToProfile', {
          title: row.title || row.username || String(row.tg_chat_id),
        }),
      );
      void profiles.reload();
    } catch {
      /* client 已统一提示 */
    } finally {
      setSavingMatchId(null);
    }
  };

  useEffect(() => {
    if (!preciseBatchId && !preciseTaskId) return;
    let stopped = false;
    let attempts = 0;
    setPreciseLoading(true);
    const tick = async () => {
      attempts += 1;
      try {
        if (preciseBatchId) {
          const batch = await groupIntelApi.preciseBatch(preciseBatchId);
          if (!stopped) {
            setPreciseBatch(batch);
            setPreciseRows(batch.matches.filter(isDiscussionRow));
          }
          if (batch.total_tasks > 0 && batch.active_tasks === 0) {
            window.clearInterval(timer);
          }
        } else if (preciseTaskId) {
          const rows = await groupIntelApi.preciseMatches(preciseTaskId);
          if (!stopped) setPreciseRows(rows.filter(isDiscussionRow));
        }
      } catch {
        /* 任务还没产出时保持旧表 */
      } finally {
        if (!stopped) setPreciseLoading(false);
      }
      if (attempts >= 60) window.clearInterval(timer);
    };
    const timer = window.setInterval(() => void tick(), 3000);
    void tick();
    return () => {
      stopped = true;
      window.clearInterval(timer);
    };
  }, [preciseBatchId, preciseTaskId]);

  const [syncingJoin, setSyncingJoin] = useState(false);
  const [exportingCsv, setExportingCsv] = useState(false);
  const profiles = useAsyncData(
    () =>
      groupIntelApi.profiles({
        q: q.filters.q || undefined,
        kind: q.filters.kind || undefined,
        speakable: q.filters.speakable || undefined,
        language: q.filters.language || undefined,
        sort: q.sort ?? undefined,
        order: q.order,
        page: q.page,
        page_size: q.pageSize,
      }),
    [q.paramsKey, q.sort, q.order],
  );

  const trimmedDraftKeyword = draftKeyword.trim();
  const hasPendingKeyword = trimmedDraftKeyword !== q.filters.q;
  const hasActiveFilters = Boolean(
    q.filters.q || q.filters.kind || q.filters.speakable || q.filters.language,
  );
  const profileTotal = profiles.data?.total ?? 0;
  const exportDisabled = !profiles.loading && !hasPendingKeyword && profileTotal === 0;
  const exportTooltip = hasPendingKeyword
    ? t('groupIntel:actions.exportCsvPendingTooltip')
    : profileTotal === 0
      ? t('groupIntel:actions.exportCsvEmptyTooltip')
      : hasActiveFilters
        ? t('groupIntel:actions.exportCsvFilteredTooltip', { count: profileTotal })
        : t('groupIntel:actions.exportCsvAllTooltip', { count: profileTotal });

  const handleExportProfiles = async () => {
    const effectiveQ = draftKeyword.trim();
    if (effectiveQ !== q.filters.q) {
      q.setFilter('q', effectiveQ);
    }
    setExportingCsv(true);
    try {
      const res = await exportApi.groupProfiles({
        q: effectiveQ || undefined,
        kind: q.filters.kind || undefined,
        speakable: q.filters.speakable || undefined,
        language: q.filters.language || undefined,
        sort: q.sort ?? undefined,
        order: q.order ?? undefined,
      });
      if (res.total === 0) {
        toast.warning(t('groupIntel:profiles.exportEmptyWarning'));
        return;
      }
      downloadBlob(res.blob, res.filename);
      if (res.truncated) {
        toast.warning(t('groupIntel:profiles.exportTruncated'));
      } else {
        toast.success(
          t('groupIntel:profiles.exportSuccess', {
            total: res.total ?? t('groupIntel:profiles.exportAll'),
            filename: res.filename,
          }),
        );
      }
    } catch {
      /* client 已统一提示 */
    } finally {
      setExportingCsv(false);
    }
  };

  // 把当前关键词下的可发言群链接带到「加群」页：邀请链接优先，公开群退化为 @username
  const syncSpeakableToJoin = async () => {
    setSyncingJoin(true);
    try {
      // 同一个群会被多个号各采一行，按 tg_chat_id 去重
      const targets = new Map<number, string>();
      for (let pageNo = 1; ; pageNo += 1) {
        const res = await groupIntelApi.profiles({
          q: q.filters.q || undefined,
          kind: q.filters.kind || undefined,
          speakable: true,
          language: q.filters.language || undefined,
          page: pageNo,
          page_size: 200,
        });
        for (const item of res.items) {
          const link = item.invite_link || (item.username ? `@${item.username}` : '');
          if (link && !targets.has(item.tg_chat_id)) targets.set(item.tg_chat_id, link);
        }
        if (pageNo * 200 >= res.total) break;
      }
      if (!targets.size) {
        toast.warning(t('groupIntel:profiles.syncEmptyWarning'));
        return;
      }
      navigate('/campaigns/join-send', { state: { joinTargets: [...targets.values()] } });
    } catch {
      /* client 已统一提示 */
    } finally {
      setSyncingJoin(false);
    }
  };

  const profileColumns: ColumnsType<GroupProfileOut> = [
    {
      title: t('groupIntel:profiles.columns.group'),
      dataIndex: 'title',
      render: (value: string, record) => (
        <span className="tg-stack" style={{ gap: 2 }}>
          <span style={{ fontWeight: 'var(--tg-font-weight-medium)' }}>
            {value || t('groupIntel:profiles.unnamedGroup')}
          </span>
          <span className="tg-muted" style={{ fontSize: 'var(--tg-font-size-xs)' }}>
            {record.username ? `@${record.username}` : record.tg_chat_id}
          </span>
        </span>
      ),
    },
    {
      title: t('groupIntel:profiles.columns.kind'),
      dataIndex: 'kind',
      width: 90,
      render: (value: string) => (
        <SoftTag tone="neutral" size="sm">
          {kindLabel(value)}
        </SoftTag>
      ),
    },
    {
      title: t('groupIntel:profiles.columns.language'),
      dataIndex: 'language',
      width: 96,
      render: (value: string | null) =>
        value ? (
          <Tooltip title={languageLabel(value)}>
            <span>{value}</span>
          </Tooltip>
        ) : (
          <span className="tg-muted">—</span>
        ),
    },
    {
      title: t('groupIntel:profiles.columns.speak'),
      dataIndex: 'send_permission',
      width: 84,
      render: (value: string | null) => {
        if (!value || !(value in SEND_COLOR)) return <span className="tg-muted">—</span>;
        return (
          <Tag color={SEND_COLOR[value]}>
            {t(`groupIntel:sendPermission.${value}`)}
          </Tag>
        );
      },
    },
    {
      title: t('groupIntel:profiles.columns.memberCount'),
      dataIndex: 'member_count',
      width: 96,
      align: 'right',
      render: (value: number | null) => (
        <span className="tg-num">{value == null ? '—' : formatNumber(value)}</span>
      ),
    },
    {
      title: t('groupIntel:profiles.columns.memberSampled'),
      dataIndex: 'member_sampled',
      width: 110,
      align: 'right',
      render: (value: number, record) => (
        <span className="tg-num">
          {formatNumber(value)}
          {record.member_synced_at ? null : (
            <span
              className="tg-muted"
              style={{ marginLeft: 6, fontSize: 'var(--tg-font-size-xs)', fontWeight: 'normal' }}
            >
              {t('groupIntel:profiles.unsynced')}
            </span>
          )}
        </span>
      ),
    },
    {
      title: t('groupIntel:profiles.columns.collectedAt'),
      dataIndex: 'collected_at',
      width: 130,
      render: (value: string | null) => <RelativeTime value={value} />,
    },
    {
      title: t('groupIntel:profiles.columns.source'),
      dataIndex: 'source',
      width: 110,
      render: (value: string) => (
        <SoftTag tone="neutral" size="sm">
          {t(`groupIntel:profiles.sources.${value}`, { defaultValue: value })}
        </SoftTag>
      ),
    },
  ];

  return (
    <PageContainer
      title={t('groupIntel:title')}
      description={t('groupIntel:description')}
      actions={
        view === 'profiles' ? (
          <Space>
            <Button icon={<ReloadOutlined />} onClick={() => void profiles.reload()}>
              {t('common:refresh')}
            </Button>
            <Button type="primary" icon={<SearchOutlined />} onClick={() => setPreciseOpen(true)}>
              {t('groupIntel:actions.preciseSearch')}
            </Button>
          </Space>
        ) : undefined
      }
    >
      <Segmented
        value={view}
        onChange={(next) => setView(next as 'profiles' | 'collect')}
        options={[
          { label: t('groupIntel:collect.viewProfiles'), value: 'profiles' },
          { label: t('groupIntel:collect.viewCollect'), value: 'collect' },
        ]}
        style={{ marginBottom: 'var(--tg-space-md)' }}
      />
      {view === 'profiles' ? (
        <>
      <FilterBar
        collapsible
        onReset={() => {
          q.reset();
          setDraftKeyword('');
        }}
        onSearch={commitKeyword}
        loading={profiles.loading}
        activeFilters={buildActiveFilters([
          {
            key: 'q',
            label: t('groupIntel:profiles.filterKeyword'),
            display: q.filters.q,
            clear: () => {
              setDraftKeyword('');
              q.setFilter('q', '');
            },
          },
          {
            key: 'kind',
            label: t('groupIntel:profiles.columns.kind'),
            display: q.filters.kind ? kindLabel(q.filters.kind) : '',
            clear: () => q.setFilter('kind', ''),
          },
          {
            key: 'speakable',
            label: t('groupIntel:profiles.columns.speak'),
            display: q.filters.speakable ? t('groupIntel:profiles.filterSpeakable') : '',
            clear: () => q.setFilter('speakable', false),
          },
          {
            key: 'language',
            label: t('groupIntel:profiles.filterLanguage'),
            display: q.filters.language ? languageLabel(q.filters.language) : '',
            clear: () => q.setFilter('language', ''),
          },
        ])}
        primary={
          <Input
            allowClear
            prefix={<SearchOutlined />}
            style={{ width: 260 }}
            placeholder={t('groupIntel:profiles.searchPlaceholder')}
            value={draftKeyword}
            onChange={(event) => setDraftKeyword(event.target.value)}
          />
        }
      >
        <Select
          allowClear
          value={q.filters.kind || undefined}
          placeholder={t('groupIntel:profiles.filterKind')}
          onChange={(value?: string) => q.setFilter('kind', value ?? '')}
          style={{ width: 156 }}
          options={kindOptions(profiles.data?.summary.kinds, q.filters.kind)}
        />
        <Select
          value={q.filters.speakable ? 'speakable' : 'all'}
          onChange={(value) => q.setFilter('speakable', value === 'speakable')}
          style={{ width: 168 }}
          options={[
            { label: t('groupIntel:profiles.filterAll'), value: 'all' },
            { label: t('groupIntel:profiles.filterSpeakable'), value: 'speakable' },
          ]}
        />
        <Select
          allowClear
          value={q.filters.language || undefined}
          placeholder={t('groupIntel:profiles.filterLanguage')}
          onChange={(value?: string) => q.setFilter('language', value ?? '')}
          style={{ width: 180 }}
          showSearch
          optionFilterProp="label"
          options={languageOptions(profiles.data?.summary.languages, q.filters.language || undefined)}
        />
      </FilterBar>

      <DataTable<GroupProfileOut>
        rowKey="id"
        columns={profileColumns}
        dataSource={profiles.data?.items ?? []}
        total={profiles.data?.total}
        page={q.page}
        pageSize={q.pageSize}
        onPageChange={q.setPage}
        loading={profiles.loading}
        error={profiles.error}
        onRetry={() => void profiles.reload()}
        sortableColumns={{ title: 'title', member_count: 'member_count', collected_at: 'collected_at' }}
        sortField={q.sort}
        sortOrder={q.order}
        onSortChange={q.setSort}
        columnSettingsKey="group-intel-profiles"
        scrollX={1040}
        title={
          <Space size={6}>
            <span style={{ fontWeight: 'var(--tg-font-weight-medium)' }}>
              {t('groupIntel:profiles.cardTitle')}
            </span>
            <Typography.Text type="secondary" style={{ fontSize: 'var(--tg-font-size-sm)' }}>
              {t('groupIntel:profiles.totalGroups', { count: profiles.data?.total ?? 0 })}
            </Typography.Text>
          </Space>
        }
        extra={
          <Tooltip title={t('groupIntel:actions.syncToJoinTooltip')}>
            <Button
              size="small"
              icon={<CloudUploadOutlined />}
              loading={syncingJoin}
              onClick={() => void syncSpeakableToJoin()}
            >
              {t('groupIntel:actions.syncToJoin')}
            </Button>
          </Tooltip>
        }
        exportAction={
          <Tooltip title={exportTooltip}>
            <Button
              size="small"
              icon={<DownloadOutlined />}
              loading={exportingCsv}
              disabled={exportDisabled}
              onClick={() => void handleExportProfiles()}
            >
              {t('common:exportCsv')}
            </Button>
          </Tooltip>
        }
        empty={{
          art: 'search',
          title: t('groupIntel:profiles.emptyTitle'),
          description: t('groupIntel:profiles.emptyText'),
          action: (
            <Button type="primary" icon={<SearchOutlined />} onClick={() => setPreciseOpen(true)}>
              {t('groupIntel:actions.preciseSearch')}
            </Button>
          ),
        }}
      />
        </>
      ) : (
        <GroupCollectPanel />
      )}

      <Modal
        open={preciseOpen}
        width={preciseBatchId || preciseTaskId ? 1040 : 640}
        title={t('groupIntel:preciseModal.title')}
        okText={
          preciseBatchId || preciseTaskId
            ? t('groupIntel:preciseModal.okRestart')
            : t('groupIntel:preciseModal.okStart')
        }
        cancelText={t('common:close')}
        confirmLoading={preciseBusy}
        onCancel={() => setPreciseOpen(false)}
        onOk={async () => {
          if (preciseBatchId || preciseTaskId) {
            setPreciseBatchId(null);
            setPreciseTaskId(null);
            setPreciseBatch(null);
            setPreciseRows([]);
            setPreciseResultTab('verified');
            return;
          }
          const keywords = preciseKeywords
            .split(/[,\n，]/)
            .map((item) => item.trim())
            .filter(Boolean);
          if (!keywords.length) {
            toast.warning(t('groupIntel:preciseModal.keywordRequired'));
            return;
          }
          setPreciseBusy(true);
          try {
            const res = await groupIntelApi.preciseSearch({
              scope: 'all',
              dispatch: 'round_robin',
              keywords,
              min_members: preciseMinMembers,
              active_only: preciseActiveOnly,
            });
            setPreciseRows([]);
            setPreciseBatch(null);
            setPreciseResultTab('verified');
            setPreciseBatchId(res.batch_id || null);
            setPreciseTaskId(res.task_ids[0] || null);
            void profiles.reload();
          } catch {
            /* client 已统一提示 */
          } finally {
            setPreciseBusy(false);
          }
        }}
      >
        {!(preciseBatchId || preciseTaskId) ? (
          <div className="tg-stack" style={{ gap: 'var(--tg-space-md)' }}>
            <div className="tg-stack" style={{ gap: 2 }}>
              <span>{t('groupIntel:preciseModal.keywordsLabel')}</span>
              <Input.TextArea
                rows={3}
                placeholder={t('groupIntel:preciseModal.keywordsPlaceholder')}
                value={preciseKeywords}
                onChange={(e) => setPreciseKeywords(e.target.value)}
              />
            </div>
            <Space size="large" wrap align="center">
              <Space size={8} align="center">
                <span>{t('groupIntel:preciseModal.minMembersLabel')}</span>
                <InputNumber
                  min={0}
                  max={1000000}
                  step={50}
                  value={preciseMinMembers}
                  onChange={(v) => setPreciseMinMembers(Number(v) || 0)}
                  style={{ width: 110 }}
                />
              </Space>
              <Space size={8} align="center">
                <Switch checked={preciseActiveOnly} onChange={setPreciseActiveOnly} size="small" />
                <span>{t('groupIntel:preciseModal.activeOnlyLabel')}</span>
              </Space>
            </Space>
          </div>
        ) : (
          <div className="tg-stack" style={{ gap: 'var(--tg-space-md)' }}>
            <Alert
              type={preciseRows.length ? 'success' : 'info'}
              showIcon
              message={
                preciseBatch
                  ? preciseRows.length
                    ? t('groupIntel:preciseModal.status.batchFound', {
                        count: preciseRows.length,
                        completed: preciseBatch.completed_tasks,
                        total: preciseBatch.total_tasks,
                      })
                    : t('groupIntel:preciseModal.status.batchRunning', {
                        completed: preciseBatch.completed_tasks,
                        total: preciseBatch.total_tasks,
                        active: preciseBatch.active_tasks,
                      })
                  : preciseRows.length
                    ? t('groupIntel:preciseModal.status.taskFound', { count: preciseRows.length })
                    : t('groupIntel:preciseModal.status.taskQueued')
              }
              description={
                preciseBatch
                  ? t('groupIntel:preciseModal.status.batchDesc', {
                      batchId: preciseBatch.batch_id,
                      failedPart: preciseBatch.failed_tasks
                        ? t('groupIntel:preciseModal.status.failedTasksPart', {
                            count: preciseBatch.failed_tasks,
                          })
                        : '',
                    })
                  : t('groupIntel:preciseModal.status.taskDesc', { taskId: preciseTaskId })
              }
            />
            {preciseBatch && preciseBatch.ai_notes.length > 0 ? (
              <Alert
                type="warning"
                showIcon
                message={t('groupIntel:preciseModal.aiNotesTitle')}
                description={preciseBatch.ai_notes.join(isEnglish() ? '; ' : '；')}
              />
            ) : null}
            {preciseBatch?.source_stats && Object.keys(preciseBatch.source_stats).length > 0 ? (
              <Space size={[6, 6]} wrap>
                <Tag color="blue">
                  {t('groupIntel:preciseModal.stats.contactsSearch', {
                    count:
                      (preciseBatch.source_stats.contacts_search ?? 0) +
                      (preciseBatch.source_stats.short_query ?? 0),
                  })}
                </Tag>
                <Tag color="cyan">
                  {t('groupIntel:preciseModal.stats.messageSearch', {
                    count: preciseBatch.source_stats.global_message_search ?? 0,
                  })}
                </Tag>
                <Tag color="purple">
                  {t('groupIntel:preciseModal.stats.postSeeds', {
                    count:
                      (preciseBatch.source_stats.channel_posts ?? 0) +
                      (preciseBatch.source_stats.story_posts ?? 0),
                  })}
                </Tag>
                <Tag color="geekblue">
                  {t('groupIntel:preciseModal.stats.channelLinked', {
                    count:
                      (preciseBatch.source_stats.linked_chat ?? 0) +
                      (preciseBatch.source_stats.channel_recommendation ?? 0) +
                      (preciseBatch.source_stats.channel_message_link ?? 0),
                  })}
                </Tag>
                <Tag>
                  {t('groupIntel:preciseModal.stats.relationGraph', {
                    count: preciseBatch.source_stats.joined_group_graph ?? 0,
                  })}
                </Tag>
                <Tag color="green">
                  {t('groupIntel:preciseModal.stats.accepted', {
                    count: preciseBatch.source_stats.accepted ?? 0,
                  })}
                </Tag>
                <Tag color="gold">
                  {t('groupIntel:preciseModal.stats.needsReview', {
                    count: preciseBatch.source_stats.needs_review ?? 0,
                  })}
                </Tag>
                <Tag>
                  {t('groupIntel:preciseModal.stats.filtered', {
                    count: preciseBatch.source_stats.rejected ?? 0,
                  })}
                </Tag>
                <Tag>
                  {t('groupIntel:preciseModal.stats.rpcUsed', {
                    count: preciseBatch.source_stats.rpc_used ?? 0,
                  })}
                </Tag>
                {((preciseBatch.source_stats.flood_stopped ?? 0) > 0 ||
                  (preciseBatch.source_stats.budget_stopped ?? 0) > 0) ? (
                  <Tag color="red">
                    {t('groupIntel:preciseModal.stats.limitStopped', {
                      count:
                        (preciseBatch.source_stats.flood_stopped ?? 0) +
                        (preciseBatch.source_stats.budget_stopped ?? 0),
                    })}
                  </Tag>
                ) : null}
              </Space>
            ) : null}
            <Tabs
              size="small"
              activeKey={preciseResultTab}
              onChange={(key) => setPreciseResultTab(key as 'verified' | 'pending')}
              items={[
                {
                  key: 'verified',
                  label: t('groupIntel:preciseModal.tabs.verified', { count: preciseRows.length }),
                  children: (
                    <Table<GroupSearchMatchOut>
                      size="small"
                      rowKey="id"
                      loading={preciseLoading}
                      dataSource={preciseRows}
                      pagination={false}
                      scroll={{ y: 360 }}
                      columns={[
                        {
                          title: t('groupIntel:preciseModal.verifiedColumns.group'),
                          dataIndex: 'title',
                          ellipsis: true,
                          render: (value: string, row) =>
                            row.username ? (
                              <a href={`https://t.me/${row.username}`} target="_blank" rel="noreferrer">
                                {value}
                              </a>
                            ) : (
                              value
                            ),
                        },
                        {
                          title: t('groupIntel:preciseModal.verifiedColumns.members'),
                          dataIndex: 'member_count',
                          width: 76,
                        },
                        {
                          title: t('groupIntel:preciseModal.verifiedColumns.activity90d'),
                          width: 120,
                          render: (_: unknown, row) => {
                            const label = activityLabel(row);
                            return <Tag color={label.color}>{label.text}</Tag>;
                          },
                        },
                        {
                          title: t('groupIntel:preciseModal.verifiedColumns.speakable'),
                          width: 100,
                          render: (_: unknown, row) => {
                            const label = speakLabel(row);
                            return <Tag color={label.color}>{label.text}</Tag>;
                          },
                        },
                        {
                          title: t('groupIntel:preciseModal.verifiedColumns.archived'),
                          dataIndex: 'status',
                          width: 132,
                          render: (value: string, row) =>
                            value === 'accepted' ? (
                              <Tag color="green">
                                {t('groupIntel:preciseModal.matchStatus.accepted')}
                              </Tag>
                            ) : value === 'needs_review' ? (
                              <Space size={4}>
                                <Tag color="gold">
                                  {t('groupIntel:preciseModal.matchStatus.needs_review')}
                                </Tag>
                                <Button
                                  size="small"
                                  type="link"
                                  style={{ padding: 0, height: 'auto' }}
                                  loading={savingMatchId === row.id}
                                  onClick={() => void handleSaveMatch(row)}
                                >
                                  {t('groupIntel:preciseModal.actions.saveToProfile')}
                                </Button>
                              </Space>
                            ) : (
                              <Tag>{t('groupIntel:preciseModal.matchStatus.rejected')}</Tag>
                            ),
                        },
                      ]}
                    />
                  ),
                },
                {
                  key: 'pending',
                  label: t('groupIntel:preciseModal.tabs.pending', {
                    count: preciseBatch?.unverified_candidates?.length ?? 0,
                  }),
                  children: (
                    <Table<UnverifiedCandidateOut>
                      size="small"
                      rowKey={(row) => `${row.kind}:${row.value}:${row.url}`}
                      dataSource={preciseBatch?.unverified_candidates ?? []}
                      pagination={{ pageSize: 10 }}
                      scroll={{ y: 360 }}
                      columns={[
                        {
                          title: t('groupIntel:preciseModal.pendingColumns.url'),
                          dataIndex: 'url',
                          width: 250,
                          render: (value: string) => <CopyableText value={value} mono maxLength={38} />,
                        },
                        {
                          title: t('groupIntel:preciseModal.pendingColumns.source'),
                          dataIndex: 'source',
                          width: 120,
                          render: (value: string) => <Tag>{discoverySourceLabel(value)}</Tag>,
                        },
                        {
                          title: t('groupIntel:preciseModal.pendingColumns.status'),
                          dataIndex: 'status_label',
                          width: 150,
                          render: (value: string | undefined) => (
                            <Tag color="orange">
                              {!value || (isEnglish() && value === '外部发现，尚未验证')
                                ? t('groupIntel:preciseModal.unverifiedDefaultStatus')
                                : value}
                            </Tag>
                          ),
                        },
                        {
                          title: t('groupIntel:preciseModal.pendingColumns.queryAdapter'),
                          dataIndex: 'query',
                          width: 160,
                          ellipsis: true,
                          render: (value: string | undefined, row) =>
                            [row.adapter, value].filter(Boolean).join(' · ') || '—',
                        },
                        {
                          title: t('groupIntel:preciseModal.pendingColumns.reason'),
                          dataIndex: 'reason',
                          ellipsis: true,
                        },
                      ]}
                    />
                  ),
                },
              ]}
            />
          </div>
        )}
      </Modal>


    </PageContainer>
  );
}