# Kindle Shelf

[English](https://www.google.com/search?q=./README.md) | [中文](https://www.google.com/search?q=.%2FREADME_CN.md)

A lightweight, self-hosted Kindle book manager and auto-converter built with FastAPI and **Calibre (`ebook-convert`)**. Designed specifically for Kindle E-Ink browsers with a clean, minimalist reading interface, zero proprietary conversion binaries, and multi-architecture Docker support (`linux/amd64` and `linux/arm64`).

## Features

- **Calibre conversion engine**: Uses open-source `ebook-convert` to handle `.epub`, `.azw3`, `.mobi`, `.azw`, `.prc`, `.txt`, `.html`, `.htm`, `.pdf`, `.docx`, `.rtf`, and `.fb2`. Chinese `.txt` files are decoded with UTF-8 / GB18030 fallback and automatically split into chapters.
- **Configurable output format**: Set `TARGET_FORMAT` to `mobi` (default, dual MOBI6+KF8), `azw3`, or `epub`.
- **Two ingestion paths**: Upload through the web admin panel (`/admin`) or drop files directly into the watched `/ingest` directory.
- **Kindle-optimized reader UI**:
  - Compact layout with responsive sizing for both 6-inch Kindles (`< 900px`) and Kindle Scribe (`>= 900px`).
  - Whole-row tap-to-download with uniform `2:3` grayscale book covers (240×360 JPEG, no gradients; toggleable on/off).
  - Automatic viewport-based pagination (no scrolling required on E-Ink).
  - Collapsible filter bar (search, multi-tag, author, sort), Shelf / Stats tabs, Light / Dark theme toggle, and full English / Chinese switching.
- **Web Admin (`/admin`)**: Custom site title, theme/language/comment/cover toggles, live instant search, author and multi-tag filters, author sorting (with Chinese pinyin support), batch edit/delete, and upload progress tracking.
- **Multi-arch ready**: Prebuilt images published via GitHub Actions for `linux/amd64` and `linux/arm64`.

## Quick Start (Docker)

### Pull from Docker Hub

```bash
docker run -d \
  --name kindle-shelf \
  -p 8090:8090 \
  -e TZ=Asia/Shanghai \
  -e TARGET_FORMAT=mobi \
  -e SCAN_INTERVAL=5 \
  -e KEEP_ORIGINAL=false \
  -v /path/to/data:/data \
  -v /path/to/ingest:/ingest \
  --restart unless-stopped \
  aivny/kindle-shelf:latest
```

### Or build locally with Docker Compose

```bash
docker compose up -d --build
```

### Access

- **Kindle reader**: `http://<NAS-IP>:8090/`
- **Admin panel**: `http://<NAS-IP>:8090/admin`
- **Health check**: `http://<NAS-IP>:8090/healthz`

> **NAS / fnOS networking tip**: In `bridge` mode, make sure TCP port `8090:8090` is mapped. If your container logs show `Uvicorn running on http://0.0.0.0:8090` but the page is unreachable from your LAN (for example due to host `iptables`/NAT or proxy/VPN container conflicts), switch the container network mode to **`host`**.

## Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `HTTP_PORT` | `8090` | Listening port inside the container |
| `TARGET_FORMAT` | `mobi` | Output format (`mobi`, `azw3`, or `epub`) |
| `SCAN_INTERVAL` | `5` | Seconds between `/ingest` folder scans |
| `KEEP_ORIGINAL` | `false` | Archive original uploaded files under `/data/originals` |
| `DATA_DIR` | `/data` | SQLite database, converted books, and cover cache directory |
| `INGEST_DIR` | `/ingest` | Watched drop folder for automatic import |
| `TZ` | `UTC` | Container timezone (e.g., `Asia/Shanghai`) |

## Build fnOS `.fpk` Package (Optional)

1. Build the local image: `docker build -t kindle-shelf:1.2.4 .`
2. On fnOS with `fnpack` installed, run: `bash scripts/build-fpk.sh`
