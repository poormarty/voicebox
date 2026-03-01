"""
RSS Newsletter / Podcast Builder — Gradio UI

Tabs:
  1. My Feeds      — add, remove, OPML import/export and manage RSS subscriptions
  2. Discover      — search for feeds by topic / keyword
  3. Generate      — build a podcast episode from recent articles
  4. History       — browse, replay and re-send past episodes
  5. Settings      — SMTP config, voice selection, recurring schedule

Run:
    cd /home/user/voicebox/newsletter
    pip install -r requirements.txt
    python app.py
"""

from __future__ import annotations

import sys
from pathlib import Path
from datetime import datetime

# Make the newsletter package importable when run as a script
sys.path.insert(0, str(Path(__file__).parent.parent))

import gradio as gr
import pandas as pd

from newsletter.database import (
    init_db, get_session,
    Feed, Article, Episode,
    get_setting, set_setting,
    load_all_settings, save_settings_dict,
)
from newsletter import feeds as feed_lib
from newsletter import summarizer as summ_lib
from newsletter import podcast as pod_lib
from newsletter import emailer as email_lib


# --------------------------------------------------------------------------- #
# Startup
# --------------------------------------------------------------------------- #

def _startup():
    """Initialise DB, start scheduler, kick off model pre-load."""
    init_db()

    # Pre-load the summariser in background so it's ready when user clicks Generate
    summ_lib.preload_pipeline()

    # Restore schedule from saved settings
    db = get_session()
    try:
        settings = load_all_settings(db)
        if settings.get("schedule_enabled", "false").lower() == "true":
            email_lib.reschedule_newsletter(
                settings,
                lambda: email_lib.run_newsletter_pipeline(
                    str(Path(__file__).parent / "data" / "newsletter.db")
                ),
            )
    finally:
        db.close()


# --------------------------------------------------------------------------- #
# Helpers shared across tabs
# --------------------------------------------------------------------------- #

def _feed_rows(topic_filter: str = "All") -> pd.DataFrame:
    """Return subscribed feeds as a DataFrame for display."""
    db = get_session()
    try:
        q = db.query(Feed)
        if topic_filter and topic_filter != "All":
            q = q.filter(Feed.topic == topic_filter)
        rows = q.order_by(Feed.created_at.desc()).all()

        data = []
        for f in rows:
            last = f.last_fetched.strftime("%Y-%m-%d %H:%M") if f.last_fetched else "Never"
            count = db.query(Article).filter(Article.feed_id == f.id).count()
            data.append({
                "Title": f.title or f.url,
                "Topic": f.topic or "General",
                "Articles": count,
                "Last Fetched": last,
                "URL": f.url,
            })
        return pd.DataFrame(data, columns=["Title", "Topic", "Articles", "Last Fetched", "URL"])
    finally:
        db.close()


def _topic_choices() -> list[str]:
    db = get_session()
    try:
        topics = feed_lib.get_topics(db)
    finally:
        db.close()
    return ["All"] + topics


def _profile_choices(voicebox_url: str) -> list[tuple[str, str]]:
    """Return (label, profile_id) pairs from the voicebox API."""
    profiles = pod_lib.get_voice_profiles(voicebox_url)
    return [(p.get("name", p["id"]), p["id"]) for p in profiles]


def _period_hours(label: str) -> int:
    return {"Last 24 hours": 24, "Last 7 days": 168, "Last 30 days": 720}.get(label, 168)


def _period_label(label: str) -> str:
    return {"Last 24 hours": "Daily", "Last 7 days": "Weekly", "Last 30 days": "Monthly"}.get(
        label, "Weekly"
    )


# --------------------------------------------------------------------------- #
# Tab 1 — My Feeds
# --------------------------------------------------------------------------- #

def tab1_load_feeds(topic_filter: str):
    df = _feed_rows(topic_filter)
    topics = _topic_choices()
    return df, gr.update(choices=topics, value=topic_filter if topic_filter in topics else "All")


def tab1_add_feed(url: str, topic: str):
    url = url.strip()
    topic = topic.strip() or "General"
    if not url:
        return "Please enter a feed URL.", _feed_rows()

    db = get_session()
    try:
        # Check for duplicates
        if db.query(Feed).filter(Feed.url == url).first():
            return f"Feed already subscribed: {url}", _feed_rows()

        # Validate and get metadata
        try:
            info = feed_lib.fetch_feed_info(url)
        except ValueError as exc:
            return f"Invalid feed: {exc}", _feed_rows()

        feed = Feed(
            url=url,
            title=info.get("title") or url,
            description=info.get("description", ""),
            topic=topic,
        )
        db.add(feed)
        db.commit()

        # Store initial articles
        new_count = feed_lib.store_articles(db, feed, info.get("entries", []))
        return (
            f"Added: {feed.title}  ({new_count} articles fetched)",
            _feed_rows(),
        )
    finally:
        db.close()


