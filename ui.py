
import base64
import html
import streamlit as st
import model_registry
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse
from scrape import scrape_multiple
from search import engines_unreachable, get_search_results_detailed
from llm_utils import (
    BufferedStreamingHandler,
    default_model,
    get_model_choices,
    get_model_display_names,
    resolve_model_config,
)
from llm import get_llm, answer_followup, build_followup_context
# The investigation lives in pipeline.py, which the MCP server calls too. This
# page supplies the widgets, the spinners and the panels.
from pipeline import PipelineError, followup_model, run_investigation
from prompts import PRESETS, PRESET_PROMPTS
from store import load_investigations
from langchain_core.messages import HumanMessage, AIMessage
from config import DEPTH_LIMITS, RobinConfig
from health import check_llm_health, check_search_engines, check_tor_proxy


def _render_pipeline_error(stage: str, err: Exception) -> None:
    message = str(err).strip() or err.__class__.__name__
    lower_msg = message.lower()
    status = getattr(err, "status_code", None)
    hints = []

    if any(t in lower_msg for t in ("context length", "context_length", "too many tokens",
                                    "maximum context", "reduce the length", "token limit")):
        hints = ["- The investigation exceeded the model's context window. Lower "
                 "**Content per Page** or **Max Pages to Scrape**, or pick a model with a larger window.",
                 "- On Ollama, raise `OLLAMA_NUM_CTX` (see TROUBLESHOOTING.md)."]
    elif any(t in lower_msg for t in ("temperature", "top_p", "top_k", "reasoning_effort",
                                      "thinking_budget", "unsupported parameter", "unknown parameter",
                                      "unexpected keyword", "not supported", "deprecated parameter")):
        hints = ["- The selected model rejected a request setting. Update Robin and its "
                 "provider dependencies, or choose another model.",
                 "- Current models can require their default sampling settings; changing the API key will not fix this error."]
    elif status in (402, 429) or any(t in lower_msg for t in ("rate limit", "rate_limit", "429", "quota",
            "resource has been exhausted", "resource_exhausted", "credits are depleted", "too many requests")):
        hints = ["- The provider's rate limit or quota was reached. Check your billing and quota; "
                 "for temporary rate limits, wait and retry, or pick another model."]
    elif status in (401, 403) or any(t in lower_msg for t in ("invalid api key", "invalid_api_key",
            "authentication", "unauthorized", "permission denied", "api_key` is not set", "user not found")):
        hints = ["- Confirm the selected provider's API key is set in your `.env` or shell, "
                 "is valid, and has access to this model.",
                 "- Remove any spaces around the key and restart Robin after updating it."]
    elif "retired" in lower_msg or ((status == 404 or "model_not_found" in lower_msg)
                                    and any(t in lower_msg for t in ("deprecated", "shut down", "shutdown"))):
        hints = ["- The provider has retired this model. Select an active model from the sidebar.",
                 "- Restarting or refreshing cannot restore a retired model. Update Robin if it still appears in the picker."]
    elif any(t in lower_msg for t in ("model_not_found", "model not found", "does not exist")):
        hints = ["- Refresh the model list or restart Robin, then select a model your provider currently serves."]
    elif status == 400:
        hints = ["- The provider rejected the request. Check the error above for the setting "
                 "or input it rejected; update Robin and its provider dependencies if needed."]
    else:
        hints = ["- Check the provider error above. Retry or choose another model if the provider is unavailable."]

    st.markdown(
        "<div class='robin-error-head'><h3>The case hit a wall while {}</h3></div>".format(stage),
        unsafe_allow_html=True,
    )
    st.error(
        "Error: {}\n\n{}".format(message, "\n".join(hints))
    )
    st.stop()


def _render_no_results(headline: str, hints: list) -> None:
    """Stop the page and say plainly that nothing was found.

    An empty result is a real answer, so no report is built from whatever
    links happen to be left.
    """
    _hint_items = "".join(f"<li>{h.lstrip('- ').strip()}</li>" for h in hints)
    st.markdown(
        "<div class='robin-empty'><h3>{}</h3><ul>{}</ul></div>".format(headline, _hint_items),
        unsafe_allow_html=True,
    )
    st.stop()


# Cached backend calls. They live here because `st.cache_data` is Streamlit's,
# and the pipeline takes them as injected callables so a repeated query reuses
# the cached search and scrape.
@st.cache_data(ttl=200, show_spinner=False)
def _cached_search(refined_query: str, threads: int):
    return get_search_results_detailed(refined_query, max_workers=threads)


def cached_search_results(refined_query: str, threads: int):
    """The cached search, except an outage: a retry has to search again."""
    outcome = _cached_search(refined_query, threads)
    if engines_unreachable(outcome["stats"]):
        _cached_search.clear(refined_query, threads)
    return outcome


@st.cache_data(ttl=200, show_spinner=False)
def cached_scrape_multiple(filtered: list, threads: int, content_chars: int):
    return scrape_multiple(filtered, max_workers=threads,
                           max_return_chars=content_chars)


st.set_page_config(
    page_title="Robin: AI-Powered Dark Web OSINT Tool",
    page_icon="R",
    layout="wide",
    initial_sidebar_state="expanded",
)

