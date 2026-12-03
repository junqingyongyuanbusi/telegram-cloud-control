/**
 * 素材预览：按 Telegram 消息的样子渲染「媒体在上、配文在下」的同一条消息。
 * 发送侧 `_campaign_send_one` 用 send_file(caption=material.text)，本来就是一条消息。
 */
import { DownloadOutlined, FileOutlined } from '@ant-design/icons';
import { Alert, Button, Empty, Modal, Spin, theme, Typography } from 'antd';
import type { ReactNode } from 'react';
import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import type { MaterialOut } from '../../api/types';
import { formatNumber } from '../../utils/format';
import { toast } from '../../utils/feedback';
import { downloadMaterial, useMaterialFileUrl } from './materialMedia';

export interface MaterialPreviewProps {
  material: MaterialOut | null;
  onClose: () => void;
}

/** 与 Telegram 消息气泡接近的宽度与圆角 */
const BUBBLE_WIDTH = 420;

export default function MaterialPreview({ material, onClose }: MaterialPreviewProps) {
  const { t } = useTranslation('campaigns');
  const { token } = theme.useToken();
  const media = !!material && material.kind !== 'text';
  const { url, loading } = useMaterialFileUrl(material?.id, media);
  const [downloading, setDownloading] = useState(false);

  const save = async () => {
    if (!material) return;
    setDownloading(true);
    try {
      if (!(await downloadMaterial(material))) toast.error(t('materials.previewFailed'));
    } finally {
      setDownloading(false);
    }
  };

  const bubble = (content: ReactNode, caption?: string) => (
    <div
      style={{
        width: BUBBLE_WIDTH,
        maxWidth: '100%',
        margin: '0 auto',
        background: token.colorBgElevated,
        color: token.colorText,
        borderRadius: 12,
        overflow: 'hidden',
        boxShadow: token.boxShadowTertiary,
      }}
    >
      {content}
      {caption ? (
        <div
          style={{
            padding: '8px 12px 10px',
            whiteSpace: 'pre-wrap',
            wordBreak: 'break-word',
            color: token.colorText,
          }}
        >
          {caption}
        </div>
      ) : null}
    </div>
  );

  const mediaBody = () => {
    if (!material) return null;
    if (loading) {
      return (
        <div style={{ padding: 48, textAlign: 'center' }}>
          <Spin />
        </div>
      );
    }
    if (!url) return <Alert type="error" showIcon message={t('materials.previewFailed')} />;

    if (material.kind === 'photo') {
      return <img src={url} alt={material.name} style={{ width: '100%', display: 'block' }} />;
    }
    if (material.kind === 'video') {
      return <video src={url} controls style={{ width: '100%', display: 'block', background: '#000' }} />;
    }
    // 文件在 Telegram 里就是一张文件卡片，配文挂在卡片下面
    return (
      <div style={{ display: 'flex', alignItems: 'center', gap: 12, padding: '14px 12px' }}>
        <span
          style={{
            width: 44,
            height: 44,
            borderRadius: '50%',
            display: 'inline-flex',
            alignItems: 'center',
            justifyContent: 'center',
            background: token.colorPrimary,
            color: '#fff',
            fontSize: 22,
            flex: 'none',
          }}
        >
          <FileOutlined />
        </span>
        <div style={{ minWidth: 0 }}>
          <Typography.Text strong ellipsis style={{ display: 'block' }}>
            {material.original_name || material.name}
          </Typography.Text>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            {formatNumber(material.size_bytes)}
          </Typography.Text>
        </div>
      </div>
    );
  };

  const body = () => {
    if (!material) return null;
    if (material.kind === 'text') {
      if (!material.text) {
        return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t('materials.previewEmpty')} />;
      }
      return bubble(
        <div style={{ padding: '10px 12px', whiteSpace: 'pre-wrap', wordBreak: 'break-word' }}>{material.text}</div>,
      );
    }
    return bubble(mediaBody(), material.text?.trim() || undefined);
  };

  return (
    <Modal
      open={!!material}
      title={t('materials.previewTitle')}
      width={520}
      onCancel={onClose}
      destroyOnClose
      footer={[
        media ? (
          <Button key="download" icon={<DownloadOutlined />} loading={downloading} onClick={() => void save()}>
            {t('materials.download')}
          </Button>
        ) : null,
        <Button key="close" type="primary" onClick={onClose}>
          {t('materials.close')}
        </Button>,
      ]}
    >
      <div style={{ background: token.colorFillTertiary, padding: 20, borderRadius: 8 }}>{body()}</div>
    </Modal>
  );
}
