"""
generate_blog.py — Automated daily blog article generator for SpeakingPad.

This script:
1. Picks a topic from a curated pool (preferring topics never published).
2. Asks an LLM for an article, trying several models until one returns a
   complete, valid article (paid OpenRouter model -> optional Gemini ->
   currently-free OpenRouter models -> OpenRouter's free router).
3. Renders the article HTML from post-template.html.
4. Updates blog-data.json and sitemap.xml.

It is idempotent: if an article already exists for today's date (IST) it exits
successfully without doing anything, so the workflow can safely run several
times a day and only the first successful run publishes.

LinkedIn publishing is handled separately by publish_linkedin.py after the
website files have been committed.

Usage (local):
  export OPENROUTER_API_KEY="your-key"
  python scripts/generate_blog.py               # publish today's article
  python scripts/generate_blog.py --dry-run     # generate + validate only

Usage (GitHub Actions):
  Called automatically by .github/workflows/daily-blog.yml
"""

from __future__ import annotations

import argparse
import datetime
import html as html_lib
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable
from zoneinfo import ZoneInfo

# ─── Config ───────────────────────────────────────────────────────────────────
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
POSTS_DIR = os.path.join(REPO_ROOT, "posts")
TEMPLATE_PATH = os.path.join(REPO_ROOT, "post-template.html")
BLOG_DATA_PATH = os.path.join(REPO_ROOT, "blog-data.json")
SITEMAP_PATH = os.path.join(REPO_ROOT, "sitemap.xml")
SITE_TZ = ZoneInfo("Asia/Kolkata")

OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "").strip()
# Paid model is tried first; if the account has no credits (HTTP 402) we move on.
OPENROUTER_PRIMARY_MODEL = os.environ.get("OPENROUTER_MODEL", "").strip() or "openai/gpt-4o-mini"
OPENROUTER_FALLBACK_MODEL = os.environ.get("OPENROUTER_FALLBACK_MODEL", "").strip() or "openrouter/free"
OPENROUTER_MAX_TOKENS = int(os.environ.get("OPENROUTER_MAX_TOKENS", "") or "3000")
# Free models cost nothing, and many are reasoning models that spend tokens on
# hidden "thinking" before writing — give them plenty of room.
FREE_MODEL_MAX_TOKENS = int(os.environ.get("FREE_MODEL_MAX_TOKENS", "") or "12000")
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
# Tried in order; a model that is overloaded or unavailable falls through to the next.
GEMINI_MODELS = [m.strip() for m in (os.environ.get("GEMINI_MODELS", "") or
                 "gemini-flash-latest,gemini-2.5-flash,gemini-flash-lite-latest,gemini-2.5-flash-lite").split(",") if m.strip()]
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

RETRYABLE_HTTP_CODES = {408, 409, 425, 429, 500, 502, 503, 504}
MAX_ATTEMPTS_PER_MODEL = 2
MAX_FREE_MODELS = 6
REQUEST_TIMEOUT_SECONDS = 150
# Whole passes over every model before giving up for this run.
GENERATION_ROUNDS = int(os.environ.get("GENERATION_ROUNDS", "") or "2")
ROUND_PAUSE_SECONDS = 60

# Used when the live free-model list cannot be fetched.
STATIC_FREE_MODELS = [
    "google/gemma-4-31b-it:free",
    "google/gemma-4-26b-a4b-it:free",
    "nvidia/nemotron-3-ultra-550b-a55b:free",
    "nvidia/nemotron-3.5-super-vl:free",
]
# Preferred families for long-form English writing, best first.
FREE_MODEL_PREFERENCE = [
    "gemma", "nemotron-3-ultra", "nemotron-3.5-super", "llama", "qwen",
    "deepseek", "mistral", "gpt-oss", "glm", "kimi",
]
# Never useful for writing an article.
FREE_MODEL_DENYLIST = ["lyria", "toolcall", "embed", "guard", "audio", "image", "tts", "omni", "nano"]

MIN_ARTICLE_WORDS = 450
MIN_ARTICLE_H2 = 2

