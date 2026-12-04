/**
 * 群情报 · 采集：只采想采的群。
 *
 * 目标群有两条来源：按群档案筛选（关键词 / 语言 / 人数 / 能否发言），或直接粘贴链接。
 * 采集内容可分别勾选成员名单与群内对话；提交后下方轮询采集进度，可按批次导出。
 */
import { useEffect, useMemo, useState } from 'react';
import {
  Alert,
  Button,
  Card,
  Checkbox,
  Input,
  InputNumber,
  Segmented,
  Select,
  Space,
  Switch,
  Table,
  Tag,
  Tooltip,
} from 'antd';
import type { ColumnsType } from 'antd/es/table';
import { CloudDownloadOutlined, DownloadOutlined, ReloadOutlined, SearchOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import { RelativeTime } from '../components';
import { useAsyncData } from '../hooks/useAsyncData';
import { groupIntelApi } from '../api/endpoints';
import { notifySuccess, toast } from '../utils/feedback';
import { languageLabel, languageOptions } from '../utils/region';
import BulkResultModal from '../features/accounts/BulkResultModal';
import type { BulkResultOut, CollectJob, GroupProfileOut } from '../api/types';

type TargetMode = 'profiles' | 'links';

const SEND_COLOR: Record<string, string | undefined> = {
  open: 'green',
  restricted: 'red',
  pending: 'gold',
};

const STAGE_KEYS = [
  'queued',
  'resolving',
  'joined',
  'resolved',
  'fetching',
  'done',
  'failed',
  'cancelled',
] as const;

function profileLink(profile: GroupProfileOut): string {
  if (profile.username) return `@${profile.username}`;
  if (profile.invite_link) return profile.invite_link;
  return String(profile.tg_chat_id);
}

export default function GroupCollectPanel() {
  const { t } = useTranslation(['groupIntel', 'common']);

  const [mode, setMode] = useState<TargetMode>('profiles');
  const [keyword, setKeyword] = useState('');
  const [language, setLanguage] = useState<string | undefined>(undefined);
  const [speakable, setSpeakable] = useState(false);
  const [minMembers, setMinMembers] = useState<number>(0);
  const [page, setPage] = useState(1);
  const [selected, setSelected] = useState<Record<string, GroupProfileOut>>({});
  const [linksText, setLinksText] = useState('');

  const [withMembers, setWithMembers] = useState(true);
  const [memberLimit, setMemberLimit] = useState(200);
  const [collectMessages, setCollectMessages] = useState(false);
  const [days, setDays] = useState(7);
  const [messageLimit, setMessageLimit] = useState(1000);
  const [keywords, setKeywords] = useState<string[]>([]);
  const [excludeAdmins, setExcludeAdmins] = useState(false);
  const [excludeBots, setExcludeBots] = useState(true);
  const [joinIfMissing, setJoinIfMissing] = useState(false);
  const [leaveAfter, setLeaveAfter] = useState(false);

  const [submitting, setSubmitting] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [result, setResult] = useState<BulkResultOut | null>(null);
  const [resultOpen, setResultOpen] = useState(false);
  const [pollKey, setPollKey] = useState(0);

  const profiles = useAsyncData(
    () =>
      groupIntelApi.profiles({
        q: keyword.trim() || undefined,
        language,
        min_members: minMembers || undefined,
        speakable,
        page,
        page_size: 20,
        sort: 'member_count',
        order: 'desc',
      }),
    [keyword, language, speakable, minMembers, page],
  );

  const jobs = useAsyncData(() => groupIntelApi.jobs({ limit: 20 }), []);

  useEffect(() => {
    let stopped = false;
    let timer = 0;
    const tick = async () => {
      const data = await jobs.reload();
      if (stopped || !data) return;
      if (data.summary.active === 0) window.clearInterval(timer);
    };
    void tick();
    timer = window.setInterval(() => void tick(), 5000);
    return () => {
      stopped = true;
      window.clearInterval(timer);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pollKey]);

  const selectedProfiles = useMemo(() => Object.values(selected), [selected]);
  const parsedLinks = useMemo(
    () =>
      Array.from(
        new Set(
          linksText
            .split(/[\n,，]/)
            .map((item) => item.trim())
            .filter(Boolean),
        ),
      ),
    [linksText],
  );

  const latestBatchId = useMemo(
    () => jobs.data?.jobs.find((job) => job.batch_id)?.batch_id ?? null,
    [jobs.data],
  );

  const rowSelection = {
    selectedRowKeys: Object.keys(selected),
    preserveSelectedRowKeys: true,
    onChange: (keys: React.Key[], rows: GroupProfileOut[]) => {
      setSelected((prev) => {
        const next = { ...prev };
        for (const row of rows) next[row.id] = row;
        for (const key of Object.keys(next)) {
          if (!keys.includes(key)) delete next[key];
        }
        return next;
      });
    },
  };

  const profileColumns: ColumnsType<GroupProfileOut> = [
    {
      title: t('groupIntel:collect.profileColumns.group'),
      dataIndex: 'title',
      ellipsis: true,
      render: (value: string, row) =>
        row.username ? (
          <a href={`https://t.me/${row.username}`} target="_blank" rel="noreferrer">
            {value || row.username}
          </a>
        ) : (
          value || String(row.tg_chat_id)
        ),
    },
    {
      title: t('groupIntel:collect.profileColumns.members'),
      dataIndex: 'member_count',
      width: 96,
      render: (value: number | null) => (value ? value.toLocaleString() : '—'),
    },
    {
      title: t('groupIntel:collect.profileColumns.language'),
      dataIndex: 'language',
      width: 96,
      render: (value: string | null) => (value ? languageLabel(value) : '—'),
    },
    {
      title: t('groupIntel:collect.profileColumns.speak'),
      dataIndex: 'send_permission',
      width: 92,
      render: (value: string | null) => (
        <Tag color={value ? SEND_COLOR[value] : undefined}>
          {value
            ? t(`groupIntel:sendPermission.${value}`, { defaultValue: value })
            : t('groupIntel:sendPermission.unknown')}
        </Tag>
      ),
    },
    {
      title: t('groupIntel:collect.profileColumns.collectedAt'),
      dataIndex: 'collected_at',
      width: 120,
      render: (value: string | null) => <RelativeTime value={value} />,
    },
  ];

  const jobColumns: ColumnsType<CollectJob> = [
    {
      title: t('groupIntel:collect.jobColumns.target'),
      dataIndex: 'link',
      ellipsis: true,
      render: (value: string | null, row) => {
        const text = value || row.title || (row.tg_chat_id ? String(row.tg_chat_id) : '—');
        return (
          <Tooltip title={text} placement="topLeft">
            <span className="tg-mono">{text}</span>
          </Tooltip>
        );
      },
    },
    { title: t('groupIntel:collect.jobColumns.type'), dataIndex: 'type_label', width: 120 },
    { title: t('groupIntel:collect.jobColumns.account'), dataIndex: 'account_label', width: 130 },
    {
      title: t('groupIntel:collect.jobColumns.stage'),
      dataIndex: 'stage',
      width: 96,
      render: (value: string) =>
        (STAGE_KEYS as readonly string[]).includes(value)
          ? t(`groupIntel:collect.stage.${value}`)
          : value || '—',
    },
    {
      title: t('groupIntel:collect.jobColumns.progress'),
      width: 110,
      render: (_: unknown, row) =>
        row.fetched != null || row.target_count != null
          ? `${row.fetched ?? 0}/${row.target_count ?? '—'}`
          : '—',
    },
    {
      title: t('groupIntel:collect.jobColumns.status'),
      dataIndex: 'status_label',
      width: 96,
      render: (value: string, row) => (
        <Tag color={row.status === 'failed' ? 'red' : row.status === 'completed' ? 'green' : 'blue'}>
          {value}
        </Tag>
      ),
    },
    {
      title: t('groupIntel:collect.jobColumns.detail'),
      dataIndex: 'error',
      ellipsis: true,
      render: (value: string, row) => {
        const text = value || row.detail || '';
        return text ? (
          <Tooltip title={text} placement="topLeft">
            <span>{text}</span>
          </Tooltip>
        ) : (
          '—'
        );
      },
    },
    {
      title: t('groupIntel:collect.jobColumns.updated'),
      width: 120,
      render: (_: unknown, row) => <RelativeTime value={row.completed_at || row.created_at} />,
    },
  ];

  const submit = async () => {
    if (submitting) return;
    if (!withMembers && !collectMessages) {
      toast.warning(t('groupIntel:collect.noContent'));
      return;
    }
    if (mode === 'profiles' && !selectedProfiles.length) {
      toast.warning(t('groupIntel:collect.noProfile'));
      return;
    }
    if (mode === 'links' && !parsedLinks.length) {
      toast.warning(t('groupIntel:collect.noLink'));
      return;
    }
    if (mode === 'links' && collectMessages) {
      toast.warning(t('groupIntel:collect.messagesNeedsProfile'));
      return;
    }

    setSubmitting(true);
    try {
      let last: BulkResultOut | null = null;
      if (withMembers) {
        const rawLinks = mode === 'profiles' ? selectedProfiles.map(profileLink) : parsedLinks;
        const links = Array.from(new Set(rawLinks.filter(Boolean)));
        if (links.length > 50) {
          toast.warning(t('groupIntel:collect.tooManyLinks', { count: links.length }));
        }
        last = await groupIntelApi.collectByLink({
          scope: 'all',
          account_ids: null,
          links: links.slice(0, 50),
          join_if_missing: joinIfMissing,
          leave_after: leaveAfter,
          member_limit: memberLimit,
        });
      }
      if (collectMessages) {
        const targets = selectedProfiles.slice(0, 20);
        if (targets.length < selectedProfiles.length) {
          toast.warning(t('groupIntel:collect.messagesTruncated', { count: targets.length }));
        }
        for (const profile of targets) {
          last = await groupIntelApi.collectMessages({
            profile_id: profile.id,
            scope: 'all',
            days,
            exclude_admins: excludeAdmins,
            exclude_bots: excludeBots,
            limit: messageLimit,
            keywords,
          });
        }
      }
      if (last) {
        setResult(last);
        setResultOpen(true);
      }
      notifySuccess(t('groupIntel:collect.submitted'));
      setPollKey((value) => value + 1);
      void jobs.reload();
    } catch {
      /* client 已统一提示 */
    } finally {
      setSubmitting(false);
    }
  };

  const exportZip = async () => {
    if (!latestBatchId) {
      toast.warning(t('groupIntel:collect.noBatch'));
      return;
    }
    setExporting(true);
    try {
      await groupIntelApi.exportZip({ batch_id: latestBatchId, include_events: true });
    } finally {
      setExporting(false);
    }
  };

  return (
    <div className="tg-stack" style={{ gap: 'var(--tg-space-lg)' }}>
      <Alert
        type="info"
        showIcon
        message={t('groupIntel:collect.alertTitle')}
        description={t('groupIntel:collect.alertDescription')}
      />

      <div className="tg-form-grid">
        <Card size="small" title={t('groupIntel:collect.targetTitle')}>
          <div className="tg-stack" style={{ gap: 'var(--tg-space-md)' }}>
            <Segmented
              value={mode}
              onChange={(next) => setMode(next as TargetMode)}
              options={[
                { label: t('groupIntel:collect.modeProfiles'), value: 'profiles' },
                { label: t('groupIntel:collect.modeLinks'), value: 'links' },
              ]}
            />

            {mode === 'profiles' ? (
              <>
                <Space wrap>
                  <Input
                    allowClear
                    prefix={<SearchOutlined />}
                    style={{ width: 220 }}
                    value={keyword}
                    placeholder={t('groupIntel:collect.filterKeywordPlaceholder')}
                    onChange={(event) => {
                      setKeyword(event.target.value);
                      setPage(1);
                    }}
                  />
                  <Select
                    value={speakable ? 'speakable' : 'all'}
                    style={{ width: 140 }}
                    onChange={(value) => {
                      setSpeakable(value === 'speakable');
                      setPage(1);
                    }}
                    options={[
                      { label: t('groupIntel:collect.filterAll'), value: 'all' },
                      { label: t('groupIntel:collect.filterSpeakable'), value: 'speakable' },
                    ]}
                  />
                  <Select
                    allowClear
                    showSearch
                    optionFilterProp="label"
                    value={language}
                    style={{ width: 170 }}
                    placeholder={t('groupIntel:collect.filterLanguage')}
                    onChange={(value?: string) => {
                      setLanguage(value);
                      setPage(1);
                    }}
                    options={languageOptions(profiles.data?.summary.languages, language)}
                  />
                  <InputNumber
                    min={0}
                    max={10000000}
                    style={{ width: 150 }}
                    value={minMembers}
                    addonBefore={t('groupIntel:collect.filterMinMembers')}
                    onChange={(value) => {
                      setMinMembers(Number(value ?? 0));
                      setPage(1);
                    }}
                  />
                </Space>

                <Space wrap>
                  <span className="tg-muted">
                    {t('groupIntel:collect.selectedCount', { count: selectedProfiles.length })}
                  </span>
                  <Button size="small" onClick={() => setSelected({})} disabled={!selectedProfiles.length}>
                    {t('groupIntel:collect.clearSelection')}
                  </Button>
                  <span className="tg-muted">{t('groupIntel:collect.selectHint')}</span>
                </Space>

                <Table<GroupProfileOut>
                  size="small"
                  rowKey="id"
                  loading={profiles.loading}
                  dataSource={profiles.data?.items ?? []}
                  columns={profileColumns}
                  rowSelection={rowSelection}
                  scroll={{ x: 720 }}
                  pagination={{
                    current: page,
                    pageSize: 20,
                    total: profiles.data?.total ?? 0,
                    showSizeChanger: false,
                    onChange: setPage,
                  }}
                />
              </>
            ) : (
              <div className="tg-stack" style={{ gap: 6 }}>
                <span>{t('groupIntel:collect.linksLabel')}</span>
                <Input.TextArea
                  rows={6}
                  value={linksText}
                  placeholder={t('groupIntel:collect.linksPlaceholder')}
                  onChange={(event) => setLinksText(event.target.value)}
                />
                <span className="tg-muted">{t('groupIntel:collect.linksHint')}</span>
              </div>
            )}
          </div>
        </Card>

        <Card size="small" title={t('groupIntel:collect.contentTitle')}>
          <div className="tg-stack" style={{ gap: 'var(--tg-space-md)' }}>
            <Space align="center" wrap>
              <Checkbox checked={withMembers} onChange={(event) => setWithMembers(event.target.checked)}>
                {t('groupIntel:collect.withMembers')}
              </Checkbox>
              <InputNumber
                min={1}
                max={500}
                style={{ width: 130 }}
                value={memberLimit}
                disabled={!withMembers}
                addonAfter={t('groupIntel:collect.memberLimitSuffix')}
                onChange={(value) => setMemberLimit(Number(value ?? 200))}
              />
            </Space>

            <Space align="center" wrap>
              <Checkbox
                checked={collectMessages}
                disabled={mode === 'links'}
                onChange={(event) => setCollectMessages(event.target.checked)}
              >
                {t('groupIntel:collect.collectMessages')}
              </Checkbox>
              {mode === 'links' ? (
                <span className="tg-muted">{t('groupIntel:collect.messagesNeedsProfile')}</span>
              ) : null}
            </Space>

            {collectMessages ? (
              <div className="tg-stack" style={{ gap: 'var(--tg-space-sm)' }}>
                <Space wrap>
                  <InputNumber
                    min={1}
                    max={365}
                    style={{ width: 130 }}
                    value={days}
                    addonAfter={t('groupIntel:collect.daysSuffix')}
                    onChange={(value) => setDays(Number(value ?? 7))}
                  />
                  <InputNumber
                    min={10}
                    max={5000}
                    style={{ width: 150 }}
                    value={messageLimit}
                    addonAfter={t('groupIntel:collect.messageLimitSuffix')}
                    onChange={(value) => setMessageLimit(Number(value ?? 1000))}
                  />
                </Space>
                <Select
                  mode="tags"
                  maxCount={10}
                  value={keywords}
                  style={{ width: '100%' }}
                  placeholder={t('groupIntel:collect.keywordsPlaceholder')}
                  onChange={(value: string[]) => setKeywords(value)}
                />
                <Space wrap>
                  <span>{t('groupIntel:collect.excludeAdmins')}</span>
                  <Switch checked={excludeAdmins} onChange={setExcludeAdmins} />
                  <span>{t('groupIntel:collect.excludeBots')}</span>
                  <Switch checked={excludeBots} onChange={setExcludeBots} />
                </Space>
              </div>
            ) : null}

            <div className="tg-stack" style={{ gap: 'var(--tg-space-sm)' }}>
              <Checkbox checked={joinIfMissing} onChange={(event) => setJoinIfMissing(event.target.checked)}>
                {t('groupIntel:collect.joinIfMissing')}
              </Checkbox>
              <Checkbox checked={leaveAfter} onChange={(event) => setLeaveAfter(event.target.checked)}>
                {t('groupIntel:collect.leaveAfter')}
              </Checkbox>
            </div>

            <Space wrap>
              <Button
                type="primary"
                icon={<CloudDownloadOutlined />}
                loading={submitting}
                onClick={() => void submit()}
              >
                {t('groupIntel:collect.submit')}
              </Button>
              <span className="tg-muted">{t('groupIntel:collect.submitHint')}</span>
            </Space>
          </div>
        </Card>
      </div>

      <Card
        size="small"
        title={t('groupIntel:collect.progressTitle')}
        extra={
          <Space>
            <span className="tg-muted">
              {jobs.data
                ? t('groupIntel:collect.progressSummary', {
                    active: jobs.data.summary.active,
                    completed: jobs.data.summary.completed,
                    failed: jobs.data.summary.failed,
                    members: jobs.data.summary.members_collected,
                  })
                : null}
            </span>
            <Button size="small" icon={<ReloadOutlined />} onClick={() => void jobs.reload()}>
              {t('common:refresh')}
            </Button>
            <Tooltip title={latestBatchId ? t('groupIntel:collect.exportHint') : t('groupIntel:collect.noBatch')}>
              <Button
                size="small"
                icon={<DownloadOutlined />}
                loading={exporting}
                disabled={!latestBatchId}
                onClick={() => void exportZip()}
              >
                {t('groupIntel:collect.export')}
              </Button>
            </Tooltip>
          </Space>
        }
      >
        <Table<CollectJob>
          size="small"
          rowKey="task_id"
          loading={jobs.loading}
          dataSource={jobs.data?.jobs ?? []}
          columns={jobColumns}
          scroll={{ x: 960 }}
          pagination={false}
          locale={{ emptyText: t('groupIntel:collect.emptyJobs') }}
        />
      </Card>

      <BulkResultModal open={resultOpen} result={result} onClose={() => setResultOpen(false)} />
    </div>
  );
}
