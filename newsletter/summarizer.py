"""
Article summarisation using a local HuggingFace model and podcast script generation.

Model: sshleifer/distilbart-cnn-12-6 (~300 MB, news-summarisation fine-tune).
Loaded lazily on first use so the app starts instantly.
"""

import threading
from datetime import datetime
from typing import Optional

# --------------------------------------------------------------------------- #
# Lazy model loading
# --------------------------------------------------------------------------- #

_pipeline = None
_pipeline_lock = threading.Lock()
_pipeline_status = "not_loaded"   # "not_loaded" | "loading" | "ready" | "error"
_pipeline_error: str = ""

DEFAULT_MODEL = "sshleifer/distilbart-cnn-12-6"


def get_pipeline(model_name: str = DEFAULT_MODEL):
    """Return the summarisation pipeline, loading it on first call."""
    global _pipeline, _pipeline_status, _pipeline_error

    with _pipeline_lock:
        if _pipeline_status == "ready":
            return _pipeline
        if _pipeline_status == "error":
            raise RuntimeError(f"Summariser failed to load: {_pipeline_error}")

        _pipeline_status = "loading"
        try:
            from transformers import pipeline
            import torch

            device = 0 if torch.cuda.is_available() else -1
            _pipeline = pipeline(
                "summarization",
                model=model_name,
                device=device,
            )
            _pipeline_status = "ready"
            return _pipeline
        except Exception as exc:
            _pipeline_error = str(exc)
            _pipeline_status = "error"
            raise


def pipeline_status() -> str:
    """Return human-readable status of the summariser pipeline."""
    return _pipeline_status


def preload_pipeline() -> None:
    """Kick off model loading in a background thread."""
    def _load():
        try:
            get_pipeline()
        except Exception:
            pass
    threading.Thread(target=_load, daemon=True).start()


# --------------------------------------------------------------------------- #
# Summarisation helpers
# --------------------------------------------------------------------------- #

def _clean_text(text: str) -> str:
    """Strip HTML and normalise whitespace."""
    try:
        from bs4 import BeautifulSoup
        text = BeautifulSoup(text, "html.parser").get_text(separator=" ")
    except Exception:
        import re
        text = re.sub(r"<[^>]+>", " ", text)
    return " ".join(text.split())


def _extractive_summary(text: str, max_sentences: int = 3) -> str:
    """Simple sentence-extraction fallback when the model is unavailable."""
    sentences = [s.strip() for s in text.split(".") if len(s.strip()) > 20]
    return ". ".join(sentences[:max_sentences]).rstrip(".") + "." if sentences else text[:300]


def summarize_text(
    text: str,
    max_length: int = 130,
    min_length: int = 30,
    use_model: bool = True,
) -> str:
    """
    Summarise article text.

    Falls back to sentence extraction if the model is not loaded yet or if
    the input is too short to summarise.
    """
    if not text or not text.strip():
        return ""

    text = _clean_text(text)

    # Too short to bother summarising
    if len(text.split()) < 40:
        return text

    # Truncate to model's effective window (~700 words)
    words = text.split()
    if len(words) > 700:
        text = " ".join(words[:700])

    if not use_model:
        return _extractive_summary(text)

    try:
        pipe = get_pipeline()
        result = pipe(
            text,
            max_length=max_length,
            min_length=min_length,
            do_sample=False,
            truncation=True,
        )
        return result[0]["summary_text"].strip()
    except Exception:
        return _extractive_summary(text)


# --------------------------------------------------------------------------- #
# Podcast script generation
# --------------------------------------------------------------------------- #

_TRANSITIONS = [
    "First up, ",
    "Next, ",
    "Moving on, ",
    "In other news, ",
    "Also making headlines today, ",
    "Coming up, ",
    "And finally, ",
]


def _period_greeting(period_label: str) -> str:
    hour = datetime.now().hour
    if hour < 12:
        tod = "morning"
    elif hour < 18:
        tod = "afternoon"
    else:
        tod = "evening"
    return f"Good {tod}"


def generate_podcast_script(
    articles: list,
    period_label: str = "Weekly",
    topics: Optional[list] = None,
    use_ai_summary: bool = True,
    progress_callback=None,
) -> str:
    """
    Turn a list of Article ORM objects (or plain dicts) into a podcast script.

    Args:
        articles: List of Article ORM objects or dicts with keys
                  title, url, content, summary, published_at.
        period_label: "Daily" | "Weekly" | "Monthly"
        topics: Optional list of topic labels for the intro.
        use_ai_summary: Whether to use the HuggingFace model for summaries.
        progress_callback: Optional callable(step, total) for UI progress.
    """
    date_str = datetime.now().strftime("%B %d, %Y")
    n = len(articles)

    topic_str = ""
    if topics and "All" not in topics:
        topic_str = f" on {', '.join(topics)}"

    greeting = _period_greeting(period_label)
    lines: list[str] = []

    # Intro
    lines.append(
        f"{greeting}, and welcome to your {period_label} News Digest for {date_str}. "
        f"We have {n} stor{'y' if n == 1 else 'ies'}{topic_str} for you today. "
        "Let's dive right in."
    )
    lines.append("")

    for i, article in enumerate(articles):
        if progress_callback:
            progress_callback(i + 1, n)

        # Support both ORM objects and dicts
        if hasattr(article, "title"):
            title = article.title or "Untitled"
            content = article.content or ""
            existing_summary = article.summary or ""
        else:
            title = article.get("title", "Untitled")
            content = article.get("content", "")
            existing_summary = article.get("summary", "")

        # Prefer cached DB summary; otherwise generate now
        if existing_summary:
            summary = existing_summary
        elif content:
            summary = summarize_text(content, use_model=use_ai_summary)
        else:
            summary = "Check the full article for more details."

        transition = _TRANSITIONS[min(i, len(_TRANSITIONS) - 1)]
        lines.append(f"{transition}{title}.")
        lines.append(f"{summary}")
        lines.append("")

    # Outro
    next_time = {
        "Daily": "tomorrow",
        "Weekly": "next week",
        "Monthly": "next month",
    }.get(period_label, "next time")

    lines.append(
        f"That's your {period_label.lower()} digest for {date_str}. "
        f"Stay curious, stay informed, and we'll see you {next_time}. "
        "Take care."
    )

    return "\n".join(lines)


def cache_summaries(db, articles: list, use_ai: bool = True) -> None:
    """
    Pre-generate and cache AI summaries for unsummarised articles.
    Updates article.summary in-place and commits to DB.
    """
    dirty = False
    for article in articles:
        if not article.summary and article.content:
            article.summary = summarize_text(article.content, use_model=use_ai)
            dirty = True
    if dirty:
        db.commit()
