# 智能馆长开发说明

## 目录

- `src/` Python 后端
- `web/` 零构建前端
- `配置/` 可提交的通用配置模板
- `tools/` 静态检查和开发工具
- `tests/` 测试代码
- `E:\穿书智能馆长开发\runtime/` 本机运行数据，不进入 Git
- `E:\穿书QA框架/` 隔离浏览器视觉测试

## 启动开发版

在本目录双击 `开图书馆-便携.bat`。启动脚本会把数据库和输入目录指向上一级的 `runtime/`。

也可以在 PowerShell 中运行：

```powershell
$env:PYTHONPATH = "src"
$env:CHUANSHU_DATA_DIR = "E:\穿书智能馆长开发\runtime\数据"
$env:CHUANSHU_INPUT_DIR = "E:\穿书智能馆长开发\runtime\输入"
python -m chuanshu --root (Get-Location).Path --port 8766 --no-browser
```

本机模型设置写入被 Git 忽略的 `配置/models.local.json`。可以从 `配置/models.local.example.json` 复制后填写实际模型路径。

## 提交前检查

```powershell
$env:PYTHONPATH = "src"
python -m compileall -q src
python -m unittest discover -s tests/v2 -v
python tools/check_style.py
node --check web/js/app.js
```

视觉验收使用 `D:\穿书QA框架\qa_session.py` 建立隔离副本。测试数据库和测试输入不会写入本目录。

## 体验优化约定：把「等待黑箱」改成「过程可见」

做任何耗时超过 3 秒的功能优化时，必须优先检查能否把「等待黑箱」改成「过程可见」，而不是只加一个转圈。评审与提交前按下面清单自检：

- **流式输出**：面向人的长文生成（对话、续写、散文脉络等）优先逐段出字；结构化 JSON 调用不得流式。
- **阶段进度**：长任务要展示当前阶段与步骤（如模型切换：校验档案 → 卸载旧模型 → 加载权重 → 健康检查），失败时明确回滚结果。
- **逐条反馈**：批量导入/扫描/归并不只给结束总数，要逐条列出已处理、待核定与未导入原因；能拿到上传进度时显示百分比。
- **状态可追踪**：排队任务显示排队位次/当前状态，完成后自动刷新并提示；阅读页单片脉络生成完成要自动载入并高亮新内容。
- **可中断**：长推理提供“停止”按钮并真正释放推理槽，保留已生成部分。
- **乐观更新**：确认脉络、审批提案等轻量写操作先更新界面，失败自动回滚并提示。
- **后台排队 + 完成通知**：馆长述职、轮班巡检、做梦整理等长任务不阻塞弹窗，排入后台并在完成时通过 SSE 通知。
- **首屏优先**：打开大书先渲染骨架屏或已有缓存，再异步补齐数据，避免整页空白等待。

当前已落地范例：助手流式输出与取消推理（`assistant.token` / `/api/v2/assistant/turns/{turn_id}/cancel`）、模型切换 `model.switch_progress`、后台任务 `steward.job_started/completed`、导入进度卡与逐条结果、阅读页脉络状态条与自动载入、确认/审批乐观更新、阅读页骨架屏。

## 开屏动画与 Three.js

开屏动画由 `web/intro.html` 使用 `web/assets/vendor/three-r128/` 渲染。粒子形状在页面内生成，当前没有根据书库内容生成场景的功能。

早期随仓库加入的 Three.js r170 原位于 `web/assets/vendor/three/`，从 Git 提交 `0b1346b` 可以取回代码及 MIT 许可证。它没有接入页面或书库数据。以后需要根据书库内容生成 3D 场景时，可以作为独立页面按需加载，读取现有的书库接口。

## Git 约定

每个提交只做一个主题，先跑测试再提交。运行数据、模型文件、密钥、日志和生成产物都不提交。发布包从干净的 Git 工作区生成。