# ─── Topic Pool ───────────────────────────────────────────────────────────────
TOPICS = [
    {"title_seed": "How to Overcome Stage Fear Before a Big Presentation", "tag": "Public Speaking"},
    {"title_seed": "5 Body Language Mistakes That Kill Your Confidence on Stage", "tag": "Body Language"},
    {"title_seed": "How MBA Students Can Ace Group Discussions With Structured Communication", "tag": "Group Discussions"},
    {"title_seed": "Why Most Self-Introductions Fail in Interviews (And How to Fix Yours)", "tag": "Interviews"},
    {"title_seed": "The 3-Part Framework for Delivering a Memorable Speech", "tag": "Public Speaking"},
    {"title_seed": "How to Sound Confident When You Don't Feel It", "tag": "Confidence"},
    {"title_seed": "Communication Habits That Get You Promoted Faster", "tag": "Career Growth"},
    {"title_seed": "How to Structure Your Thoughts Before Speaking in Meetings", "tag": "Workplace Communication"},
    {"title_seed": "Why Filler Words Destroy Your Credibility (And How to Eliminate Them)", "tag": "Speech Skills"},
    {"title_seed": "How to Tell a Compelling Story in a Business Presentation", "tag": "Storytelling"},
    {"title_seed": "What Makes Executive Presence Different From Confidence", "tag": "Leadership"},
    {"title_seed": "How to Prepare for Campus Placements: A Communication-First Approach", "tag": "Placements"},
    {"title_seed": "The Feedback Loop: Why Practicing Alone Never Works", "tag": "Practice Methods"},
    {"title_seed": "How to Handle Tough Questions During Presentations Without Panicking", "tag": "Public Speaking"},
    {"title_seed": "Building Vocabulary for Professional Communication: A Practical Guide", "tag": "Vocabulary"},
    {"title_seed": "The Difference Between Speaking Fast and Speaking with Clarity", "tag": "Speech Skills"},
    {"title_seed": "How to Start a Speech: 7 Openings That Instantly Grab Attention", "tag": "Public Speaking"},
    {"title_seed": "Why Introverts Can Be Brilliant Public Speakers", "tag": "Confidence"},
    {"title_seed": "How to Communicate in High-Pressure Situations Without Freezing", "tag": "Confidence"},
    {"title_seed": "The Art of Pausing: Why Silence is Your Strongest Speaking Tool", "tag": "Speech Skills"},
    {"title_seed": "How to Build a Personal Brand Through Better Communication", "tag": "Career Growth"},
    {"title_seed": "What Freshers Get Wrong About Interview Communication", "tag": "Interviews"},
    {"title_seed": "How to Give Constructive Feedback Without Sounding Harsh", "tag": "Leadership"},
    {"title_seed": "Presentation Storytelling: How to Make Data Feel Like a Narrative", "tag": "Storytelling"},
    {"title_seed": "How Leaders Communicate Differently: Lessons for Young Professionals", "tag": "Leadership"},
    {"title_seed": "How to Improve English Speaking Fluency for Indian Professionals", "tag": "Fluency"},
    {"title_seed": "Mastering Virtual Presentations: Tips for Zoom and Video Calls", "tag": "Workplace Communication"},
    {"title_seed": "Why Communication Skills Are the #1 Career Accelerator", "tag": "Career Growth"},
    {"title_seed": "How to Speak With Authority in Team Meetings", "tag": "Workplace Communication"},
    {"title_seed": "Common Grammar Mistakes in Spoken English and How to Avoid Them", "tag": "Speech Skills"},
    {"title_seed": "The Psychology Behind Stage Fright and How to Rewire It", "tag": "Confidence"},
    {"title_seed": "How to Deliver a Persuasive Pitch in Under 2 Minutes", "tag": "Public Speaking"},
    {"title_seed": "How to Read the Room While Presenting", "tag": "Public Speaking"},
    {"title_seed": "From Nervous to Natural: A 30-Day Speaking Improvement Plan", "tag": "Practice Methods"},
    {"title_seed": "How to Sound Professional in Stakeholder Meetings", "tag": "Workplace Communication"},
    {"title_seed": "The Role of Emotional Intelligence in Great Communication", "tag": "Leadership"},
    {"title_seed": "How to Win Debates: Structure, Logic, and Delivery", "tag": "Public Speaking"},
    {"title_seed": "Why Most People Fail at Public Speaking and What SpeakingPad Does Differently", "tag": "Practice Methods"},
    {"title_seed": "How to Prepare a Speech in 15 Minutes: A Step-by-Step Guide", "tag": "Public Speaking"},
    {"title_seed": "Communication Tips for First-Time Managers", "tag": "Leadership"},
]

