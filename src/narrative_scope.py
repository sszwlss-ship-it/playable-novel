"""解说产物的输入范围。写入时记录，读取时与当前解说比对。"""
import hashlib
import json
from pathlib import Path

import bookinfo
from graph_core import recap_files


def fingerprint(value):
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def snapshot(path, text=None, total=None, *, progress=None):
    if path is None or not Path(path).exists():
        return None
    path = Path(path)
    if text is None:
        if path.is_dir():
            parts = [(file.name, file.read_text(encoding='utf-8', errors='ignore'))
                     for file in recap_files(path)]
            return {'done': 0, 'total': None, 'digest': fingerprint(parts)}
        text = path.read_text(encoding='utf-8', errors='ignore')
        try:
            plan = json.loads(Path(str(path) + '.plan.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            plan = None
        chunks = plan.get('chunks') if isinstance(plan, dict) else None
        total = len(chunks) if isinstance(chunks, list) and chunks else None
    done = bookinfo.read_progress(text) if progress is None else progress
    if total:
        done = {index: length for index, length in done.items() if index < total}
    return {'done': len(done), 'total': total, 'digest': fingerprint(text)}


def unresolved(scope):
    return not scope or not scope.get('total') or scope['done'] < scope['total']


def describe(scope):
    if not scope or not scope.get('total'):
        return '覆盖范围待核实'
    done, total = scope['done'], scope['total']
    return f'覆盖 {done}/{total} 片（{100 * done / total:.1f}%）'