st.markdown(
    """
    <style>
            /* ============================================================
               ROBIN DESIGN SYSTEM — named tokens, not one-off CSS.
               Sources: repos starred by the user on GitHub (tianola).
               - VoltAgent/awesome-design-md (MIT, 137k stars): a
                 collection of DESIGN.md files analysing real brand
                 design systems. The system below follows one of them:
               - LangChain DESIGN.md (in awesome-design-md): "a quiet
                 control room" — near-black canvas #030710 lit in pale
                 ice blue, ultra-light display type (weight 200-300,
                 tight negative tracking, size carries hierarchy,
                 weight does not), Aeonik Mono for EVERY button, link
                 and label and never for headlines, one bright fill
                 only (the pale ice button), hairline borders, dot-
                 matrix and agent-graph node diagrams for atmosphere,
                 small radii (6.75px controls, 18px cards), 4.5px
                 spacing steps, depth from light not shadow.
                 Font substitutes from the file itself: Inter 300 for
                 the display face, JetBrains Mono 400 for the mono.
               - antfu/img-auto-parallax (982 stars): depth and
                 parallax for photos. Cannot exist in Streamlit — the
                 logo is a static image, no mouse parallax — so it was
                 not faked; the dot-matrix texture below is the
                 closest honest equivalent.
               - p-e-w/heretic: "suppress slop" — the anti-slop ethos
                 behind this pass, not a UI technique.
               Character: the user asked for cooler, a little spooky —
               noir detective, dark, mysterious, a touch of menace,
               never a Halloween costume. It lives in the case-file
               voice (every question opens a case, sources are
               exhibits, past work is the archive), the mono eyebrow
               labels, the red seal dot, and the evidence edge — not
               in gimmicks, and never at the cost of readability.
               READABILITY PASS (user: "I don't see things clearly,
               easily and beautifully" — bold, no safe choices): the
               findings panel is now the biggest thing on the page
               (18px/1.7 body, 26px section titles, 32px case
               headline); results are a numbered dossier (01 Findings,
               02 Exhibits, 03 Case notes, 04 Follow-up); the sidebar
               hides its sliders and provider rows behind one-line
               summaries; onion addresses are never shown in full in
               the UI chrome — a short fingerprint instead. The hero
               shrinks to a slim bar while a case is open, so the
               report owns the screen.
               ULTRAWIDE PASS (user has an ultrawide screen): layout
               is wide, but prose is capped — container 1680px,
               findings text 1200px. The width is spent on layout
               (two-column exhibits, three stat tiles), never on
               longer lines. One "Findings" heading only; links in
               the findings truncate with an ellipsis; the case meta
               wraps only between items, never mid-phrase.
               ============================================================ */
            :root {
                /* LangChain control room, in OKLCH. */
                --bg: oklch(0.135 0.02 260);          /* canvas #030710 */
                --bg-alt: oklch(0.15 0.02 260);       /* canvas-alt #05070b */
                --surface: oklch(0.17 0.025 255);     /* navy #0d1322 */
                --surface-2: oklch(0.21 0.03 255);    /* slate #161f34 */
                --input: oklch(0.18 0.025 255);       /* input navy #0e1628 */
                --chip: oklch(0.16 0.02 255);         /* chip #0b1018 */
                --line: oklch(0.32 0.02 255);         /* hairline #262c36 */
                --line-soft: oklch(0.25 0.02 255);    /* hairline-soft */
                --line-steel: oklch(0.38 0.05 250);   /* steel #2f4b68 */
                --line-input: oklch(0.42 0.05 250);   /* input border */
                --text: oklch(0.90 0.03 230);         /* ink #cce9ff */
                --muted: oklch(0.68 0.01 250);        /* ink-muted */
                --subtle: oklch(0.62 0.02 250);       /* ink-subtle #8b96a8 */
                --faint: oklch(0.48 0.01 250);        /* ink-faint #686a70 */
                --primary: oklch(0.94 0.03 230);      /* ice button #e5f4ff */
                --on-primary: oklch(0.13 0.02 260);   /* night label #030710 */
                --sky: oklch(0.78 0.09 235);          /* sky #7fc8ff */
                --azure: oklch(0.45 0.15 255);        /* azure #006ddd */
                --sky-stroke: oklch(0.82 0.07 235);   /* sky stroke #99d3ff */
                /* Red is no longer the main accent: it is the seal —
                   the live dot, the evidence edge, the error edge. */
                --accent: oklch(0.62 0.19 25);
                --accent-soft: oklch(0.62 0.19 25 / 0.12);
                --accent-line: oklch(0.62 0.19 25 / 0.45);
                --ok: oklch(0.74 0.13 165);
                --warn: oklch(0.79 0.12 85);
                --info: oklch(0.73 0.08 250);
                --radius: 18px;
                --radius-sm: 7px;
                --mono: "JetBrains Mono", ui-monospace, SFMono-Regular,
                    Menlo, Consolas, "Liberation Mono", monospace;
                --ease: cubic-bezier(0.22, 1, 0.36, 1);
                --speed: 160ms;
            }
            .stApp {
                background: var(--bg);
                font-family: -apple-system, BlinkMacSystemFont, "Segoe UI",
                    Roboto, "Helvetica Neue", Arial, sans-serif;
                -webkit-font-smoothing: antialiased;
            }
            /* Ultrawide layout: the page is wide, but prose is not.
               The container caps at 1680px and findings prose caps at
               1200px (about 75 characters at 18px). The extra width is
               spent on layout — two-column exhibits, three stat tiles —
               never on longer lines. */
            .block-container { padding-top: 1rem; padding-bottom: 2.5rem; max-width: 1680px; }
            /* Size carries hierarchy, weight does not (LangChain). */
            h1 { font-size: 26px; line-height: 1.15; letter-spacing: -0.02em; font-weight: 300; color: var(--text); }
            h2 { font-size: 15px; line-height: 1.35; letter-spacing: -0.01em; font-weight: 300; }
            h3 { font-size: 14px; font-weight: 400; }
            a { color: var(--sky); }
            /* Mono is the voice of every control, label and link —
               never of headlines (LangChain). */
            .robin-eyebrow {
                font-family: var(--mono); font-size: 12px; font-weight: 400;
                letter-spacing: 0.12em; text-transform: uppercase;
                color: var(--sky); margin: 0 0 6px 0;
            }
            .robin-eyebrow .seal {
                display: inline-block; width: 7px; height: 7px;
                border-radius: 50%; background: var(--accent);
                margin-right: 7px; vertical-align: 1px;
            }
            .robin-label {
                font-family: var(--mono);
                font-size: 11px; letter-spacing: 0.12em; text-transform: uppercase;
                color: var(--faint); font-weight: 400; margin: 0;
            }

            /* Hero: flat navy surface, hairline steel frame, and a faint
               dot-matrix texture — LangChain's depth-from-light. One
               focal point per screen (staging): the search box. */
            .robin-hero {
                background: var(--surface);
                background-image: radial-gradient(circle, oklch(0.78 0.09 235 / 0.07) 1px, transparent 1px);
                background-size: 14px 14px;
                border: 1px solid var(--line-steel);
                border-radius: var(--radius);
                padding: 18px 20px;
                margin: 4px 0 16px 0;
            }
            .robin-hero h1 { margin: 0 0 4px 0; }
            .robin-hero p { color: var(--muted); margin: 0; font-size: 14px; line-height: 1.5; }
            .robin-pill {
                display: inline-flex; align-items: center; gap: 6px;
                font-family: var(--mono); font-size: 12px; font-weight: 400;
                color: var(--muted);
                background: transparent; border: 1px solid var(--line);
                border-radius: 999px; padding: 3px 10px; margin: 10px 6px 0 0;
            }
            .robin-pill::before {
                content: ""; width: 6px; height: 6px; border-radius: 50%;
                background: var(--ok);
            }
            .robin-pill.cool::before { background: var(--info); }

            /* Welcome step cards: flat, even spacing, hover lift. */
            .robin-step {
                background: var(--surface);
                border: 1px solid var(--line-soft);
                border-radius: var(--radius);
                padding: 16px;
                height: 100%;
                transition: transform var(--speed) var(--ease),
                    border-color var(--speed) var(--ease);
            }
            .robin-step:hover { transform: translateY(-2px); border-color: var(--line); }
            .robin-step h3 { font-size: 15px; margin: 0 0 4px 0; }
            .robin-step p { color: var(--muted); font-size: 13px; line-height: 1.55; margin: 0; }
            .robin-step .num {
                display: inline-block; font-family: var(--mono);
                font-weight: 400; color: var(--sky);
                font-size: 13px; letter-spacing: 0.08em; margin-bottom: 8px;
            }
            .robin-note { color: var(--faint); font-size: 12px; line-height: 1.5; }

            /* Stat tiles: number + what it is, always. LangChain stat:
               huge and light, size carries it, not weight. */
            .robin-stat-num {
                font-size: 34px; font-weight: 300; letter-spacing: -0.02em;
                margin: 2px 0 0 0;
                font-variant-numeric: tabular-nums;
                white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
            }
            .robin-stat-label {
                font-family: var(--mono);
                font-size: 11px; letter-spacing: 0.12em; text-transform: uppercase;
                color: var(--faint); font-weight: 400; margin: 0;
            }
            .robin-stat {
                border: 1px solid var(--line-soft); border-radius: var(--radius);
                background: var(--surface); padding: 12px 14px;
            }

            /* Controls: flat, hairline, focus ring, press anticipation. */
            div[data-testid="stTextInput"] input,
            div[data-testid="stTextArea"] textarea,
            div[data-testid="stSelectbox"] > div > div {
                background: var(--input);
                border: 1px solid var(--line-input);
                border-radius: var(--radius-sm);
                transition: border-color var(--speed) var(--ease),
                    box-shadow var(--speed) var(--ease);
            }
            div[data-testid="stTextInput"] input:focus,
            div[data-testid="stTextArea"] textarea:focus {
                border-color: var(--sky);
                box-shadow: 0 0 0 3px oklch(0.78 0.09 235 / 0.15);
            }
            /* Buttons speak in mono (LangChain). One bright fill only:
               the pale-ice primary. Everything else is a ghost with a
               steel hairline. */
            div[data-testid="stButton"] button,
            div[data-testid="stFormSubmitButton"] button {
                border-radius: var(--radius-sm);
                font-family: var(--mono); font-weight: 400;
                transition: transform var(--speed) var(--ease),
                    background var(--speed) var(--ease),
                    border-color var(--speed) var(--ease);
            }
            div[data-testid="stButton"] button {
                border: 1px solid var(--line-steel);
                background: transparent; color: var(--text);
            }
            div[data-testid="stButton"] button:hover { border-color: var(--sky-stroke); }
            div[data-testid="stButton"] button:active,
            div[data-testid="stFormSubmitButton"] button:active { transform: scale(0.98); }
            div[data-testid="stButton"] button[kind="primary"],
            div[data-testid="stFormSubmitButton"] button {
                background: var(--primary); border: none;
                color: var(--on-primary); font-weight: 400;
            }
            div[data-testid="stButton"] button[kind="primary"]:hover,
            div[data-testid="stFormSubmitButton"] button:hover { filter: brightness(1.04); }
            div[data-testid="stButton"] button:focus-visible,
            div[data-testid="stFormSubmitButton"] button:focus-visible {
                box-shadow: 0 0 0 3px oklch(0.78 0.09 235 / 0.25); outline: none;
            }
            div[data-testid="stSlider"] [data-baseweb="slider"] { padding-top: 2px; }

            /* Sidebar: darker panel, micro-label section headers. */
            section[data-testid="stSidebar"] { background: var(--bg-alt); }
            section[data-testid="stSidebar"] h2 {
                font-family: var(--mono);
                font-size: 11px; text-transform: uppercase; letter-spacing: 0.12em;
                color: var(--faint); font-weight: 400; margin-top: 1.25rem;
            }
            section[data-testid="stSidebar"] h3 { font-size: 14px; color: var(--text); }
            section[data-testid="stSidebar"] .stSelectbox label,
            section[data-testid="stSidebar"] .stSlider label,
            section[data-testid="stSidebar"] .stTextInput label,
            section[data-testid="stSidebar"] .stTextArea label {
                font-family: var(--mono); color: var(--muted); font-weight: 400;
            }
            /* Sidebar title in the display voice, light and tight. */
            section[data-testid="stSidebar"] h1 {
                font-weight: 300; letter-spacing: -0.02em;
            }
            section[data-testid="stSidebar"] [data-testid="stExpander"] {
                background: var(--surface); border: 1px solid var(--line-soft);
                border-radius: var(--radius);
            }
            /* Expanders as cards, everywhere. */
            [data-testid="stExpander"] {
                background: var(--surface); border: 1px solid var(--line-soft);
                border-radius: var(--radius);
            }
            [data-testid="stExpander"] summary { font-family: var(--mono); font-weight: 400; font-size: 13px; }
            /* Alerts: flat cards with a status edge, never flat banners. */
            [data-testid="stAlert"] {
                border-radius: var(--radius); border: 1px solid var(--line-soft);
                background: var(--surface);
            }
            [data-testid="stAlertSuccess"] { border-left: 3px solid var(--ok); }
            [data-testid="stAlertError"] { border-left: 3px solid var(--accent); }
            [data-testid="stAlertWarning"] { border-left: 3px solid var(--warn); }
            [data-testid="stAlertInfo"] { border-left: 3px solid var(--info); }
            .stSpinner > div { color: var(--text); }

            /* Chat: user and assistant read differently at a glance. */
            [data-testid="stChatMessage"] {
                background: var(--surface); border: 1px solid var(--line-soft);
                border-radius: var(--radius); padding: 8px 12px; margin-bottom: 10px;
            }
            [data-testid="stChatMessageAvatarUser"] { background: var(--accent-soft); border-radius: 50%; }
            [data-testid="stChatInput"] { border-radius: var(--radius); }

            /* Source cards: index square, title, domain; hover lift. */
            .robin-source {
                background: var(--surface); border: 1px solid var(--line-soft);
                border-radius: var(--radius); padding: 12px 14px; margin: 8px 0;
                transition: transform var(--speed) var(--ease),
                    border-color var(--speed) var(--ease);
            }
            .robin-source:hover { transform: translateY(-2px); border-color: var(--line); }
            .robin-source .num {
                display: inline-block; font-family: var(--mono);
                font-weight: 400; color: var(--sky);
                background: oklch(0.78 0.09 235 / 0.08);
                border-radius: 6px;
                padding: 1px 8px; margin-right: 8px; font-size: 12px;
                font-variant-numeric: tabular-nums;
            }
            .robin-source a {
                font-weight: 650; color: var(--text); text-decoration: none;
                font-size: 16px; line-height: 1.4;
                display: -webkit-box; -webkit-line-clamp: 2;
                -webkit-box-orient: vertical; overflow: hidden;
            }
            .robin-source a:hover { color: var(--sky); text-decoration: underline; }
            /* Onion addresses are never a wall of text: a short fingerprint
               in mono, truncated with an ellipsis. The full URL lives only
               in the link itself. */
            .robin-source .domain {
                color: var(--faint); font-family: var(--mono);
                font-size: 12px; margin-top: 4px;
                white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
            }
            .robin-source .meta {
                color: var(--faint); font-family: var(--mono);
                font-size: 11px; letter-spacing: 0.08em; text-transform: uppercase;
                margin-top: 6px;
            }
            /* Ultrawide: exhibits read as a two-column grid instead of
               one long list — the width is spent on scanning, not on
               longer lines. Below 1100px it stays one column. If the
               expander DOM ever changes, this rule quietly stops
               matching and the list is one column again. */
            @media (min-width: 1100px) {
                div[data-testid="stExpanderDetails"]:has(.robin-source) > div[data-testid="stVerticalBlock"] {
                    display: grid; grid-template-columns: 1fr 1fr;
                    column-gap: 16px; align-items: start;
                }
            }

            /* Pipeline stepper: an agent-graph node diagram (LangChain) —
               a line with nodes, motion carries, don't cut. Chips animate
               between states instead of snapping. Labels in mono caps. */
            .robin-stages {
                position: relative; display: flex; flex-wrap: wrap; gap: 6px;
                margin: 12px 0 4px 0;
            }
            .robin-stages::before {
                content: ""; position: absolute; left: 12px; right: 12px; top: 50%;
                height: 1px; background: var(--line-soft); z-index: 0;
            }
            .robin-stage {
                position: relative; z-index: 1;
                display: inline-flex; align-items: center; gap: 6px;
                font-family: var(--mono); font-size: 11px; font-weight: 400;
                letter-spacing: 0.08em; text-transform: uppercase;
                color: var(--faint);
                border: 1px solid var(--line-soft); border-radius: 999px;
                padding: 4px 10px; background: var(--bg);
                transition: color var(--speed) var(--ease),
                    border-color var(--speed) var(--ease),
                    background var(--speed) var(--ease);
            }
            .robin-stage .dot {
                width: 7px; height: 7px; border-radius: 50%;
                background: transparent; border: 1px solid var(--faint);
                flex: none;
                transition: background var(--speed) var(--ease),
                    border-color var(--speed) var(--ease);
            }
            .robin-stage.done { color: var(--muted); border-color: var(--line-soft); }
            .robin-stage.done .dot { background: var(--sky); border-color: var(--sky); }
            .robin-stage.now {
                color: var(--text); border-color: var(--sky-stroke);
                background: oklch(0.78 0.09 235 / 0.08);
            }
            .robin-stage.now .dot { background: var(--sky); border-color: var(--sky); animation: robin-pulse 1.2s ease-in-out infinite; }
            @keyframes robin-pulse {
                0%, 100% { opacity: 1; } 50% { opacity: 0.35; }
            }

            /* Provider / engine status rows: clean dots, not emoji. */
            .robin-provider {
                border: 1px solid var(--line-soft); border-radius: 10px;
                padding: 8px 10px; margin: 4px 0; font-size: 13px;
                background: var(--surface);
                display: flex; align-items: center; gap: 8px;
            }
            .robin-provider.ok { border-left: 3px solid var(--ok); }
            .robin-provider.warn { border-left: 3px solid var(--warn); }
            .robin-provider.info { border-left: 3px solid var(--info); }
            .robin-dot {
                width: 8px; height: 8px; border-radius: 50%; flex: none;
            }
            .robin-dot.ok { background: var(--ok); }
            .robin-dot.warn { background: var(--warn); }
            .robin-dot.info { background: var(--info); }
            .robin-dot.bad { background: var(--accent); }
            .robin-engine {
                color: var(--muted); font-size: 13px; padding: 2px 0 2px 8px;
                display: flex; align-items: center; gap: 8px;
                font-variant-numeric: tabular-nums;
            }

            /* Empty / no-result card and error header. */
            .robin-empty {
                background: var(--surface); border: 1px solid var(--line-soft);
                border-left: 3px solid var(--warn);
                border-radius: var(--radius); padding: 18px 20px; margin: 12px 0;
            }
            .robin-empty h3 { margin: 0 0 8px 0; font-size: 17px; }
            .robin-empty p, .robin-empty li { color: var(--muted); font-size: 14px; line-height: 1.55; }
            .robin-error-head {
                background: var(--surface); border: 1px solid var(--line-soft);
                border-left: 3px solid var(--accent);
                border-radius: var(--radius); padding: 14px 18px; margin: 12px 0 4px 0;
            }
            .robin-error-head h3 { margin: 0; font-size: 16px; color: var(--text); }

            /* The findings panel is found by its marker, not by a visible
               heading — the section head above it already says "01
               Findings". The marker stays in the DOM (empty, hidden) so
               the :has() rules below still find the panel. */
            /* The marker is hidden but present: :has() still finds it,
               and a non-empty marker cannot be stripped as an empty element. */
            .robin-findings-head { display: none; }
            /* Download button: the one bright fill — pale ice, night
               label, same as Run. */
            .robin-download a {
                display: inline-block; background: var(--primary);
                color: var(--on-primary) !important;
                font-family: var(--mono); font-weight: 400;
                text-decoration: none;
                border-radius: var(--radius-sm); padding: 9px 16px; margin: 10px 0 4px 0;
                transition: filter var(--speed) var(--ease), transform var(--speed) var(--ease);
            }
            .robin-download a:hover { filter: brightness(1.04); }
            .robin-download a:active { transform: scale(0.98); }
            .robin-info-banner {
                background: var(--surface); border: 1px solid var(--line-soft);
                border-radius: var(--radius); padding: 10px 14px; margin: 8px 0;
                color: var(--muted); font-size: 14px;
            }

            /* ============================================================
               READABILITY PASS — the findings are the biggest thing on
               the page, sections are numbered and obviously grouped, and
               nothing is a wall of unreadable text. Bold on purpose:
               the summary now reads larger than the hero.
               ============================================================ */
            /* Numbered dossier section header: big mono number, display
               title, one hairline rule. */
            .robin-section {
                display: flex; align-items: baseline; gap: 14px;
                margin: 28px 0 12px 0; padding-top: 20px;
                border-top: 1px solid var(--line-soft);
            }
            .robin-section:first-child { border-top: none; padding-top: 0; margin-top: 8px; }
            .robin-case-head + .robin-section { border-top: none; padding-top: 0; margin-top: 8px; }
            .robin-section .sec-num {
                font-family: var(--mono); font-size: 26px; font-weight: 400;
                color: var(--sky); letter-spacing: -0.02em; flex: none;
                font-variant-numeric: tabular-nums;
            }
            .robin-section h2 {
                font-size: 26px; line-height: 1.15; letter-spacing: -0.02em;
                font-weight: 300; margin: 0; color: var(--text);
            }
            .robin-section .sec-note {
                color: var(--faint); font-size: 13px; margin: 2px 0 0 0;
                line-height: 1.5;
            }
            /* Case header for a loaded investigation: the question IS the
               headline. */
            .robin-case-head { margin: 6px 0 4px 0; }
            .robin-case-head h1 {
                font-size: 32px; line-height: 1.15; letter-spacing: -0.02em;
                font-weight: 300; margin: 4px 0 8px 0; color: var(--text);
            }
            .robin-case-meta {
                font-family: var(--mono); font-size: 12px;
                letter-spacing: 0.06em; color: var(--faint); margin: 0;
                display: flex; flex-wrap: wrap; align-items: baseline;
                column-gap: 10px;
            }
            /* Meta items never break mid-phrase: the row wraps only
               between items, never inside one. */
            .robin-case-meta .meta-item { white-space: nowrap; }
            .robin-case-meta .meta-sep { color: var(--faint); }
            /* Slim hero while a case is open: the results own the page,
               the pitch does not. */
            .robin-hero-slim {
                border-bottom: 1px solid var(--line-soft);
                padding: 2px 0 10px 0; margin: 0 0 14px 0;
            }
            /* The findings panel: the single most important thing on the
               page. Streamlit gives a bordered container no class, so
               the panel is styled by what it contains — the findings
               head is only ever inside it. */
            div[data-testid="stVerticalBlockBorderWrapper"]:has(.robin-findings-head) {
                border: 1px solid var(--line-steel) !important;
                border-left: 4px solid var(--accent) !important;
                border-radius: var(--radius) !important;
                background: var(--surface) !important;
                padding: 24px 26px !important;
            }
            div[data-testid="stVerticalBlockBorderWrapper"]:has(.robin-findings-head) p {
                font-size: 18px; line-height: 1.7; color: var(--text);
                margin: 0 0 14px 0; max-width: 1200px;
            }
            div[data-testid="stVerticalBlockBorderWrapper"]:has(.robin-findings-head) li {
                font-size: 17px; line-height: 1.6; color: var(--text);
                margin-bottom: 8px; max-width: 1200px;
            }
            div[data-testid="stVerticalBlockBorderWrapper"]:has(.robin-findings-head) h1 {
                font-size: 28px; margin: 18px 0 10px 0;
            }
            div[data-testid="stVerticalBlockBorderWrapper"]:has(.robin-findings-head) h2 {
                font-size: 22px; font-weight: 300; letter-spacing: -0.01em;
                margin: 20px 0 8px 0; color: var(--text);
            }
            div[data-testid="stVerticalBlockBorderWrapper"]:has(.robin-findings-head) h3 {
                font-size: 18px; font-weight: 400;
                margin: 16px 0 6px 0; color: var(--text);
            }
            div[data-testid="stVerticalBlockBorderWrapper"]:has(.robin-findings-head) strong {
                color: var(--text);
            }
            /* Links inside a report are evidence, not prose: mono, small,
               and truncated to one line with an ellipsis — a long onion
               URL never becomes a wall of text. The full URL is still
               the link target. */
            div[data-testid="stVerticalBlockBorderWrapper"]:has(.robin-findings-head) a {
                font-family: var(--mono); font-size: 14px;
                display: inline-block; max-width: 100%;
                white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
                vertical-align: bottom;
            }
            div[data-testid="stVerticalBlockBorderWrapper"]:has(.robin-findings-head) code {
                font-size: 14px;
            }
            div[data-testid="stVerticalBlockBorderWrapper"]:has(.robin-findings-head) hr {
                border-color: var(--line-soft); margin: 20px 0;
            }
            /* Chat bubbles read at a glance: bigger text, clearer split. */
            [data-testid="stChatMessage"] p { font-size: 16px; line-height: 1.6; }
            [data-testid="stChatMessageAvatarAssistant"] { background: var(--surface-2); border-radius: 50%; }
    </style>""",
    unsafe_allow_html=True,
)


