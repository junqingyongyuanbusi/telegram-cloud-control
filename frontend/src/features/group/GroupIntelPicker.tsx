/**
 * 「从群情报选可发言群」按钮 + 选群弹窗。
 *
 * 数据形态：目标群字段是纯文本，一行一个链接（邀请链接优先，公开群用 @用户名）。
 * 本组件只做两件事，选中后把链接去重合并回表单字段，不碰提交逻辑：
 * - 列表按群情报的 speakable 过滤，只能勾到「可发言」的群；
 * - 跨分页保留已选，表头勾选只覆盖当前页，另有「全选筛选结果」按同一条件翻完所有页。
 *
 * 需要外层 antd Form 上下文（Form.useFormInstance），字段名默认 targets。
 */
import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Button, Form, Input, Modal, Select, Space, Table, Tag, Tooltip } from 'antd';
import type { ColumnsType } from 'antd/es/table';
import { CheckSquareOutlined, PlusOutlined, ReloadOutlined } from '@ant-design/icons';
import { groupIntelApi } from '../../api/endpoints';
import type { GroupProfileOut } from '../../api/types';
import { useAsyncData } from '../../hooks/useAsyncData';
import { toast } from '../../utils/feedback';
import { formatNumber } from '../../utils/format';
import { languageLabel, languageOptions } from '../../utils/region';

const PAGE_SIZE = 20;
/** 后端 page_size 上限 */
const MAX_PAGE_SIZE = 200;

/** 目标群文本按行/逗号切成链接列表，与页面上的 splitField 同规则 */
function splitLinks(value?: unknown): string[] {
  return String(value ?? '')
    .split(/[\n,]/)
    .map((item) => item.trim())
    .filter(Boolean);
}

function linkOf(item: GroupProfileOut): string {
  return item.invite_link || (item.username ? `@${item.username}` : '');
}

