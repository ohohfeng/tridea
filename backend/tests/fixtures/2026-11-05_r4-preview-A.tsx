/* R4 A · 详情抽屉内嵌预览。把本片段的 CSS 追加到 FilesPage.tsx 的 <style>，把 R4DrawerPreview 插到 .drw-body 顶部。 */
import React from 'react'

export type R4PreviewDetail = {
  id: string; rel_path: string; host_path: string; size: number; status: string;
  mtime: string | null; first_seen: string | null;
  content_age_days: number | null; path_age_days: number | null;
  has_preview: boolean; preview_url: string | null;
};

export const R4_PREVIEW_NOTICE = '预览是检索辅助，不是唯一真源，AI 决策仍需自己过目';

export const R4A_CSS = `
.v4shell .r4a-preview{margin:0 0 12px;padding:9px;border:1px solid var(--border);border-radius:var(--radius-sm);background:var(--surface2)}
.v4shell .r4-img{display:block;max-width:100%;width:auto;height:auto;border:1px solid var(--border);border-radius:var(--radius-sm);background:var(--bg2)}
.v4shell .r4-notice{font-size:11px;line-height:1.6;color:var(--muted);margin-top:7px}
`;

export function R4DrawerPreview({ detail }: { detail: R4PreviewDetail }) {
  if (!detail.has_preview || !detail.preview_url) return null;
  const preview_url = detail.preview_url;
  return (
    <section className="r4a-preview" data-preview-frame data-file-id={detail.id}>
      <div className="drw-sec">图片预览 · 原图字节</div>
      <img className="r4-img" src={preview_url} alt={detail.rel_path + ' 的图片预览'} data-preview-img />
      <div className="r4-notice" data-preview-notice>{R4_PREVIEW_NOTICE}</div>
    </section>
  );
}