st.sidebar.markdown(
    "<p class='robin-eyebrow'><span class='seal'></span>Case file — Dark-web OSINT</p>",
    unsafe_allow_html=True,
)
st.sidebar.title("Robin")
st.sidebar.text("AI-Powered Dark Web OSINT Tool")
st.sidebar.caption("Search the dark web through Tor, then let the AI read it for you.")
st.sidebar.markdown(
    """Made by [Apurv Singh Gautam](https://www.linkedin.com/in/apurvsinghgautam/)"""
)
st.sidebar.subheader("Settings")
def _env_is_set(value) -> bool:
    return bool(value and str(value).strip() and "your_" not in str(value))

# Seed session state from .env on first run. This must happen before
# get_model_choices.
_env_cfg = RobinConfig.from_env()
if "custom_api_url" not in st.session_state:
    st.session_state["custom_api_url"] = _env_cfg.custom_api_base_url or ""
if "custom_api_key" not in st.session_state:
    st.session_state["custom_api_key"] = _env_cfg.custom_api_key or ""
if "custom_api_model" not in st.session_state:
    st.session_state["custom_api_model"] = _env_cfg.custom_api_model or ""

# The config for this rerun is the environment, with whatever the user typed
# into the Custom API Provider box layered on top.
_robin_cfg = replace(
    _env_cfg,
    custom_api_base_url=st.session_state["custom_api_url"].strip() or None,
    custom_api_key=st.session_state["custom_api_key"].strip() or None,
    custom_api_model=st.session_state["custom_api_model"].strip() or None,
)

