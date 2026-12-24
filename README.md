# 我的书库（轻量 KindleGen 版 · 飞牛 OS 标准应用）

超轻量自建 Kindle 图书管理与自动转码网站（无需安装 Calibre / Qt）：
- **转码引擎**：`kindlegen` + 纯 Python（自动读取 EPUB 元数据、自动把 UTF-8 / GB18030 `.txt` 按章转成 HTML 再转 `.mobi`；`.mobi/.azw/.prc` 直接入库）
- **支持格式**：`.epub`、`.mobi`、`.azw`、`.prc`、`.txt`、`.html`、`.htm`（需 Linux **x86_64** 架构）
- **功能清单**：
  - 网页上传 + 监控文件夹双通道导入
  - 学术衬线字体排版 + 现代简约中文界面
  - Kindle 端**紧凑目录行 + 真实 `window.innerHeight` 无滚动自适应分页**（极简 ES5 脚本，老 Kindle 也能跑，且自带纯服务端分页兜底）
  - 自定义网站名称、深色/浅色模式（两端同步）
  - 按作者拼音首字母排序与紧凑下拉筛选
  - 一句话评语（后台可开关、逐书编辑）
  - 批量删除与二次确认弹窗
  - 飞牛 `.fpk` 模板默认 `pull_policy: never`，支持本地构建无需 GHCR

## 部署步骤

1. 将 Linux x86_64 版 `kindlegen` 放入项目 `bin/kindlegen`。
2. 在飞牛本地构建镜像：
   ```bash
   docker build -t kindle-shelf:1.0.0 .
   ```
   （想直接跑体验，也可以跳过 `.fpk` 打包，直接执行 `docker compose up -d --build`。）
3. 下载官方 `fnpack`（https://developer.fnnas.com/docs/guide/）后打包：
   ```bash
   ./scripts/build-fpk.sh kindle-shelf 1.0.0
   ```
4. 上传 `fnos/` 里生成的 `.fpk` 到飞牛 **应用中心 → 设置 → 手动安装应用**。