# Gradient palettes for card visuals
GRADIENTS = [
    "linear-gradient(135deg,#e8f0fe,#f0e6ff)",
    "linear-gradient(135deg,#dbeafe,#e0f2fe)",
    "linear-gradient(135deg,#fef3c7,#fde68a)",
    "linear-gradient(135deg,#d1fae5,#a7f3d0)",
    "linear-gradient(135deg,#fce7f3,#fbcfe8)",
    "linear-gradient(135deg,#e0e7ff,#c7d2fe)",
    "linear-gradient(135deg,#f0fdf4,#bbf7d0)",
    "linear-gradient(135deg,#fff7ed,#fed7aa)",
    "linear-gradient(135deg,#faf5ff,#e9d5ff)",
    "linear-gradient(135deg,#ecfdf5,#a7f3d0)",
]



# More seeds so the pool does not run dry and start repeating titles.
TOPICS += [
    {"title_seed": "How to Answer 'Tell Me About Yourself' Without Rambling", "tag": "Interviews"},
    {"title_seed": "The STAR Method Done Right: Answering Behavioural Interview Questions", "tag": "Interviews"},
    {"title_seed": "How to Speak Up When You Are the Youngest Person in the Room", "tag": "Confidence"},
    {"title_seed": "How to Disagree With Your Manager Respectfully", "tag": "Workplace Communication"},
    {"title_seed": "Writing a Speech vs Talking Naturally: Finding the Balance", "tag": "Public Speaking"},
    {"title_seed": "How to Use Your Voice: Pace, Pitch, and Volume Explained", "tag": "Speech Skills"},
    {"title_seed": "Eye Contact on Stage and on Camera: A Practical Guide", "tag": "Body Language"},
    {"title_seed": "What to Do With Your Hands While Presenting", "tag": "Body Language"},
    {"title_seed": "How to Recover When Your Mind Goes Blank Mid-Speech", "tag": "Confidence"},
    {"title_seed": "How to Run a Meeting People Actually Want to Attend", "tag": "Leadership"},
    {"title_seed": "How to Give a Great Status Update in Under 60 Seconds", "tag": "Workplace Communication"},
    {"title_seed": "The Elevator Pitch: How to Introduce Yourself at Networking Events", "tag": "Career Growth"},
    {"title_seed": "How to Make Small Talk Without Feeling Awkward", "tag": "Confidence"},
    {"title_seed": "How to Present to Senior Leadership Without Getting Derailed", "tag": "Leadership"},
    {"title_seed": "The Pyramid Principle: Lead With the Answer", "tag": "Workplace Communication"},
    {"title_seed": "How to Structure a Case Interview Answer Out Loud", "tag": "Placements"},
    {"title_seed": "Group Discussion Mistakes That Get You Eliminated", "tag": "Group Discussions"},
    {"title_seed": "How to Enter a Group Discussion When Everyone Is Talking", "tag": "Group Discussions"},
    {"title_seed": "How to Prepare for a Personal Interview After the GD Round", "tag": "Placements"},
    {"title_seed": "Why Your Slides Are Hurting Your Presentation", "tag": "Public Speaking"},
    {"title_seed": "How to Practise a Presentation the Right Way", "tag": "Practice Methods"},
    {"title_seed": "Recording Yourself: The Fastest Way to Improve Your Speaking", "tag": "Practice Methods"},
    {"title_seed": "How to Think on Your Feet: Impromptu Speaking Frameworks", "tag": "Public Speaking"},
    {"title_seed": "How to Explain Complex Ideas Simply", "tag": "Workplace Communication"},
    {"title_seed": "How to Handle Being Interrupted in Meetings", "tag": "Workplace Communication"},
    {"title_seed": "Mother Tongue Influence: How to Speak Clear English Without Losing Your Identity", "tag": "Fluency"},
    {"title_seed": "How to Stop Translating in Your Head When Speaking English", "tag": "Fluency"},
    {"title_seed": "Power Words That Make You Sound More Persuasive", "tag": "Vocabulary"},
    {"title_seed": "Phrases to Avoid in Professional Conversations", "tag": "Vocabulary"},
    {"title_seed": "How to Negotiate Your First Salary Offer With Confidence", "tag": "Career Growth"},
    {"title_seed": "How to Ask for Feedback That Actually Helps You Grow", "tag": "Career Growth"},
    {"title_seed": "How to Deliver Bad News to Your Team", "tag": "Leadership"},
    {"title_seed": "How to Open and Close a Presentation With Impact", "tag": "Public Speaking"},
    {"title_seed": "Using Anecdotes to Make Your Point Stick", "tag": "Storytelling"},
    {"title_seed": "The Hero's Journey for Business Presentations", "tag": "Storytelling"},
    {"title_seed": "How to Speak Confidently in a Panel Discussion", "tag": "Public Speaking"},
    {"title_seed": "How to Sound Natural in Video Interviews", "tag": "Interviews"},
    {"title_seed": "Active Listening: The Underrated Half of Communication", "tag": "Leadership"},
    {"title_seed": "How to Build Rapport Quickly With a New Team", "tag": "Workplace Communication"},
    {"title_seed": "How Body Language Changes on a Video Call", "tag": "Body Language"},
]


