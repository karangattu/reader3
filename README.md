# Reader3

Reader3 is a small, self-hosted reader for EPUB and PDF books. I built it to keep my own library in one place and read in the browser without accounts, subscriptions, or a cloud service in between.

## Local setup

Requirements:

- Python 3.12+
- `uv`

Install dependencies:

```bash
uv sync
```

Run locally:

```bash
uv run python launcher.py
```

The app opens in your browser. Upload a book to start reading.

## Screenshots

![Library](assets/library.png)

![Reader](assets/reader.png)
