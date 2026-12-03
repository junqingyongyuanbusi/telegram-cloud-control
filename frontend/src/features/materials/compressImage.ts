/**
 * 上传前压缩大图。
 *
 * 跨境上行只有几十 KB/s，一张手机原图要传几分钟；Telegram 的 photo 消息本来
 * 也会再压到 1280 长边，所以先在浏览器里缩到 1920、JPEG 0.85，画质损失可忽略。
 * 只处理 jpeg/png，gif 动图和 webp 原样返回。
 */

const MAX_EDGE = 1920;
const QUALITY = 0.85;
/** 小于这个体积不值得压，直接传原图 */
const MIN_BYTES = 300 * 1024;

export async function compressImage(file: File): Promise<File> {
  if (!/^image\/(jpeg|png)$/.test(file.type) || file.size <= MIN_BYTES) return file;
  try {
    const bitmap = await createImageBitmap(file, { imageOrientation: 'from-image' });
    const scale = Math.min(1, MAX_EDGE / Math.max(bitmap.width, bitmap.height));
    const canvas = document.createElement('canvas');
    canvas.width = Math.max(1, Math.round(bitmap.width * scale));
    canvas.height = Math.max(1, Math.round(bitmap.height * scale));
    const context = canvas.getContext('2d');
    if (!context) {
      bitmap.close();
      return file;
    }
    context.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
    bitmap.close();
    const blob = await new Promise<Blob | null>((resolve) =>
      canvas.toBlob(resolve, 'image/jpeg', QUALITY),
    );
    if (!blob || blob.size >= file.size) return file;
    return new File([blob], `${file.name.replace(/\.[^.]+$/, '')}.jpg`, { type: 'image/jpeg' });
  } catch {
    // 浏览器不支持解码或图片损坏时，退回原文件让后端决定
    return file;
  }
}