def slugify(text: str) -> str:
    """Convert a title to a URL-safe slug."""
    text = text.lower().strip()
    text = re.sub(r"[^\w\s-]", "", text)
    text = re.sub(r"[\s_]+", "-", text)
    text = re.sub(r"-+", "-", text)
    return text.strip("-")


def today_ist() -> str:
    """The site is for an Indian audience; its 'day' is the IST calendar day."""
    return datetime.datetime.now(SITE_TZ).date().isoformat()


def load_blog_data() -> list:
    """Load existing blog-data.json. A corrupt file is an error, never silently reset."""
    if not os.path.exists(BLOG_DATA_PATH):
        return []
    with open(BLOG_DATA_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, list):
        raise ValueError("blog-data.json must contain a JSON list")
    return data


def save_blog_data(data: list):
    """Save blog-data.json atomically."""
    tmp_path = BLOG_DATA_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp_path, BLOG_DATA_PATH)


def pick_topic(existing_data: list) -> dict:
    """Prefer never-published topics; otherwise the least recently used ones."""
    used_at: dict[str, int] = {}
    for index, post in enumerate(existing_data):
        for key in (post.get("slug", ""), slugify(str(post.get("title", "")))):
            if key:
                used_at[re.sub(r"-\d{4}-\d{2}-\d{2}$", "", key)] = index

    def last_use(topic: dict) -> int:
        return used_at.get(slugify(topic["title_seed"]), -1)

    never_used = [t for t in TOPICS if last_use(t) < 0]
    if never_used:
        return random.choice(never_used)
    oldest = sorted(TOPICS, key=last_use)[: max(5, len(TOPICS) // 4)]
    return random.choice(oldest)


class LLMGenerationError(RuntimeError):
    """Raised after every configured model has failed."""


class ArticleValidationError(ValueError):
    """Raised when a model response is not a complete, publishable article."""


def unique_slug(title: str, date_str: str, existing_data: list) -> str:
    """Avoid overwriting an older post when the model reuses a title."""
    base_slug = slugify(title)
    existing_slugs = {post.get("slug", "") for post in existing_data}
    if base_slug not in existing_slugs:
        return base_slug
    return f"{base_slug}-{date_str}"


# ─── Model discovery ──────────────────────────────────────────────────────────

def discover_free_models() -> list[str]:
    """Ask OpenRouter which models are free right now (the list changes often)."""
    try:
        with urllib.request.urlopen(OPENROUTER_MODELS_URL, timeout=30) as response:
            models = json.loads(response.read().decode("utf-8")).get("data", [])
    except Exception as error:  # network/JSON problems: use the static list
        print(f"⚠️  Could not fetch the free-model list ({error}); using built-in list.")
        return list(STATIC_FREE_MODELS)

    candidates = []
    for model in models:
        model_id = str(model.get("id", ""))
        pricing = model.get("pricing") or {}
        if str(pricing.get("prompt")) != "0" or str(pricing.get("completion")) != "0":
            continue
        if model_id == "openrouter/free" or any(bad in model_id.lower() for bad in FREE_MODEL_DENYLIST):
            continue
        outputs = (model.get("architecture") or {}).get("output_modalities") or ["text"]
        if outputs != ["text"]:
            continue
        if (model.get("context_length") or 0) < 16000:
            continue
        max_out = (model.get("top_provider") or {}).get("max_completion_tokens")
        if max_out is not None and max_out < 16000:
            continue
        candidates.append(model_id)

    def rank(model_id: str) -> tuple[int, str]:
        lowered = model_id.lower()
        for position, family in enumerate(FREE_MODEL_PREFERENCE):
            if family in lowered:
                return position, model_id
        return len(FREE_MODEL_PREFERENCE), model_id

    ranked = sorted(candidates, key=rank)[:MAX_FREE_MODELS]
    return ranked or list(STATIC_FREE_MODELS)


def model_candidates() -> list[tuple[str, str]]:
    """(provider, model) pairs in priority order, without duplicates."""
    routes: list[tuple[str, str]] = []
    if OPENROUTER_API_KEY:
        routes.append(("openrouter", OPENROUTER_PRIMARY_MODEL))
    if GEMINI_API_KEY:
        routes.extend(("gemini", m) for m in GEMINI_MODELS)
    if OPENROUTER_API_KEY:
        routes.extend(("openrouter", m) for m in discover_free_models())
        routes.append(("openrouter", OPENROUTER_FALLBACK_MODEL))
    return list(dict.fromkeys(routes))


def is_free_model(model: str) -> bool:
    return model.endswith(":free") or model == "openrouter/free"


# ─── LLM calls ────────────────────────────────────────────────────────────────

class _HTTPFailure(Exception):
    def __init__(self, code: int, body: str):
        super().__init__(f"HTTP {code}: {body[:300]}")
        self.code = code


def _post_json(url: str, payload: dict, headers: dict) -> dict:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        raise _HTTPFailure(error.code, error.read().decode("utf-8", errors="replace")) from error


def _call_openrouter(model: str, prompt: str) -> str:
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.8,
        "max_tokens": FREE_MODEL_MAX_TOKENS if is_free_model(model) else OPENROUTER_MAX_TOKENS,
    }
    if is_free_model(model):
        # Keep hidden reasoning short so the budget goes to the article itself.
        payload["reasoning"] = {"effort": "low", "exclude": True}
    result = _post_json(OPENROUTER_URL, payload, {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "HTTP-Referer": "https://speakingpad.in",
        "X-Title": "SpeakingPad Blog Generator",
    })
    if "error" in result and not result.get("choices"):
        code = (result.get("error") or {}).get("code") or 502
        raise _HTTPFailure(int(code) if str(code).isdigit() else 502, json.dumps(result["error"]))
    choice = (result.get("choices") or [{}])[0]
    content = (choice.get("message") or {}).get("content")
    if not isinstance(content, str) or not content.strip():
        raise ArticleValidationError(f"model returned empty content (finish_reason={choice.get('finish_reason')})")
    return content


def _call_gemini(model: str, prompt: str) -> str:
    url = GEMINI_URL.format(model=urllib.parse.quote(model, safe="-._"))
    result = _post_json(url, {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.8, "maxOutputTokens": 8192},
    }, {"x-goog-api-key": GEMINI_API_KEY})
    parts = ((result.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
    content = "".join(part.get("text", "") for part in parts if not part.get("thought"))
    if not content.strip():
        raise ArticleValidationError("model returned empty content")
    return content


def call_llm(prompt: str, validate: Callable[[str], object] | None = None):
    """Try every route until one returns a response that passes `validate`.

    Returns validate(content) when a validator is given, else the raw content.
    """
    routes = model_candidates()
    if not routes:
        raise LLMGenerationError("Neither OPENROUTER_API_KEY nor GEMINI_API_KEY is set")

    failures: list[str] = []
    skip: set[tuple[str, str]] = set()
    for round_number in range(1, GENERATION_ROUNDS + 1):
        if round_number > 1:
            print(f"⏳ All routes failed in round {round_number - 1}; retrying in {ROUND_PAUSE_SECONDS}s...")
            time.sleep(ROUND_PAUSE_SECONDS)
        for route in routes:
            if route in skip:
                continue
            provider, model = route
            for attempt in range(1, MAX_ATTEMPTS_PER_MODEL + 1):
                print(f"🤖 {provider}: {model} (round {round_number}, attempt {attempt}/{MAX_ATTEMPTS_PER_MODEL})")
                try:
                    if provider == "gemini":
                        content = _call_gemini(model, prompt)
                    else:
                        content = _call_openrouter(model, prompt)
                    return validate(content) if validate else content
                except _HTTPFailure as error:
                    failures.append(f"{model}: {error}")
                    print(f"⚠️  {model} returned HTTP {error.code}; trying another route.")
                    if error.code in (401, 402, 403, 404):
                        skip.add(route)  # no credits / no access / gone: pointless to retry today
                    if error.code not in RETRYABLE_HTTP_CODES:
                        break
                except (ArticleValidationError, json.JSONDecodeError, KeyError, IndexError, TypeError) as error:
                    failures.append(f"{model}: {error}")
                    print(f"⚠️  {model} gave an unusable response: {error}")
                except Exception as error:  # timeouts, connection resets
                    failures.append(f"{model}: {error}")
                    print(f"⚠️  {model} failed: {error}")
                if attempt < MAX_ATTEMPTS_PER_MODEL:
                    time.sleep(2 * attempt)

    raise LLMGenerationError("All models failed. " + " | ".join(failures[-12:]))


# ─── Parsing & validation ─────────────────────────────────────────────────────

FIELD_NAMES = ("TITLE", "META_DESCRIPTION", "EXCERPT")
BLOCK_CLOSE_RE = re.compile(r"</(?:p|ul|ol|blockquote|h2|h3)>", re.IGNORECASE)


def _strip_wrappers(raw: str) -> str:
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL | re.IGNORECASE)
    raw = raw.strip()
    raw = re.sub(r"^```[a-zA-Z]*\s*\n?", "", raw)
    raw = re.sub(r"\n?```\s*$", "", raw)
    return raw.strip()


def _inline_markdown(text: str) -> str:
    text = html_lib.escape(text, quote=False)
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"<em>\1</em>", text)
    return text


