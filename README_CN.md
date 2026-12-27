# Kindle Shelf（Calibre 版 · 飞牛 OS 标准应用）

[English](https://www.google.com/search?q=./README.md) | [中文](https://www.google.com/search?q=.%2FREADME_CN.md)

自建 Kindle 图书管理与自动转码网站，使用开源 **Calibre (`ebook-convert`)** 作为转换后端，无闭源组件再分发风险，支持通过环境变量灵活切换输出格式（`mobi` / `azw3` / `epub`）。

## 主要特性
- **转码引擎**：Calibre (`ebook-convert`)，支持 `epub`、`azw3`、`mobi`、`azw`、`prc`、`txt`、`html`、`htm`、`pdf`、`docx`、`rtf`、`fb2` 等常见格式；中文 `txt` 会先按 UTF-8 / GB18030 解码并自动分章。
- **灵活输出格式**：通过环境变量 `TARGET_FORMAT` 控制（默认 `mobi`，以后如需切换只需改为 `azw3` 或 `epub`）。
- **双通道入库**：支持网页上传与监视目录 `ingest/` 自动扫描入库。
- **Kindle 优化前端**：紧凑列表、整行点击下载、无滚动自动分页、书架/统计双标签（概览、标签分布、最近添加）、浅色/深色主题切换。
- **管理后台 (`/admin`)**：自定义书库名称、主题切换、一句话书评开关、多标签编辑与筛选、作者拼音排序、分页、单条/批量删除。
- **多架构友好**：不再依赖 x86_64 专有二进制，GitHub Actions 可直接构建 `linux/amd64` 与 `linux/arm64` 镜像并推送到 GHCR / Docker Hub。

## 直接使用 Docker 启动

```bash
docker compose up -d --build
```

启动后访问：
- Kindle 阅读端：`http://<NAS-IP>:8090/`
- 管理后台：`http://<NAS-IP>:8090/admin`
- 健康检查：`http://<NAS-IP>:8090/healthz`

## 打包飞牛 OS `.fpk`（可选）

1. 在本地先构建镜像：`docker build -t kindle-shelf:1.0.0 .`
2. 在装有 `fnpack` 的飞牛 OS 上运行：`bash scripts/build-fpk.sh`
