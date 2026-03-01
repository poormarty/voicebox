"""
Email delivery and APScheduler-based recurring newsletter scheduling.
"""

import smtplib
import ssl
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.audio import MIMEAudio
from datetime import datetime
from pathlib import Path
from typing import Optional


# --------------------------------------------------------------------------- #
# HTML email template
# --------------------------------------------------------------------------- #

def build_html_email(
    articles: list,
    period_label: str = "Weekly",
    episode_audio_attached: bool = False,
) -> str:
    """
    Build a styled HTML newsletter body.

    Args:
        articles:  List of Article ORM objects or dicts (title, url, summary/content).
        period_label: "Daily" | "Weekly" | "Monthly"
        episode_audio_attached: Whether to mention the attached audio file.
    """
    date_str = datetime.now().strftime("%B %d, %Y")

    articles_html = ""
    for article in articles:
        if hasattr(article, "title"):
            title = article.title or "Untitled"
            url = article.url or "#"
            raw = article.summary or article.content or ""
            pub = article.published_at
        else:
            title = article.get("title", "Untitled")
            url = article.get("url", "#")
            raw = article.get("summary") or article.get("content", "")
            pub = article.get("published_at")

        # Strip HTML from summary snippet
        try:
            from bs4 import BeautifulSoup
            snippet = BeautifulSoup(raw, "html.parser").get_text(separator=" ")
        except Exception:
            snippet = raw
        snippet = " ".join(snippet.split())[:280]

        pub_str = ""
        if pub:
            try:
                pub_str = pub.strftime("%b %d, %Y")
            except Exception:
                pub_str = str(pub)

        articles_html += f"""
        <div style="border-left:4px solid #6366f1;padding:12px 16px;margin:16px 0;
                    background:#f8f9ff;border-radius:0 6px 6px 0;">
          <h3 style="margin:0 0 6px;font-size:16px;line-height:1.3;">
            <a href="{url}" style="color:#1a1a2e;text-decoration:none;">{title}</a>
          </h3>
          {"<p style='color:#888;font-size:12px;margin:0 0 6px;'>" + pub_str + "</p>" if pub_str else ""}
          <p style="margin:0;color:#444;font-size:14px;line-height:1.6;">{snippet}…</p>
        </div>
        """

    audio_banner = ""
    if episode_audio_attached:
        audio_banner = """
        <div style="text-align:center;padding:16px;background:#ede9fe;border-radius:8px;margin:24px 0;">
          <p style="margin:0;color:#7c3aed;font-weight:600;">🎙️ Podcast Episode Attached</p>
          <p style="margin:8px 0 0;color:#555;font-size:13px;">
            Open the attached WAV file to listen to the full audio digest.
          </p>
        </div>
        """

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Your {period_label} Digest – {date_str}</title>
</head>
<body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif;
             max-width:620px;margin:0 auto;padding:24px 16px;color:#1a1a2e;background:#fff;">

  <!-- Header -->
  <div style="text-align:center;padding:28px 0 20px;border-bottom:2px solid #6366f1;">
    <h1 style="margin:0;font-size:26px;color:#6366f1;letter-spacing:-0.5px;">
      Your {period_label} Digest
    </h1>
    <p style="margin:8px 0 0;color:#666;font-size:14px;">{date_str}</p>
  </div>

  <!-- Intro -->
  <p style="color:#444;margin:20px 0 8px;font-size:15px;">
    Here are your top stories for this {period_label.lower()}:
  </p>

  <!-- Articles -->
  {articles_html}

  <!-- Audio banner -->
  {audio_banner}

  <!-- Footer -->
  <div style="border-top:1px solid #eee;padding-top:16px;text-align:center;
              color:#aaa;font-size:12px;margin-top:24px;">
    <p style="margin:0;">Powered by <strong>Voicebox Newsletter Builder</strong></p>
  </div>