def tab1_remove_feed(url: str):
    url = url.strip()
    if not url:
        return "Enter the URL of the feed to remove.", _feed_rows()
    db = get_session()
    try:
        feed = db.query(Feed).filter(Feed.url == url).first()
        if not feed:
            return f"Feed not found: {url}", _feed_rows()
        title = feed.title or url
        # Cascade-delete articles
        db.query(Article).filter(Article.feed_id == feed.id).delete()
        db.delete(feed)
        db.commit()
        return f"Removed: {title}", _feed_rows()
    finally:
        db.close()


def tab1_fetch_all():
    db = get_session()
    try:
        results = feed_lib.update_all_feeds(db)
        if not results:
            return "No active feeds to update.", _feed_rows()
        lines = [f"• {title}: {count} new article(s)" for title, count in results.items()]
        return "Feeds updated:\n" + "\n".join(lines), _feed_rows()
    finally:
        db.close()


def tab1_select_feed(df: pd.DataFrame, evt: gr.SelectData):
    """Populate the remove-URL box when user clicks a row in the feeds table."""
    try:
        row_idx = evt.index[0]
        return str(df.iloc[row_idx]["URL"])
    except Exception:
        return ""


# --------------------------------------------------------------------------- #
# Tab 2 — Discover Feeds
# --------------------------------------------------------------------------- #

def tab2_search(query: str):
    query = query.strip()
    if not query:
        return pd.DataFrame(), "Enter a topic or keyword to search."

    results = feed_lib.discover_feeds_for_query(query)

    # Also try domain detection if query looks like a URL
    if query.startswith("http"):
        results += feed_lib.discover_feeds_for_domain(query)

    if not results:
        return pd.DataFrame(), "No feeds found. Try a different keyword or paste a website URL."

    data = []
    for r in results:
        data.append({
            "Title": r.get("title", "—"),
            "Description": (r.get("description") or "")[:80],
            "Articles": r.get("entry_count", "—"),
            "Source": r.get("source", "—"),
            "URL": r.get("url", ""),
        })
    df = pd.DataFrame(data, columns=["Title", "Description", "Articles", "Source", "URL"])
    return df, f"Found {len(data)} feed(s)."


def tab2_select_result(df: pd.DataFrame, evt: gr.SelectData):
    """Populate the add-URL box when user clicks a result row."""
    try:
        row_idx = evt.index[0]
        return str(df.iloc[row_idx]["URL"]), str(df.iloc[row_idx]["Title"])
    except Exception:
        return "", ""


def tab2_add_discovered(url: str, topic: str):
    return tab1_add_feed(url, topic)


# --------------------------------------------------------------------------- #
# Tab 3 — Generate Episode
# --------------------------------------------------------------------------- #

def tab3_refresh_voices(voicebox_url: str):
    profiles = _profile_choices(voicebox_url)
    if not profiles:
        return gr.update(choices=[], value=None), "⚠️ Could not reach voicebox. Is it running?"
    choices = [label for label, _ in profiles]
    ids = {label: pid for label, pid in profiles}
    return gr.update(choices=choices, value=choices[0] if choices else None), (
        f"Found {len(profiles)} voice profile(s)."
    )


def tab3_fetch_articles(period: str, topics: list, progress=gr.Progress()):
    """Refresh feeds and return article count."""
    progress(0, desc="Refreshing feeds…")
    db = get_session()
    try:
        results = feed_lib.update_all_feeds(db)
        total_new = sum(results.values())
        hours = _period_hours(period)
        topic_list = None if (not topics or "All" in topics) else topics
        articles = feed_lib.get_articles(db, period_hours=hours, topics=topic_list, max_articles=15)
        return f"Feeds refreshed. {total_new} new article(s) fetched. {len(articles)} article(s) in selected period."
    finally:
        db.close()