model_options = get_model_choices(_robin_cfg)
model_display_names = get_model_display_names(model_options, _robin_cfg)

# Preselect the newest inexpensive model. The rule lives in llm_utils because
# robin_investigate needs the same answer when nobody names a model.
default_model_index = (model_options.index(default_model(model_options))
                       if model_options else 0)

if not model_options:
    # Distinguish "nothing configured" from "configured but unreachable": a
    # good key with an unreachable provider is a different fix.
    try:
        _configured = model_registry.configured_providers(_robin_cfg)
    except Exception:
        _configured = []
    # In the main area, not the sidebar: with the sidebar closed, the page would
    # otherwise be blank.
    if _configured:
        st.error(
            "**Could not load models for: {}.**\n\n"
            "Check the provider's availability and model access for this key, "
            "then refresh the model list. "
            "See TROUBLESHOOTING.md.".format(", ".join(_configured))
        )
    elif Path(__file__).with_name(".env").is_dir():
        # Docker mounts a .env that does not exist yet as an empty folder.
        st.error(
            "**`.env` is a folder, not a file, so no API keys were loaded.**\n\n"
            "Docker creates an empty folder when the `.env` you mount does not "
            "exist yet. Stop Robin, delete that folder, create a `.env` file with "
            "your API key in it (see `.env.example`), and start Robin again.\n\n"
            "See TROUBLESHOOTING.md."
        )
    else:
        st.error(
            "**No LLM models available.**\n\n"
            "No API keys or local providers are configured. "
            "Set at least one in your `.env` file and restart Robin.\n\n"
            "See TROUBLESHOOTING.md."
        )
    st.stop()

