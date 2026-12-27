# Kindle Shelf

[English](./README.md) | [简体中文](./README_CN.md)

**Kindle Shelf** is a lightweight, self-hosted web bookshelf and e-book conversion tool designed for e-ink devices (like Kindle) and modern browsers. Built with a focus on academic serif typography and distraction-free reading management, it supports Docker and fnOS (`.fpk`) deployments.

## ✨ Features

### E-Ink & Reading Experience
- **Kindle-Optimized UI**: Non-scrolling pagination designed specifically for e-ink displays to avoid ghosting and sluggish scrolling.
- **Tap-to-Download**: Clean row-based layout—simply tap a book row to download directly without cluttered per-book buttons.
- **Customizable Appearance**: Switch between **Dark / Light** modes, toggle **book cover visibility**, and customize your **site name**.
- **Bilingual Support**: Seamless switching between **English** and **Chinese (EN/ZH)** interfaces.

### Library Management
- **Format Conversion**: Integrated with Calibre (`ebook-convert`) for automatic format conversion (e.g., to MOBI / AZW3 / EPUB) suitable for Kindle devices.
- **Multi-Tag Intersection Filtering**: Filter books by combining multiple tags simultaneously, complete with live item counts and total result indicators.
- **Smart Sorting & Numbering**: Sort books by author initials or use custom book numbering.
- **Notes & Batch Actions**: Add italic quoted comments/reviews to books, use the right-floating batch save bar, and perform batch deletions with confirmation prompts.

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