def tab3_generate(
    period: str,
    topics: list,
    max_stories: int,
    voice_label: str,
    voicebox_url: str,
    generate_audio: bool,
    fetch_full: bool = False,
    progress=gr.Progress(),
):
    db = get_session()
    try:
        hours = _period_hours(period)
        label = _period_label(period)
        topic_list = None if (not topics or "All" in topics) else topics

        progress(0.05, desc="Fetching articles…")
        articles = feed_lib.get_articles(
            db, period_hours=hours, topics=topic_list, max_articles=max_stories
        )
        if not articles:
            return (
                "No articles found for this period and topic selection. "
                "Try fetching feeds first or expanding the time range.",
                None,
                "No articles available.",
            )

        if fetch_full:
            progress(0.10, desc="Fetching full article text…")
            enriched = feed_lib.enrich_articles(db, articles)
            if enriched:
                progress(0.14, desc=f"Enriched {enriched} article(s) with full text.")

        progress(0.15, desc="Summarising articles…")

        model_ready = summ_lib.pipeline_status() == "ready"
        total = len(articles)

        def summ_progress(step, tot):
            frac = 0.15 + 0.55 * (step / max(tot, 1))
            progress(frac, desc=f"Summarising article {step}/{tot}…")

        script = summ_lib.generate_podcast_script(
            articles,
            period_label=label,
            topics=topic_list,
            use_ai_summary=model_ready,
            progress_callback=summ_progress,
        )

        # Save script to episode
        episode = Episode(
            title=f"{label} Digest – {datetime.now().strftime('%Y-%m-%d')}",
            period_label=label,
            period_start=articles[-1].published_at if articles else None,
            period_end=articles[0].published_at if articles else None,
            topics=", ".join(topic_list) if topic_list else "All",
            script=script,
        )
        db.add(episode)
        db.commit()

        audio_out = None

        if generate_audio:
            progress(0.72, desc="Looking up voice profile…")

            # Resolve voice profile ID from label
            profiles = pod_lib.get_voice_profiles(voicebox_url)
            profile_id = None
            for p in profiles:
                if p.get("name") == voice_label or p.get("id") == voice_label:
                    profile_id = p["id"]
                    break

            if not profile_id:
                status = "Script generated. ⚠️ Voice profile not found — audio skipped."
                return script, None, status

            if not pod_lib.check_voicebox(voicebox_url):
                status = "Script generated. ⚠️ Voicebox not reachable — audio skipped."
                return script, None, status

            progress(0.75, desc="Generating audio via Voicebox…")
            chunks = pod_lib._split_script(script)

            def audio_progress(step, tot):
                frac = 0.75 + 0.22 * (step / max(tot, 1))
                progress(frac, desc=f"Generating audio chunk {step}/{tot}…")

            try:
                audio_path = pod_lib.generate_episode_audio(
                    script,
                    profile_id,
                    base_url=voicebox_url,
                    progress_callback=audio_progress,
                )
                episode.audio_path = str(audio_path)
                db.commit()
                audio_out = str(audio_path)
                status = f"Episode ready. Script: {len(script)} chars | Audio: {audio_path.name}"
            except Exception as exc:
                status = f"Script generated. Audio generation failed: {exc}"
        else:
            status = f"Script generated ({len(articles)} stories, {len(script)} chars). Audio generation skipped."

        progress(1.0, desc="Done.")
        return script, audio_out, status

    finally:
        db.close()


def tab3_send_now(script: str, audio_path_str: str, voicebox_url: str):
    """Send the currently displayed episode via email immediately."""
    if not script:
        return "Nothing to send — generate an episode first."

    db = get_session()
    try:
        settings = load_all_settings(db)
        recipients_raw = settings.get("recipient_emails", "")
        recipients = [r.strip() for r in recipients_raw.split(",") if r.strip()]
        if not recipients:
            return "No recipient emails configured. Go to the Settings tab."

        smtp_config = {
            "smtp_host": settings.get("smtp_host", ""),
            "smtp_port": settings.get("smtp_port", "587"),
            "smtp_user": settings.get("smtp_user", ""),
            "smtp_password": settings.get("smtp_password", ""),
            "from_email": settings.get("from_email", ""),
        }
        if not smtp_config["smtp_host"]:
            return "SMTP not configured. Go to the Settings tab."

        # Build article list for HTML from the last episode
        episode = db.query(Episode).order_by(Episode.generated_at.desc()).first()
        period_label = episode.period_label if episode else "Weekly"

        # Get the same articles as the episode covered
        hours = {"Daily": 24, "Weekly": 168, "Monthly": 720}.get(period_label, 168)
        articles = feed_lib.get_articles(db, period_hours=hours, max_articles=10)

        audio_path = Path(audio_path_str) if audio_path_str else None
        html = email_lib.build_html_email(
            articles,
            period_label=period_label,
            episode_audio_attached=bool(audio_path and audio_path.is_file()),
        )

        date_str = datetime.now().strftime("%B %d, %Y")
        subject = f"Your {period_label} News Digest – {date_str}"

        email_lib.send_email(smtp_config, recipients, subject, html, audio_path)
        return f"Email sent to: {', '.join(recipients)}"
    except Exception as exc:
        return f"Failed to send: {exc}"
    finally:
        db.close()


# --------------------------------------------------------------------------- #
# Tab 4 — Settings & Schedule
# --------------------------------------------------------------------------- #

def tab4_load_settings():
    db = get_session()
    try:
        s = load_all_settings(db)
        return (
            s.get("voicebox_url", "http://localhost:8000"),
            s.get("smtp_host", ""),
            s.get("smtp_port", "587"),
            s.get("smtp_user", ""),
            s.get("smtp_password", ""),
            s.get("from_email", ""),
            s.get("recipient_emails", ""),
            s.get("schedule_enabled", "false") == "true",
            s.get("schedule_frequency", "weekly"),
            s.get("schedule_time", "08:00"),
            int(s.get("schedule_day_of_week", "0")),
            int(s.get("schedule_day_of_month", "1")),
        )
    finally:
        db.close()


