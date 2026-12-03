/**
 * 素材预览：文字看正文，图片 / 视频直接播放，PDF 内嵌，其余类型提示下载。
 */
import { DownloadOutlined } from '@ant-design/icons';
import { Alert, Button, Empty, Modal, Spin, Typography } from 'antd';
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

export default function MaterialPreview({ material, onClose }: MaterialPreviewProps) {
  const { t } = useTranslation('campaigns');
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

  const body = () => {
    if (!material) return null;
    if (material.kind === 'text') {
      return material.text ? (
        <Typography.Paragraph style={{ whiteSpace: 'pre-wrap', marginBottom: 0 }}>
          {material.text}
        </Typography.Paragraph>
      ) : (
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t('materials.previewEmpty')} />
      );
    }
    if (loading) {
      return (
        <div style={{ padding: 48, textAlign: 'center' }}>
          <Spin />
        </div>
      );
    }
    if (!url) return <Alert type="error" showIcon message={t('materials.previewFailed')} />;

    if (material.kind === 'photo') {
      return <img src={url} alt={material.name} style={{ maxWidth: '100%', maxHeight: '65vh', display: 'block', margin: '0 auto' }} />;
    }
    if (material.kind === 'video') {
      return <video src={url} controls style={{ maxWidth: '100%', maxHeight: '65vh', display: 'block', margin: '0 auto' }} />;
    }
    if (material.mime_type === 'application/pdf') {
      return <iframe title={material.name} src={url} style={{ width: '100%', height: '65vh', border: 0 }} />;
    }
    return (
      <Alert
        type="info"
        showIcon
        message={t('materials.previewUnsupported')}
        description={[material.original_name, material.size_bytes ? formatNumber(material.size_bytes) : ''].filter(Boolean).join(' · ')}
      />
    );
  };

  return (
    <Modal
      open={!!material}
      title={material?.name}
      width={760}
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
      {body()}
    </Modal>
  );
}
