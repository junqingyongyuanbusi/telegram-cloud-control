import { useEffect, useState } from 'react';
import { healthApi } from '../api/endpoints';

const FALLBACK_VERSION = typeof __APP_VERSION__ === 'string' ? __APP_VERSION__ : '';

/**
 * 获取当前运行版本号：
 * - 初始使用构建期注入的 __APP_VERSION__（源自仓库根 VERSION），首屏无闪烁；
 * - 挂载后请求后端 /health 获取实时运行版本，确保仅重建后端容器时登录页与侧栏也能保持一致。
 */
export function useAppVersion(): string {
  const [version, setVersion] = useState<string>(FALLBACK_VERSION);

  useEffect(() => {
    let alive = true;
    void healthApi
      .live()
      .then((res) => {
        if (alive && res?.version) setVersion(res.version);
      })
      .catch(() => {
        /* 后端暂不可达时沿用构建期版本 */
      });
    return () => {
      alive = false;
    };
  }, []);

  return version;
}
