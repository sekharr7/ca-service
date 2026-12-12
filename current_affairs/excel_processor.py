import asyncio
import csv
import json
import os
import shutil
import uuid
from datetime import date, datetime
import openpyxl

from concurrent.futures import ThreadPoolExecutor
from crawl4ai import AsyncWebCrawler

from current_affairs.config import LOGS_DIR, BASE_DIR, IMAGE_CONCURRENCY
from current_affairs.crawler import preprocess_url, get_default_browser_config, check_unsupported_url
from current_affairs.database import get_db_session, CurrentAffair, BulkJob
from current_affairs.image_generator import image_tracker
from current_affairs.pipeline import process_article_service
from current_affairs.validator import classify_failure_reason


async def process_excel_file(
    excel_path: str = "ca_lists.xlsx",
    start_row: int = 1,
    limit: int | None = None,
) -> str:
    """
    Read an Excel file of current affairs articles, process them sequentially with Crawl4AI,
    run image generation concurrently in the background, classify missing topics via gpt-6-luna,
    skip duplicates, and maintain audit logs in logs/ and mtr_ca_bulk_jobs.
    """
    if not os.path.isabs(excel_path):
        excel_path = os.path.join(BASE_DIR, excel_path)

    if not os.path.exists(excel_path):
        raise FileNotFoundError(f"Excel file not found: {excel_path}")

    wb = openpyxl.load_workbook(excel_path, data_only=True)
    ws = wb.active

    headers = [str(cell.value).strip() if cell.value is not None else "" for cell in ws[1]]
    header_idx = {h.lower().replace(" ", "_").replace("-", "_"): i for i, h in enumerate(headers) if h}

    col_date = header_idx.get("ca_created_date")
    if col_date is None:
        col_date = header_idx.get("date")

    col_theme = header_idx.get("theme")

    col_topic = header_idx.get("theme_topic")
    if col_topic is None:
        col_topic = header_idx.get("topic")

    col_subtopic = header_idx.get("theme_subtopic")
    if col_subtopic is None:
        col_subtopic = header_idx.get("subtopic")

    col_url = header_idx.get("article_url")
    if col_url is None:
        col_url = header_idx.get("url")
    if col_url is None:
        col_url = header_idx.get("link")

    col_fact_check = header_idx.get("fact_check")
    if col_fact_check is None:
        col_fact_check = header_idx.get("factcheck")

    if col_url is None:
        raise ValueError(f"Could not find article_url column in headers: {headers}")

    total_rows = ws.max_row

    # Initialize CSV status log inside logs/
    log_timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_filename = f"ca_status_log_{log_timestamp}.csv"
    log_filepath = LOGS_DIR / log_filename
    latest_log_path = LOGS_DIR / "ca_status_log_latest.csv"

    fieldnames = [
        "row_num",
        "status",
        "url",
        "date",
        "theme",
        "topic",
        "article_id",
        "failure_category",
        "failure_reason",
        "scrape_sec",
        "synthesis_sec",
        "taxonomy_sec",
        "db_sec",
        "total_sec",
        "input_tokens",
        "output_tokens",
        "reasoning_tokens",
        "total_tokens",
        "error_details",
        "processed_at",
    ]

    log_file = open(log_filepath, "w", newline="", encoding="utf-8")
    log_writer = csv.DictWriter(log_file, fieldnames=fieldnames)
    log_writer.writeheader()
    log_file.flush()

    db = get_db_session()

    # Create job in mtr_ca_bulk_jobs
    job_id = str(uuid.uuid4())
    job_started_at = datetime.now()
    bulk_job = BulkJob(
        id=job_id,
        status="processing",
        total=total_rows - 1,
        processed=0,
        succeeded=0,
        failed=0,
        skipped=0,
        details="[]",
        started_at=job_started_at,
        created_at=job_started_at,
    )
    db.add(bulk_job)
    db.commit()

    job_details = []
    processed_count = 0
    success_count = 0
    failed_count = 0
    skipped_count = 0
    image_tracker.reset()
    pending_image_tasks = []
    img_log_path = None
    image_executor = ThreadPoolExecutor(max_workers=IMAGE_CONCURRENCY, thread_name_prefix="ca_img_worker")