def markdown_to_html(markdown: str) -> str:
    """Minimal Markdown -> HTML for models that ignore the HTML instruction."""
    blocks: list[str] = []
    paragraph: list[str] = []
    list_items: list[str] = []
    list_tag = "ul"

    def flush():
        nonlocal paragraph, list_items
        if paragraph:
            blocks.append(f"<p>{_inline_markdown(' '.join(paragraph))}</p>")
            paragraph = []
        if list_items:
            blocks.append(f"<{list_tag}>" + "".join(f"<li>{_inline_markdown(i)}</li>" for i in list_items) + f"</{list_tag}>")
            list_items = []

    for line in markdown.splitlines():
        stripped = line.strip()
        if not stripped:
            flush()
            continue
        heading = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        bullet = re.match(r"^[-*•]\s+(.*)$", stripped)
        numbered = re.match(r"^\d+[.)]\s+(.*)$", stripped)
        if heading:
            flush()
            level = 3 if len(heading.group(1)) >= 3 else 2
            blocks.append(f"<h{level}>{_inline_markdown(heading.group(2).strip('# '))}</h{level}>")
        elif stripped.startswith(">"):
            flush()
            blocks.append(f"<blockquote>{_inline_markdown(stripped.lstrip('> '))}</blockquote>")
        elif bullet or numbered:
            if paragraph:
                flush()
            new_tag = "ol" if numbered else "ul"
            if list_items and new_tag != list_tag:
                flush()
            list_tag = new_tag
            list_items.append((bullet or numbered).group(1))
        else:
            if list_items:
                flush()
            paragraph.append(stripped)
    flush()
    return "\n".join(blocks)


