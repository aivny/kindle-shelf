# Kindle Shelf

[English](./README.md) | [简体中文](./readmeCN.md)

**Kindle Shelf** is a lightweight, self-hosted web bookshelf and e-book conversion tool designed for e-ink devices (like Kindle) and modern browsers. Built with a focus on academic serif typography and distraction-free reading management, it supports Docker and fnOS (`.fpk`) deployments.

## ✨ Features

### E-Ink & Reading Experience
- **Kindle-Optimized UI**: Non-scrolling pagination designed specifically for e-ink displays to avoid ghosting and sluggish scrolling.
- **Tap-to-Download**: Clean row-based layout—simply tap a book row to download directly without cluttered per-book buttons.
- **Customizable Appearance**: Switch between **Dark / Light** modes, toggle **book cover visibility** (with optional grayscale mode for e-ink), and customize your **site name**.
- **Bilingual Support**: Seamless switching between **English** and **Chinese (EN/ZH)** interfaces.

### Library Management
- **Format Conversion**: Integrated with Calibre (`ebook-convert`) for automatic format conversion (e.g., to MOBI / AZW3 / EPUB) suitable for Kindle devices.
- **Multi-Tag Intersection Filtering**: Filter books by combining multiple tags simultaneously, complete with live item counts and total result indicators.
- **Smart Sorting & Numbering**: Sort books by author initials, filter by author, or use custom book numbering.
- **Notes & Batch Actions**: Add italic quoted comments/reviews to books, use the live search filter, save changes in a single batch action, and perform batch deletions with confirmation prompts.

## 🚀 Deployment

### Option 1: Docker (Recommended)

Images are available on both **Docker Hub** and **GitHub Container Registry (GHCR)**.

```bash
docker run -d \
  --name kindle-shelf \
  -p 8080:8080 \
  -v /path/to/your/books:/app/books \
  -v /path/to/your/data:/app/data \
  --restart unless-stopped \
  aivny/kindle-shelf:latest
```

*Or pull from GHCR:*
```bash
docker pull ghcr.io/aivny/kindle-shelf:latest
```

### Option 2: Docker Compose

```yaml
version: "3.8"
services:
  kindle-shelf:
    image: aivny/kindle-shelf:latest
    container_name: kindle-shelf
    restart: unless-stopped
    ports:
      - "8080:8080"
    volumes:
      - ./books:/app/books
      - ./data:/app/data
```

### Option 3: fnOS (飞牛 NAS)
If you are using **fnOS**, you can install the pre-built `.fpk` package directly from the [Releases](https://github.com/aivny/kindle-shelf/releases) page.

> **Note:** Make sure to map the ports and use `bridge` network mode (default) to avoid potential conflicts with host-network containers like Tailscale.

## 🛠️ Development & Local Build

If you want to build the Docker image locally:

```bash
git clone [https://github.com/aivny/kindle-shelf.git](https://github.com/aivny/kindle-shelf.git)
cd kindle-shelf
docker build -t kindle-shelf:local .
```

## 📄 License

This project is open source and available under the [MIT License](LICENSE).
