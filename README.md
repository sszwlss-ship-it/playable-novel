# 穿书智能馆长

穿书智能馆长是运行在本机的小说书库，支持批量导入 TXT、生成故事脉络、查看人物关系和分幕档案。当前版本为 `2.9.0`。

## 运行

在 Windows 安装 Python 3.11 或更高版本，解压后双击 `开图书馆-便携.bat`，打开 `http://127.0.0.1:8766/`。数据库、输入小说、导出物和缓存保存在程序目录旁的 `runtime/`。

需要本地模型时，将 `配置/models.local.example.json` 复制为 `配置/models.local.json`，填写本机权重路径后再使用对应模型。书稿、数据库和模型权重由使用者自行准备。

升级旧版前请备份原来的书库目录。GitHub 上的 `v0.1.0` 采用早期运行目录结构，本版使用 `runtime/`。从该版本升级时，先在单独目录启动本版验证，再通过导入功能导入 TXT 原稿。

## 开发

开发说明见 [README_DEV.md](README_DEV.md)。架构、规范和历史文档见 [文档/README.md](文档/README.md)。

提交前运行：

```powershell
$env:PYTHONPATH = "src"
python -m compileall -q src
python tools/check_style.py
node --check web/js/app.js
```

项目许可沿用 [CC BY-NC-SA 4.0](LICENSE)。第三方组件的许可随文件提供。