model = st.sidebar.selectbox(
    "Select LLM Model",
    model_options,
    format_func=lambda m: model_display_names.get(m, m),
    index=default_model_index,
    key="model_select",
)
if any(model_display_names.get(name, "").startswith("[ollama]") for name in model_options):
    st.sidebar.caption("Locally detected Ollama models are automatically added to this list.")

with st.sidebar.expander("Custom API Provider"):
    st.text_input(
        "Base URL",
        key="custom_api_url",
        placeholder="https://api.groq.com/openai/v1",
        help="Base URL for any OpenAI-compatible API (Groq, Mistral, LM Studio, etc.)",
    )
    st.text_input(
        "API Key",
        key="custom_api_key",
        type="password",
        help="API key for the custom provider (leave blank if not required)",
    )
    st.text_input(
        "Model Name",
        key="custom_api_model",
        placeholder="llama-3.3-70b-versatile",
        help="Model to use. Required if the provider doesn't expose /v1/models for auto-discovery.",
    )
# The four limit sliders used to be a wall in the sidebar. They now live
# behind one expander, collapsed by default — the model picker and the
# archive are what the sidebar is for. Widget keys are unchanged, so
# saved values carry over.
# Starting values come from ROBIN_DEFAULT_* when set, already clamped into these
# ranges by config.py; the ranges are the same ones the MCP server advertises.
with st.sidebar.expander("Investigation limits", expanded=False):
    threads = st.slider(
        "Scraping Threads", *DEPTH_LIMITS["threads"], _env_cfg.default_threads,
        key="thread_slider",
    )
    max_results = st.slider(
        "Max Results to Filter", *DEPTH_LIMITS["max_results"], _env_cfg.default_max_results,
        key="max_results_slider",
        help="Cap the number of raw search results passed to the LLM filter step.",
    )
    max_scrape = st.slider(
        "Max Pages to Scrape", *DEPTH_LIMITS["max_scrape"], _env_cfg.default_max_scrape,
        key="max_scrape_slider",
        help="Cap the number of filtered results that get scraped for content.",
    )
    content_chars = st.slider(
        "Content per Page (characters)", *DEPTH_LIMITS["content_chars"],
        _env_cfg.default_content_chars, step=1000,
        key="content_chars_slider",
        help="How much of each scraped page the model reads. Higher means richer "
             "reports and more tokens per investigation. Raising this does not slow "
             "down the Tor scrape.",
    )
    st.caption(
        "~{:,} characters (~{:,} tokens) sent to the model per investigation.".format(
            content_chars * max_scrape, (content_chars * max_scrape) // 4
        )
    )

st.sidebar.divider()
_providers = [
    ("OpenAI",      _robin_cfg.openai_api_key,     True),
    ("Anthropic",   _robin_cfg.anthropic_api_key,  True),
    ("Google",      _robin_cfg.google_api_key,     True),
    ("Mistral",     _robin_cfg.mistral_api_key,    True),
    ("OpenRouter",  _robin_cfg.openrouter_api_key, True),
    ("Ollama",      _robin_cfg.ollama_base_url,    False),
    ("llama.cpp",   _robin_cfg.llama_cpp_base_url, False),
]
# Seven provider rows were a second wall in the sidebar. One line now says
# what is ready; the rows live behind an expander for the rare check.
_ready = [name for name, value, _ in _providers if _env_is_set(value)]
st.sidebar.caption(
    "Providers configured: {} — tap Providers for the full list.".format(
        ", ".join(_ready) if _ready else "none"
    )
)
with st.sidebar.expander("Providers", expanded=False):
    for name, value, is_cloud in _providers:
        if _env_is_set(value):
            st.markdown(f"<div class='robin-provider ok'><span class='robin-dot ok'></span><span><b>{name}</b> — configured</span></div>", unsafe_allow_html=True)
        elif is_cloud:
            st.markdown(f"<div class='robin-provider warn'><span class='robin-dot warn'></span><span><b>{name}</b> — API key not set</span></div>", unsafe_allow_html=True)
        else:
            st.markdown(f"<div class='robin-provider info'><span class='robin-dot info'></span><span><b>{name}</b> — not configured <i>(optional)</i></span></div>", unsafe_allow_html=True)

with st.sidebar.expander("Prompt Settings"):
    # Labels come from the preset catalog, so the sidebar and the MCP tools name
    # the four domains identically.
    preset_options = {label: key for key, (label, _) in PRESETS.items()}
    preset_placeholders = {
        "threat_intel": "e.g. Pay extra attention to cryptocurrency wallet addresses and exchange names.",
        "ransomware_malware": "e.g. Highlight any references to double-extortion tactics or known ransomware-as-a-service affiliates.",
        "personal_identity": "e.g. Flag any passport or government ID numbers and note which country they appear to be from.",
        "corporate_espionage": "e.g. Prioritize any mentions of source code repositories, API keys, or internal Slack/email dumps.",
    }
    _preset_keys = list(preset_options.values())
    selected_preset_label = st.selectbox(
        "Research Domain",
        list(preset_options.keys()),
        index=(_preset_keys.index(_env_cfg.default_preset)
               if _env_cfg.default_preset in _preset_keys else 0),
        key="preset_select",
    )
    selected_preset = preset_options[selected_preset_label]
    st.text_area(
        "System Prompt",
        value=PRESET_PROMPTS[selected_preset].strip(),
        height=200,
        disabled=True,
        key="system_prompt_display",
    )
    custom_instructions = st.text_area(
        "Custom Instructions (optional)",
        placeholder=preset_placeholders[selected_preset],
        height=100,
        key="custom_instructions",
    )

st.sidebar.divider()
# Health checks are a sometimes-tool, not a permanent wall: behind an
# expander. Button labels are unchanged, so their state is unaffected.
with st.sidebar.expander("Health checks", expanded=False):
    if st.button("Check LLM Connection", use_container_width=True):
        with st.sidebar:
            with st.spinner(f"Testing {model}..."):
                result = check_llm_health(model, _robin_cfg)
            if result["status"] == "up":
                st.sidebar.success(
                    f"**{result['provider']}** — Connected ({result['latency_ms']}ms)"
                )
            else:
                st.sidebar.error(
                    f"**{result['provider']}** — Failed\n\n{result['error']}"
                )

    if st.button("Check Search Engines", use_container_width=True):
        with st.sidebar:
            with st.spinner("Checking Tor proxy..."):
                tor_result = check_tor_proxy()
            if tor_result["status"] == "down":
                st.sidebar.error(
                    f"**Tor Proxy** — Not reachable\n\n{tor_result['error']}\n\n"
                    "Ensure Tor is running: `sudo systemctl start tor`"
                )
            elif tor_result["status"] != "up":
                st.sidebar.warning(
                    f"**Tor Proxy** — Still starting\n\n{tor_result['error']}\n\n"
                    "The engines cannot be reached until Tor has bootstrapped."
                )
            else:
                st.sidebar.success(
                    f"**Tor Proxy** — Connected ({tor_result['latency_ms']}ms)"
                )
                with st.spinner("Pinging 16 search engines via Tor..."):
                    engine_results = check_search_engines()
                up_count = sum(1 for r in engine_results if r["status"] == "up")
                total = len(engine_results)
                if up_count == total:
                    st.sidebar.success(f"All {total} engines reachable")
                elif up_count > 0:
                    st.sidebar.warning(f"**{up_count}/{total} engines reachable**")
                else:
                    st.sidebar.error(f"**0/{total} engines reachable**")

                for r in engine_results:
                    if r["status"] == "up":
                        st.sidebar.markdown(
                            f"<div class='robin-engine'><span class='robin-dot ok'></span><span><b>{r['name']}</b> — {r['latency_ms']}ms</span></div>",
                            unsafe_allow_html=True,
                        )
                    else:
                        st.sidebar.markdown(
                            f"<div class='robin-engine'><span class='robin-dot bad'></span><span><b>{r['name']}</b> — {r['error']}</span></div>",
                            unsafe_allow_html=True,
                        )