def tab4_save_settings(
    voicebox_url, smtp_host, smtp_port, smtp_user, smtp_password,
    from_email, recipients, sched_enabled, frequency, sched_time,
    dow, dom,
):
    db = get_session()
    try:
        save_settings_dict(db, {
            "voicebox_url": voicebox_url,
            "smtp_host": smtp_host,
            "smtp_port": str(smtp_port),
            "smtp_user": smtp_user,
            "smtp_password": smtp_password,
            "from_email": from_email,
            "recipient_emails": recipients,
            "schedule_enabled": "true" if sched_enabled else "false",
            "schedule_frequency": frequency,
            "schedule_time": sched_time,
            "schedule_day_of_week": str(dow),
            "schedule_day_of_month": str(dom),
        })

        # Apply schedule changes immediately
        db_path = str(Path(__file__).parent / "data" / "newsletter.db")
        settings = load_all_settings(db)
        desc = email_lib.reschedule_newsletter(
            settings,
            lambda: email_lib.run_newsletter_pipeline(db_path),
        )
        status = "Settings saved."
        if desc:
            status += f" Schedule active: {desc}"
        elif sched_enabled:
            status += " Schedule disabled (check settings)."
        return status
    except Exception as exc:
        return f"Error saving settings: {exc}"
    finally:
        db.close()


def tab4_test_email(
    voicebox_url, smtp_host, smtp_port, smtp_user, smtp_password,
    from_email, recipients, *_rest,
):
    recipient_list = [r.strip() for r in recipients.split(",") if r.strip()]
    if not recipient_list:
        return "Enter at least one recipient email address."
    if not smtp_host:
        return "Enter SMTP host."

    smtp_config = {
        "smtp_host": smtp_host,
        "smtp_port": smtp_port,
        "smtp_user": smtp_user,
        "smtp_password": smtp_password,
        "from_email": from_email or smtp_user,
    }
    html = "<h2>Test email from Voicebox Newsletter Builder</h2><p>If you see this, SMTP is working!</p>"
    try:
        email_lib.send_email(smtp_config, recipient_list, "Voicebox Newsletter — Test Email", html)
        return f"Test email sent to: {', '.join(recipient_list)}"
    except Exception as exc:
        return f"Failed: {exc}"


def tab4_check_voicebox(url: str):
    ok = pod_lib.check_voicebox(url)
    return "Voicebox is reachable." if ok else "Cannot reach voicebox. Make sure it's running."


# --------------------------------------------------------------------------- #
# OPML helpers (Tab 1)
# --------------------------------------------------------------------------- #

def tab1_export_opml():
    """Write all subscribed feeds to a temp OPML file and return its path."""
    import tempfile
    db = get_session()
    try:
        opml_str = feed_lib.export_opml(db)
        tmp = tempfile.NamedTemporaryFile(
            suffix=".opml", delete=False, mode="w", encoding="utf-8"
        )
        tmp.write(opml_str)
        tmp.close()
        return tmp.name, f"Exported {db.query(Feed).count()} feed(s)."
    except Exception as exc:
        return None, f"Export failed: {exc}"
    finally:
        db.close()


def tab1_import_opml(file_obj):
    """Import feeds from an uploaded OPML file."""
    if file_obj is None:
        return "No file selected.", _feed_rows()

    db = get_session()
    try:
        # Gradio 6 passes the file path as a string
        path = file_obj if isinstance(file_obj, str) else getattr(file_obj, "name", str(file_obj))
        content = Path(path).read_bytes()
        added, skipped, errors = feed_lib.import_opml(content, db)
        msg = f"Imported {added} new feed(s)"
        if skipped:
            msg += f", {skipped} already subscribed"
        if errors:
            msg += f". Errors: {'; '.join(errors[:3])}"
        return msg, _feed_rows()
    except ValueError as exc:
        return f"Invalid OPML: {exc}", _feed_rows()
    except Exception as exc:
        return f"Import failed: {exc}", _feed_rows()
    finally:
        db.close()


# --------------------------------------------------------------------------- #
# Episode history helpers (Tab 4)
# --------------------------------------------------------------------------- #

def _history_rows() -> pd.DataFrame:
    db = get_session()
    try:
        episodes = db.query(Episode).order_by(Episode.generated_at.desc()).all()
        data = []
        for ep in episodes:
            has_audio = bool(ep.audio_path and Path(ep.audio_path).is_file())
            data.append({
                "Date": ep.generated_at.strftime("%Y-%m-%d %H:%M") if ep.generated_at else "",
                "Title": ep.title or "",
                "Period": ep.period_label or "",
                "Topics": ep.topics or "All",
                "Audio": "✓" if has_audio else "—",
                "ID": ep.id,
            })
        return pd.DataFrame(data, columns=["Date", "Title", "Period", "Topics", "Audio", "ID"])
    finally:
        db.close()


