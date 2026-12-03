/**
 * 素材文件接口需要 `Authorization`，`<img>` / `<video>` / `<a href>` 都带不上，
 * 统一先 fetch 成 blob 再转 objectURL；按素材 id 缓存，列表缩略图和预览弹窗共用。
 */
import { useEffect, useState } from 'react';
import { getToken } from '../../api/client';
import type { MaterialOut, UUID } from '../../api/types';

/** 只缓存成功结果；失败不落缓存，重新打开预览还能再试 */
const cache = new Map<string, string>();
const pending = new Map<string, Promise<string | null>>();

async function load(id: UUID): Promise<string | null> {
  const hit = cache.get(id);
  if (hit) return hit;
  const running = pending.get(id);
  if (running) return running;
  const task = (async () => {
    try {
      const token = getToken();
      const res = await fetch(`/api/materials/${id}?download=true`, {
        headers: token ? { Authorization: `Bearer ${token}` } : undefined,
      });
      if (!res.ok) return null;
      const url = URL.createObjectURL(await res.blob());
      cache.set(id, url);
      return url;
    } catch {
      return null;
    } finally {
      pending.delete(id);
    }
  })();
  pending.set(id, task);
  return task;
}

/** 素材文件的 objectURL；media 为 false 时不请求（文字素材没有文件） */
export function useMaterialFileUrl(id: UUID | undefined, media: boolean) {
  const [url, setUrl] = useState<string | null>(() => (id && media ? cache.get(id) ?? null : null));
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    if (!id || !media) return;
    const hit = cache.get(id);
    if (hit) {
      setUrl(hit);
      setLoading(false);
      return;
    }
    let alive = true;
    setUrl(null);
    setLoading(true);
    void load(id).then((next) => {
      if (!alive) return;
      setUrl(next);
      setLoading(false);
    });
    return () => {
      alive = false;
    };
  }, [id, media]);

  return { url, loading };
}

/** 带鉴权下载；返回 false 表示文件拉取失败 */
export async function downloadMaterial(material: MaterialOut): Promise<boolean> {
  const url = await load(material.id);
  if (!url) return false;
  const link = document.createElement('a');
  link.href = url;
  link.download = material.original_name || material.name || 'material';
  document.body.appendChild(link);
  link.click();
  link.remove();
  return true;
}