#     print(f"[IMAGE] Configured image worker thread pool with max_concurrency={IMAGE_CONCURRENCY}", flush=True)

    # -------------------------------------------------------------
    # Upfront Pre-screening: Validate links & deduplicate in 1 batch query
    # -------------------------------------------------------------
    candidates = []
    for row_num in range(2, total_rows + 1):
        if row_num < start_row + 1:
            continue

        row_cells = [cell.value for cell in ws[row_num]]
        # Ignore entirely empty trailing rows
        if not any(c is not None and str(c).strip() != "" for c in row_cells):
            continue

        url_raw = row_cells[col_url] if col_url is not None and col_url < len(row_cells) else None
        date_raw = row_cells[col_date] if col_date is not None and col_date < len(row_cells) else None
        theme_val = str(row_cells[col_theme]).strip() if col_theme is not None and col_theme < len(row_cells) and row_cells[col_theme] else "General"
        topic_val = str(row_cells[col_topic]).strip() if col_topic is not None and col_topic < len(row_cells) and row_cells[col_topic] else None
        subtopic_val = str(row_cells[col_subtopic]).strip() if col_subtopic is not None and col_subtopic < len(row_cells) and row_cells[col_subtopic] else None
        fc_raw = row_cells[col_fact_check] if col_fact_check is not None and col_fact_check < len(row_cells) else None
        fact_check_val = str(fc_raw).strip().lower() in ("yes", "true", "1", "y") if fc_raw is not None else False
        url = str(url_raw).strip() if url_raw is not None else ""

        candidates.append({
            "row_num": row_num,
            "url_raw": url_raw,
            "url": url,
            "url_clean": preprocess_url(url) if url and url.startswith("http") else "",
            "date_raw": date_raw,
            "theme_val": theme_val,
            "topic_val": topic_val,
            "subtopic_val": subtopic_val,
            "fact_check": fact_check_val,
            "status": None,
            "failure_category": None,
            "failure_reason": None,
            "error_details": None,
        })

    # Validate URL structure and unsupported link types upfront
    valid_urls_to_check = set()
    for cand in candidates:
        url = cand["url"]
        if not url or not url.startswith("http"):
            cand["status"] = "FAILURE"
            cand["failure_category"] = "INVALID_LINK"
            cand["failure_reason"] = "Link incorrect: URL is missing or not a valid http/https link"
            cand["error_details"] = f"Raw cell value: {repr(cand['url_raw'])}"
            continue

        unsupported_reason = check_unsupported_url(url)
        if unsupported_reason:
            cand["status"] = "FAILURE"
            cand["failure_category"] = "UNSUPPORTED_URL_TYPE"
            cand["failure_reason"] = f"URL cannot be processed: {unsupported_reason}"
            cand["error_details"] = unsupported_reason
            continue

        if cand["date_raw"] is None or str(cand["date_raw"]).strip() == "":
            cand["status"] = "FAILURE"
            cand["failure_category"] = "MISSING_DATE"
            cand["failure_reason"] = f"Date missing in row {cand['row_num']}: ca_created_date must be provided in the file"
            cand["error_details"] = "ca_created_date cell is empty"
            continue

        valid_urls_to_check.add(url)
        if cand["url_clean"]:
            valid_urls_to_check.add(cand["url_clean"])

    # Batch-query database for existing URLs in a single query
    existing_by_url = {}
    if valid_urls_to_check:
        url_list = list(valid_urls_to_check)
        for i in range(0, len(url_list), 500):
            chunk = url_list[i : i + 500]
            existing_records = db.query(CurrentAffair.id, CurrentAffair.source, CurrentAffair.topic).filter(
                CurrentAffair.source.in_(chunk)
            ).all()
            for r in existing_records:
                existing_by_url[r.source] = r

    for cand in candidates:
        if cand["status"] is not None:
            continue
        match = existing_by_url.get(cand["url"]) or (existing_by_url.get(cand["url_clean"]) if cand["url_clean"] else None)
        if match:
            cand["status"] = "SKIPPED"
            cand["failure_category"] = "DUPLICATE"
            cand["failure_reason"] = f"Duplicate (id={match.id})"
            cand["article_id"] = match.id
            cand["existing_topic"] = match.topic or ""
        else:
            cand["status"] = "ACTIONABLE"

    actionable_candidates = []
    for cand in candidates:
        row_num = cand["row_num"]
        url = cand["url"]
        date_raw = cand["date_raw"]
        theme_val = cand["theme_val"]
        topic_val = cand["topic_val"]

        if cand["status"] == "ACTIONABLE":
            actionable_candidates.append(cand)
        elif cand["status"] == "SKIPPED":
            skipped_count += 1
            processed_count += 1
            print(f"[{processed_count}] Row {row_num} ({url}): [SKIPPED] {cand['failure_reason']}", flush=True)
            job_details.append({
                "row": row_num,
                "url": url,
                "reason": cand["failure_reason"],
                "status": "skipped",
            })
            log_writer.writerow({
                "row_num": row_num,
                "status": "SKIPPED",
                "url": url,
                "date": str(date_raw) if date_raw else "",
                "theme": theme_val,
                "topic": cand.get("existing_topic") or topic_val or "",
                "article_id": cand.get("article_id", ""),
                "failure_category": cand["failure_category"],
                "failure_reason": cand["failure_reason"],
                "scrape_sec": "",
                "synthesis_sec": "",
                "taxonomy_sec": "",
                "db_sec": "",
                "total_sec": "",
                "error_details": cand.get("error_details", "") or "",
                "processed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            })
            log_file.flush()
        else:  # FAILURE
            failed_count += 1
            processed_count += 1
            print(f"[{processed_count}] Row {row_num}: [FAILED] [{cand['failure_category']}] {cand['failure_reason']}", flush=True)
            job_details.append({
                "row": row_num,
                "url": url,
                "status": "failed",
                "reason": cand["failure_reason"],
            })
            log_writer.writerow({
                "row_num": row_num,
                "status": "FAILURE",
                "url": url,
                "date": str(date_raw) if date_raw else "",
                "theme": theme_val,
                "topic": topic_val or "",
                "article_id": "",
                "failure_category": cand["failure_category"],
                "failure_reason": cand["failure_reason"],
                "scrape_sec": "",
                "synthesis_sec": "",
                "taxonomy_sec": "",
                "db_sec": "",
                "total_sec": "",
                "error_details": cand.get("error_details", "") or "",
                "processed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            })
            log_file.flush()

    if limit is not None:
        actionable_candidates = actionable_candidates[:limit]

    print(
        f"\n[PRE-SCREEN] Total inspected: {len(candidates)} | "
        f"Actionable: {len(actionable_candidates)} | "
        f"Duplicates (Skipped): {skipped_count} | "
        f"Invalid/Failed: {failed_count}\n",
        flush=True,
    )

    browser_config = get_default_browser_config()

    # Thread/async locks and counters for safe parallel article execution (concurrency = 2)
    article_semaphore = asyncio.Semaphore(2)
    excel_lock = asyncio.Lock()
    log_lock = asyncio.Lock()
    stats_lock = asyncio.Lock()

    async def _process_single_candidate(cand: dict, shared_crawler: AsyncWebCrawler):
        nonlocal processed_count, success_count, failed_count
        row_num = cand["row_num"]
        url = cand["url"]
        date_raw = cand["date_raw"]
        theme_val = cand["theme_val"]
        topic_val = cand["topic_val"]
        subtopic_val = cand["subtopic_val"]
        fact_check_val = cand.get("fact_check", False)

        # Format date as DD-MM-YYYY string for process_article_service
        if isinstance(date_raw, (datetime, date)):
            date_val = date_raw.strftime("%d-%m-%Y")
        else:
            date_val = str(date_raw).strip()

        async with stats_lock:
            processed_count += 1
            curr_idx = processed_count

        print(f"\n[{curr_idx}] Processing Row {row_num}: {url}", flush=True)
        print(f"    Date: {date_val} (from file) | Theme: {theme_val} | Topic: {topic_val} | Subtopic: {subtopic_val} | FactCheck: {fact_check_val}", flush=True)

        # Isolated DB session per concurrent article to avoid race conditions
        article_db = get_db_session()
        try:
            result = await process_article_service(
                ca_created_date=date_val,
                theme=theme_val,
                article_url=url,
                db=article_db,
                theme_topic=topic_val,
                theme_subtopic=subtopic_val,
                wait_for_image=False,
                crawler=shared_crawler,
                image_executor=image_executor,
                fact_check=fact_check_val,
            )
            if result.get("image_task"):
                pending_image_tasks.append(result["image_task"])

            # If theme_topic or theme_subtopic were blank, save classified values back to Excel under lock
            resolved_topic = result.get("theme_topic") or topic_val or ""
            resolved_subtopic = result.get("theme_subtopic") or subtopic_val or ""

            if (col_topic is not None and result.get("theme_topic") and (topic_val is None or str(topic_val).strip() == "")) or \
               (col_subtopic is not None and result.get("theme_subtopic") and (subtopic_val is None or str(subtopic_val).strip() == "")):
                async with excel_lock:
                    if col_topic is not None and result.get("theme_topic") and (topic_val is None or str(topic_val).strip() == ""):
                        ws.cell(row=row_num, column=col_topic + 1).value = result["theme_topic"]
                    if col_subtopic is not None and result.get("theme_subtopic") and (subtopic_val is None or str(subtopic_val).strip() == ""):
                        ws.cell(row=row_num, column=col_subtopic + 1).value = result["theme_subtopic"]
                    try:
                        wb.save(excel_path)
                        print(f"[EXCEL] Saved classified topic/subtopic to row {row_num} in {os.path.basename(excel_path)}: Topic='{resolved_topic}' | Subtopic='{resolved_subtopic}'", flush=True)
                    except Exception as save_err:
                        print(f"[EXCEL] Notice: could not save back to Excel: {save_err}", flush=True)

            async with stats_lock:
                success_count += 1
                job_details.append({
                    "id": result["id"],
                    "row": row_num,
                    "url": url,
                    "status": "success",
                    "topic": result.get("topic", ""),
                    "theme_topic": resolved_topic,
                    "theme_subtopic": resolved_subtopic,
                })

            print(f"[SUCCESS] Row {row_num} completed -> Article ID: {result['id']} - Topic: {result['topic']} | Theme Topic: {resolved_topic} | Subtopic: {resolved_subtopic}", flush=True)

            timings = result.get("timings", {})
            usage = result.get("usage", {})
            async with log_lock:
                log_writer.writerow({
                    "row_num": row_num,
                    "status": "SUCCESS",
                    "url": url,
                    "date": date_val,
                    "theme": theme_val,
                    "topic": resolved_topic or result.get("topic", ""),
                    "article_id": result.get("id", ""),
                    "failure_category": "",
                    "failure_reason": "",
                    "scrape_sec": timings.get("scrape", ""),
                    "synthesis_sec": timings.get("synthesis", ""),
                    "taxonomy_sec": timings.get("taxonomy", ""),
                    "db_sec": timings.get("db", ""),
                    "total_sec": timings.get("total", ""),
                    "input_tokens": usage.get("input_tokens", ""),
                    "output_tokens": usage.get("output_tokens", ""),
                    "reasoning_tokens": usage.get("reasoning_tokens", ""),
                    "total_tokens": usage.get("total_tokens", ""),
                    "error_details": "",
                    "processed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                })
                log_file.flush()

        except Exception as ex:
            article_db.rollback()
            cat, reason = classify_failure_reason(ex, url)
            print(f"[FAILED] Row {row_num} ({url}): [{cat}] {reason}", flush=True)

            async with stats_lock:
                failed_count += 1
                job_details.append({
                    "row": row_num,
                    "url": url,
                    "status": "failed",
                    "reason": reason,
                })

            async with log_lock:
                log_writer.writerow({
                    "row_num": row_num,
                    "status": "FAILURE",
                    "url": url,
                    "date": date_val,
                    "theme": theme_val,
                    "topic": topic_val or "",
                    "article_id": "",
                    "failure_category": cat,
                    "failure_reason": reason,
                    "scrape_sec": "",
                    "synthesis_sec": "",
                    "taxonomy_sec": "",
                    "db_sec": "",
                    "total_sec": "",
                    "error_details": str(ex).replace("\n", " ")[:500],
                    "processed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                })
                log_file.flush()
        finally:
            article_db.close()

    async def _worker(cand: dict, shared_crawler: AsyncWebCrawler):
        async with article_semaphore:
            await _process_single_candidate(cand, shared_crawler)

    try:
        if actionable_candidates:
            async with AsyncWebCrawler(config=browser_config) as shared_crawler:
                tasks = [
                    asyncio.create_task(_worker(cand, shared_crawler))
                    for cand in actionable_candidates
                ]
                await asyncio.gather(*tasks)
        else:
            print("[PRE-SCREEN] All rows skipped or invalid. Skipping web crawler execution.", flush=True)

        # Await any concurrent image generation tasks before completing the batch job
        if pending_image_tasks:
            print(f"\n[IMAGE] Awaiting completion of {len(pending_image_tasks)} background image task(s) (concurrency: {IMAGE_CONCURRENCY})...", flush=True)
            image_results = await asyncio.gather(*pending_image_tasks, return_exceptions=True)
            print(f"[IMAGE] All background image generation and Azure Blob upload tasks completed.", flush=True)

            # Check if any tasks failed with an exception
            image_failures = [r for r in image_results if isinstance(r, Exception)]
            if image_failures:
                print(f"[IMAGE] Notice: {len(image_failures)} background image task(s) encountered errors.", flush=True)

        # Export image metrics to CSV and JSON
        img_log_path = LOGS_DIR / f"image_generation_log_{log_timestamp}.csv"
        img_latest_log_path = LOGS_DIR / "image_generation_log_latest.csv"
        image_tracker.export_csv(img_log_path)
        try:
            shutil.copyfile(str(img_log_path), str(img_latest_log_path))
        except Exception:
            pass
        image_tracker.export_json(LOGS_DIR / "image_metrics_latest.json")

        # Correlate image metrics with job_details
        img_records_by_id = {r.article_id: r for r in image_tracker.records}
        for item in job_details:
            aid = item.get("id")
            if aid and aid in img_records_by_id:
                rec = img_records_by_id[aid]
                item["image_status"] = rec.status
                item["image_latency_sec"] = rec.latency
                item["image_gen_sec"] = rec.gen_duration
                item["image_save_sec"] = rec.save_duration
                item["image_blob_sec"] = rec.blob_duration
                item["image_retries"] = rec.retries
                item["image_blob_url"] = rec.blob_url
                if rec.status == "FAILURE":
                    item["image_error"] = rec.error

    finally:
        image_executor.shutdown(wait=False)
        # Update bulk_job in database
        try:
            bulk_job.status = "completed" if failed_count == 0 else "completed_with_errors"
            bulk_job.processed = processed_count
            bulk_job.succeeded = success_count
            bulk_job.failed = failed_count
            bulk_job.skipped = skipped_count
            bulk_job.details = json.dumps(job_details)
            bulk_job.completed_at = datetime.now()
            db.commit()
        except Exception as job_err:
            print(f"[WARN] Failed to update mtr_ca_bulk_jobs: {job_err}", flush=True)
            db.rollback()

        db.close()
        wb.close()
        log_file.close()
        try:
            shutil.copyfile(str(log_filepath), str(latest_log_path))
        except Exception:
            pass

    img_summary = image_tracker.get_summary()
    print(f"\n==================================================")
    print(f"[BATCH COMPLETED] Job ID: {job_id}")
    print(f"  Articles Evaluated:    {processed_count} (Success: {success_count}, Skipped: {skipped_count}, Failed: {failed_count})")
    print(f"  Images Generated:      {img_summary['succeeded']}/{img_summary['total']} (Failed: {img_summary['failed']}, 429 Retries: {img_summary['total_429_retries']})")
    if img_summary['succeeded'] > 0:
        print(f"  Image Avg Latency:     {img_summary['avg_latency_sec']}s (AI: {img_summary['avg_gen_sec']}s, Blob: {img_summary['avg_blob_sec']}s)")
    print(f"  Status Log File:       {log_filepath}")
    print(f"==================================================")
    return job_id