export default function GroupIntelPickerButton({ fieldName = 'targets' }: { fieldName?: string }) {
  const { t } = useTranslation(['campaigns', 'common']);
  const form = Form.useFormInstance();
  const [open, setOpen] = useState(false);
  const [keyword, setKeyword] = useState('');
  const [language, setLanguage] = useState<string | undefined>(undefined);
  const [page, setPage] = useState(1);
  const [pickingAll, setPickingAll] = useState(false);
  // 跨分页保留选择：tg_chat_id → 可直接使用的链接
  const [picked, setPicked] = useState<Record<string, string>>({});

  const groups = useAsyncData(
    () =>
      open
        ? groupIntelApi.profiles({
            q: keyword || undefined,
            speakable: true,
            language,
            page,
            page_size: PAGE_SIZE,
          })
        : Promise.resolve(null),
    [open, keyword, language, page],
  );

  const columns: ColumnsType<GroupProfileOut> = [
    {
      title: t('campaigns:joinAndSend.colGroupName'),
      dataIndex: 'title',
      render: (value: string, record) => (
        <span className="tg-stack" style={{ gap: 2 }}>
          <span>{value || t('campaigns:joinAndSend.unnamedGroup')}</span>
          <span className="tg-muted" style={{ fontSize: 'var(--tg-font-size-xs)' }}>
            {record.username ? `@${record.username}` : record.tg_chat_id}
          </span>
        </span>
      ),
    },
    {
      title: t('campaigns:joinAndSend.colLanguage'),
      dataIndex: 'language',
      width: 90,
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
      title: t('campaigns:joinAndSend.colMembers'),
      dataIndex: 'member_count',
      width: 90,
      render: (value: number | null) => (value ? formatNumber(value) : '—'),
    },
    {
      title: t('campaigns:joinAndSend.colSpeak'),
      dataIndex: 'send_permission',
      width: 90,
      render: (value: string | null) =>
        value === 'open' ? (
          <Tag color="green">{t('campaigns:joinAndSend.speakOpen')}</Tag>
        ) : value === 'pending' ? (
          <Tag color="gold">{t('campaigns:joinAndSend.speakPending')}</Tag>
        ) : (
          <Tag color={value === 'restricted' ? 'red' : undefined}>
            {value === 'restricted'
              ? t('campaigns:joinAndSend.speakRestricted')
              : t('campaigns:joinAndSend.speakUnverified')}
          </Tag>
        ),
    },
  ];

  /** 勾选变化：当前页按本次勾选覆盖，其他页已选的保留 */
  const onPick = (keys: string[]) => {
    const next = { ...picked };
    (groups.data?.items ?? []).forEach((item) => {
      const key = String(item.tg_chat_id);
      if (keys.includes(key)) {
        next[key] = linkOf(item);
      } else {
        delete next[key];
      }
    });
    setPicked(next);
  };

  /** 全选当前筛选结果：表格是服务端分页，表头勾选只覆盖当前这 20 条 */
  const pickAllFiltered = async () => {
    setPickingAll(true);
    try {
      const next: Record<string, string> = {};
      for (let pageNo = 1; ; pageNo += 1) {
        const res = await groupIntelApi.profiles({
          q: keyword || undefined,
          speakable: true,
          language,
          page: pageNo,
          page_size: MAX_PAGE_SIZE,
        });
        for (const item of res.items) {
          const link = linkOf(item);
          if (link) next[String(item.tg_chat_id)] = link;
        }
        if (!res.items.length || pageNo * MAX_PAGE_SIZE >= res.total) break;
      }
      setPicked(next);
      if (!Object.keys(next).length) {
        toast.warning(t('campaigns:joinAndSend.pickerSelectAllEmpty'));
      }
    } catch {
      /* client 已统一提示 */
    } finally {
      setPickingAll(false);
    }
  };

  const apply = () => {
    const links = Object.values(picked).filter((link): link is string => Boolean(link));
    if (!links.length) {
      toast.warning(t('campaigns:joinAndSend.warnNoLink'));
      return;
    }
    const merged = Array.from(new Set([...splitLinks(form.getFieldValue(fieldName)), ...links]));
    form.setFieldValue(fieldName, merged.join('\n'));
    setPicked({});
    setOpen(false);
  };

  return (
    <>
      <Space wrap style={{ marginBottom: 'var(--tg-space-sm)' }}>
        <Button size="small" icon={<PlusOutlined />} onClick={() => setOpen(true)}>
          {t('campaigns:joinAndSend.pickFromIntel')}
        </Button>
        <span className="tg-muted">{t('campaigns:joinAndSend.onePerLineLimit')}</span>
      </Space>
      <Modal
        open={open}
        title={t('campaigns:joinAndSend.pickerModalTitle')}
        width={820}
        okText={t('campaigns:joinAndSend.pickerModalOk', { count: Object.keys(picked).length })}
        okButtonProps={{ disabled: !Object.keys(picked).length }}
        onOk={apply}
        onCancel={() => {
          setOpen(false);
          setPicked({});
        }}
      >
        <Space wrap style={{ marginBottom: 'var(--tg-space-md)' }}>
          <Input.Search
            allowClear
            placeholder={t('campaigns:joinAndSend.pickerSearchPlaceholder')}
            style={{ width: 300 }}
            onSearch={(value) => {
              setPage(1);
              setKeyword(value);
            }}
          />
          <Select
            allowClear
            value={language}
            placeholder={t('campaigns:joinAndSend.pickerLanguage')}
            style={{ width: 170 }}
            showSearch
            optionFilterProp="label"
            onChange={(value?: string) => {
              setLanguage(value);
              setPage(1);
            }}
            options={languageOptions(groups.data?.summary.languages, language)}
          />
          <Button icon={<ReloadOutlined />} onClick={() => void groups.reload()}>
            {t('common:refresh')}
          </Button>
          <Button
            icon={<CheckSquareOutlined />}
            loading={pickingAll}
            onClick={() => void pickAllFiltered()}
          >
            {t('campaigns:joinAndSend.pickerSelectAll', { count: groups.data?.total ?? 0 })}
          </Button>
          {Object.keys(picked).length ? (
            <Button type="link" size="small" onClick={() => setPicked({})}>
              {t('campaigns:joinAndSend.pickerClearSelection')}
            </Button>
          ) : null}
          <span className="tg-muted">{t('campaigns:joinAndSend.pickerHint')}</span>
        </Space>
        <Table<GroupProfileOut>
          size="small"
          rowKey={(record) => String(record.tg_chat_id)}
          columns={columns}
          dataSource={groups.data?.items ?? []}
          loading={groups.loading}
          rowSelection={{
            selectedRowKeys: Object.keys(picked),
            onChange: (keys) => onPick(keys.map(String)),
            getCheckboxProps: (record) => ({ disabled: !linkOf(record) }),
          }}
          pagination={{
            current: page,
            pageSize: PAGE_SIZE,
            total: groups.data?.total ?? 0,
            showSizeChanger: false,
            onChange: (next) => setPage(next),
          }}
        />
      </Modal>
    </>
  );
}