def clean_body_html(body: str) -> str:
    """Normalise a generated body into safe article HTML."""
    body = body.strip()
    if not re.search(r"<(p|h2|ul|ol|blockquote)\b", body, re.IGNORECASE):
        body = markdown_to_html(body)
    # Drop anything that must never be injected into the page.
    body = re.sub(r"<(script|style|iframe|object|embed|form|head|title)\b.*?</\1\s*>", "", body, flags=re.DOTALL | re.IGNORECASE)
    body = re.sub(r"<(script|iframe|object|embed|form|input|meta|link)\b[^>]*>", "", body, flags=re.IGNORECASE)
    body = re.sub(r"\son\w+\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]+)", "", body, flags=re.IGNORECASE)
    body = re.sub(r"</?(html|body|article|main|!doctype)[^>]*>", "", body, flags=re.IGNORECASE)
    # The template already shows the title as the page's H1.
    body = re.sub(r"<h1\b[^>]*>.*?</h1>", "", body, flags=re.DOTALL | re.IGNORECASE)
    # If the response was cut off, drop the unfinished trailing fragment.
    closes = list(BLOCK_CLOSE_RE.finditer(body))
    if closes:
        body = body[: closes[-1].end()]
    return body.strip()


def _plain_text(fragment: str) -> str:
    return html_lib.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", fragment))).strip()


