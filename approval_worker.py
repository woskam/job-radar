import os

from dotenv import load_dotenv

from db.runs import finish_run, start_run
from letters.cv_short_builder import load_short_cv_data
from letters.cv_tailor import generate_cv_variant, save_cv_variant
from letters.description_fetcher import fetch_posting
from letters.generator import generate_letter, load_cv, load_projects, save_letter
from letters.letter_style import letter_language
from letters.llm import ModelReplyError
from matching.scorer import load_config
from matching.telegram_approval import process_telegram_approvals
from notify.telegram_bot import send_letter, send_message
from scheduler import ROOT, get_db


def run_approvals(dry_run: bool) -> dict:
    """
    Fast cycle (runs on the ~90s systemd timer): processes Telegram
    Approve/Reject clicks and rejection reasons, and immediately generates the
    cover-letter draft for every newly-approved job (via Telegram or the
    dashboard), sent over Telegram. Decoupled from scheduler.py's slow
    scrape/score cycle so a reply doesn't have to wait up to 3 hours for the
    next run.
    """
    conn = get_db()
    config = load_config()
    run_id = start_run(conn, "approvals")
    failures = []

    processed = 0
    if not dry_run:
        processed = process_telegram_approvals(conn)

    projects = load_projects()

    drafted_ids = []
    closed_skipped = 0
    needs_text = 0
    for row in conn.execute("SELECT * FROM jobs WHERE status = 'approved'").fetchall():
        job = dict(row)

        # Approved after the posting disappeared (e.g. an old Telegram request
        # answered late): no letter, no AI call. Writing one anyway used to
        # produce a letter without the job text -- in the wrong language, and
        # saying the posting "names no tools".
        if job.get("closed_at"):
            conn.execute(
                "UPDATE jobs SET status = 'rejected', rejected_at = CURRENT_TIMESTAMP, rejected_stage = 'closed', "
                "rejected_reason = 'Posting closed before a letter was written' WHERE id = ?",
                (job["id"],),
            )
            conn.commit()
            closed_skipped += 1
            message = (f"No letter for {job['title']} at {job['company']}: the posting is no longer "
                       "on their site, so it's been moved to Rejected.")
            if dry_run:
                print(f"[DRY_RUN] would send over Telegram: {message}")
            else:
                send_message(message)
            continue

        # The job text is only fetched once a job is approved (not for every
        # scraped job), and a letter is only written from it: without it the
        # letter was written blind -- language guessed from the title, and
        # remarks like "the posting names no tools".
        description, problem = fetch_posting(job, config)
        if description:
            job["description"] = description
            conn.execute("UPDATE jobs SET description = ? WHERE id = ?", (description, job["id"]))
            conn.commit()
        elif not dry_run:
            conn.execute("UPDATE jobs SET status = 'needs_text' WHERE id = ?", (job["id"],))
            conn.commit()
            needs_text += 1
            send_message(
                f"No letter yet for {job['title']} at {job['company']}: couldn't get the job text -- {problem}. "
                "Paste it on the job's page in the dashboard and the letter gets written."
            )
            continue
        else:
            print(f"[DRY_RUN] no job text for {job['title']} ({problem}); writing from the title only")

        # The letter's (and the CV's) language follows the job posting's language.
        language = letter_language(job.get("description") or job.get("title") or "")
        cv_text = load_cv(language)

        # No automatic content-relevance check anymore after approval -- your
        # "Yes" in Telegram/the dashboard is the relevance check. That step used
        # to silently overrule an explicit approval without telling you.
        try:
            draft = generate_letter(job, cv_text=cv_text, projects=projects, dry_run=dry_run, language=language)
        except ModelReplyError as exc:
            # Leave status at 'approved' so the next cycle retries this job --
            # a cut-off/empty reply must never be saved as a finished draft.
            print(f"[generator] skipped for {job['title']} at {job['company']}: {exc}")
            failures.append({"source": f"letter:{job['company']}", "error": f"{job['title']}: {str(exc)[:150]}"})
            if not dry_run:
                send_message(
                    f"Letter generation failed for {job['title']} at {job['company']}: {exc}\n"
                    "Will retry next cycle."
                )
            continue
        save_letter(conn, job["id"], draft, language=language)
        drafted_ids.append(job["id"])

        # A tailored CV alongside the letter -- best-effort: a broken/missing
        # cv_short.yaml must never take down the letter flow or the rest of
        # this batch, same spirit as scheduler.py's _safe_fetch. A malformed
        # LLM reply is handled inside generate_cv_variant itself (falls back
        # to the untouched CV) -- fallback_reason tells us it happened so it
        # isn't silently invisible.
        try:
            cv_data = load_short_cv_data(language)
            variant_data, missing_terms, fallback_reason = generate_cv_variant(job, cv_data, language, dry_run)
            save_cv_variant(conn, job["id"], variant_data, missing_terms, language)
            if fallback_reason and not dry_run:
                send_message(
                    f"CV tailoring fell back to the untouched CV for {job['title']} at "
                    f"{job['company']}: {fallback_reason}"
                )
        except Exception as exc:
            print(f"[cv_tailor] skipped for {job['title']} at {job['company']}: {exc}")
            failures.append({"source": f"cv:{job['company']}", "error": f"{job['title']}: {str(exc)[:150]}"})

        if dry_run:
            print(f"[DRY_RUN] would send the letter over Telegram for {job['title']} at {job['company']}:\n{draft}")
        else:
            send_letter(job, draft)

    summary = {
        "telegram_updates_processed": processed,
        "drafted": len(drafted_ids),
        "closed_skipped": closed_skipped,
        "needs_text": needs_text,
    }
    finish_run(conn, run_id, {**summary, "dry_run": dry_run}, failures=failures)
    conn.close()
    return summary


if __name__ == "__main__":
    load_dotenv(ROOT / ".env")

    dry_run = os.environ.get("DRY_RUN", "true").lower() == "true"

    result = run_approvals(dry_run=dry_run)
    print(result)
