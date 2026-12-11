# 单书沉浸页

界面与交互来源：`归档/gemini功能-已落地/单本小说沉浸阅读完整工程包.zip` 的「单本小说沉浸阅读源码包」。
保留 Gemini 的封面、天气、正文、人物巨幕/选角轨道、六槽画板、经历、关系卡片和物证区结构。

正式入口：`/immersive/index.html?book=<书ID>`；`tab=cover/reader/dossier/exhibits` 定位板块。
书架点击默认封面，「阅读」直达正文，「查看人物图谱」直达本页人物档案。

`js/library-data.js` 将 `/api/immersive` 的当前书籍数据注入原型，`fusion-app.js` 保留原型交互并处理空资料。
原型的三套示例数据未导入运行页，不以示例故事、台词或物证填补真实数据。
`/api/novel` 为独立的只读原文章节接口，按需加载正文，不改解说的 plan.json。
解说与原文可切换，续读分别写入 `lastChunk` / `originalChapter`，进度请求按顺序提交。

图片按书和人物匹配，从本书封面和生成资产加载。
缺少物证或能力评分时隐藏对应区域。人物对话使用页面中配置的模型，手电筒和上锁笔记展示现有人物资料。
加工中心可提交封面和人物定妆照。生成结果从该书的 `输出/<书>/assets/manifest.json` 读取。

修改此页或 JS 中的 Tailwind 类后，运行项目根目录的 Tailwind 构建命令。
CSS 与 lucide 从本地加载，无需 CDN。