def _clip(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rsplit(" ", 1)[0].rstrip(" ,;:-") + "…"


def _extract_fields(raw: str) -> tuple[dict, str]:
    """Parse the 'FIELD: value' header + body format (or JSON, if a model insists)."""
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                return ({
                    "title": str(data.get("title", "")),
                    "meta_description": str(data.get("meta_description", "")),
                    "excerpt": str(data.get("excerpt", "")),
                }, str(data.get("body_html", "")))
        except json.JSONDecodeError:
            pass  # e.g. truncated JSON — fall through to the lenient parser
        # Salvage truncated JSON: pull the fields out with regexes.
        def grab(key: str) -> str:
            match = re.search(rf'"{key}"\s*:\s*"((?:[^"\\]|\\.)*)', raw, re.DOTALL)
            if not match:
                return ""
            try:
                return json.loads(f'"{match.group(1).rstrip(chr(92))}"')
            except json.JSONDecodeError:
                return match.group(1)
        return ({"title": grab("title"), "meta_description": grab("meta_description"), "excerpt": grab("excerpt")},
                grab("body_html"))

    fields: dict[str, str] = {}
    body_match = re.search(r"^\s*\**\s*BODY\s*\**\s*:?\s*\**\s*$", raw, re.MULTILINE | re.IGNORECASE)
    header = raw[: body_match.start()] if body_match else raw
    body = raw[body_match.end():] if body_match else ""
    for name in FIELD_NAMES:
        match = re.search(rf"^\s*\**\s*{name}\s*\**\s*:\s*\**\s*(.+?)\s*$", header, re.MULTILINE | re.IGNORECASE)
        fields[name.lower()] = match.group(1).strip().strip('*"') if match else ""
    if not body_match:
        # No BODY marker: everything after the last header line is the body.
        last_end = 0
        for name in FIELD_NAMES:
            match = re.search(rf"^\s*\**\s*{name}\s*\**\s*:.*$", raw, re.MULTILINE | re.IGNORECASE)
            if match:
                last_end = max(last_end, match.end())
        body = raw[last_end:]
    return fields, body


def parse_article(raw: str, min_words: int = MIN_ARTICLE_WORDS, min_h2: int = MIN_ARTICLE_H2) -> dict:
    """Turn a model response into a validated article dict, or raise."""
    raw = _strip_wrappers(raw)
    fields, body = _extract_fields(raw)

    title = re.sub(r"\s+", " ", _plain_text(fields.get("title", ""))).strip(" #*\"'")
    body_html = clean_body_html(body)
    words = len(_plain_text(body_html).split())
    h2_count = len(re.findall(r"<h2\b", body_html, re.IGNORECASE))

    if not 10 <= len(title) <= 160:
        raise ArticleValidationError(f"missing or invalid title ({title[:60]!r})")
    if words < min_words:
        raise ArticleValidationError(f"article too short ({words} words, need {min_words})")
    if h2_count < min_h2:
        raise ArticleValidationError(f"article has {h2_count} subheadings, need {min_h2}")

    first_paragraph = re.search(r"<p\b[^>]*>(.*?)</p>", body_html, re.DOTALL | re.IGNORECASE)
    first_text = _plain_text(first_paragraph.group(1)) if first_paragraph else _plain_text(body_html)
    excerpt = _plain_text(fields.get("excerpt", "")) or first_text
    meta = _plain_text(fields.get("meta_description", "")) or excerpt

    return {
        "title": title,
        "meta_description": _clip(meta, 160),
        "excerpt": _clip(excerpt, 200),
        "read_time": f"{max(3, round(words / 220))} min read",
        "body_html": body_html,
        "word_count": words,
    }


def build_prompt(topic: dict, existing_titles: list[str]) -> str:
    avoid = "\n".join(f"- {t}" for t in existing_titles[-40:])
    return f"""You are the content writer for SpeakingPad — a communication coaching platform founded by Arpit Gupta.
SpeakingPad helps MBA students, final-year college students, and early-stage corporate professionals improve their public speaking, interview skills, presentation delivery, and leadership communication.

Write a blog article on the topic: "{topic['title_seed']}"

RULES:
- Tone: confident, direct, practical, honest, conversational — like a mentor with real corporate experience.
- Use "you" voice. Write for ambitious Indian students and young professionals.
- Real, actionable advice. No fluffy motivational filler.
- 800–1100 words. Short paragraphs (2–3 sentences).
- At least 3 subheadings using <h2>, and at least 1 <blockquote> with a punchy insight.
- End with a subtle mention of SpeakingPad and how readers can improve through structured coaching.
- Do NOT start with "In today's world" or any cliché opener. Start with a strong, specific hook.
- The title must be different from these already-published titles:
{avoid}

OUTPUT FORMAT — follow exactly. No JSON, no code fences, nothing before TITLE:
TITLE: <the final polished article title>
META_DESCRIPTION: <one sentence, max 155 characters, for SEO>
EXCERPT: <two short sentences for the blog listing card, max 180 characters>
BODY:
<the full article as HTML using only <h2>, <p>, <ul>, <ol>, <li>, <blockquote>, <strong>, <em> tags>"""


def generate_article(topic: dict, existing_titles: list[str] | None = None) -> dict:
    """Generate and validate a full article; raises LLMGenerationError on failure."""
    return call_llm(build_prompt(topic, existing_titles or []), validate=parse_article)


# ─── Rendering ────────────────────────────────────────────────────────────────

def render_post(article: dict, topic: dict, date_str: str) -> str:
    """Render the article HTML from the template."""
    with open(TEMPLATE_PATH, "r", encoding="utf-8") as f:
        template = f.read()

    date_display = datetime.datetime.strptime(date_str, "%Y-%m-%d").strftime("%d %b %Y")
    replacements = {
        "{{TITLE}}": html_lib.escape(article["title"]),
        "{{META_DESCRIPTION}}": html_lib.escape(article.get("meta_description", "")),
        "{{TAG}}": html_lib.escape(topic["tag"]),
        "{{DATE_DISPLAY}}": date_display,
        "{{READ_TIME}}": html_lib.escape(article.get("read_time", "5 min read")),
        "{{ARTICLE_BODY}}": article.get("body_html", ""),
    }
    html = template
    for placeholder, value in replacements.items():
        html = html.replace(placeholder, value)
    leftover = re.findall(r"\{\{[A-Z_]+\}\}", html)
    if leftover:
        raise RuntimeError(f"Template placeholders left unfilled: {leftover}")
    return html


def update_sitemap(existing_data: list):
    """Regenerate sitemap.xml with all blog posts for SEO discovery."""
    urls = [
        "<url><loc>https://speakingpad.in/</loc><priority>1.0</priority></url>",
        "<url><loc>https://speakingpad.in/blog.html</loc><priority>0.9</priority></url>",
    ]
    for post in existing_data:
        slug = post.get("slug", "")
        if slug:
            urls.append(
                f"<url><loc>https://speakingpad.in/posts/{html_lib.escape(slug)}.html</loc>"
                f"<lastmod>{html_lib.escape(post.get('date', ''))}</lastmod><priority>0.8</priority></url>"
            )
    sitemap_content = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f'  {"".join(urls)}\n'
        "</urlset>"
    )
    with open(SITEMAP_PATH, "w", encoding="utf-8") as f:
        f.write(sitemap_content)