st.sidebar.divider()
st.sidebar.subheader("Case Archive")
saved_investigations = load_investigations()
if saved_investigations:
    st.sidebar.caption(f"{len(saved_investigations)} saved investigation(s) — pick one to reload it with its chat and pivots.")
    inv_labels = [
        f"{inv['_filename'].replace('investigation_','').replace('.json','')} — {inv['query'][:40]}"
        for inv in saved_investigations
    ]
    selected_inv_label = st.sidebar.selectbox(
        "Load investigation", ["(none)"] + inv_labels, key="inv_select"
    )
    if selected_inv_label != "(none)":
        selected_inv_idx = inv_labels.index(selected_inv_label)
        if st.sidebar.button("Load", use_container_width=True, key="load_inv_btn"):
            _saved = saved_investigations[selected_inv_idx]
            # Some saved files carry only the display label, not the preset key,
            # so the label is mapped back to its key for follow-ups.
            _saved_preset = _saved.get("preset", "threat_intel")
            if _saved.get("preset_key") in PRESETS:
                _preset_key = _saved["preset_key"]
            elif _saved_preset in preset_options:
                _preset_key = preset_options[_saved_preset]
            elif _saved_preset in preset_options.values():
                _preset_key = _saved_preset
            else:
                _preset_key = "threat_intel"
            # The same keys a fresh run stores below, with None where the file
            # lacks a value: the follow-up chat reads content_chars and
            # max_scrape from either shape.
            st.session_state["active_investigation"] = {
                "query": _saved.get("query", ""),
                "refined": _saved.get("refined_query", ""),
                "model": _saved.get("model", ""),
                "preset": _preset_key,
                "preset_label": _saved.get("preset", ""),
                "sources": _saved.get("sources", []),
                "scraped": None,  # The raw scrape is not saved to disk.
                "summary": _saved.get("summary", ""),
                "results_count": _saved.get("results_count",
                                            len(_saved.get("sources", []))),
                "content_chars": _saved.get("content_chars"),
                "max_scrape": _saved.get("max_scrape"),
                "timestamp": _saved.get("timestamp", ""),
            }
            st.session_state["chat_history"] = []
            # The saved record carries the pivots, so a reloaded investigation
            # offers the same follow-up searches as the run that wrote it.
            st.session_state["pivot_suggestions"] = list(_saved.get("pivots") or [])
            st.rerun()
else:
    st.sidebar.caption("No saved investigations yet.")


# While a case is open the report owns the screen: the hero shrinks to a
# slim bar. The full pitch only shows on the empty state.
if st.session_state.get("active_investigation"):
    st.markdown(
        "<div class='robin-hero-slim'>"
        "<p class='robin-eyebrow'><span class='seal'></span>Case file — open &nbsp;·&nbsp; Tor network</p>"
        "</div>",
        unsafe_allow_html=True,
    )
else:
    _hero_logo, _hero_text = st.columns([1, 4])
    with _hero_logo:
        st.image(".github/assets/robin_logo.png", width=110)
    with _hero_text:
        st.markdown(
            """
            <div class="robin-hero">
                <p class="robin-eyebrow"><span class="seal"></span>Open case &nbsp;·&nbsp; Tor network</p>
                <h1>Ask Robin anything about the dark web</h1>
                <p>Every question opens a case. Robin refines it, searches the dark
                web over Tor, and brings back a report with sources you can check.</p>
                <span class="robin-pill">Searched over Tor</span>
                <span class="robin-pill cool">Grounded in sources</span>
                <span class="robin-pill cool">Saved investigations</span>
            </div>
            """,
            unsafe_allow_html=True,
        )

with st.form("search_form", clear_on_submit=True):
    col_input, col_button = st.columns([10, 1])
    query = col_input.text_input(
        "What do you want to investigate?",
        placeholder="e.g. Recent ransomware leaks mentioning hospitals",
        label_visibility="collapsed",
        key="query_input",
    )
    run_button = col_button.form_submit_button("Run", type="primary")

status_slot = st.empty()
stages_placeholder = st.empty()
_stat_cols = st.columns(3)
p1, p2, p3 = [col.empty() for col in _stat_cols]
# Dossier order: the findings are the first thing on the page, then the
# exhibits, then the case notes. Each placeholder holds its whole section
# (header + panel), so the header always sits above its panel.
findings_placeholder = st.empty()
sources_placeholder = st.empty()
notes_placeholder = st.empty()


def _source_domain(link: str) -> str:
    try:
        return urlparse(link).netloc or link
    except Exception:
        return link


def _short_onion(domain: str) -> str:
    """An onion address as a fingerprint, never a wall of text.

    'oizxmnenuqr6zxlqwase3ftq2prje5fdiliti7l5hwiqbp7qxyjyd.onion'
    reads as 'oizxmnenuqr6zxlq… .onion'. The full address still lives
    in the link itself and in the title tooltip.
    """
    if domain.endswith(".onion") and len(domain) > 28:
        return domain[:16] + "… .onion"
    return domain


def _section_head(num: str, eyebrow: str, title: str, note: str = "") -> None:
    """One numbered dossier section header, same shape everywhere."""
    _note = f"<p class='sec-note'>{note}</p>" if note else ""
    st.markdown(
        "<div class='robin-section'><span class='sec-num'>{}</span>"
        "<div><p class='robin-eyebrow'>{}</p><h2>{}</h2>{}</div></div>".format(
            num, eyebrow, title, _note
        ),
        unsafe_allow_html=True,
    )


def _render_source_cards(sources) -> None:
    """Each source as its own card: number badge, title link, domain.

    Titles are cut at 90 characters — a repeated-word spam title is a
    wall of noise, not a title — and onion domains show as a short
    fingerprint. The full title is on hover; the full URL is the link.
    """
    for i, item in enumerate(sources, 1):
        _title = item.get("title", "Untitled") or "Untitled"
        _title = " ".join(_title.split())
        _short_title = _title if len(_title) <= 90 else _title[:87].rstrip() + "…"
        _link = item.get("link", "") or ""
        _domain = _short_onion(_source_domain(_link))
        # Titles and links arrive from search engines: untrusted text
        # rendered with unsafe_allow_html, so escape everything and
        # only link http(s) addresses - a javascript: href in a title
        # would otherwise run in the reader's browser.
        _safe_title = html.escape(_title, quote=True)
        _safe_short = html.escape(_short_title)
        if _link.startswith(("http://", "https://")):
            _link_html = (
                "<a href='{}' target='_blank' rel='noopener' title='{}'>{}</a>".format(
                    html.escape(_link, quote=True), _safe_title, _safe_short
                )
            )
        else:
            _link_html = f"<span title='{_safe_title}'>{_safe_short}</span>"
        st.markdown(
            "<div class='robin-source'><span class='num'>{}</span>"
            "{}"
            "<div class='domain'>{}</div>"
            "<div class='meta'>Exhibit {:02d}</div></div>".format(
                i, _link_html, html.escape(_domain), i
            ),
            unsafe_allow_html=True,
        )