def tab_hist_select(df: pd.DataFrame, evt: gr.SelectData):
    """Load script and audio for the clicked episode row."""
    try:
        row_idx = evt.index[0]
        episode_id = str(df.iloc[row_idx]["ID"])
    except Exception:
        return "", None, "", gr.update()

    db = get_session()
    try:
        ep = db.query(Episode).filter(Episode.id == episode_id).first()
        if not ep:
            return "", None, "Episode not found.", gr.update()
        audio = ep.audio_path if (ep.audio_path and Path(ep.audio_path).is_file()) else None
        return ep.script or "", audio, f"Loaded: {ep.title}", gr.update(value=episode_id)
    finally:
        db.close()


def tab_hist_resend(episode_id: str):
    """Re-send a historical episode via email using saved settings."""
    if not episode_id:
        return "No episode selected."

    db = get_session()
    try:
        ep = db.query(Episode).filter(Episode.id == episode_id).first()
        if not ep:
            return "Episode not found."

        settings = load_all_settings(db)
        recipients_raw = settings.get("recipient_emails", "")
        recipients = [r.strip() for r in recipients_raw.split(",") if r.strip()]
        if not recipients:
            return "No recipient emails configured — go to Settings."

        smtp_cfg = {
            "smtp_host": settings.get("smtp_host", ""),
            "smtp_port": settings.get("smtp_port", "587"),
            "smtp_user": settings.get("smtp_user", ""),
            "smtp_password": settings.get("smtp_password", ""),
            "from_email": settings.get("from_email", ""),
        }
        if not smtp_cfg["smtp_host"]:
            return "SMTP not configured — go to Settings."

        hours = {"Daily": 24, "Weekly": 168, "Monthly": 720}.get(ep.period_label or "Weekly", 168)
        articles = feed_lib.get_articles(db, period_hours=hours, max_articles=10)
        html = email_lib.build_html_email(
            articles,
            period_label=ep.period_label or "Weekly",
            episode_audio_attached=bool(ep.audio_path and Path(ep.audio_path).is_file()),
        )
        audio_path = Path(ep.audio_path) if ep.audio_path else None
        date_str = ep.generated_at.strftime("%B %d, %Y") if ep.generated_at else datetime.now().strftime("%B %d, %Y")
        subject = f"Your {ep.period_label or 'Weekly'} News Digest – {date_str}"
        email_lib.send_email(smtp_cfg, recipients, subject, html, audio_path)
        return f"Re-sent to: {', '.join(recipients)}"
    except Exception as exc:
        return f"Failed: {exc}"
    finally:
        db.close()


def tab_hist_delete(episode_id: str):
    """Delete the selected episode and its audio file."""
    if not episode_id:
        return "No episode selected.", _history_rows()

    db = get_session()
    try:
        ep = db.query(Episode).filter(Episode.id == episode_id).first()
        if not ep:
            return "Episode not found.", _history_rows()
        title = ep.title
        if ep.audio_path:
            try:
                Path(ep.audio_path).unlink(missing_ok=True)
            except Exception:
                pass
        db.delete(ep)
        db.commit()
        return f"Deleted: {title}", _history_rows()
    finally:
        db.close()


# --------------------------------------------------------------------------- #
# Gradio interface
# --------------------------------------------------------------------------- #

_LAUNCH_KWARGS: dict = {
    "theme": gr.themes.Soft(primary_hue="violet"),
    "css": ".gradio-container { max-width: 960px !important; }",
}