# ─── Entry point ──────────────────────────────────────────────────────────────

def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Generate today's SpeakingPad blog article.")
    parser.add_argument("--dry-run", action="store_true", help="Generate and validate only; write nothing to the site")
    parser.add_argument("--output", help="With --dry-run, write the rendered HTML here")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    print("🚀 SpeakingPad Blog Generator")
    print("=" * 40)

    os.makedirs(POSTS_DIR, exist_ok=True)
    existing = load_blog_data()
    today = today_ist()

    if not args.dry_run and any(post.get("date") == today for post in existing):
        print(f"✅ Article already exists for {today} (IST). Nothing to do.")
        return 0

    topic = pick_topic(existing)
    print(f"📅 Date (IST): {today}")
    print(f"📝 Topic: {topic['title_seed']}")
    print(f"🏷️  Tag: {topic['tag']}")

    try:
        article = generate_article(topic, [str(p.get("title", "")) for p in existing])
    except LLMGenerationError as error:
        print(f"❌ Article generation failed: {error}", file=sys.stderr)
        return 1
    print(f"✅ Generated: {article['title']} ({article['word_count']} words)")

    html = render_post(article, topic, today)
    if args.dry_run:
        if args.output:
            with open(args.output, "w", encoding="utf-8") as f:
                f.write(html)
            print(f"🧪 Dry run: rendered HTML written to {args.output}")
        print("🧪 Dry run complete — no site files changed.")
        return 0

    slug = unique_slug(article["title"], today, existing)
    post_path = os.path.join(POSTS_DIR, f"{slug}.html")
    with open(post_path, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"📄 Saved: posts/{slug}.html")

    existing.append({
        "slug": slug,
        "title": article["title"],
        "excerpt": article["excerpt"],
        "tag": topic["tag"],
        "date": today,
        "readTime": article["read_time"],
        "gradient": random.choice(GRADIENTS),
    })
    save_blog_data(existing)
    print(f"📊 Updated blog-data.json ({len(existing)} articles total)")

    update_sitemap(existing)
    print("🗺️  Updated sitemap.xml")
    print("✅ Done!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
