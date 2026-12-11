"""历史失败记录的读者文案；原始诊断仍保留在显式打开的运行日志中。"""
import re


def failure_reason(reason, *, model_ready=False):
    text = str(reason or "")
    if re.search(r"10061|Connection refused|HTTP Error 503|urlopen|ConnectionRefused", text, re.I):
        return ("上次未能连接模型服务。服务已就绪，可重试。" if model_ready
                else "上次未能连接模型服务。启动服务后可重试。")
    if re.search(r"KeyboardInterrupt|进程退出码|进程已退出|Traceback", text, re.I):
        return "上次加工被中断，可手动继续。"
    if re.search(r"[A-Z]:[\\/]|WinError|File \"|line \d+", text):
        return "加工未完成，请查看运行日志后重试。"
    return text
