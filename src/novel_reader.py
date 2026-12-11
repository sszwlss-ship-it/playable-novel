"""只读原文章节目录；与解说切片计划独立，不写入或重算加工计划。"""
from functools import lru_cache

import bookinfo
import config
import reader_data


@lru_cache(maxsize=8)
def _chapters(path, modified, size):
    lines = bookinfo._read_lines_raw(path)
    # 与书架统计共用真实章/节/回/卷/集识别；仅无标题时按字数分页。
    headings = bookinfo.parse(lines)
    if headings:
        starts = [(line - 1, lines[line - 1].strip()) for line, _ in headings]
        if starts[0][0] > 0 and any(line.strip() for line in lines[:starts[0][0]]):
            starts.insert(0, (0, "卷首"))
    else:
        # 无章标题仅做阅读分页，不改变解说片号。
        starts, chars = [(0, "原文 · 第 1 节")], 0
        for i, line in enumerate(lines):
            chars += len(line)
            if chars >= 8000 and i + 1 < len(lines):
                starts.append((i + 1, f"原文 · 第 {len(starts) + 1} 节"))
                chars = 0
    result = []
    for index, (start, title) in enumerate(starts):
        end = starts[index + 1][0] if index + 1 < len(starts) else len(lines)
        result.append({"no": index + 1, "title": title, "startLine": start + 1, "endLine": end,
                       "text": "\n".join(lines[start:end]).strip()})
    return result


def read_novel(book, chapter=None):
    if not reader_data.is_safe_book_id(book):
        raise ValueError("书名不合法")
    path = (config.ROOT / f"{book}.txt").resolve()
    if config.ROOT.resolve() not in path.parents:
        raise ValueError("原文路径越界")
    if not path.is_file():
        raise FileNotFoundError("原文不存在")
    info = path.stat()
    rows = _chapters(str(path), info.st_mtime_ns, info.st_size)
    if chapter is None:
        return {"bookId": book, "chapters": [{k: v for k, v in row.items() if k != "text"} for row in rows], "total": len(rows)}
    if isinstance(chapter, bool) or not isinstance(chapter, int) or chapter < 1 or chapter > len(rows):
        raise IndexError("章节不存在")
    return dict(rows[chapter - 1], bookId=book)