def _render_investigation_body(inv):
    """Render a stored investigation as a numbered dossier.

    The question is the headline; the findings are section 01 and the
    biggest thing on the page; exhibits and case notes follow.
    """
    _ts = inv.get("timestamp") or ""
    _meta = "<span class='meta-sep'>·</span>".join(
        "<span class='meta-item'>{}</span>".format(p)
        for p in [
            _ts[:16] if _ts else "",
            inv.get("model", "") or "",
            inv.get("preset_label") or inv.get("preset", "") or "",
        ]
        if p
    )
    st.markdown(
        "<div class='robin-case-head'>"
        "<p class='robin-eyebrow'><span class='seal'></span>Case file — reopened</p>"
        "<h1>{}</h1><p class='robin-case-meta'>{}</p></div>".format(
            html.escape(inv.get("query", "")), _meta
        ),
        unsafe_allow_html=True,
    )
    _section_head("01", "Case report", "Findings",
                  "The report — read this first. Everything below it is evidence.")
    summary = inv.get("summary", "") or ""
    with st.container(border=True):
        st.markdown("<div class='robin-findings-head' aria-hidden='true'>&nbsp;</div>", unsafe_allow_html=True)
        st.markdown(summary)
    if summary:
        now = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        b64 = base64.b64encode(summary.encode()).decode()
        href = (
            f'<div class="robin-download"><a href="data:file/markdown;base64,{b64}" '
            f'download="summary_{now}.md">Download report</a></div>'
        )
        st.markdown(href, unsafe_allow_html=True)
    sources = inv.get("sources", [])
    with st.expander(f"02 — Exhibits ({len(sources)} sources)", expanded=False):
        _render_source_cards(sources)
    with st.expander("03 — Case notes", expanded=False):
        st.markdown(f"**Refined Query:** `{inv.get('refined', '')}`")
        st.markdown(
            f"**Model:** `{inv.get('model', '')}` &nbsp;&nbsp; "
            f"**Domain:** {inv.get('preset_label') or inv.get('preset', '')}"
        )
        _counts = f"**Sources:** {len(inv.get('sources', []))}"
        if inv.get("scraped"):
            _counts += f" &nbsp;&nbsp; **Scraped:** {len(inv['scraped'])}"
        st.markdown(_counts)


def _followup_history_messages(chat_history, max_turns=5):
    """Convert the last `max_turns` Q&A turns into LangChain messages for the model."""
    recent = chat_history[-(max_turns * 2):] if chat_history else []
    msgs = []
    for turn in recent:
        if turn.get("role") == "user":
            msgs.append(HumanMessage(content=turn.get("content", "")))
        else:
            msgs.append(AIMessage(content=turn.get("content", "")))
    return msgs


def _render_chat_panel(inv):
    """Suggested pivots, chat history, clear control, and the follow-up input."""
    _section_head("04", "Follow-up", "Ask the case",
                  "Answers come only from this investigation — never a fresh search.")

    # One click on a suggested pivot runs it as a new investigation.
    pivots = st.session_state.get("pivot_suggestions", [])
    if pivots:
        st.caption("Suggested pivots — click to run as a new investigation:")
        pivot_cols = st.columns(len(pivots))
        for i, (col, pq) in enumerate(zip(pivot_cols, pivots)):
            if col.button(pq, key=f"pivot_{i}", use_container_width=True):
                st.session_state["pivot_query"] = pq
                st.rerun()

    for turn in st.session_state.get("chat_history", []):
        with st.chat_message(turn.get("role", "assistant")):
            st.markdown(turn.get("content", ""))

    if st.session_state.get("chat_history"):
        if st.button("Clear chat", key="clear_chat"):
            st.session_state["chat_history"] = []
            st.rerun()

    # A follow-up is answered from this investigation's context.
    followup = st.chat_input("Ask a follow-up about this investigation")
    if followup:
        with st.chat_message("user"):
            st.markdown(followup)
        # Budget the follow-up against the same amount of evidence the summary
        # saw. A fixed 12,000 would answer chat questions from a fraction of a
        # high-budget investigation while the report used all of it.
        _inv_budget = inv.get("content_chars") and inv.get("max_scrape")
        context = build_followup_context(
            inv.get("query", ""), inv.get("refined", ""),
            inv.get("sources", []), inv.get("scraped"), inv.get("summary", ""),
            char_budget=(inv["content_chars"] * inv["max_scrape"]) if _inv_budget else 12000,
        )
        history = _followup_history_messages(st.session_state.get("chat_history", []))
        with st.chat_message("assistant"):
            answer_slot = st.empty()
            acc = {"text": ""}

            def _emit(chunk: str):
                acc["text"] += chunk
                answer_slot.markdown(acc["text"])

            try:
                # The stored model is provenance. A report an agent saved
                # stores "host", which is not a model this page can build, so
                # the follow-up runs on the sidebar's model instead.
                f_llm = get_llm(followup_model(
                    inv.get("model"), model,
                    lambda name: resolve_model_config(name, _robin_cfg) is not None,
                ), _robin_cfg)
                f_llm.callbacks = [BufferedStreamingHandler(ui_callback=_emit)]
                answer = answer_followup(
                    f_llm, followup, context, history=history,
                    preset=inv.get("preset", "threat_intel"),
                )
                # Reasoning models stream nothing, so fall back to the return value.
                if not acc["text"].strip() and answer:
                    acc["text"] = answer
                    answer_slot.markdown(answer)
            except Exception as e:
                acc["text"] = f"Failed to answer follow-up: {e}"
                answer_slot.markdown(acc["text"])

        st.session_state.setdefault("chat_history", [])
        st.session_state["chat_history"].append({"role": "user", "content": followup})
        st.session_state["chat_history"].append({"role": "assistant", "content": acc["text"]})


_STAGE_LABELS = {
    "load_llm": "Loading LLM...",
    "refine": "Refining query...",
    "search": "Searching dark web...",
    "filter": "Filtering results...",
    "scrape": "Scraping content...",
    "summarize": "Generating summary...",
    "pivots": "Suggesting pivots...",
    "save": "Saving investigation...",
}


class _StageIndicator:
    """One spinner at a time in the status slot, driven by the pipeline.

    The investigation is one blocking call, so the stage callback enters and
    closes the spinner's context managers by hand instead of a `with` block.
    """

    def __init__(self, slot):
        self._slot = slot
        self._stack = None

    def show(self, label: str) -> None:
        self.close()
        if not label:
            return
        stack = ExitStack()
        stack.enter_context(self._slot.container())
        stack.enter_context(st.spinner(label))
        self._stack = stack

    def close(self) -> None:
        if self._stack is not None:
            self._stack.close()
            self._stack = None


def _render_stat(slot, title, value) -> None:
    slot.container(border=False).markdown(
        "<div class='robin-stat'>"
        f"<p class='robin-stat-label'>{title}</p>"
        f"<p class='robin-stat-num'>{value}</p></div>",
        unsafe_allow_html=True,
    )


_STAGE_NAMES = {
    "load_llm": "Load LLM", "refine": "Refine", "search": "Search Tor",
    "filter": "Filter", "scrape": "Scrape", "summarize": "Summarize",
    "pivots": "Pivots", "save": "Save",
}


def _render_stage_tracker(slot, current: str) -> None:
    """Pipeline progress as chips: done / now / waiting, updated per stage."""
    _order = list(_STAGE_LABELS)
    _pos = _order.index(current) if current in _order else -1
    _chips = []
    for _i, _key in enumerate(_order):
        _cls = "done" if _i < _pos else ("now" if _i == _pos else "")
        _chips.append(f"<span class='robin-stage {_cls}'><span class='dot'></span>{_STAGE_NAMES.get(_key, _key)}</span>")
    slot.markdown("<div class='robin-stages'>" + "".join(_chips) + "</div>", unsafe_allow_html=True)


class _StatTiles:
    """The three counters: "…" while a tile's stage runs, its value once done."""

    _ORDER = tuple(_STAGE_LABELS)
    _TILES = (
        ("Refined Query", "refine", lambda inv: inv.refined),
        ("Search Results", "search", lambda inv: f"{len(inv.results)} results"),
        ("Filtered Results", "filter", lambda inv: f"{len(inv.filtered)} kept"),
    )

    def __init__(self, slots):
        self._slots = slots
        self._reached = -1

    def stage_started(self, stage: str, inv) -> None:
        if stage in self._ORDER:
            self._reached = self._ORDER.index(stage)
        self._render(inv, running=True)

    def finish(self, inv) -> None:
        self._render(inv, running=False)

    def fail(self) -> None:
        """Clear the tile whose stage failed, so no "…" is left behind."""
        for slot, (_, stage, _) in zip(self._slots, self._TILES):
            if self._ORDER.index(stage) == self._reached:
                slot.empty()

    def _render(self, inv, running: bool) -> None:
        for slot, (title, stage, value) in zip(self._slots, self._TILES):
            position = self._ORDER.index(stage)
            if position < self._reached or (position == self._reached and not running):
                _render_stat(slot, title, value(inv))
            elif position == self._reached:
                _render_stat(slot, title, "…")


