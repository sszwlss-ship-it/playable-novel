"""清洗模型以字符串表达的空值；写入和读取旧产物使用同一规则。"""


def clean_missing(value):
    if isinstance(value, str):
        return None if value.strip().lower() in ("", "null", "none") else value
    if isinstance(value, dict):
        return {key: clean_missing(item) for key, item in value.items()}
    if isinstance(value, list):
        return [clean for item in value if (clean := clean_missing(item)) is not None]
    return value
