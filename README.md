# jg-news-digest

Pre-filters news for the morning digest so the digest reads one file instead of running 7 web searches.

- `feeds.json`: sources per topic. Edit this to change coverage.
- `news_digest.py`: fetches feeds, keeps the last 26 hours, drops opinion, previews, betting and rumors, merges duplicate headlines, and ranks by how many outlets cover a story.
- `latest.md`: the output the digest reads. `latest.json` is the same data, machine-readable.
- Runs daily at 11:47 UTC via GitHub Actions (`.github/workflows/digest.yml`), or on demand from the Actions tab.

Sports trade and signing reports are kept only when they name Schefter, Shams Charania, Rapoport, Pelissero or The Athletic, and are tagged `REPORTED`. Speculation ("exploring", "interested in", "in talks") is always dropped.

Failed feeds are listed at the bottom of `latest.md`.

Tests: `python3 -m unittest discover tests`