</body>
</html>"""


# --------------------------------------------------------------------------- #
# SMTP sending
# --------------------------------------------------------------------------- #

def send_email(
    smtp_config: dict,
    recipients: list[str],
    subject: str,
    html_body: str,
    audio_path: Optional[Path] = None,
) -> None:
    """
    Send the newsletter via SMTP.

    smtp_config keys: smtp_host, smtp_port (int), smtp_user, smtp_password, from_email.
    Raises RuntimeError on failure.
    """
    if not recipients:
        raise ValueError("No recipient email addresses provided.")

    msg = MIMEMultipart("mixed")
    from_addr = smtp_config.get("from_email") or smtp_config.get("smtp_user", "")
    msg["From"] = from_addr
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = subject

    # HTML body
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    # Audio attachment
    if audio_path and Path(audio_path).is_file():
        with open(audio_path, "rb") as fh:
            audio_bytes = fh.read()
        audio_part = MIMEAudio(audio_bytes, "wav")
        audio_part.add_header(
            "Content-Disposition", "attachment",
            filename=Path(audio_path).name,
        )
        msg.attach(audio_part)

    host = smtp_config.get("smtp_host", "")
    port = int(smtp_config.get("smtp_port", 587))
    user = smtp_config.get("smtp_user", "")
    password = smtp_config.get("smtp_password", "")

    try:
        if port == 465:
            ctx = ssl.create_default_context()
            with smtplib.SMTP_SSL(host, port, context=ctx) as server:
                server.login(user, password)
                server.sendmail(from_addr, recipients, msg.as_string())
        else:
            with smtplib.SMTP(host, port, timeout=20) as server:
                server.ehlo()
                server.starttls()
                server.login(user, password)
                server.sendmail(from_addr, recipients, msg.as_string())
    except Exception as exc:
        raise RuntimeError(f"SMTP error: {exc}") from exc


# --------------------------------------------------------------------------- #
# Scheduler
# --------------------------------------------------------------------------- #

_scheduler = None


def get_scheduler():
    """Return the singleton APScheduler BackgroundScheduler, creating it if needed."""
    global _scheduler
    if _scheduler is None:
        from apscheduler.schedulers.background import BackgroundScheduler
        _scheduler = BackgroundScheduler(timezone="UTC")
    return _scheduler


def start_scheduler() -> None:
    sched = get_scheduler()
    if not sched.running:
        sched.start()


def stop_scheduler() -> None:
    sched = get_scheduler()
    if sched.running:
        sched.shutdown(wait=False)


def reschedule_newsletter(settings: dict, job_func) -> str:
    """
    Add or replace the recurring newsletter job based on *settings*.

    Returns a human-readable description of the new schedule (or "" if disabled).
    """
    sched = get_scheduler()
    from apscheduler.triggers.cron import CronTrigger

    # Remove existing job silently
    try:
        sched.remove_job("newsletter_job")
    except Exception:
        pass

    if settings.get("schedule_enabled", "false").lower() != "true":
        return ""

    frequency = settings.get("schedule_frequency", "weekly")
    time_str = settings.get("schedule_time", "08:00")
    try:
        hour, minute = [int(x) for x in time_str.split(":")]
    except ValueError:
        hour, minute = 8, 0

    if frequency == "daily":
        trigger = CronTrigger(hour=hour, minute=minute)
        desc = f"Daily at {time_str} UTC"
    elif frequency == "weekly":
        dow = int(settings.get("schedule_day_of_week", 0))
        day_name = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"][dow]
        trigger = CronTrigger(day_of_week=dow, hour=hour, minute=minute)
        desc = f"Weekly on {day_name} at {time_str} UTC"
    else:  # monthly
        dom = int(settings.get("schedule_day_of_month", 1))
        trigger = CronTrigger(day=dom, hour=hour, minute=minute)
        desc = f"Monthly on day {dom} at {time_str} UTC"

    sched.add_job(
        job_func,
        trigger=trigger,
        id="newsletter_job",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    if not sched.running:
        sched.start()

    return desc


# --------------------------------------------------------------------------- #
# Full newsletter pipeline (called by the scheduler)
# --------------------------------------------------------------------------- #

def run_newsletter_pipeline(db_path: str) -> None:
    """
    End-to-end newsletter job:
      1. Refresh all feeds
      2. Fetch recent articles
      3. Generate podcast script
      4. Generate voicebox audio
      5. Send email
    """
    from .database import init_db, get_session, load_all_settings, Setting
    from .feeds import update_all_feeds, get_articles
    from .summarizer import generate_podcast_script, cache_summaries
    from .podcast import generate_episode_audio

    from pathlib import Path
    init_db(Path(db_path))
    db = get_session()

    try:
        settings = load_all_settings(db)

        recipients_raw = settings.get("recipient_emails", "")
        recipients = [r.strip() for r in recipients_raw.split(",") if r.strip()]
        if not recipients:
            print("[newsletter] No recipients configured – skipping run.")
            return

        voicebox_url = settings.get("voicebox_url", "http://localhost:8000")
        voice_profile_id = settings.get("voice_profile_id", "")
        frequency = settings.get("schedule_frequency", "weekly")
        period_hours = {"daily": 24, "weekly": 168, "monthly": 720}.get(frequency, 168)
        period_label = frequency.capitalize()

        # 1. Refresh feeds
        print("[newsletter] Refreshing feeds…")
        update_all_feeds(db)

        # 2. Get articles
        articles = get_articles(db, period_hours=period_hours, max_articles=10)
        if not articles:
            print("[newsletter] No articles found – skipping email.")
            return

        # 3. Cache summaries
        cache_summaries(db, articles)

        # 4. Generate script
        script = generate_podcast_script(articles, period_label=period_label)

        # 5. Generate audio (if a profile is configured)
        audio_path: Optional[Path] = None
        if voice_profile_id:
            try:
                audio_path = generate_episode_audio(
                    script, voice_profile_id, base_url=voicebox_url
                )
            except Exception as exc:
                print(f"[newsletter] Audio generation failed: {exc}")

        # 6. Build HTML
        html = build_html_email(
            articles,
            period_label=period_label,
            episode_audio_attached=audio_path is not None,
        )

        # 7. Send
        smtp_config = {
            "smtp_host": settings.get("smtp_host", ""),
            "smtp_port": settings.get("smtp_port", "587"),
            "smtp_user": settings.get("smtp_user", ""),
            "smtp_password": settings.get("smtp_password", ""),
            "from_email": settings.get("from_email", ""),
        }
        date_str = datetime.now().strftime("%B %d, %Y")
        subject = f"Your {period_label} News Digest – {date_str}"
        send_email(smtp_config, recipients, subject, html, audio_path)
        print(f"[newsletter] Email sent to {recipients}.")

    finally:
        db.close()
