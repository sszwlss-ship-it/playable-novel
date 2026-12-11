/* 原文章节和解说分片各有书签，续读使用上次的阅读模式。 */
window.readingPosition = function (reading, hasSource) {
  const saved = reading || {};
  const source = hasSource && saved.mode !== 'recap'
    && (saved.mode === 'source' || Number(saved.originalChapter) > 0);
  const no = Number(source ? saved.originalChapter : saved.lastChunk) || 0;
  const mode = source || (hasSource && !no) ? 'source' : 'recap';
  return {mode, no, label: no ? (mode === 'source' ? '原文 · 目录第 ' + no + ' 项' : '解说 · 第 ' + no + ' 片') : ''};
};