def build_ui() -> gr.Blocks:
    with gr.Blocks(title="RSS Newsletter Builder") as demo:

        gr.Markdown(
            """
# 📰 RSS Newsletter Builder
*Powered by Voicebox — fetch, summarise, voice and deliver your personalised news podcast.*
            """
        )

        # ------------------------------------------------------------------- #
        # Shared state
        # ------------------------------------------------------------------- #
        discover_df_state = gr.State(pd.DataFrame())
        current_audio_path = gr.State("")

        # ------------------------------------------------------------------- #
        # Tab 1 — My Feeds
        # ------------------------------------------------------------------- #
        with gr.Tab("My Feeds"):
            gr.Markdown("### Manage your RSS feed subscriptions")

            with gr.Row():
                topic_filter_dd = gr.Dropdown(
                    choices=_topic_choices(),
                    value="All",
                    label="Filter by topic",
                    scale=2,
                )
                fetch_all_btn = gr.Button("🔄 Fetch All Feeds Now", scale=1)

            feeds_df = gr.Dataframe(
                value=_feed_rows(),
                headers=["Title", "Topic", "Articles", "Last Fetched", "URL"],
                interactive=False,
                wrap=True,
                label="Subscribed Feeds",
            )

            with gr.Accordion("➕ Add a Feed", open=False):
                with gr.Row():
                    add_url = gr.Textbox(
                        label="RSS Feed URL",
                        placeholder="https://example.com/feed",
                        scale=3,
                    )
                    add_topic = gr.Textbox(
                        label="Topic / Category",
                        placeholder="Technology",
                        scale=1,
                    )
                    add_btn = gr.Button("Add Feed", variant="primary", scale=1)

            with gr.Accordion("🗑️ Remove a Feed", open=False):
                with gr.Row():
                    remove_url = gr.Textbox(
                        label="Feed URL (click a row above to populate)",
                        placeholder="https://example.com/feed",
                        scale=4,
                    )
                    remove_btn = gr.Button("Remove", variant="stop", scale=1)

            with gr.Accordion("📂 OPML Import / Export", open=False):
                gr.Markdown(
                    "Import an OPML file from any RSS reader (Feedly, NetNewsWire, etc.) "
                    "or export your current subscriptions."
                )
                with gr.Row():
                    opml_file_in = gr.File(
                        label="Import OPML file",
                        file_types=[".opml", ".xml"],
                        scale=3,
                    )
                    import_opml_btn = gr.Button("⬆ Import", scale=1)
                with gr.Row():
                    export_opml_btn = gr.Button("⬇ Export OPML", scale=1)
                    opml_file_out = gr.File(label="Download", interactive=False, scale=3)

            feeds_status = gr.Textbox(label="Status", interactive=False, lines=2)

            # Events
            topic_filter_dd.change(
                fn=tab1_load_feeds,
                inputs=[topic_filter_dd],
                outputs=[feeds_df, topic_filter_dd],
            )
            fetch_all_btn.click(
                fn=tab1_fetch_all,
                outputs=[feeds_status, feeds_df],
            )
            add_btn.click(
                fn=tab1_add_feed,
                inputs=[add_url, add_topic],
                outputs=[feeds_status, feeds_df],
            )
            remove_btn.click(
                fn=tab1_remove_feed,
                inputs=[remove_url],
                outputs=[feeds_status, feeds_df],
            )
            feeds_df.select(
                fn=tab1_select_feed,
                inputs=[feeds_df],
                outputs=[remove_url],
            )
            import_opml_btn.click(
                fn=tab1_import_opml,
                inputs=[opml_file_in],
                outputs=[feeds_status, feeds_df],
            )
            export_opml_btn.click(
                fn=tab1_export_opml,
                outputs=[opml_file_out, feeds_status],
            )

        # ------------------------------------------------------------------- #
        # Tab 2 — Discover Feeds
        # ------------------------------------------------------------------- #
        with gr.Tab("Discover Feeds"):
            gr.Markdown(
                "Search by topic keyword (e.g. *artificial intelligence*, *climate*) "
                "or paste a website URL to find its RSS feed."
            )

            with gr.Row():
                discover_query = gr.Textbox(
                    label="Topic, keyword or website URL",
                    placeholder="artificial intelligence",
                    scale=4,
                )
                discover_btn = gr.Button("🔍 Search", variant="primary", scale=1)

            discover_df = gr.Dataframe(
                headers=["Title", "Description", "Articles", "Source", "URL"],
                interactive=False,
                wrap=True,
                label="Results — click a row to select",
            )

            with gr.Row():
                disc_add_url = gr.Textbox(
                    label="Feed URL (click a result above to populate)",
                    placeholder="https://…",
                    scale=3,
                )
                disc_add_topic = gr.Textbox(
                    label="Topic / Category",
                    placeholder="Technology",
                    scale=1,
                )
                disc_add_btn = gr.Button("Add to My Feeds", variant="primary", scale=1)

            discover_status = gr.Textbox(label="Status", interactive=False)

            # Events
            discover_btn.click(
                fn=tab2_search,
                inputs=[discover_query],
                outputs=[discover_df, discover_status],
            )
            discover_df.select(
                fn=tab2_select_result,
                inputs=[discover_df],
                outputs=[disc_add_url, disc_add_topic],
            )
            disc_add_btn.click(
                fn=tab2_add_discovered,
                inputs=[disc_add_url, disc_add_topic],
                outputs=[discover_status, feeds_df],
            )

        # ------------------------------------------------------------------- #
        # Tab 3 — Generate Episode
        # ------------------------------------------------------------------- #
        with gr.Tab("Generate Episode"):
            gr.Markdown("### Build your podcast episode from recent articles")

            with gr.Row():
                period_radio = gr.Radio(
                    choices=["Last 24 hours", "Last 7 days", "Last 30 days"],
                    value="Last 7 days",
                    label="Time period",
                    scale=2,
                )
                max_stories_sl = gr.Slider(
                    minimum=3, maximum=15, step=1, value=7,
                    label="Max stories",
                    scale=1,
                )

            topic_ms = gr.Dropdown(
                choices=_topic_choices(),
                value=["All"],
                multiselect=True,
                label="Topics to include (leave as All for everything)",
            )

            with gr.Row():
                voicebox_url_gen = gr.Textbox(
                    label="Voicebox Server URL",
                    value="http://localhost:8000",
                    scale=3,
                )
                voice_dd = gr.Dropdown(
                    choices=[],
                    label="Voice Profile",
                    scale=2,
                )
                refresh_voices_btn = gr.Button("↻ Voices", scale=1)

            with gr.Row():
                gen_audio_cb = gr.Checkbox(
                    label="Generate audio (requires Voicebox running with a voice profile)",
                    value=True,
                    scale=2,
                )
                full_fetch_cb = gr.Checkbox(
                    label="Fetch full article text (slower, richer summaries)",
                    value=False,
                    scale=2,
                )

            with gr.Row():
                fetch_btn = gr.Button("🔄 Fetch Latest Articles First")
                generate_btn = gr.Button("🎙️ Generate Episode", variant="primary")

            gen_status = gr.Textbox(label="Status", interactive=False)
            script_box = gr.Textbox(
                label="Episode Script",
                lines=14,
                interactive=False,
            )
            audio_player = gr.Audio(label="Episode Audio", interactive=False)

            with gr.Row():
                send_now_btn = gr.Button("📧 Send Episode Now")

            # Events
            refresh_voices_btn.click(
                fn=tab3_refresh_voices,
                inputs=[voicebox_url_gen],
                outputs=[voice_dd, gen_status],
            )
            fetch_btn.click(
                fn=tab3_fetch_articles,
                inputs=[period_radio, topic_ms],
                outputs=[gen_status],
            )
            generate_btn.click(
                fn=tab3_generate,
                inputs=[
                    period_radio, topic_ms, max_stories_sl,
                    voice_dd, voicebox_url_gen, gen_audio_cb, full_fetch_cb,
                ],
                outputs=[script_box, audio_player, gen_status],
            )
            send_now_btn.click(
                fn=tab3_send_now,
                inputs=[script_box, audio_player, voicebox_url_gen],
                outputs=[gen_status],
            )

        # ------------------------------------------------------------------- #
        # Tab 4 — Episode History
        # ------------------------------------------------------------------- #
        with gr.Tab("Episode History"):
            gr.Markdown("### Past episodes — click a row to load its script and audio.")

            hist_episode_id = gr.State("")   # tracks selected episode ID

            with gr.Row():
                hist_refresh_btn = gr.Button("🔄 Refresh")

            hist_df = gr.Dataframe(
                value=_history_rows(),
                headers=["Date", "Title", "Period", "Topics", "Audio", "ID"],
                interactive=False,
                wrap=True,
                label="Episodes",
            )

            hist_script = gr.Textbox(
                label="Script",
                lines=12,
                interactive=False,
            )
            hist_audio = gr.Audio(label="Audio", interactive=False)

            with gr.Row():
                hist_resend_btn = gr.Button("📧 Re-send Email")
                hist_delete_btn = gr.Button("🗑️ Delete Episode", variant="stop")

            hist_status = gr.Textbox(label="Status", interactive=False)

            # Events
            hist_refresh_btn.click(
                fn=_history_rows,
                outputs=[hist_df],
            )
            hist_df.select(
                fn=tab_hist_select,
                inputs=[hist_df],
                outputs=[hist_script, hist_audio, hist_status, hist_episode_id],
            )
            hist_resend_btn.click(
                fn=tab_hist_resend,
                inputs=[hist_episode_id],
                outputs=[hist_status],
            )
            hist_delete_btn.click(
                fn=tab_hist_delete,
                inputs=[hist_episode_id],
                outputs=[hist_status, hist_df],
            )

        # ------------------------------------------------------------------- #
        # Tab 5 — Settings & Schedule
        # ------------------------------------------------------------------- #
        with gr.Tab("Settings & Schedule"):

            # Load persisted settings once
            (
                _vb_url, _smtp_host, _smtp_port, _smtp_user, _smtp_pw,
                _from, _recip, _sched_on, _freq, _stime, _dow, _dom,
            ) = tab4_load_settings()

            with gr.Accordion("🎙️ Voicebox", open=True):
                with gr.Row():
                    vb_url_in = gr.Textbox(
                        label="Server URL",
                        value=_vb_url,
                        placeholder="http://localhost:8000",
                        scale=4,
                    )
                    vb_check_btn = gr.Button("Check Connection", scale=1)
                vb_status = gr.Textbox(label="Connection status", interactive=False)
                vb_check_btn.click(tab4_check_voicebox, inputs=[vb_url_in], outputs=[vb_status])

            with gr.Accordion("📧 Email (SMTP)", open=True):
                with gr.Row():
                    smtp_host_in = gr.Textbox(
                        label="SMTP Host",
                        value=_smtp_host,
                        placeholder="smtp.gmail.com",
                        scale=3,
                    )
                    smtp_port_in = gr.Number(
                        label="Port",
                        value=int(_smtp_port) if _smtp_port else 587,
                        precision=0,
                        scale=1,
                    )
                with gr.Row():
                    smtp_user_in = gr.Textbox(
                        label="Username / Email",
                        value=_smtp_user,
                        scale=2,
                    )
                    smtp_pw_in = gr.Textbox(
                        label="Password / App Password",
                        value=_smtp_pw,
                        type="password",
                        scale=2,
                    )
                from_email_in = gr.Textbox(
                    label="From Address (leave blank to use username)",
                    value=_from,
                    placeholder="newsletter@example.com",
                )
                recipients_in = gr.Textbox(
                    label="Recipient Emails (comma-separated)",
                    value=_recip,
                    placeholder="alice@example.com, bob@example.com",
                    lines=2,
                )

            with gr.Accordion("🗓️ Recurring Schedule", open=True):
                sched_enabled_cb = gr.Checkbox(
                    label="Enable automatic recurring newsletter",
                    value=_sched_on,
                )
                with gr.Row():
                    freq_radio = gr.Radio(
                        choices=["daily", "weekly", "monthly"],
                        value=_freq,
                        label="Frequency",
                        scale=2,
                    )
                    sched_time_in = gr.Textbox(
                        label="Send at (UTC, HH:MM)",
                        value=_stime,
                        placeholder="08:00",
                        scale=1,
                    )
                with gr.Row():
                    dow_in = gr.Dropdown(
                        choices=["Monday", "Tuesday", "Wednesday", "Thursday",
                                 "Friday", "Saturday", "Sunday"],
                        value=["Monday", "Tuesday", "Wednesday", "Thursday",
                               "Friday", "Saturday", "Sunday"][_dow],
                        label="Day of week (weekly only)",
                        scale=2,
                    )
                    dom_in = gr.Slider(
                        minimum=1, maximum=28, step=1, value=_dom,
                        label="Day of month (monthly only)",
                        scale=2,
                    )

            gr.Markdown(
                "_For Gmail use port 587 with TLS and an [App Password]"
                "(https://myaccount.google.com/apppasswords). "
                "For port 465 use SSL._"
            )

            with gr.Row():
                save_btn = gr.Button("💾 Save All Settings", variant="primary")
                test_email_btn = gr.Button("📤 Send Test Email")

            settings_status = gr.Textbox(label="Status", interactive=False, lines=2)

            # Resolve day-of-week dropdown back to int index
            def _dow_label_to_int(label):
                days = ["Monday", "Tuesday", "Wednesday", "Thursday",
                        "Friday", "Saturday", "Sunday"]
                try:
                    return days.index(label)
                except ValueError:
                    return 0

            def save_settings_wrapper(
                vb_url, smtp_host, smtp_port, smtp_user, smtp_pw,
                from_email, recipients, sched_on, freq, sched_time, dow_label, dom,
            ):
                dow_int = _dow_label_to_int(dow_label)
                return tab4_save_settings(
                    vb_url, smtp_host, smtp_port, smtp_user, smtp_pw,
                    from_email, recipients, sched_on, freq, sched_time,
                    dow_int, int(dom),
                )

            save_btn.click(
                fn=save_settings_wrapper,
                inputs=[
                    vb_url_in, smtp_host_in, smtp_port_in, smtp_user_in, smtp_pw_in,
                    from_email_in, recipients_in,
                    sched_enabled_cb, freq_radio, sched_time_in, dow_in, dom_in,
                ],
                outputs=[settings_status],
            )

            def test_email_wrapper(
                vb_url, smtp_host, smtp_port, smtp_user, smtp_pw,
                from_email, recipients, *rest,
            ):
                return tab4_test_email(
                    vb_url, smtp_host, smtp_port, smtp_user, smtp_pw,
                    from_email, recipients,
                )

            test_email_btn.click(
                fn=test_email_wrapper,
                inputs=[
                    vb_url_in, smtp_host_in, smtp_port_in, smtp_user_in, smtp_pw_in,
                    from_email_in, recipients_in,
                ],
                outputs=[settings_status],
            )

    return demo


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="RSS Newsletter Builder")
    parser.add_argument("--host", default="0.0.0.0", help="Bind host (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=7860, help="Bind port (default: 7860)")
    parser.add_argument("--share", action="store_true", help="Create a public Gradio share link")
    args = parser.parse_args()

    _startup()

    demo = build_ui()
    demo.launch(
        server_name=args.host,
        server_port=args.port,
        share=args.share,
        **_LAUNCH_KWARGS,
    )
