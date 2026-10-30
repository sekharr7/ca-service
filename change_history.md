# Change History

This document tracks all architecture updates, performance optimizations, bug fixes, and database migrations for the Current Affairs Service pipeline.

---

## [2026-10-30]

### 1. Upfront Link Pre-Screening & Single-Query Deduplication
- **Component**: `current_affairs/excel_processor.py`
- **Details**:
  - Implemented an upfront pre-screening pass that scans all candidate rows before initializing the browser or scraper.
  - Replaced sequential row-by-row duplicate database checks with a single batched SQL `IN (...)` query against `mntor_dev.mtr_current_affairs_edk`.
  - Automatically identifies missing URLs, unsupported formats (PDFs, media, e-paper), missing dates, and duplicates in memory in ~10ms.
  - If all rows are duplicates or invalid, the pipeline marks and logs them immediately and exits in under 2 seconds, completely bypassing `AsyncWebCrawler` (Chromium) startup.

### 2. Immediate Background Image Generation on Article 1
- **Components**: `current_affairs/excel_processor.py`, `current_affairs/pipeline.py`
- **Details**:
  - Replaced the event-loop-bound `asyncio.Semaphore` task dispatch with a dedicated `ThreadPoolExecutor(max_workers=3, thread_name_prefix="ca_img_worker")`.
  - As soon as Article 1 finishes database commit, image generation is dispatched immediately via `image_executor.submit()`, launching in an OS thread right away without waiting for subsequent rows or event-loop ticks.
  - Max concurrency is strictly enforced at 3.
  - Allows image generation to run fully in parallel while subsequent articles are scraped and synthesized.

### 3. Non-Blocking LLM Synthesis & Taxonomy Classification
- **Component**: `current_affairs/pipeline.py`
- **Details**:
  - Wrapped `generate_content` and `classify_topic_subtopic` with `await asyncio.to_thread(...)`.
  - Prevents synchronous Azure OpenAI and Perplexity HTTP network requests from freezing the main Python asyncio event loop during the 15–25s synthesis duration.

### 4. Fast-Failure Image Generation Timeout
- **Components**: `current_affairs/config.py`, `.env`
- **Details**:
  - Reduced `IMAGE_TIMEOUT` from `120.0s` to `65.0s`.
  - Stalled or dropped Azure OpenAI image requests now timeout within ~65s rather than blocking worker threads for 2 minutes, recovering twice as fast via exponential retry backoff.

### 5. Fix: Subtitle Parsing on Bare Section Labels
- **Components**: `current_affairs/synthesizer.py`, `current_affairs/validator.py`
- **Details**:
  - Fixed an issue where the LLM generated `##### Description` on its own header line followed by the actual text on the subsequent line. Previously, the parser assigned the literal string `"Description"` as the subtitle, which failed length validation (`len < 20`).
  - Updated `split_markdown_sections()` to strip leading label prefixes and skip bare label lines (`Description`, `[Topic Name]`, `Subtitle`, etc.), extracting the actual description text.
  - Added fallback logic to inspect subsequent lines or derive from the first takeaway bullet in `body` if subtitle is empty or `< 20` characters.
  - Added `"description in 15-20 words"` to `DUMMY_CONTENT_INDICATORS`.
  - Successfully re-processed failed Indian Express NCLT article into Article ID `10372`.

---

## [2026-10-28]

### 1. Refined WAF Block Detection
- **Component**: `current_affairs/crawler.py`
- **Details**:
  - Refined `_is_blocked_response` to avoid false positives on legitimate, long articles that mention cybersecurity, firewalls, or Cloudflare in their body text.
  - Added short-content threshold constraints (< 1500 chars) for generic firewall keywords, while maintaining definitive block markers regardless of length.

### 2. Expanded Retryable Image Generation Errors
- **Component**: `current_affairs/image_generator.py`
- **Details**:
  - Added `_is_retryable_image_error` to catch transient connection drops, timeouts (`APITimeoutError`, `APIConnectionError`), and HTTP 408/5xx errors in addition to HTTP 429 rate limits.
  - Integrated exponential backoff with full jitter across all transient error types.

### 3. Image Generation Telemetry & Latency Tracking
- **Components**: `current_affairs/image_generator.py`, `current_affairs/excel_processor.py`
- **Details**:
  - Added `ImageGenerationTracker` to measure end-to-end latency, AI generation time, local file write time, Azure Blob upload time, and retry counts per article.
  - Generates detailed telemetry logs (`image_generation_log_*.csv` and `image_metrics_latest.json`).

---

## [2026-10-24 & Earlier]

### 1. URL Preprocessing & Sanitization
- **Component**: `current_affairs/crawler.py`
- **Details**:
  - Added `preprocess_url` to strip tracking query parameters (`utm_*`, `ref`, `term`, `cx_*`) and normalize URLs before deduplication checks.

### 2. Modular Architecture & Direct HTTP Scrapers
- **Components**: `current_affairs/crawler.py`, `current_affairs/pipeline.py`
- **Details**:
  - Implemented direct fast HTTP parsers for PIB (`extract_pib_direct`), The Hindu (`extract_thehindu_direct`), and Times of India (`extract_toi_direct`) bypassing headless browser startup for static content.
  - Added multi-level fallbacks using Crawl4AI and Wayback Machine archives.
  - Added database audit logging to `mtr_ca_bulk_jobs`.

