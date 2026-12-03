/**
 * MaterialThumb —— 素材库列表里的缩略图。
 *
 * 媒体文件接口要带 `Authorization`，`<img src>` 带不了，走 materialMedia 的
 * blob 缓存（与预览弹窗共用）；图片以外的类型没有可渲染的缩略图，按类型显示图标。
 */
import { FileOutlined, FileTextOutlined, PlayCircleOutlined } from '@ant-design/icons';
import type { MaterialKind, UUID } from '../../api/types';
import { useMaterialFileUrl } from './materialMedia';

export interface MaterialThumbProps {
  materialId: UUID;
  kind: MaterialKind;
  alt?: string;
  /** 边长（像素） */
  size?: number;
  onClick?: () => void;
}

export default function MaterialThumb({ materialId, kind, alt, size = 40, onClick }: MaterialThumbProps) {
  const isPhoto = kind === 'photo';
  const { url } = useMaterialFileUrl(materialId, isPhoto);

  let content;
  if (isPhoto && url) {
    content = (
      <img
        src={url}
        alt={alt ?? ''}
        title={alt}
        width={size}
        height={size}
        style={{ objectFit: 'cover', borderRadius: 6, display: 'block', background: 'rgba(0, 0, 0, 0.04)' }}
      />
    );
  } else {
    const Icon = kind === 'video' ? PlayCircleOutlined : kind === 'document' ? FileOutlined : FileTextOutlined;
    content = (
      <span
        title={alt}
        style={{
          width: size,
          height: size,
          borderRadius: 6,
          display: 'inline-flex',
          alignItems: 'center',
          justifyContent: 'center',
          background: 'rgba(0, 0, 0, 0.04)',
          color: 'rgba(0, 0, 0, 0.45)',
          fontSize: size * 0.45,
        }}
      >
        <Icon />
      </span>
    );
  }

  if (!onClick) return content;
  return (
    <button
      type="button"
      onClick={onClick}
      aria-label={alt}
      style={{ padding: 0, border: 0, background: 'none', cursor: 'pointer', lineHeight: 0 }}
    >
      {content}
    </button>
  );
}