# Welcome state: shown only when nothing is running and nothing is loaded.
if not st.session_state.get("active_investigation"):
    _w1, _w2, _w3 = st.columns(3)
    with _w1:
        st.markdown(
            "<div class='robin-step'><span class='num'>01</span>"
            "<h3>Open a case</h3>"
            "<p>Every case starts with a question. Robin turns it into a "
            "search query on its own.</p></div>",
            unsafe_allow_html=True,
        )
    with _w2:
        st.markdown(
            "<div class='robin-step'><span class='num'>02</span>"
            "<h3>Follow the trail</h3>"
            "<p>The trail runs through Tor — search engines are queried, "
            "pages scraped, results filtered.</p></div>",
            unsafe_allow_html=True,
        )
    with _w3:
        st.markdown(
            "<div class='robin-step'><span class='num'>03</span>"
            "<h3>Read the report</h3>"
            "<p>The report lands with sources, pivots and a follow-up "
            "chat — then it is filed away.</p></div>",
            unsafe_allow_html=True,
        )
    st.caption("Try an example — it only fills the search box, it does not run:")
    _ex = st.columns(3)
    _examples = [
        "Recent ransomware leaks mentioning hospitals",
        "Data breach chatter about a major retailer",
        "Stolen credentials trading on dark-web forums",
    ]
    for _col, _q in zip(_ex, _examples):
        if _col.button(_q, key=f"example_{_q[:12]}", use_container_width=True):
            st.session_state["query_input"] = _q
            st.rerun()
    st.markdown(
        "<p class='robin-note'>For lawful, educational investigations only. "
        "Robin searches public dark-web sources through Tor; it never logs in, "
        "buys, or interacts with anything it finds.</p>",
        unsafe_allow_html=True,
    )

# A run is triggered by a submitted query OR a one-click pivot from the chat panel.
_pivot_query = st.session_state.pop("pivot_query", None)
_active_query = _pivot_query or query
_do_run = bool(_active_query) and (run_button or _pivot_query is not None)

if _do_run:
    query = _active_query
    for k in ["active_investigation", "chat_history", "pivot_suggestions"]:
        st.session_state.pop(k, None)

    _indicator = _StageIndicator(status_slot)
    _tiles = _StatTiles((p1, p2, p3))
    _summary_view = {"slot": None, "text": ""}

    def _on_stage(stage: str, inv) -> None:
        # The findings panel opens as the summary starts.
        if stage == "summarize" and _summary_view["slot"] is None:
            with findings_placeholder.container():
                _section_head("01", "Case report", "Findings",
                              "The report — read this first. Everything below it is evidence.")
                with st.container(border=True):
                    st.markdown("<div class='robin-findings-head' aria-hidden='true'>&nbsp;</div>", unsafe_allow_html=True)
                    _summary_view["slot"] = st.empty()
        _tiles.stage_started(stage, inv)
        _render_stage_tracker(stages_placeholder, stage)
        _indicator.show(_STAGE_LABELS.get(stage, ""))

    def _on_token(chunk: str) -> None:
        _summary_view["text"] += chunk
        if _summary_view["slot"] is not None:
            _summary_view["slot"].markdown(_summary_view["text"])

    try:
        investigation = run_investigation(
            _robin_cfg, query, model,
            preset=selected_preset,
            custom_instructions=custom_instructions,
            max_results=max_results,
            max_scrape=max_scrape,
            content_chars=content_chars,
            threads=threads,
            on_stage=_on_stage,
            on_token=_on_token,
            search_fn=cached_search_results,
            scrape_fn=cached_scrape_multiple,
            preset_label=selected_preset_label,
        )
    except PipelineError as e:
        _tiles.fail()
        _render_pipeline_error(e.action, e.original)
    finally:
        _indicator.close()

    _tiles.finish(investigation)

    if investigation.status == "engines_unreachable":
        _render_no_results(
            "No search engine answered, so nothing was searched.",
            [
                "- This is not an empty result: the search never ran.",
                "- Run **Check Search Engines** in the sidebar to see which are down.",
                "- Confirm Tor is running and reachable on `socks5h://127.0.0.1:9050`.",
            ],
        )

    if investigation.status == "no_results":
        _render_no_results(
            "The trail went cold — no dark-web results came back for this query.",
            [
                "- Try broader or differently worded search terms.",
                "- Run **Check Search Engines** in the sidebar; onion engines have irregular uptime.",
                "- Confirm Tor is running and reachable on `socks5h://127.0.0.1:9050`.",
            ],
        )

    if investigation.status == "nothing_relevant":
        _render_no_results(
            "Found {} raw leads, but none of them panned out.".format(
                len(investigation.results)
            ),
            [
                "- The engines that responded returned nothing relevant to these terms.",
                "- Try broader terms, or a different phrasing of the same question.",
                "- Robin stops here on purpose rather than summarizing unrelated pages.",
            ],
        )

    if investigation.status == "nothing_readable":
        _render_no_results(
            "Found {} relevant results, but none of the pages could be read "
            "over Tor right now.".format(len(investigation.filtered)),
            [
                "- Onion services have irregular uptime; the same pages often answer a few minutes later.",
                "- Retry this investigation in a few minutes.",
                "- Run **Check Search Engines** in the sidebar to confirm Tor is healthy.",
                "- Raise **Max Pages to Scrape** so more candidates are tried.",
            ],
        )

    with findings_placeholder.container():
        _section_head("01", "Case report", "Findings",
                      "The report — read this first. Everything below it is evidence.")
        with st.container(border=True):
            st.markdown("<div class='robin-findings-head' aria-hidden='true'>&nbsp;</div>", unsafe_allow_html=True)
            st.markdown(investigation.summary)
            now = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            fname = f"summary_{now}.md"
            b64 = base64.b64encode(investigation.summary.encode()).decode()
            href = f'<div class="robin-download"><a href="data:file/markdown;base64,{b64}" download="{fname}">Download report</a></div>'
            st.markdown(href, unsafe_allow_html=True)

    with sources_placeholder.container():
        with st.expander(f"02 — Exhibits ({len(investigation.filtered)} sources)", expanded=False):
            _render_source_cards(investigation.filtered)

    with notes_placeholder.container():
        with st.expander("03 — Case notes", expanded=False):
            st.markdown(f"**Refined Query:** `{investigation.refined}`")
            st.markdown(f"**Model:** `{model}` &nbsp;&nbsp; **Domain:** {selected_preset_label}")
            st.markdown(
                f"**Results found:** {len(investigation.results)} &nbsp;&nbsp; "
                f"**Filtered to:** {len(investigation.filtered)} &nbsp;&nbsp; "
                f"**Scraped:** {len(investigation.scraped)}"
            )

    if investigation.saved_as:
        status_slot.success(
            f"Case closed — investigation saved as `{investigation.saved_as}`"
        )
    else:
        # The report is on the page and downloadable; only the copy on disk is
        # missing, and that is a mount permission problem with a known fix.
        status_slot.warning(
            "Case closed, but the investigation could not be saved to disk.\n\n"
            'See "Saved investigations fail with permission denied on Linux" in '
            "TROUBLESHOOTING.md."
        )

    # Persist as the active investigation so it survives chat reruns.
    st.session_state["active_investigation"] = {
        "query": query,
        "refined": investigation.refined,
        "model": model,
        "preset": selected_preset,
        "preset_label": selected_preset_label,
        "sources": investigation.filtered,
        "scraped": investigation.scraped,
        "summary": investigation.summary,
        "results_count": len(investigation.results),
        "content_chars": content_chars,
        "max_scrape": max_scrape,
        # Both shapes carry the same keys. This one stays empty because the banner
        # above the chat panel only dates an investigation loaded from disk.
        "timestamp": "",
    }
    st.session_state["chat_history"] = []
    st.session_state["pivot_suggestions"] = investigation.pivots

    _render_chat_panel(st.session_state["active_investigation"])

# Returning visit (no run this pass, e.g. after a chat submit or a loaded
# investigation): render the active investigation and its chat panel.
elif st.session_state.get("active_investigation"):
    _inv = st.session_state["active_investigation"]
    _render_investigation_body(_inv)
    _render_chat_panel(_inv)
