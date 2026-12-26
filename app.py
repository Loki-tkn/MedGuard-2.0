import os
import io
import re
import json
import logging
import textwrap
import time
import base64
import urllib.parse
import html as html_lib
import unicodedata
from html.parser import HTMLParser
from concurrent.futures import ThreadPoolExecutor
import numpy as np
from PIL import Image, ImageDraw, ImageFont
import requests
import pandas as pd
import cv2
import streamlit as st

logger = logging.getLogger("medguard")

# Safe import for gTTS (voice readout)
try:
    from gtts import gTTS
    GTTS_AVAILABLE = True
except ImportError:
    GTTS_AVAILABLE = False


def esc(value) -> str:
    """Escape untrusted text for safe use inside HTML."""
    return html_lib.escape(str(value), quote=True)


def render_html_safely(html_content: str):
    """Render trusted, app-generated HTML in Streamlit.

    Lines that start with an HTML tag are left-aligned so nested blocks can
    never become Markdown indented code blocks (which show raw tags as text).
    Text inside preformatted boxes keeps its own whitespace.
    """
    lines = textwrap.dedent(html_content).strip().splitlines()
    cleaned_html = "\n".join(
        line.lstrip() if line.lstrip().startswith("<") else line
        for line in lines
    )
    st.markdown(cleaned_html, unsafe_allow_html=True)


class _ExternalHTMLStripper(HTMLParser):
    """Convert untrusted external HTML into plain text with simple block breaks."""

    _BLOCK_TAGS = {
        "p", "div", "section", "article", "header", "footer", "table", "tr",
        "ul", "ol", "li", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote",
    }
    _SKIP_TAGS = {"script", "style", "noscript"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP_TAGS:
            self._skip_depth += 1
        elif tag == "br":
            self.parts.append("\n")
        elif tag == "li":
            self.parts.append("\n• ")
        elif tag in self._BLOCK_TAGS:
            self.parts.append("\n")

    def handle_startendtag(self, tag, attrs):
        if tag == "br":
            self.parts.append("\n")
        elif tag in self._BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self._SKIP_TAGS and self._skip_depth:
            self._skip_depth -= 1
        elif tag in self._BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip_depth:
            self.parts.append(data)


def clean_external_text(value, max_chars: int = 12000) -> str:
    """Sanitize text that comes from an external API.

    Strips HTML tags, decodes entities, collapses extra whitespace and keeps
    paragraph breaks. The words of the source are not changed. The result is
    plain text and must still be escaped with esc() before HTML output.
    """
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        value = " ".join(str(v) for v in value if v is not None)
    text = str(value)
    if not text.strip():
        return ""
    try:
        stripper = _ExternalHTMLStripper()
        stripper.feed(text)
        stripper.close()
        text = "".join(stripper.parts)
    except Exception:
        text = re.sub(r"<[^>]*>", " ", text)
    # Remove any leftover tag-like fragments from malformed input.
    text = re.sub(r"</?[A-Za-z][^>]{0,300}>", " ", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ")
    text = text.replace("\u200b", "").replace("\ufeff", "")
    text = "\n".join(re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n"))
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if max_chars and len(text) > max_chars:
        cut = text[:max_chars]
        if " " in cut[max_chars // 2:]:
            cut = cut.rsplit(" ", 1)[0]
        text = cut.rstrip(" ,;:.") + " …"
    return text


def safe_https_url(url: str, fallback: str = "") -> str:
    """Allow only absolute https links from fixed/validated sources."""
    try:
        parsed = urllib.parse.urlparse(str(url or "").strip())
        if parsed.scheme == "https" and parsed.netloc:
            return parsed.geturl()
    except Exception:
        pass
    return fallback


# Check OpenCV built-in barcode engine availability
OPENCV_BARCODE_AVAILABLE = hasattr(cv2, "barcode") and hasattr(cv2.barcode, "BarcodeDetector")

# Safe import for easyocr
try:
    import easyocr
    EASYOCR_AVAILABLE = True
except Exception as e:
    EASYOCR_AVAILABLE = False
    EASYOCR_ERROR = str(e)

# Safe import for fuzzy matching
try:
    from thefuzz import fuzz
    THEFUZZ_AVAILABLE = True
except ImportError:
    try:
        from fuzzywuzzy import fuzz
        THEFUZZ_AVAILABLE = True
    except ImportError:
        THEFUZZ_AVAILABLE = False


REQUIRED_COLUMNS = [
    "barcode", "keywords", "drug_name", "active_ingredient", "dosage", "uses", "contraindications"
]


# ==========================================
# STREAMLIT PAGE CONFIG & CUSTOM CSS STYLING
# ==========================================
st.set_page_config(
    page_title="MedGuard | Medicine Verification",
    page_icon="💊",
    layout="wide",
    initial_sidebar_state="auto"
)

# ==========================================
# STREAMLIT PAGE CONFIG & CUSTOM CSS STYLING
# ==========================================
_CSS_TEMPLATE = textwrap.dedent("""
    <style>
        :root {
            --mg-bg: #F5F7F6;
            --mg-surface: #FFFFFF;
            --mg-border: #DDE4E1;
            --mg-border-strong: #C6D1CC;
            --mg-text: #1B2A26;
            --mg-text-muted: #5A6A64;
            --mg-accent: #0E7C5A;
            --mg-accent-dark: #0A5C44;
            --mg-accent-tint: #E8F4EF;
            --mg-warn: #9A5B06;
            --mg-warn-bg: #FDF6E7;
            --mg-warn-border: #EAD7A8;
            --mg-danger: #B42318;
            --mg-danger-bg: #FDF1F0;
            --mg-danger-border: #EFC5C1;
            --mg-info: #175CD3;
            --mg-info-bg: #EFF4FF;
            --mg-info-border: #C7D7FE;
            --mg-radius: 10px;
            --mg-radius-sm: 6px;
            --mg-shadow: 0 1px 2px rgba(16, 24, 40, 0.05);
        }

        html, body, [class*="css"], .stApp {
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
            color: var(--mg-text);
        }
        [data-testid="stAppViewContainer"] {
            background-color: var(--mg-bg);
        }
        [data-testid="stHeader"] {
            background-color: transparent;
        }
        .block-container {
            padding-top: 1.5rem;
            padding-bottom: 3rem;
            padding-left: 2rem;
            padding-right: 2rem;
            max-width: 1120px;
        }
        [data-testid="stSidebar"] {
            background-color: var(--mg-surface);
            border-right: 1px solid var(--mg-border);
            width: 264px !important;
            min-width: 264px !important;
            max-width: 264px !important;
        }
        [data-testid="stSidebar"] .block-container {
            padding-left: 1.1rem;
            padding-right: 1.1rem;
        }
        [data-testid="stSidebar"] .block-container {
            padding-top: 1rem;
        }
        [data-testid="stSidebar"] h4 {
            font-size: 0.95rem;
            font-weight: 700;
            margin-bottom: 0.35rem;
            color: var(--mg-text);
        }

        /* App header */
        .header-container {
            background: var(--mg-surface);
            border: 1px solid var(--mg-border);
            border-radius: var(--mg-radius);
            padding: 1.4rem 1.6rem;
            margin-bottom: 1.25rem;
            box-shadow: var(--mg-shadow);
        }
        .header-eyebrow {
            font-size: 0.72rem;
            font-weight: 700;
            letter-spacing: 0.08em;
            text-transform: uppercase;
            color: var(--mg-accent);
            margin-bottom: 0.25rem;
        }
        .header-title {
            font-size: 1.85rem;
            font-weight: 700;
            color: var(--mg-text);
            letter-spacing: -0.01em;
            margin: 0;
        }
        .header-subtitle {
            color: var(--mg-text-muted);
            font-size: 0.95rem;
            max-width: 760px;
            margin-top: 0.35rem;
            line-height: 1.55;
        }

        /* Tabs: underline style */
        [data-testid="stTabs"] div[data-baseweb="tab-list"] {
            gap: 4px;
            background: transparent;
            border-bottom: 1px solid var(--mg-border);
            border-radius: 0;
            padding: 0;
        }
        [data-testid="stTabs"] button[data-baseweb="tab"] {
            border-radius: 0;
            padding: 10px 14px;
            font-weight: 600;
            font-size: 0.92rem;
            color: var(--mg-text-muted);
            background-color: transparent;
        }
        [data-testid="stTabs"] button[data-baseweb="tab"]:hover {
            color: var(--mg-text);
        }
        [data-testid="stTabs"] button[data-baseweb="tab"][aria-selected="true"] {
            color: var(--mg-accent);
            background-color: transparent;
            box-shadow: none;
        }
        [data-testid="stTabs"] div[data-baseweb="tab-highlight"] {
            background-color: var(--mg-accent);
            height: 2px;
        }
        [data-testid="stTabs"] div[data-baseweb="tab-border"] {
            display: none;
        }

        /* Buttons */
        .stButton > button, .stDownloadButton > button {
            border-radius: var(--mg-radius-sm) !important;
            background-color: var(--mg-accent) !important;
            color: #FFFFFF !important;
            border: 1px solid var(--mg-accent) !important;
            font-weight: 600 !important;
            font-size: 0.9rem !important;
            padding: 0.45rem 1.1rem !important;
            box-shadow: none !important;
        }
        .stButton > button:hover, .stDownloadButton > button:hover {
            background-color: var(--mg-accent-dark) !important;
            border-color: var(--mg-accent-dark) !important;
            color: #FFFFFF !important;
        }
        .stDownloadButton > button {
            background-color: var(--mg-surface) !important;
            color: var(--mg-accent) !important;
        }
        .stDownloadButton > button:hover {
            background-color: var(--mg-accent-tint) !important;
            color: var(--mg-accent-dark) !important;
        }
        [data-testid="stFileUploaderDropzone"] button {
            border-radius: var(--mg-radius-sm) !important;
            font-weight: 600 !important;
        }
        [data-testid="stMetricValue"] {
            color: var(--mg-text) !important;
            font-weight: 700 !important;
        }

        /* Cards and structured blocks */
        .mg-card {
            background: var(--mg-surface);
            border: 1px solid var(--mg-border);
            border-radius: var(--mg-radius);
            padding: 1.2rem 1.35rem;
            margin-top: 1rem;
            box-shadow: var(--mg-shadow);
        }
        .mg-card-ok { border-left: 4px solid var(--mg-accent); }
        .mg-card-warn { border-left: 4px solid var(--mg-warn); }
        .mg-card-danger { border-left: 4px solid var(--mg-danger); }
        .mg-card-header {
            display: flex;
            justify-content: space-between;
            align-items: flex-start;
            gap: 0.75rem;
            flex-wrap: wrap;
            margin-bottom: 0.6rem;
        }
        .mg-eyebrow {
            font-size: 0.72rem;
            font-weight: 700;
            letter-spacing: 0.06em;
            text-transform: uppercase;
            color: var(--mg-text-muted);
        }
        .mg-title {
            font-size: 1.3rem;
            font-weight: 700;
            margin: 0.1rem 0;
            color: var(--mg-text);
        }
        .mg-subtitle {
            font-size: 0.9rem;
            color: var(--mg-text-muted);
            line-height: 1.5;
        }
        .mg-badge {
            display: inline-block;
            font-size: 0.75rem;
            font-weight: 600;
            padding: 2px 8px;
            border-radius: 4px;
            border: 1px solid var(--mg-border-strong);
            background: var(--mg-bg);
            color: var(--mg-text);
            white-space: nowrap;
        }

        /* Status indicators: color + symbol + text */
        .status-row {
            display: flex;
            align-items: center;
            flex-wrap: wrap;
            gap: 0.5rem 0.75rem;
            margin: 0.9rem 0;
        }
        .status-pill {
            display: inline-flex;
            align-items: center;
            gap: 6px;
            font-size: 0.8rem;
            font-weight: 700;
            padding: 5px 10px;
            border-radius: 4px;
            border: 1px solid;
        }
        .status-symbol { font-weight: 800; }
        .status-ok { background: var(--mg-accent-tint); color: var(--mg-accent-dark); border-color: #B9DCCD; }
        .status-caution { background: var(--mg-warn-bg); color: var(--mg-warn); border-color: var(--mg-warn-border); }
        .status-danger { background: var(--mg-danger-bg); color: var(--mg-danger); border-color: var(--mg-danger-border); }
        .status-neutral { background: var(--mg-bg); color: var(--mg-text-muted); border-color: var(--mg-border-strong); }
        .status-desc { font-size: 0.85rem; color: var(--mg-text-muted); }

        /* Medicine fields */
        .mg-field { margin-top: 0.85rem; }
        .mg-field-label {
            font-size: 0.72rem;
            font-weight: 700;
            text-transform: uppercase;
            letter-spacing: 0.05em;
            color: var(--mg-text-muted);
            margin-bottom: 0.2rem;
        }
        .mg-field-value {
            font-size: 0.95rem;
            line-height: 1.55;
            color: var(--mg-text);
            padding-bottom: 0.55rem;
            border-bottom: 1px solid var(--mg-border);
        }
        .mg-field-caution {
            background: var(--mg-warn-bg);
            border: 1px solid var(--mg-warn-border);
            border-radius: var(--mg-radius-sm);
            padding: 0.6rem 0.75rem;
            color: #6B3F05;
        }
        .mg-meta {
            margin-top: 1rem;
            padding-top: 0.75rem;
            border-top: 1px solid var(--mg-border);
            font-size: 0.82rem;
            color: var(--mg-text-muted);
        }

        /* Alerts */
        .mg-alert {
            border-radius: var(--mg-radius);
            padding: 0.85rem 1.05rem;
            margin: 0.75rem 0;
            border: 1px solid;
        }
        .mg-alert-warn { background: var(--mg-warn-bg); border-color: var(--mg-warn-border); color: #6B3F05; }
        .mg-alert-danger { background: var(--mg-danger-bg); border-color: var(--mg-danger-border); color: #7A1A13; }
        .mg-alert-ok { background: var(--mg-accent-tint); border-color: #B9DCCD; color: var(--mg-accent-dark); }
        .mg-alert-info { background: var(--mg-info-bg); border-color: var(--mg-info-border); color: #0F3D91; }
        .mg-alert-title { font-weight: 700; font-size: 0.95rem; margin-bottom: 0.25rem; }
        .mg-alert-body { font-size: 0.88rem; line-height: 1.5; }
        .mg-alert-body ul { margin: 0.35rem 0 0.1rem 1.1rem; padding: 0; }
        .mg-alert-body li { margin-bottom: 0.15rem; }

        /* List items (debunk feed, interactions) */
        .mg-list-item {
            border: 1px solid var(--mg-border);
            border-left-width: 4px;
            border-radius: var(--mg-radius-sm);
            padding: 0.8rem 1rem;
            margin-bottom: 0.6rem;
            background: var(--mg-surface);
        }
        .mg-list-item-head {
            display: flex;
            justify-content: space-between;
            align-items: center;
            gap: 0.6rem;
            flex-wrap: wrap;
        }
        .mg-list-title { font-weight: 700; font-size: 0.95rem; color: var(--mg-text); }
        .mg-list-text { font-size: 0.88rem; color: var(--mg-text-muted); margin-top: 0.3rem; line-height: 1.5; }
        .mg-list-meta { font-size: 0.78rem; color: var(--mg-text-muted); margin-top: 0.35rem; }

        .mg-link { color: var(--mg-accent); font-weight: 600; text-decoration: none; }
        .mg-link:hover { text-decoration: underline; }

        .raw-box {
            background-color: var(--mg-bg);
            border: 1px solid var(--mg-border);
            border-radius: var(--mg-radius-sm);
            padding: 0.85rem 1rem;
            font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
            font-size: 0.85rem;
            color: var(--mg-text);
            white-space: pre-wrap;
            max-height: 260px;
            overflow-y: auto;
        }

        .disclaimer-banner {
            background-color: var(--mg-warn-bg);
            border: 1px solid var(--mg-warn-border);
            border-radius: var(--mg-radius);
            padding: 0.85rem 1.1rem;
            margin-top: 1.5rem;
        }
        .disclaimer-text {
            font-size: 0.85rem;
            line-height: 1.5;
            color: #6B3F05;
        }
        .disclaimer-text strong { color: #4F2E04; font-weight: 700; }

        /* Sidebar */
        .sidebar-eyebrow {
            font-size: 0.7rem;
            font-weight: 700;
            letter-spacing: 0.08em;
            text-transform: uppercase;
            color: var(--mg-text-muted);
            margin-top: 0.25rem;
        }

        /* Minimal splash */
        .splash-screen {
            position: fixed;
            inset: 0;
            z-index: 9999;
            background: #FFFFFF;
            display: flex;
            flex-direction: column;
            align-items: center;
            justify-content: center;
            animation: splashFadeOut 0.9s ease forwards;
        }
        .splash-logo {
            width: 56px;
            height: 56px;
            display: flex;
            align-items: center;
            justify-content: center;
            background: var(--mg-accent);
            border-radius: var(--mg-radius);
            margin-bottom: 1rem;
        }
        .splash-logo svg { width: 30px; height: 30px; stroke: #FFFFFF; }
        .splash-title {
            font-size: 1.8rem;
            font-weight: 700;
            color: var(--mg-text);
        }
        .splash-subtitle {
            color: var(--mg-text-muted);
            font-size: 0.95rem;
            margin-top: 0.2rem;
        }
        @keyframes splashFadeOut {
            0%   { opacity: 1; }
            70%  { opacity: 1; }
            100% { opacity: 0; }
        }

        /* Long-form medical document */
        .mg-doc { padding: 1.25rem 1.5rem; }
        .mg-doc-head {
            display: flex;
            justify-content: space-between;
            align-items: flex-start;
            gap: 0.75rem;
            flex-wrap: wrap;
            padding-bottom: 0.9rem;
            border-bottom: 1px solid var(--mg-border);
        }
        .mg-card .mg-doc-title {
            font-size: 1.4rem !important;
            line-height: 1.25 !important;
            font-weight: 700;
            margin: 0.1rem 0 0 !important;
            color: var(--mg-text);
        }
        .mg-doc-sub { font-size: 0.88rem; color: var(--mg-text-muted); margin-top: 0.2rem; }
        .mg-doc-section { padding: 1rem 0; border-top: 1px solid var(--mg-border); }
        .mg-doc-head + .mg-doc-section { border-top: none; padding-top: 0.95rem; }
        .mg-card .mg-doc-heading {
            font-size: 1rem !important;
            line-height: 1.4 !important;
            font-weight: 700;
            color: var(--mg-text);
            margin: 0 0 0.45rem !important;
            padding: 0 !important;
        }
        .mg-card .mg-subheading {
            font-size: 0.78rem !important;
            line-height: 1.4 !important;
            font-weight: 700;
            text-transform: uppercase;
            letter-spacing: 0.04em;
            color: var(--mg-text-muted);
            margin: 0.85rem 0 0.35rem !important;
        }
        .mg-prose { font-size: 0.94rem; line-height: 1.62; color: var(--mg-text); }
        .mg-prose p { margin: 0 0 0.65rem; }
        .mg-prose p:last-child { margin-bottom: 0; }
        .mg-prose ul { margin: 0.2rem 0 0.65rem 1.15rem; padding: 0; }
        .mg-prose li { margin-bottom: 0.3rem; }
        .mg-prose ul:last-child { margin-bottom: 0; }
        .mg-muted { color: var(--mg-text-muted); font-size: 0.9rem; margin: 0; }
        .mg-rows { margin: 0; display: grid; grid-template-columns: 180px 1fr; gap: 0.4rem 1rem; }
        .mg-rows dt { color: var(--mg-text-muted); font-size: 0.82rem; font-weight: 600; margin: 0; }
        .mg-rows dd { margin: 0; font-size: 0.93rem; line-height: 1.55; color: var(--mg-text); }
        .mg-safety {
            background: var(--mg-warn-bg);
            border: 1px solid var(--mg-warn-border);
            border-left: 4px solid var(--mg-warn);
            border-radius: var(--mg-radius-sm);
            padding: 0.85rem 1rem;
            margin: 1rem 0 0.25rem;
        }
        .mg-safety .mg-doc-heading { color: #6B3F05; }
        .mg-safety .mg-prose { color: #5C3605; }
        .mg-safety .mg-subheading { color: #7A4A08; }
        .mg-expand { margin-top: 0.45rem; }
        .mg-expand summary {
            cursor: pointer;
            color: var(--mg-accent-dark);
            font-weight: 600;
            font-size: 0.88rem;
            width: fit-content;
        }
        .mg-expand summary:hover { text-decoration: underline; }
        .mg-expand .mg-prose { margin-top: 0.6rem; }
        .mg-source {
            display: inline-flex;
            align-items: center;
            font-size: 0.72rem;
            font-weight: 700;
            padding: 3px 8px;
            border-radius: 4px;
            border: 1px solid;
            white-space: nowrap;
        }
        .mg-source-official { background: var(--mg-accent-tint); color: var(--mg-accent-dark); border-color: #B9DCCD; }
        .mg-source-reference { background: var(--mg-bg); color: var(--mg-text-muted); border-color: var(--mg-border-strong); }
        .mg-ref-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 0.55rem; }
        .mg-ref-list li { margin: 0; }
        .mg-ref-title { font-size: 0.92rem; font-weight: 600; color: var(--mg-text); line-height: 1.45; overflow-wrap: anywhere; }
        .mg-source-line { font-size: 0.84rem; color: var(--mg-text-muted); line-height: 1.5; overflow-wrap: anywhere; }
        .mg-source-line a { white-space: nowrap; }
        .mg-note {
            font-size: 0.84rem;
            color: var(--mg-text-muted);
            background: var(--mg-bg);
            border: 1px solid var(--mg-border);
            border-radius: var(--mg-radius-sm);
            padding: 0.55rem 0.75rem;
            margin: 0 0 0.8rem;
            line-height: 1.5;
        }

        /* Responsive layout */
        @media (max-width: 1024px) {
            /* Stack the reference summary and link panels on tablets / narrow windows. */
            [data-testid="stHorizontalBlock"]:has(.mg-source-reference) {
                flex-wrap: wrap !important;
            }
            [data-testid="stHorizontalBlock"]:has(.mg-source-reference) > div {
                flex: 1 1 100% !important;
                width: 100% !important;
                min-width: 100% !important;
                max-width: 100% !important;
            }
        }
        @media (max-width: 900px) {
            .mg-rows { grid-template-columns: 150px 1fr; }
        }
        @media (max-width: 768px) {
            .block-container {
                padding-left: 1rem;
                padding-right: 1rem;
            }
            .header-container { padding: 1.05rem 1.1rem; }
            .header-title { font-size: 1.45rem; }
            .mg-card { padding: 1rem; }
            .mg-doc { padding: 1rem; }
            .mg-title { font-size: 1.15rem; }
            .mg-card .mg-doc-title { font-size: 1.2rem !important; }
            .mg-rows { grid-template-columns: 1fr; gap: 0.1rem; }
            .mg-rows dd { margin-bottom: 0.55rem; }
            .mg-safety { padding: 0.8rem 0.85rem; }
            [data-testid="stTabs"] button[data-baseweb="tab"] {
                padding: 8px 10px;
                font-size: 0.85rem;
            }
        }
    </style>
""")

st.markdown(_CSS_TEMPLATE, unsafe_allow_html=True)


# ==========================================
# OPENFDA API INTEGRATION
# ==========================================

# Common name variants used by US drug labels. This only changes the search
# term, not any medical content.
_OPENFDA_QUERY_SYNONYMS = {
    "paracetamol": "acetaminophen",
    "acetylsalicylic": "aspirin",
    "acetylsalicylic acid": "aspirin",
}

# Words that describe a dose form or salt, not which drug it is.
_INGREDIENT_WORD_SKIP = {
    "acid", "and", "with", "the", "for", "each", "active", "ingredient",
    "ingredients", "drug", "facts", "tablet", "tablets", "capsule",
    "capsules", "oral", "solution", "suspension", "cream", "gel",
    "ointment", "usp", "hcl", "hydrochloride", "dihydrochloride",
    "potassium", "sodium", "calcium", "sulfate", "tartrate", "maleate",
    "fumarate", "citrate", "succinate", "hydrate", "trihydrate",
    "anhydrous", "monohydrate", "extended", "release", "film", "coated",
    "mg", "mcg", "ml", "per", "contains", "in", "other", "information",
    "directions", "warnings", "purpose", "uses",
    # Common filler words in label text that are never a drug name.
    "than", "not", "more", "less", "when", "using", "ask", "doctor",
    "pharmacist", "before", "after", "while", "taking", "this", "product",
    "medicine", "medicines", "help", "helps", "relieve", "relieves",
    "prevents", "prevent", "treats", "treat", "symptoms", "symptom", "due",
    "such", "shown", "listed", "see", "read", "leaflet", "package", "insert",
    "do", "you", "your", "have", "had", "are", "allergic", "reaction",
    "severity", "stop", "consult", "physician", "child", "children", "adults",
    "adult", "keep", "away", "reach", "water", "take", "taken", "swallow",
    "whole", "empty", "stomach", "without", "food", "meals", "hours", "hour",
    "days", "day", "times", "time", "once", "twice", "every", "until",
    "least", "maximum", "minimum", "greater", "under", "over", "between",
}


def _ingredient_tokens(text) -> set:
    words = re.findall(r"[a-z]+", str(text or "").lower())
    return {w for w in words if len(w) >= 3 and w not in _INGREDIENT_WORD_SKIP}


def _openfda_score_result(item: dict, query: str) -> int:
    """Score one OpenFDA label by how well its ingredients match the query."""
    of = item.get("openfda")
    if not isinstance(of, dict):
        of = {}
    q = str(query or "").strip().lower()
    target = _ingredient_tokens(_OPENFDA_QUERY_SYNONYMS.get(q, q))
    generic = " ".join(
        str(x) for x in ((of.get("generic_name") or []) + (of.get("substance_name") or []))
    )
    if not generic:
        generic = " ".join(str(x) for x in (item.get("active_ingredient") or []))
    ing = _ingredient_tokens(generic)
    brand = " ".join(str(x) for x in (of.get("brand_name") or [])).lower()
    score = 0
    if target and target <= ing:
        score += 10
        extra = ing - target
        score += 10 if not extra else -min(6, 2 * len(extra))
    if q and re.search(rf"\b{re.escape(q)}\b", brand):
        score += 3
    if target & _ingredient_tokens(brand):
        score += 2
    return score


def _wiki_matches_query(query, title, extract) -> bool:
    """True when the Wikipedia page is about the queried word (or a known redirect of it)."""
    q = _fold_text(query).strip()
    if not q:
        return False
    title_f = _fold_text(title)
    if q in title_f or q in _fold_text(extract):
        return True
    q_tokens = [t for t in re.findall(r"[a-z]+", q) if len(t) >= 4]
    title_tokens = set(re.findall(r"[a-z]+", title_f))
    return bool(q_tokens) and any(tok in title_tokens for tok in q_tokens)


def _wikipedia_with_redirects(keyword: str, lang: str):
    clean_keyword = str(keyword).strip()
    url = (
        f"https://{lang}.wikipedia.org/w/api.php?action=query&prop=extracts&exintro"
        f"&explaintext&redirects=1&titles={urllib.parse.quote(clean_keyword)}&format=json"
    )
    headers = {"User-Agent": "MedGuard/1.3 (contact@example.com) Python-requests/2.31"}
    try:
        r = requests.get(url, headers=headers, timeout=5)
        if r.status_code == 200:
            data = r.json()
            pages = data.get("query", {}).get("pages", {})
            for page_id, page_data in pages.items():
                if page_id != "-1":
                    extract = clean_external_text(page_data.get("extract", ""))
                    title = clean_external_text(page_data.get("title", clean_keyword), 200)
                    if extract and _wiki_matches_query(clean_keyword, title, extract):
                        return {"title": title, "extract": extract}
    except Exception:
        pass
    return None


def _dailymed_relevance(title: str, keyword: str) -> int:
    """Score DailyMed titles. Zero or less means the title is not about this keyword."""
    t = " ".join(str(title or "").lower().split())
    kw = str(keyword or "").strip().lower()
    if not t or not kw:
        return 0
    esc_kw = re.escape(kw)
    if re.search(rf"\bnon[-\s]?{esc_kw}\b", t):
        return -10
    score = 0
    # Ingredient list in parentheses, for example "AC FAST (PARACETAMOL) CAPSULE".
    for group in re.findall(r"\(([^)]*)\)", t):
        if re.search(rf"\b{esc_kw}\b", group):
            extra = _ingredient_tokens(group) - {kw}
            score += 4 if not extra else 1
            break
    if re.match(rf"{esc_kw}\b", t):
        # Title starts with the keyword, for example "IBUPROFEN TABLET".
        score += 3
    if re.search(rf"\b{esc_kw}\s+and\b", t):
        score -= 3
    return score


@st.cache_data(ttl=3600)
def search_openfda(query: str):
    if not query or not str(query).strip():
        return None

    clean_q = str(query).strip().replace('"', '')
    if len(clean_q) < 3:
        return None

    query_terms = [clean_q]
    synonym = _OPENFDA_QUERY_SYNONYMS.get(clean_q.lower())
    if synonym and synonym.lower() != clean_q.lower():
        query_terms.append(synonym)

    # Get a few labels per term and keep the one with the closest ingredients,
    # so a single-ingredient medicine does not show a combination-product label.
    item = None
    best_score = -999
    for term in query_terms:
        term_urls = [
            f'https://api.fda.gov/drug/label.json?search=openfda.brand_name:"{term}"+OR+openfda.generic_name:"{term}"+OR+openfda.substance_name:"{term}"&limit=5',
            f'https://api.fda.gov/drug/label.json?search=active_ingredient:"{term}"+OR+openfda.brand_name:"{term}"&limit=5',
            f'https://api.fda.gov/drug/label.json?search={term}&limit=5',
        ]
        for url in term_urls:
            try:
                r = requests.get(url, timeout=4)
                if r.status_code != 200:
                    continue
                results = r.json().get("results", [])
            except Exception:
                continue
            if not results:
                continue
            for cand in results:
                if not isinstance(cand, dict):
                    continue
                sc = _openfda_score_result(cand, term)
                if sc > best_score:
                    best_score = sc
                    item = cand
            if best_score >= 10:
                break
        if best_score >= 10:
            break

    # Reject full-text hits that do not name the queried drug in brand or ingredients.
    if not item or best_score <= 0:
        return None

    openfda = item.get("openfda")
    if not isinstance(openfda, dict):
        openfda = {}

    brand_names = openfda.get("brand_name", [])
    brand_name = clean_external_text(brand_names, 300) if brand_names else clean_external_text(item.get("drug_name") or clean_q.title(), 300)

    generic_names = openfda.get("generic_name", [])
    active_ing = item.get("active_ingredient", openfda.get("substance_name", []))

    if isinstance(active_ing, list) and active_ing:
        active_ingredient = "; ".join(clean_external_text(a, 500) for a in active_ing if clean_external_text(a, 500))
    elif generic_names:
        active_ingredient = clean_external_text(generic_names, 500)
    else:
        active_ingredient = clean_external_text(active_ing, 500)

    # Keep the full source text (up to a safe cap). The UI formats and collapses it.
    usage = clean_external_text(item.get("indications_and_usage", []))
    purpose = clean_external_text(item.get("purpose", []))
    if not usage:
        usage = purpose
    dosage = clean_external_text(item.get("dosage_and_administration", []))
    warnings = clean_external_text(item.get("warnings", item.get("warnings_and_cautions", [])))
    interactions = clean_external_text(item.get("drug_interactions", []))
    effectiveness = clean_external_text(item.get("clinical_pharmacology", item.get("clinical_studies", [])))
    set_id = clean_external_text(item.get("set_id", ""), 120)
    label_id = clean_external_text(item.get("id", ""), 120)
    if set_id:
        source_url = f"https://dailymed.nlm.nih.gov/dailymed/lookup.cfm?setid={urllib.parse.quote(set_id)}"
    else:
        source_url = "https://open.fda.gov/apis/drug/label/"

    return {
        "brand_name": brand_name,
        "generic_name": clean_external_text(generic_names, 300) if generic_names else "",
        "active_ingredient": active_ingredient,
        "purpose": purpose,
        "usage": usage,
        "dosage": dosage,
        "warnings": warnings,
        "interactions": interactions,
        "effectiveness": effectiveness,
        "set_id": set_id,
        "label_id": label_id,
        "source_url": source_url,
    }


@st.cache_data(ttl=86400)
def lookup_ndc_by_barcode(barcode: str):
    if not barcode or not str(barcode).strip():
        return None

    raw = str(barcode).strip()
    digits = "".join(ch for ch in raw if ch.isdigit())

    candidates = [raw]
    if len(digits) >= 11:
        candidates.append(digits[-11:])
    if len(digits) >= 10:
        candidates.append(digits[-10:])
    seen = set()
    candidates = [c for c in candidates if not (c in seen or seen.add(c))]

    for cand in candidates:
        url = f'https://api.fda.gov/drug/ndc.json?search=product_ndc:"{cand}"+OR+package_ndc:"{cand}"&limit=1'
        try:
            r = requests.get(url, timeout=4)
            if r.status_code == 200:
                results = r.json().get("results", [])
                if results:
                    item = results[0]
                    if not isinstance(item, dict):
                        continue
                    active_ings = item.get("active_ingredients") or []
                    if not isinstance(active_ings, list):
                        active_ings = []
                    active_str = clean_external_text(
                        ", ".join(
                            f"{a.get('name', '')} {a.get('strength', '')}".strip()
                            for a in active_ings if isinstance(a, dict) and a.get("name")
                        ), 500
                    ) or "N/A"

                    dosage_form = clean_external_text(item.get("dosage_form", ""), 200)
                    route = clean_external_text(item.get("route", []), 200)
                    dosage_str = ", ".join(filter(None, [dosage_form, route])) or "Refer to official FDA label."

                    pharm_classes = clean_external_text(item.get("pharm_class", []), 500)
                    uses_str = pharm_classes or "Refer to official FDA label for indications."

                    return {
                        "drug_name": clean_external_text(item.get("brand_name") or item.get("generic_name") or "Unknown (NDC Match)", 300),
                        "active_ingredient": active_str,
                        "dosage": dosage_str,
                        "uses": uses_str,
                        "contraindications": "Not listed by NDC Directory — see official FDA label for full contraindications.",
                        "barcode": raw,
                        "keywords": [],
                        "_ndc_labeler": item.get("labeler_name", ""),
                        "_ndc_product_ndc": item.get("product_ndc", ""),
                    }
        except Exception:
            continue
    return None


@st.cache_data(ttl=86400)
def lookup_rxnorm_approximate(term: str, max_entries: int = 1):
    if not term or not str(term).strip():
        return None
    clean_term = str(term).strip()
    url = f"https://rxnav.nlm.nih.gov/REST/approximateTerm.json?term={urllib.parse.quote(clean_term)}&maxEntries={max_entries}"
    try:
        r = requests.get(url, timeout=5)
        if r.status_code == 200:
            data = r.json()
            candidates = data.get("approximateGroup", {}).get("candidate", [])
            if candidates:
                best = candidates[0]
                name = (best.get("name") or "").strip()
                rxcui = best.get("rxcui")
                score = best.get("score")
                if name and rxcui:
                    return {"name": name, "rxcui": rxcui, "score": int(score) if score else 0}
    except Exception:
        pass
    return None


def extract_brand_name(drug_name_str: str) -> str:
    if not drug_name_str:
        return ""
    first_part = drug_name_str.split("/")[0]
    words = [w for w in first_part.split() if len(w) >= 3 and w.isalpha()]
    return words[0] if words else first_part.split()[0]


def extract_generic_name(active_ingredient_str: str) -> str:
    if not active_ingredient_str:
        return ""
    first_part = active_ingredient_str.split(",")[0]
    words = [w for w in first_part.split() if len(w) >= 3 and w.isalpha()]
    return words[0] if words else first_part.split()[0]


@st.cache_data(ttl=86400)
def lookup_rxnav(keyword: str):
    if not keyword or not str(keyword).strip():
        return None
    clean_keyword = str(keyword).strip()
    url = f"https://rxnav.nlm.nih.gov/REST/rxcui.json?name={urllib.parse.quote(clean_keyword)}"
    try:
        r = requests.get(url, timeout=5)
        if r.status_code == 200:
            data = r.json()
            rxnorm_ids = data.get("idGroup", {}).get("rxnormId", [])
            if rxnorm_ids:
                return rxnorm_ids
    except Exception:
        pass
    return None


@st.cache_data(ttl=86400)
def lookup_dailymed(keyword: str):
    if not keyword or not str(keyword).strip():
        return None
    clean_keyword = str(keyword).strip()
    url = f"https://dailymed.nlm.nih.gov/dailymed/services/v2/spls.json?drug_name={urllib.parse.quote(clean_keyword)}"
    try:
        r = requests.get(url, timeout=5)
        if r.status_code == 200:
            data = r.json()
            spl_list = data.get("spl", []) or data.get("data", [])
            ranked = []
            for idx, spl in enumerate(spl_list):
                if not isinstance(spl, dict):
                    continue
                setid = clean_external_text(spl.get("setid", ""), 120)
                title = clean_external_text(spl.get("title", ""), 300) or "Untitled label"
                if setid and re.fullmatch(r"[A-Za-z0-9\-]+", setid):
                    link = f"https://dailymed.nlm.nih.gov/dailymed/lookup.cfm?setid={urllib.parse.quote(setid)}"
                    ranked.append((
                        _dailymed_relevance(title, clean_keyword),
                        idx,
                        {"spl_id": setid, "title": title, "link": link},
                    ))
            ranked = [row for row in ranked if row[0] > 0]
            if ranked:
                ranked.sort(key=lambda row: (-row[0], row[1]))
                return [row[2] for row in ranked]
    except Exception:
        pass
    return None


@st.cache_data(ttl=86400)
def lookup_wikipedia_vietnam(keyword: str):
    if not keyword or not str(keyword).strip():
        return None
    return _wikipedia_with_redirects(keyword, "vi")


@st.cache_data(ttl=86400)
def lookup_wikipedia_english(keyword: str):
    if not keyword or not str(keyword).strip():
        return None
    return _wikipedia_with_redirects(keyword, "en")


def fetch_all_external_apis(brand_query: str, generic_query: str):
    results = {
        "openfda": None,
        "rxnav": None,
        "dailymed": None,
        "wikipedia": None,
        "wikipedia_en": None
    }
    if not brand_query and not generic_query:
        return results

    # The generic (active ingredient) name is the most reliable OpenFDA query.
    fda_primary = generic_query or brand_query
    fda_secondary = brand_query if brand_query and brand_query != fda_primary else ""

    def _safe_result(future):
        # One failing source must not stop the other sources from showing.
        try:
            return future.result()
        except Exception:
            return None

    with ThreadPoolExecutor(max_workers=5) as executor:
        future_fda = executor.submit(search_openfda, fda_primary)
        future_rxnav = executor.submit(lookup_rxnav, generic_query or brand_query)
        future_dailymed = executor.submit(lookup_dailymed, brand_query or generic_query)
        future_wiki = executor.submit(lookup_wikipedia_vietnam, generic_query or brand_query)
        future_wiki_en = executor.submit(lookup_wikipedia_english, generic_query or brand_query)
        
        results["openfda"] = _safe_result(future_fda)
        results["rxnav"] = _safe_result(future_rxnav)
        results["dailymed"] = _safe_result(future_dailymed)
        results["wikipedia"] = _safe_result(future_wiki)
        results["wikipedia_en"] = _safe_result(future_wiki_en)

    if not results["openfda"] and fda_secondary:
        results["openfda"] = search_openfda(fda_secondary)
        
    if not results["rxnav"] and brand_query and brand_query != generic_query:
        results["rxnav"] = lookup_rxnav(brand_query)
        
    if not results["dailymed"] and generic_query and generic_query != brand_query:
        results["dailymed"] = lookup_dailymed(generic_query)
        
    if not results["wikipedia"] and brand_query and brand_query != generic_query:
        results["wikipedia"] = lookup_wikipedia_vietnam(brand_query)

    if not results["wikipedia_en"] and brand_query and brand_query != generic_query:
        results["wikipedia_en"] = lookup_wikipedia_english(brand_query)
        
    return results


# ==========================================
# MIL — BILINGUAL STRINGS & AUDIT
# ==========================================

MIL_STRINGS = {
    "en": {
        "claim_audit_title": "Claim audit alert",
        "claim_audit_body": "Exaggerated or suspicious phrases were found in the scanned text: {phrases}. Check official sources before use.",
        "cred_label": "Credibility",
        "cred_high": "HIGH",
        "cred_med": "MEDIUM",
        "cred_low": "LOW",
        "cred_vn_label": "MEDIUM - FORMAT CHECK ONLY",
        "cred_exag_label": "LOW - EXAGGERATED CLAIMS",
        "cred_high_desc": "Exact barcode or NDC match, or an official FDA / DailyMed record was found.",
        "cred_med_desc": "Partial match from fuzzy OCR with a Wikipedia or FDA reference.",
        "cred_ext_desc": "No local database match. An external reference was found for the OCR text only. Check the package carefully.",
        "cred_vn_desc": "Registration code format found in the OCR text. The format alone does not confirm registration.",
        "cred_exag_desc": "Suspicious marketing phrases were detected. Check official sources before use.",
        "cred_low_desc": "Not verified. OCR text only, with no official API confirmation.",
        "recall_title": "FDA recall notice found",
        "recall_firm": "Firm",
        "recall_reason": "Reason",
        "recall_status": "Status",
        "recall_date": "Date",
        "xcheck_title": "Cross-check: OCR vs official API",
        "xcheck_field": "Field",
        "xcheck_ocr": "OCR / Local DB",
        "xcheck_api": "Official API data",
        "xcheck_status": "Status",
        "xcheck_drug": "Drug name",
        "xcheck_ingredient": "Active ingredient",
        "xcheck_dosage": "Dosage",
        "xcheck_warnings": "Warnings",
        "xcheck_checklabel": "Check label",
        "xcheck_match": "Match",
        "xcheck_partial": "Partial",
        "xcheck_notfound": "Not found",
        "xcheck_available": "Available",
        "xcheck_seefda": "See FDA",
        "xcheck_notverified": "Not verified",
        "disclaimer_title": "Medical disclaimer:",
        "guide_title": "Guide: 4 steps to spot fake or unverified medicines",
        "guide_body": """
**Step 1 - Check the registration code**
Vietnamese medicines must show a registration number on the label:
- `VD-XXXXX-XX`: made in Vietnam
- `VS-XXXXX-XX`: traditional or herbal product
- `GC-XXXXX-XX`: import permit
- `VN-XXXXX-XX`: imported medicine registered abroad

**Step 2 - Check the barcode origin**
- **893** = Vietnam | **000-019** = USA | **400-440** = Germany | **690-699** = China

**Step 3 - Watch for exaggerated claims**
- "100% cure", "miracle drug", "no side effects"

**Step 4 - Cross-check with official sources**
- **OpenFDA**: [api.fda.gov](https://api.fda.gov) - U.S. FDA drug label database
- **DailyMed**: [dailymed.nlm.nih.gov](https://dailymed.nlm.nih.gov) - official package inserts
        """,
        "disclaimer_body": "All medical information and verification results provided on this application are for reference only and cannot replace professional doctors' diagnosis or treatment. When making medical decisions such as disease diagnosis or medication, be sure to consult a professional doctor.",
        "sdk_title": "Registration code format detected",
        "sdk_body": "The OCR text contains this S\u0110K code format: {codes}. This checks the code format only. It does not prove that the code is real or that the product is registered. Verify the code on the Vietnam Drug Administration lookup (dugiac.com.vn) before you trust the product.",
        "sdk_link": "Open the Vietnam Drug Administration lookup (dugiac.com.vn)",
    },
    "vi": {
        "claim_audit_title": "C\u1ea3nh b\u00e1o ki\u1ec3m tra tuy\u00ean b\u1ed1",
        "claim_audit_body": "Ph\u00e1t hi\u1ec7n c\u1ee5m t\u1eeb \u0111\u00e1ng ng\u1edd / ph\u00f3ng \u0111\u1ea1i trong v\u0103n b\u1ea3n qu\u00e9t: {phrases}. Vui l\u00f2ng x\u00e1c minh qua ngu\u1ed3n ch\u00ednh th\u1ee9c tr\u01b0\u1edbc khi s\u1eed d\u1ee5ng.",
        "cred_label": "\u0110\u1ed8 TIN C\u1eacY",
        "cred_high": "CAO",
        "cred_med": "TRUNG B\u00ccNH",
        "cred_low": "TH\u1ea4P",
        "cred_vn_label": "TRUNG B\u00ccNH - CH\u1ec8 KI\u1ec2M TRA \u0110\u1ecaNH D\u1ea0NG",
        "cred_exag_label": "TH\u1ea4P - TUY\u00caN B\u1ed0 PH\u00d3NG \u0110\u1ea0I",
        "cred_high_desc": "\u0110\u00e3 kh\u1edbp m\u00e3 v\u1ea1ch / NDC ch\u00ednh x\u00e1c, ho\u1eb7c c\u00f3 b\u1ea3n ghi FDA / DailyMed ch\u00ednh th\u1ee9c.",
        "cred_med_desc": "Kh\u1edbp m\u1ed9t ph\u1ea7n qua OCR m\u1edd v\u1edbi tham chi\u1ebfu Wikipedia ho\u1eb7c FDA.",
        "cred_ext_desc": "Kh\u00f4ng kh\u1edbp c\u01a1 s\u1edf d\u1eef li\u1ec7u n\u1ed9i b\u1ed9. Ch\u1ec9 t\u00ecm th\u1ea5y tham chi\u1ebfu b\u00ean ngo\u00e0i cho v\u0103n b\u1ea3n OCR. H\u00e3y ki\u1ec3m tra k\u1ef9 bao b\u00ec.",
        "cred_vn_desc": "Ph\u00e1t hi\u1ec7n \u0111\u1ecbnh d\u1ea1ng m\u00e3 \u0111\u0103ng k\u00fd trong v\u0103n b\u1ea3n OCR. \u0110\u1ecbnh d\u1ea1ng \u0111\u00fang kh\u00f4ng x\u00e1c nh\u1eadn thu\u1ed1c \u0111\u00e3 \u0111\u01b0\u1ee3c \u0111\u0103ng k\u00fd.",
        "cred_exag_desc": "Ph\u00e1t hi\u1ec7n c\u1ee5m t\u1eeb qu\u1ea3ng c\u00e1o \u0111\u00e1ng ng\u1edd. H\u00e3y ki\u1ec3m tra ngu\u1ed3n ch\u00ednh th\u1ee9c tr\u01b0\u1edbc khi s\u1eed d\u1ee5ng.",
        "cred_low_desc": "Ch\u01b0a x\u00e1c minh. Ch\u1ec9 c\u00f3 v\u0103n b\u1ea3n OCR, kh\u00f4ng c\u00f3 x\u00e1c nh\u1eadn API ch\u00ednh th\u1ee9c.",
        "recall_title": "\u0110\u00c3 T\u00ccM TH\u1ea4Y TH\u00d4NG B\u00c1O THU H\u1ed2I FDA",
        "recall_firm": "C\u00f4ng ty",
        "recall_reason": "L\u00fd do",
        "recall_status": "Tr\u1ea1ng th\u00e1i",
        "recall_date": "Ng\u00e0y",
        "xcheck_title": "B\u1ea3ng \u0111\u1ed1i chi\u1ebfu: OCR vs API ch\u00ednh th\u1ee9c",
        "xcheck_field": "Tr\u01b0\u1eddng",
        "xcheck_ocr": "OCR / CSDL c\u1ee5c b\u1ed9",
        "xcheck_api": "D\u1eef li\u1ec7u API ch\u00ednh th\u1ee9c",
        "xcheck_status": "Tr\u1ea1ng th\u00e1i",
        "xcheck_drug": "T\u00ean thu\u1ed1c",
        "xcheck_ingredient": "Ho\u1ea1t ch\u1ea5t",
        "xcheck_dosage": "Li\u1ec1u d\u00f9ng",
        "xcheck_warnings": "C\u1ea3nh b\u00e1o",
        "xcheck_checklabel": "Ki\u1ec3m tra nh\u00e3n",
        "xcheck_match": "Kh\u1edbp",
        "xcheck_partial": "M\u1ed9t ph\u1ea7n",
        "xcheck_notfound": "Kh\u00f4ng t\u00ecm th\u1ea5y",
        "xcheck_available": "C\u00f3 s\u1eb5n",
        "xcheck_seefda": "Xem FDA",
        "xcheck_notverified": "Ch\u01b0a x\u00e1c minh",
        "disclaimer_title": "C\u1ea3nh b\u00e1o y t\u1ebf:",
        "guide_title": "H\u01b0\u1edbng d\u1eabn: 4 b\u01b0\u1edbc nh\u1eadn bi\u1ebft thu\u1ed1c gi\u1ea3 / ch\u01b0a \u0111\u01b0\u1ee3c ki\u1ec3m duy\u1ec7t",
        "guide_body": """
**B\u01b0\u1edbc 1 - Ki\u1ec3m tra m\u00e3 \u0111\u0103ng k\u00fd**
- `VD-XXXXX-XX`: Thu\u1ed1c s\u1ea3n xu\u1ea5t trong n\u01b0\u1edbc
- `VS-XXXXX-XX`: Thu\u1ed1c \u0111\u00f4ng y / th\u1ea3o d\u01b0\u1ee3c
- `GC-XXXXX-XX`: Thu\u1ed1c nh\u1eadp kh\u1ea9u (gi\u1ea5y ph\u00e9p)
- `VN-XXXXX-XX`: Thu\u1ed1c nh\u1eadp kh\u1ea9u \u0111\u00e3 \u0111\u0103ng k\u00fd

**B\u01b0\u1edbc 2 - X\u00e1c minh ngu\u1ed3n g\u1ed1c m\u00e3 v\u1ea1ch**
- **893** = Vi\u1ec7t Nam | **000-019** = M\u1ef9 | **400-440** = \u0110\u1ee9c | **690-699** = Trung Qu\u1ed1c

**B\u01b0\u1edbc 3 - C\u1ea3nh gi\u00e1c v\u1edbi c\u00e1c tuy\u00ean b\u1ed1 ph\u00f3ng \u0111\u1ea1i**
- "Th\u1ea7n d\u01b0\u1ee3c", "ch\u1eefa kh\u1ecfi 100%", "kh\u00f4ng t\u00e1c d\u1ee5ng ph\u1ee5"

**B\u01b0\u1edbc 4 - \u0110\u1ed1i chi\u1ebfu v\u1edbi ngu\u1ed3n ch\u00ednh th\u1ee9c**
- **OpenFDA**: [api.fda.gov](https://api.fda.gov) | **DailyMed**: [dailymed.nlm.nih.gov](https://dailymed.nlm.nih.gov)
        """,
        "disclaimer_body": "T\u1ea5t c\u1ea3 th\u00f4ng tin y t\u1ebf v\u00e0 k\u1ebft qu\u1ea3 x\u00e1c minh tr\u00ean \u1ee9ng d\u1ee5ng n\u00e0y ch\u1ec9 mang t\u00ednh ch\u1ea5t tham kh\u1ea3o v\u00e0 kh\u00f4ng th\u1ec3 thay th\u1ebf cho ch\u1ea9n \u0111o\u00e1n ho\u1eb7c \u0111i\u1ec1u tr\u1ecb c\u1ee7a b\u00e1c s\u0129 chuy\u00ean khoa. Khi \u0111\u01b0a ra c\u00e1c quy\u1ebft \u0111\u1ecbnh y t\u1ebf nh\u01b0 ch\u1ea9n \u0111o\u00e1n b\u1ec7nh ho\u1eb7c d\u00f9ng thu\u1ed1c, h\u00e3y ch\u1eafc ch\u1eafn tham kh\u1ea3o \u00fd ki\u1ebfn b\u00e1c s\u0129.",
        "sdk_title": "\u0110\u00e3 ph\u00e1t hi\u1ec7n \u0111\u1ecbnh d\u1ea1ng m\u00e3 \u0111\u0103ng k\u00fd",
        "sdk_body": "V\u0103n b\u1ea3n OCR c\u00f3 \u0111\u1ecbnh d\u1ea1ng m\u00e3 S\u0110K: {codes}. K\u1ebft qu\u1ea3 n\u00e0y ch\u1ec9 ki\u1ec3m tra \u0111\u1ecbnh d\u1ea1ng m\u00e3. K\u1ebft qu\u1ea3 n\u00e0y kh\u00f4ng ch\u1ee9ng minh m\u00e3 l\u00e0 th\u1eadt ho\u1eb7c s\u1ea3n ph\u1ea9m \u0111\u00e3 \u0111\u01b0\u1ee3c \u0111\u0103ng k\u00fd. H\u00e3y tra c\u1ee9u m\u00e3 tr\u00ean trang c\u1ee7a C\u1ee5c Qu\u1ea3n l\u00fd D\u01b0\u1ee3c (dugiac.com.vn) tr\u01b0\u1edbc khi tin s\u1ea3n ph\u1ea9m.",
        "sdk_link": "M\u1edf trang tra c\u1ee9u c\u1ee7a C\u1ee5c Qu\u1ea3n l\u00fd D\u01b0\u1ee3c (dugiac.com.vn)",
    },
}


SUSPICIOUS_PATTERNS = [
    "100% cure", "miracle", "thần dược", "đặc trị", "no side effect",
    "guaranteed", "instant cure", "chữa khỏi", "đặc hiệu", "bí quyết",
    "không cần đơn", "cải thiện ngay", "thần kỳ", "bách bệnh",
    "không tác dụng phụ"
]

_VN_SDK_PATTERN = re.compile(
    r'\b(?:VD|VS|GC|VN)-\d{5}-\d{2}\b',
    re.IGNORECASE
)


def extract_vietnam_registration_code(text: str) -> list:
    """Extract full SĐK registration codes (for example VD-12345-67) from text."""
    if not text:
        return []
    return [m.group(0) for m in _VN_SDK_PATTERN.finditer(text)]


def _fold_text(text) -> str:
    """Lowercase text and remove accents so OCR text without diacritics still matches."""
    text = str(text or "").replace("\u0111", "d").replace("\u0110", "D")
    text = unicodedata.normalize("NFD", text)
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Mn")
    return text.lower()


def run_claim_audit(text: str) -> list:
    if not text:
        return []
    text_folded = _fold_text(text)
    return [p for p in SUSPICIOUS_PATTERNS if _fold_text(p) in text_folded]


def get_credibility_score(match_type, external_data, lang="en", ocr_text="", barcodes=None):
    s = MIL_STRINGS[lang]
    has_fda = bool(external_data and (external_data.get("openfda") or external_data.get("dailymed")))
    has_wiki = bool(external_data and (external_data.get("wikipedia") or external_data.get("wikipedia_en")))
    vn_codes = extract_vietnam_registration_code(ocr_text or "")
    has_suspicious = bool(run_claim_audit(ocr_text or ""))

    # A registration code format in OCR text is a format check only.
    # It does not confirm that the code is real or that the product is registered.
    if vn_codes:
        return s["cred_vn_label"], "#9A5B06", "!", s["cred_vn_desc"]
    if has_suspicious and not has_fda:
        return s["cred_exag_label"], "#B42318", "!", s["cred_exag_desc"]
    if match_type in ("BARCODE", "NDC_MATCH"):
        return s["cred_high"], "#0E7C5A", "OK", s["cred_high_desc"]
    if match_type in ("FUZZY_OCR", "RXNORM_MATCH") and has_fda:
        return s["cred_high"], "#0E7C5A", "OK", s["cred_high_desc"]
    if match_type in ("FUZZY_OCR", "RXNORM_MATCH") and has_wiki:
        return s["cred_med"], "#9A5B06", "!", s["cred_med_desc"]
    if match_type == "RXNORM_MATCH":
        return s["cred_med"], "#9A5B06", "!", s["cred_med_desc"]
    if has_fda or has_wiki:
        # No local record matched. External data came from OCR text only.
        return s["cred_med"], "#9A5B06", "!", s["cred_ext_desc"]
    return s["cred_low"], "#B42318", "?", s["cred_low_desc"]


def render_credibility_badge(match_type, external_data, lang="en", ocr_text="", barcodes=None):
    s = MIL_STRINGS[lang]
    label, color, symbol, desc = get_credibility_score(
        match_type, external_data, lang, ocr_text=ocr_text, barcodes=barcodes
    )
    cls = {
        "#0E7C5A": "status-ok",
        "#9A5B06": "status-caution",
        "#B42318": "status-danger",
    }.get(color, "status-neutral")
    html = (
        '<div class="status-row">'
        f'<span class="status-pill {cls}">'
        f'<span class="status-symbol">{esc(symbol)}</span> '
        f'{esc(s["cred_label"])}: {esc(label)}</span>'
        f'<span class="status-desc">{esc(desc)}</span>'
        '</div>'
    )
    render_html_safely(html)


@st.cache_data(ttl=3600)
def check_fda_recall(keyword: str):
    if not keyword or len(keyword.strip()) < 3:
        return None
    kw = keyword.strip().replace('"', '')
    url = f"https://api.fda.gov/drug/enforcement.json?search=product_description:{kw}&limit=1"
    try:
        r = requests.get(url, timeout=4)
        if r.status_code == 200:
            results = r.json().get("results", [])
            if results:
                rec = results[0]
                return {
                    "recall_number": clean_external_text(rec.get("recall_number", "N/A"), 80),
                    "reason": clean_external_text(rec.get("reason_for_recall", "N/A"), 400),
                    "status": clean_external_text(rec.get("status", "N/A"), 80),
                    "date": clean_external_text(rec.get("recall_initiation_date", "N/A"), 40),
                    "firm": clean_external_text(rec.get("recalling_firm", "N/A"), 200),
                }
    except Exception:
        pass
    return None


def render_recall_alert(keyword: str, lang="en"):
    if not keyword:
        return
    s = MIL_STRINGS[lang]
    recall = check_fda_recall(keyword)
    if recall:
        st.warning(
            f"{s['recall_title']} — Recall #{recall['recall_number']}  \n"
            f"**{s['recall_firm']}**: {recall['firm']}  \n"
            f"**{s['recall_reason']}**: {recall['reason']}  \n"
            f"**{s['recall_status']}**: {recall['status']} | **{s['recall_date']}**: {recall['date']}"
        )


def render_cross_check_table(matched_med, ocr_text, external_data, lang="en"):
    s = MIL_STRINGS[lang]
    openfda = external_data.get("openfda") if external_data else None
    ocr_snip = (ocr_text[:60] + "...") if ocr_text and len(ocr_text) > 60 else (ocr_text or "—")

    def short(value):
        text = str(value or "—")
        return text if len(text) <= 80 else text[:80].rstrip() + "…"

    fields = [
        (s["xcheck_drug"],
         ocr_snip,
         openfda.get("brand_name", "—") if openfda else "—",
         matched_med.get("drug_name", "—") if matched_med else "—"),
        (s["xcheck_ingredient"],
         matched_med.get("active_ingredient", "—") if matched_med else "—",
         short(openfda.get("active_ingredient", "—")) if openfda else "—",
         s["xcheck_match"] if matched_med and openfda else (s["xcheck_partial"] if matched_med or openfda else s["xcheck_notfound"])),
        (s["xcheck_dosage"],
         matched_med.get("dosage", "—") if matched_med else "—",
         short(openfda.get("dosage", "—")) if openfda else "—",
         s["xcheck_available"] if matched_med or openfda else s["xcheck_notfound"]),
        (s["xcheck_warnings"],
         s["xcheck_checklabel"] if matched_med else "—",
         short(openfda.get("warnings", "—")) if openfda else "—",
         s["xcheck_seefda"] if openfda else s["xcheck_notverified"]),
    ]
    table_rows = [
        {s["xcheck_field"]: f, s["xcheck_ocr"]: o, s["xcheck_api"]: a, s["xcheck_status"]: st_}
        for f, o, a, st_ in fields
    ]
    with st.expander(s["xcheck_title"], expanded=False):
        st.dataframe(pd.DataFrame(table_rows), use_container_width=True, hide_index=True)


def render_mil_guide(lang="en"):
    s = MIL_STRINGS[lang]
    with st.expander(s["guide_title"], expanded=False):
        st.markdown(s["guide_body"])


def render_disclaimer_banner(lang="en"):
    s = MIL_STRINGS[lang]
    render_html_safely(f"""
    <div class="disclaimer-banner">
        <div class="disclaimer-text">
            <strong>{esc(s['disclaimer_title'])}</strong> {esc(s['disclaimer_body'])}
        </div>
    </div>
    """)


# ==========================================
# RESOURCE & DATA LOADERS
# ==========================================

def standardize_dataframe(df: pd.DataFrame) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame(columns=REQUIRED_COLUMNS)

    df.columns = [str(c).strip().lower() for c in df.columns]

    for col in REQUIRED_COLUMNS:
        if col not in df.columns:
            df[col] = ""

    string_cols = ["barcode", "drug_name", "active_ingredient", "dosage", "uses", "contraindications"]
    for col in string_cols:
        df[col] = df[col].fillna("").astype(str).str.strip()

    def parse_keywords(val):
        if isinstance(val, list):
            return [str(k).strip() for k in val if str(k).strip()]
        if isinstance(val, str) and val.strip():
            v_str = val.strip()
            if v_str.startswith("[") and v_str.endswith("]"):
                try:
                    parsed = json.loads(v_str.replace("'", '"'))
                    if isinstance(parsed, list):
                        return [str(k).strip() for k in parsed]
                except Exception:
                    pass
            return [k.strip() for k in v_str.split(",") if k.strip()]
        return []

    df["keywords"] = df["keywords"].apply(parse_keywords)
    return df[REQUIRED_COLUMNS]


def _get_db_backend() -> str:
    """Return the local database backend from MEDGUARD_DB_BACKEND.

    Allowed values are 'json' (default) and 'sqlite'. Any other value is
    logged and treated as 'json'.
    """
    raw = os.environ.get("MEDGUARD_DB_BACKEND")
    if raw is None or not raw.strip():
        return "json"
    value = raw.strip().lower()
    if value in ("json", "sqlite"):
        return value
    logger.warning("Unknown MEDGUARD_DB_BACKEND value %r. Using 'json'.", raw)
    return "json"


def _get_sqlite_db_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "medguard.db")


def _sqlite_cache_token(db_path: str) -> str:
    """Return a cache key part for the SQLite database files.

    The token covers medguard.db and its WAL/SHM side files. A database update
    changes the token, so the cached data is not reused.
    """
    parts = []
    for suffix in ("", "-wal", "-shm"):
        path = db_path + suffix
        try:
            info = os.stat(path)
            parts.append(f"{suffix or 'db'}:{info.st_mtime_ns}:{info.st_size}")
        except OSError:
            parts.append(f"{suffix or 'db'}:missing")
    return "|".join(parts)


def _json_cache_token(json_path: str) -> str:
    """Return a cache key part for database.json.

    A file update changes the token, so Streamlit does not reuse stale JSON.
    """
    try:
        info = os.stat(json_path)
        return f"json:{info.st_mtime_ns}:{info.st_size}"
    except OSError:
        return "json:missing"


def _load_local_sqlite(dataframe_path: str):
    """Read medguard.db through MedicineRepository and return (df, message)."""
    if not os.path.exists(dataframe_path):
        raise FileNotFoundError(f"SQLite database missing at {dataframe_path}")
    from db.repository import MedicineRepository

    repo = MedicineRepository(db_path=dataframe_path)
    try:
        df = repo.to_legacy_dataframe()
    finally:
        repo.close()
    return df, f"Loaded successfully from local SQLite database {os.path.basename(dataframe_path)}"


@st.cache_data(ttl=3600)
def _load_medicine_database_cached(source_url: str, db_backend: str, sqlite_token: str, json_token: str = ""):
    df = None
    source_name = "Local File"
    status_msg = "Loaded successfully from local database.json"
    is_fallback = False

    if source_url and source_url.strip():
        url = source_url.strip()
        try:
            if "docs.google.com/spreadsheets" in url:
                if "/export" not in url:
                    url = url.split("/edit")[0] + "/export?format=csv" if "/edit" in url else url.rstrip("/") + "/export?format=csv"

            if "csv" in url.lower() or "export?format=csv" in url.lower():
                response = requests.get(url, timeout=10)
                response.raise_for_status()
                df = pd.read_csv(io.StringIO(response.text))
                source_name = "Remote CSV / Google Sheets"
                status_msg = "Successfully fetched live data from remote CSV."
            else:
                response = requests.get(url, timeout=10)
                response.raise_for_status()
                json_data = response.json()
                
                records = json_data.get("medicines", []) if isinstance(json_data, dict) else json_data
                if not isinstance(records, list):
                    raise ValueError("JSON payload must be a list of objects or contain 'medicines' array.")
                
                df = pd.DataFrame(records)
                source_name = "Remote JSON API"
                status_msg = "Successfully fetched live data from remote JSON API."

        except Exception as e:
            is_fallback = True
            source_name = "Local Fallback"
            local_name = "medguard.db" if db_backend == "sqlite" else "database.json"
            status_msg = f"⚠️ Remote fetch failed ({str(e)}). Falling back to local {local_name}."
            df = None

    if df is None or df.empty:
        db_path = os.path.join(os.path.dirname(__file__), "database.json")
        loaded_local = False
        if db_backend == "sqlite":
            sqlite_path = _get_sqlite_db_path()
            try:
                df, local_msg = _load_local_sqlite(sqlite_path)
                loaded_local = True
                if not is_fallback:
                    source_name = "Local SQLite"
                    status_msg = local_msg
            except Exception as e:
                logger.error(
                    "SQLite backend failed for %s (%s). Falling back to database.json.",
                    sqlite_path, e,
                )
                df = None
                if is_fallback:
                    status_msg = f"{status_msg} Local SQLite also failed ({e}). Using local database.json."
                else:
                    source_name = "Local JSON Fallback"
                    status_msg = f"⚠️ SQLite read failed ({e}). Fell back to local database.json."
        if not loaded_local:
            if os.path.exists(db_path):
                try:
                    with open(db_path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                        records = data.get("medicines", [])
                        df = pd.DataFrame(records)
                    if not is_fallback and db_backend == "json":
                        status_msg = "Loaded successfully from local database.json"
                except Exception as e:
                    df = pd.DataFrame(columns=REQUIRED_COLUMNS)
                    status_msg = f"❌ Error reading local database.json: {e}"
            else:
                df = pd.DataFrame(columns=REQUIRED_COLUMNS)
                status_msg = f"❌ Local database.json missing at {db_path}"

    df = standardize_dataframe(df)
    return df, source_name, status_msg, is_fallback


def load_medicine_database(source_url: str = None):
    """Load the medicine database from the configured local backend.

    MEDGUARD_DB_BACKEND defaults to 'json' (database.json). Set it to 'sqlite'
    to read medguard.db. A remote URL is still used first when it is set.
    """
    db_backend = _get_db_backend()
    sqlite_token = ""
    json_token = ""
    if db_backend == "sqlite":
        sqlite_token = _sqlite_cache_token(_get_sqlite_db_path())
    else:
        json_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "database.json")
        json_token = _json_cache_token(json_path)
    return _load_medicine_database_cached(source_url, db_backend, sqlite_token, json_token)


def _log_db_pipeline_diagnostics(database_df, db_backend):
    """Log a runtime diagnostic of the SQLite-to-matching pipeline.

    Runs immediately after the database is loaded so the actual database path,
    repository counts and matching inputs are visible in the application log.
    """
    try:
        if db_backend == "sqlite":
            db_path = _get_sqlite_db_path()
            from db.repository import MedicineRepository
            _repo = MedicineRepository(db_path=db_path)
            try:
                total_products = len(_repo._product_ids())
                try:
                    all_products = total_products
                except Exception:
                    all_products = len(database_df) if database_df is not None else 0
            finally:
                _repo.close()
        else:
            db_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "database.json")
            total_products = len(database_df) if database_df is not None else 0

        df = database_df if database_df is not None else pd.DataFrame()
        rows = len(df)
        non_empty_names = 0
        non_empty_ingredients = 0
        non_empty_keywords = 0
        searchable_barcodes = 0
        if not df.empty:
            if "drug_name" in df.columns:
                non_empty_names = int((df["drug_name"].astype(str).str.strip() != "").sum())
            if "active_ingredient" in df.columns:
                non_empty_ingredients = int((df["active_ingredient"].astype(str).str.strip() != "").sum())
            if "keywords" in df.columns:
                non_empty_keywords = int(df["keywords"].apply(lambda v: isinstance(v, list) and len(v) > 0).sum())
            if "barcode" in df.columns:
                searchable_barcodes = int((df["barcode"].astype(str).str.strip() != "").sum())

        excluded = max(0, total_products - rows)

        print("=== MedGuard DB pipeline diagnostic ===", flush=True)
        logger.info("=== MedGuard DB pipeline diagnostic ===")
        _diag_lines = [
            "1. Actual SQLite/DB path: " + str(db_path),
            "2. Total products returned by MedicineRepository: " + str(total_products),
            "3. Total rows in legacy DataFrame: " + str(rows),
            "4. Non-empty drug_name values: " + str(non_empty_names),
            "5. Non-empty active_ingredient values: " + str(non_empty_ingredients),
            "6. Non-empty keywords lists: " + str(non_empty_keywords),
            "7. Searchable barcode records: " + str(searchable_barcodes),
            "8. Products excluded by verification-status filtering: " + str(excluded),
        ]
        for _line in _diag_lines:
            print(_line, flush=True)
            logger.info(_line)
        print("=== end diagnostic ===", flush=True)
        logger.info("=== end diagnostic ===")
    except Exception as exc:
        logger.warning("DB pipeline diagnostic failed: %s", exc)


@st.cache_resource
def get_ocr_reader():
    if EASYOCR_AVAILABLE:
        try:
            return easyocr.Reader(['en'], gpu=False)
        except Exception as e:
            st.error(f"Failed to initialize EasyOCR: {e}")
            return None
    return None


# ==========================================
# OPENCV BARCODE & OCR DETECTION
# ==========================================

def _split_barcode_result(res):
    """Return (decoded_info, decoded_type, points) from OpenCV detectAndDecode.

    OpenCV versions return either 4 values (ok, info, type, points) or 3 values
    in different orders, so identify each value by its data shape.
    """
    if not isinstance(res, (tuple, list)):
        return None, None, None
    if len(res) == 4:
        _ok, decoded_info, decoded_type, points = res
        return decoded_info, decoded_type, points
    decoded_info = None
    decoded_type = None
    points = None
    for val in res:
        if val is None:
            continue
        if isinstance(val, np.ndarray):
            if val.ndim >= 2:
                points = val
            elif val.size == 0:
                continue
            else:
                val = val.tolist()
        if isinstance(val, str):
            if decoded_info is None:
                decoded_info = val
            elif decoded_type is None and val:
                decoded_type = val
        elif isinstance(val, (list, tuple)):
            if len(val) == 0:
                continue
            if all(isinstance(x, str) for x in val):
                if decoded_info is None:
                    decoded_info = val
                elif decoded_type is None:
                    decoded_type = val
    return decoded_info, decoded_type, points


def scan_barcode(image: Image.Image):
    img_np = np.array(image.convert('RGB'))
    gray = cv2.cvtColor(img_np, cv2.COLOR_RGB2GRAY)

    barcodes_found = []
    draw_img = image.convert('RGB').copy()
    draw = ImageDraw.Draw(draw_img)

    def add_detection(info_str, b_type, pts_curr):
        pts_list = [(int(p[0]), int(p[1])) for p in pts_curr]
        if len(pts_list) < 2:
            return None
        draw.line(pts_list + [pts_list[0]], fill='#0E7C5A', width=3)
        xs = [p[0] for p in pts_list]
        ys = [p[1] for p in pts_list]
        rect = [min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)]
        barcodes_found.append({'data': info_str, 'type': b_type, 'rect': rect})
        return rect

    if hasattr(cv2, "barcode") and hasattr(cv2.barcode, "BarcodeDetector"):
        try:
            barcode_detector = cv2.barcode.BarcodeDetector()
            # The OpenCV barcode engine is sensitive to bar size. Try a few
            # image scales so phone photos and small images both decode.
            res = None
            pts_scale = 1.0
            img_h, img_w = gray.shape[:2]
            for scale in (1.0, 0.75, 0.5, 0.35, 0.25, 1.5):
                if scale == 1.0:
                    trial_gray = gray
                else:
                    nw, nh = int(img_w * scale), int(img_h * scale)
                    if nw < 80 or nh < 80:
                        continue
                    interp = cv2.INTER_AREA if scale < 1 else cv2.INTER_CUBIC
                    trial_gray = cv2.resize(gray, (nw, nh), interpolation=interp)
                trial_res = barcode_detector.detectAndDecode(trial_gray)
                trial_info, _, _ = _split_barcode_result(trial_res)
                if isinstance(trial_info, str):
                    trial_codes = [trial_info]
                elif isinstance(trial_info, (list, tuple)):
                    trial_codes = list(trial_info)
                else:
                    trial_codes = []
                if any(str(x).strip() for x in trial_codes):
                    res = trial_res
                    pts_scale = scale
                    break

            if res is not None:
                decoded_info, decoded_type, points = _split_barcode_result(res)
                if isinstance(decoded_info, str):
                    decoded_info = [decoded_info]
                if not decoded_info:
                    decoded_info = []
                if decoded_type is None:
                    decoded_type = []
                elif isinstance(decoded_type, str):
                    decoded_type = [decoded_type]
                else:
                    decoded_type = [str(t) for t in decoded_type]

                for i, info in enumerate(decoded_info):
                    info_str = str(info).strip()
                    if not info_str:
                        continue
                    b_type = str(decoded_type[i]) if i < len(decoded_type) and decoded_type[i] else "BARCODE"
                    pts_curr = None
                    if points is not None:
                        try:
                            if i < len(points):
                                pts_curr = points[i]
                        except Exception:
                            pts_curr = points if len(decoded_info) == 1 else None
                    if pts_curr is not None:
                        pts_curr = np.asarray(pts_curr, dtype=float) / pts_scale
                        add_detection(info_str, b_type, pts_curr)
                    else:
                        barcodes_found.append({'data': info_str, 'type': b_type, 'rect': None})
        except Exception:
            pass

    if hasattr(cv2, "QRCodeDetector"):
        try:
            qr_detector = cv2.QRCodeDetector()
            retval, decoded_info, points, _ = qr_detector.detectAndDecodeMulti(gray)
            if retval and decoded_info:
                for i, info in enumerate(decoded_info):
                    info_str = str(info).strip()
                    if info_str and not any(b['data'] == info_str for b in barcodes_found):
                        pts_curr = points[i] if (points is not None and i < len(points)) else None
                        if pts_curr is not None:
                            add_detection(info_str, "QRCODE", pts_curr)
                        else:
                            barcodes_found.append({'data': info_str, 'type': 'QRCODE', 'rect': None})
        except Exception:
            try:
                info_str, points, _ = qr_detector.detectAndDecode(gray)
                if info_str and info_str.strip():
                    info_clean = info_str.strip()
                    if not any(b['data'] == info_clean for b in barcodes_found):
                        if points is not None:
                            pts_curr = points[0] if getattr(points, "ndim", 2) == 3 else points
                            add_detection(info_clean, "QRCODE", pts_curr)
                        else:
                            barcodes_found.append({'data': info_clean, 'type': 'QRCODE', 'rect': None})
            except Exception:
                pass

    return barcodes_found, draw_img


def preprocess_image_for_ocr(image: Image.Image) -> np.ndarray:
    img_np = np.array(image.convert('RGB'))
    gray = cv2.cvtColor(img_np, cv2.COLOR_RGB2GRAY)

    clahe = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8))
    contrasted = clahe.apply(gray)
    denoised = cv2.fastNlMeansDenoising(contrasted, h=10)
    sharpen_kernel = np.array([[0, -1, 0], [-1, 5, -1], [0, -1, 0]])
    sharpened = cv2.filter2D(denoised, -1, sharpen_kernel)

    return cv2.cvtColor(sharpened, cv2.COLOR_GRAY2RGB)


def scan_ocr_text(image: Image.Image):
    reader = get_ocr_reader()
    if not reader:
        return "", [], image

    img_np = np.array(image.convert('RGB'))

    def run_ocr(np_img):
        raw_results = reader.readtext(np_img)
        good = [r for r in raw_results if r[2] > 0.2]
        return raw_results, good

    results, good_results = run_ocr(img_np)

    if len(good_results) < 2:
        try:
            enhanced_np = preprocess_image_for_ocr(image)
            enhanced_results, enhanced_good = run_ocr(enhanced_np)
            if len(enhanced_good) > len(good_results):
                results, good_results = enhanced_results, enhanced_good
        except Exception:
            pass

    extracted_tokens = []
    draw_img = image.convert('RGB').copy()
    draw = ImageDraw.Draw(draw_img)
    
    for bbox, text, prob in results:
        if prob > 0.2:
            extracted_tokens.append(text)
            pts = [(int(p[0]), int(p[1])) for p in bbox]
            pts.append(pts[0])
            draw.line(pts, fill='#0284C7', width=2)
            
    raw_text_combined = " ".join(extracted_tokens)
    return raw_text_combined, results, draw_img


# ==========================================
# DATABASE MATCHING ENGINE
# ==========================================

# Words on a package that describe a drug class, not one specific medicine.
_WEAK_MATCH_KEYWORDS = {
    "antibiotic", "anti-inflammatory", "antihistamine", "allergy",
    "antacid", "ppi", "caffeine",
}

# Label words (English and Vietnamese, without accents) that are not a drug name
# and must not be used as a fallback API search term.
_LABEL_NOISE_WORDS = {
    "tablet", "tablets", "capsule", "capsules", "relief", "allergy", "allergies",
    "extra", "express", "medicine", "medicines", "drug", "drugs", "pain", "fever",
    "oral", "film", "coated", "solution", "syrup", "cream", "gel", "drops",
    "daily", "fast", "plus", "max", "strong", "regular", "adult", "adults",
    "child", "children", "childrens", "night", "day", "cold", "flu", "cough",
    "treat", "treatment", "uses", "relieves", "temporary", "minor", "aches",
    "pains", "effervescent", "flavour", "flavor", "orange", "lemon", "sugar",
    "free", "product", "products", "test", "with", "from", "this",
    "vitamin", "vitamins", "multivitamin", "multivitamins", "supplement",
    "supplements", "mineral", "minerals", "herbal", "natural", "organic",
    "dietary",
    "than", "duoc", "khong", "benh", "chua", "khoi", "tac", "dung", "phu",
    "bach", "thuoc", "giam", "dau", "sot", "hop", "vien", "nen", "thang",
    "chai", "ong", "goi", "mieng", "boi", "uong", "truoc", "bao", "quan",
    "tranh", "anh", "sang", "nguoi", "cong", "tnhh", "xuat", "khop", "xuong",
    "dac", "hieu", "nhanh", "tuyet", "hoan", "toan", "thien", "nhien", "thao",
    "duong", "tieu", "hoa", "gan", "tim", "mau", "nao", "bung", "mat", "tai",
}


# Common label words that do not identify a medicine by themselves.
_NON_SPECIFIC_MATCH_WORDS = {
    "tablet", "tablets", "capsule", "capsules", "relief", "allergy",
    "allergies", "extra", "express", "medicine", "medicines", "drug", "drugs",
    "pain", "fever", "oral", "film", "coated", "solution", "syrup", "cream",
    "gel", "drop", "drops", "daily", "fast", "plus", "max", "strong", "regular",
    "adult", "adults", "child", "children", "childrens", "night", "day", "cold",
    "flu", "cough", "antihistamine", "antibiotic", "antacid", "ppi", "nsaid",
    "caffeine", "hydrate", "hydrochloride", "dihydrochloride", "treat",
    "treatment", "use", "uses", "relieves", "temporary", "minor", "aches",
    "pains", "mg", "mcg", "ml",
}


def _has_specific_token(candidate_text: str, ocr_text: str) -> bool:
    """True when a distinctive drug word from candidate_text is in the OCR text."""
    ocr_tokens = re.findall(r"[a-z]+", str(ocr_text or "").lower())
    if not ocr_tokens:
        return False
    for tok in re.findall(r"[a-z]+", str(candidate_text or "").lower()):
        if len(tok) < 5 or tok in _NON_SPECIFIC_MATCH_WORDS:
            continue
        if tok in ocr_tokens:
            return True
        if any(abs(len(ot) - len(tok)) <= 2 and fuzz.ratio(tok, ot) >= 86 for ot in ocr_tokens):
            return True
    return False


def pick_lookup_term(ocr_text: str) -> str:
    """Pick the most drug-like word from OCR text for a fallback API search."""
    for word in re.findall(r"[A-Za-z]+", str(ocr_text or "")):
        if len(word) >= 4 and _fold_text(word) not in _LABEL_NOISE_WORDS:
            return word
    return ""


def _keyword_score(kw_clean: str, clean_ocr: str) -> int:
    if not kw_clean or kw_clean in _WEAK_MATCH_KEYWORDS or len(kw_clean) < 3:
        return 0
    if re.search(rf"\b{re.escape(kw_clean)}\b", clean_ocr):
        return 100
    if _has_specific_token(kw_clean, clean_ocr):
        return max(
            fuzz.token_set_ratio(kw_clean, clean_ocr),
            fuzz.partial_ratio(kw_clean, clean_ocr),
        )
    return 0


def match_medicine(barcodes: list, ocr_text: str, database_df: pd.DataFrame, fuzzy_threshold: int = 65):
    if database_df is None or database_df.empty:
        return None, None, 0, "Medical Database is empty."

    for b in barcodes:
        code_str = str(b['data']).strip()
        if not code_str:
            continue
        code_digits = "".join(ch for ch in code_str if ch.isdigit())
        if code_digits and not code_digits.strip("0"):
            # All-zero codes are not valid product barcodes.
            continue
        matched_rows = database_df[database_df['barcode'].astype(str).str.strip() == code_str]
        if matched_rows.empty:
            code_digits = "".join(ch for ch in code_str if ch.isdigit())
            if len(code_digits) >= 8:
                matched_rows = database_df[
                    database_df['barcode'].astype(str).str.replace(r"\D", "", regex=True) == code_digits
                ]
        if not matched_rows.empty:
            med_dict = matched_rows.iloc[0].to_dict()
            return med_dict, "BARCODE", 100, f"Exact Barcode Match ({b['type']}: {code_str})"

    if not str(ocr_text or "").strip():
        return None, None, 0, "No Barcode matched and OCR text was empty or fuzzy engine unavailable."

    # Phase F4: ingredient matches are candidates only. Product identity needs
    # product-name evidence plus compatible composition and strengths.
    from db.matching import find_ocr_match

    result = find_ocr_match(database_df.to_dict("records"), ocr_text, fuzzy_threshold=fuzzy_threshold)
    if result["match"] is not None:
        return result["match"], result["match_type"], result["confidence"], result["reason"]
    match_type = result["match_type"]
    confidence = result["confidence"] if match_type in ("INGREDIENT_ONLY", "UNCERTAIN") else 0
    return None, match_type, confidence, result["reason"]


def get_medicine_candidates(ocr_text: str, database_df: pd.DataFrame) -> list:
    """Return ranked candidate products for OCR text without confirming identity."""
    if database_df is None or database_df.empty or not str(ocr_text or "").strip():
        return []
    from db.matching import find_ocr_match

    return find_ocr_match(database_df.to_dict("records"), ocr_text)["candidates"]


def match_medicine_extended(barcodes: list, ocr_text: str, database_df: pd.DataFrame, fuzzy_threshold: int = 65):
    med, mtype, conf, reason = match_medicine(barcodes, ocr_text, database_df, fuzzy_threshold)
    if med:
        return med, mtype, conf, reason

    for b in barcodes:
        code_str = str(b.get('data', '')).strip()
        digits = "".join(ch for ch in code_str if ch.isdigit())
        # Only NDC-shaped codes (10 or 11 digits) can be NDCs. Retail EAN/UPC
        # codes must never be sent to the NDC Directory.
        if len(digits) not in (10, 11):
            continue
        ndc_med = lookup_ndc_by_barcode(b['data'])
        if ndc_med:
            return ndc_med, "NDC_MATCH", 90, f"FDA NDC Directory Match (Barcode: {b['data']})"

    if ocr_text and ocr_text.strip():
        # Build a small query from extracted fields, never the full OCR paragraph.
        from ingestion.search import build_search_query

        fields = build_search_query(ocr_text)
        terms = [item["canonical"] for item in fields.get("ingredients", [])]
        if not terms:
            words = [w for w in ocr_text.split() if len(w) >= 4 and w.isalpha()]
            words = [w for w in words if _fold_text(w) not in _LABEL_NOISE_WORDS]
            terms = words[:5]
        for w in terms[:5]:
            approx = lookup_rxnorm_approximate(w)
            if approx:
                synth_med = {
                    "drug_name": approx["name"],
                    "active_ingredient": approx["name"],
                    "dosage": "Refer to official FDA label below.",
                    "uses": "Refer to official FDA label below.",
                    "contraindications": "Not available via RxNorm — see official FDA label for full contraindications.",
                    "barcode": "",
                    "keywords": [],
                }
                return (
                    synth_med, "RXNORM_MATCH", approx["score"],
                    f"RxNorm Approximate Match: OCR token '{w}' → '{approx['name']}' (RxCUI {approx['rxcui']}, Score: {approx['score']}%)"
                )

    return None, None, 0, "Product could not be verified in the local database, FDA NDC Directory, or RxNorm. This does not prove the product is counterfeit."


# ==========================================
# NEW FEATURES: X-RAY LENS, ALLERGY, DEBUNK, INTERACTIONS, VOICE
# ==========================================

# Allergy / health risk profiles
ALLERGY_PROFILES = {
    "Paracetamol (Acetaminophen) Allergy": ["paracetamol", "acetaminophen", "tylenol"],
    "NSAID / Ibuprofen Allergy": ["ibuprofen", "naproxen", "aspirin", "diclofenac", "nsaid"],
    "Penicillin / Amoxicillin Allergy": ["amoxicillin", "penicillin", "ampicillin", "amoxiclav"],
    "Sulfonamide Allergy": ["sulfamethoxazole", "trimethoprim", "sulfa"],
    "Peptic Ulcer Risk": ["ibuprofen", "aspirin", "naproxen", "diclofenac", "corticosteroid"],
    "High Blood Pressure": ["pseudoephedrine", "phenylephrine", "decongestant", "ephedrine"],
    "Pregnancy (avoid)": ["ibuprofen", "naproxen", "aspirin", "tetracycline", "retinoid", "methotrexate"],
    "Kidney Disease": ["nsaid", "ibuprofen", "naproxen", "nephrotoxic"],
    "Liver Disease": ["paracetamol", "acetaminophen", "hepatotoxic"],
}

DRUG_INTERACTION_DB = {
    ("Paracetamol", "Warfarin"): {"risk": 72, "level": "HIGH", "advice": "Paracetamol can increase anticoagulant effect of Warfarin. Monitor INR closely."},
    ("Paracetamol", "Alcohol"): {"risk": 85, "level": "HIGH", "advice": "Combined use significantly increases hepatotoxicity risk. Avoid alcohol."},
    ("Ibuprofen", "Aspirin"): {"risk": 68, "level": "MODERATE", "advice": "NSAIDs can reduce aspirin's cardioprotective effect. Consult physician."},
    ("Ibuprofen", "Warfarin"): {"risk": 78, "level": "HIGH", "advice": "Ibuprofen potentiates bleeding risk with anticoagulants. Avoid co-use."},
    ("Amoxicillin", "Warfarin"): {"risk": 55, "level": "MODERATE", "advice": "Some antibiotics may alter gut flora and affect Warfarin metabolism."},
    ("Metformin", "Alcohol"): {"risk": 60, "level": "MODERATE", "advice": "Risk of lactic acidosis. Limit alcohol while on Metformin."},
    ("Aspirin", "Warfarin"): {"risk": 90, "level": "VERY HIGH", "advice": "Extremely high bleeding risk. Avoid combination without specialist supervision."},
    ("Ciprofloxacin", "Antacid"): {"risk": 50, "level": "MODERATE", "advice": "Antacids reduce ciprofloxacin absorption. Take 2 hours apart."},
    ("Simvastatin", "Erythromycin"): {"risk": 75, "level": "HIGH", "advice": "Erythromycin increases statin blood levels, raising myopathy risk."},
    ("Clopidogrel", "Omeprazole"): {"risk": 65, "level": "MODERATE", "advice": "Omeprazole may reduce clopidogrel's antiplatelet effect. Use pantoprazole instead."},
}

COMMON_DRUGS_FOR_SIMULATOR = [
    "Paracetamol", "Ibuprofen", "Aspirin", "Amoxicillin", "Metformin",
    "Warfarin", "Alcohol", "Ciprofloxacin", "Antacid", "Simvastatin",
    "Erythromycin", "Clopidogrel", "Omeprazole", "Diclofenac", "Cetirizine",
]

DEBUNK_FEED = [
    {
        "drug_vi": "Thần Dược Xương Khớp",
        "drug_en": "\"Miracle\" Joint & Bone Cure",
        "claim_vi": "Chữa 100% bệnh xương khớp trong 7 ngày",
        "claim_en": "Cures 100% of joint and bone diseases in 7 days",
        "verdict_code": "fake",
        "color": "#DC2626",
        "reason_vi": "Không có số đăng ký VD/VS. Tuyên bố chữa khỏi 100% vi phạm luật quảng cáo dược phẩm.",
        "reason_en": "No VD/VS registration number. The '100% cure' claim violates pharmaceutical advertising law.",
        "reports": 142,
        "date": "2026-08-15",
    },
    {
        "drug_vi": "NaturePower Detox Plus",
        "drug_en": "NaturePower Detox Plus",
        "claim_vi": "Không tác dụng phụ, thải độc toàn bộ cơ thể",
        "claim_en": "No side effects, cures all toxins in body",
        "verdict_code": "unverified",
        "color": "#D97706",
        "reason_vi": "Không có mã vạch GS1. Không có đăng ký FDA. Tuyên bố 'không tác dụng phụ' bị gắn cờ nghi vấn.",
        "reason_en": "No GS1 barcode. No FDA registration. 'No side effects' claim flagged.",
        "reports": 87,
        "date": "2026-08-18",
    },
    {
        "drug_vi": "Thảo Dược Bách Bệnh",
        "drug_en": "\"Cure-All\" Herbal Remedy",
        "claim_vi": "Thần kỳ, chữa bách bệnh, không cần đơn thuốc",
        "claim_en": "Miraculous, cures all diseases, no prescription needed",
        "verdict_code": "fake",
        "color": "#DC2626",
        "reason_vi": "Cụm từ bị cấm theo Thông tư 09/2015/TT-BYT. Không tìm thấy trong cơ sở dữ liệu Bộ Y tế.",
        "reason_en": "Phrasing prohibited under Circular 09/2015/TT-BYT (Vietnam MOH). Not found in the Ministry of Health database.",
        "reports": 231,
        "date": "2026-08-20",
    },
    {
        "drug_vi": "Slim Fast Wonder Pill VN",
        "drug_en": "Slim Fast Wonder Pill VN",
        "claim_vi": "Cam kết giảm 10kg trong 2 tuần",
        "claim_en": "Guaranteed weight loss 10kg in 2 weeks",
        "verdict_code": "fake",
        "color": "#DC2626",
        "reason_vi": "Không tìm thấy sản phẩm trong cơ sở dữ liệu OpenFDA hoặc Bộ Y tế. Cam kết hiệu quả tuyệt đối là bất hợp pháp.",
        "reason_en": "Product not found in OpenFDA or MOH database. Guaranteed claims are illegal.",
        "reports": 56,
        "date": "2026-08-22",
    },
]

DEBUNK_VERDICT_LABELS = {
    "fake": {"en": "FAKE", "vi": "GI\u1ea2 M\u1ea0O"},
    "unverified": {"en": "UNVERIFIED", "vi": "CH\u01afA X\u00c1C MINH"},
}


def annotate_xray_lens(
    image: Image.Image,
    barcodes: list,
    ocr_text: str,
    ocr_results: list,
    matched_med: dict,
    allergy_profiles: list,
) -> Image.Image:
    """
    'X-Ray Lens' overlay: draws colored bounding boxes on the image.
    Green  = detected SĐK/GS1 barcode
    Red    = suspicious/fake marketing keywords
    Yellow = active ingredients matching user allergy profile
    """
    annotated = image.convert("RGB").copy()
    draw = ImageDraw.Draw(annotated, "RGBA")

    # Determine allergy-flagged ingredient keywords
    allergy_keywords = set()
    for profile in (allergy_profiles or []):
        kws = ALLERGY_PROFILES.get(profile, [])
        allergy_keywords.update(kws)

    suspicious_lower = [_fold_text(p) for p in SUSPICIOUS_PATTERNS]
    active_ing_lower = ""
    if matched_med:
        active_ing_lower = str(matched_med.get("active_ingredient", "")).lower()

    for bbox, text, prob in (ocr_results or []):
        if prob < 0.2:
            continue
        text_lower = _fold_text(text)
        pts = [(int(p[0]), int(p[1])) for p in bbox]
        x_vals = [p[0] for p in pts]
        y_vals = [p[1] for p in pts]
        x0, y0, x1, y1 = min(x_vals), min(y_vals), max(x_vals), max(y_vals)

        # Check VN SDK codes in text
        vn_codes_in_text = _VN_SDK_PATTERN.findall(text)
        # Check suspicious claims (accent-insensitive, because OCR may drop diacritics)
        is_suspicious = any(sp in text_lower for sp in suspicious_lower)
        # Check allergy match
        is_allergy = any(_fold_text(ak) in text_lower for ak in allergy_keywords) or (
            allergy_keywords and any(ak in active_ing_lower for ak in allergy_keywords)
        )

        if vn_codes_in_text:
            # Green box for VN SDK
            draw.rectangle([x0 - 3, y0 - 3, x1 + 3, y1 + 3], outline=(5, 150, 105, 255), width=4)
            draw.rectangle([x0 - 3, y0 - 3, x1 + 3, y1 + 3], fill=(5, 150, 105, 30))
        elif is_allergy:
            # Yellow box for allergy
            draw.rectangle([x0 - 3, y0 - 3, x1 + 3, y1 + 3], outline=(234, 179, 8, 255), width=4)
            draw.rectangle([x0 - 3, y0 - 3, x1 + 3, y1 + 3], fill=(234, 179, 8, 40))
        elif is_suspicious:
            # Red box for suspicious claims
            draw.rectangle([x0 - 3, y0 - 3, x1 + 3, y1 + 3], outline=(220, 38, 38, 255), width=4)
            draw.rectangle([x0 - 3, y0 - 3, x1 + 3, y1 + 3], fill=(220, 38, 38, 40))

    # Draw green boxes around barcode regions
    for b in (barcodes or []):
        if b.get("rect"):
            x, y, w, h = b["rect"]
            draw.rectangle([x - 4, y - 4, x + w + 4, y + h + 4], outline=(5, 150, 105, 255), width=5)

    return annotated


def check_allergy_risk(matched_med: dict, ocr_text: str, selected_profiles: list) -> list:
    """Returns list of (profile_name, matched_keyword) tuples for detected risks."""
    risks = []
    if not selected_profiles:
        return risks
    combined_text = ""
    if matched_med:
        combined_text += str(matched_med.get("active_ingredient", "")).lower() + " "
        combined_text += str(matched_med.get("drug_name", "")).lower() + " "
        combined_text += str(matched_med.get("contraindications", "")).lower() + " "
    combined_text += (ocr_text or "").lower()
    for profile in selected_profiles:
        keywords = ALLERGY_PROFILES.get(profile, [])
        for kw in keywords:
            if kw in combined_text:
                risks.append((profile, kw))
                break
    return risks


def _load_audit_font(size: int, bold: bool = False):
    """Load a TrueType font for the audit PNG. Fall back to the PIL default."""
    file_names = ["DejaVuSans-Bold.ttf", "DejaVuSans.ttf"] if bold else ["DejaVuSans.ttf"]
    paths = list(file_names)
    win_dir = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
    paths += [
        os.path.join(win_dir, "segoeuib.ttf" if bold else "segoeui.ttf"),
        os.path.join(win_dir, "arialbd.ttf" if bold else "arial.ttf"),
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/Library/Fonts/Arial Bold.ttf" if bold else "/Library/Fonts/Arial.ttf",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf" if bold else "/System/Library/Fonts/Supplemental/Arial.ttf",
    ]
    for path in paths:
        if os.path.isabs(path) and not os.path.exists(path):
            continue
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            continue
    try:
        return ImageFont.load_default(size=size)
    except Exception:
        return ImageFont.load_default()


def generate_debunk_card(drug_name: str, match_type, confidence, flagged_phrases: list, vn_codes: list) -> bytes:
    """Generate a downloadable PNG audit report. Uses plain text, no emoji."""
    W, H = 900, 470
    BG, TEXT, MUTED, BORDER = "#FFFFFF", "#1B2A26", "#5A6A64", "#DDE4E1"
    img = Image.new("RGB", (W, H), color=BG)
    draw = ImageDraw.Draw(img)

    f_title = _load_audit_font(22, bold=True)
    f_head = _load_audit_font(16, bold=True)
    f_body = _load_audit_font(14)
    f_small = _load_audit_font(12)

    draw.rectangle([0, 0, W, 6], fill="#0E7C5A")
    draw.text((40, 26), "MedGuard - Medicine audit report", font=f_title, fill=TEXT)
    draw.line([(40, 68), (W - 40, 68)], fill=BORDER, width=1)

    if vn_codes:
        status_text = "REGISTRATION CODE FORMAT FOUND: " + ", ".join(vn_codes)
        status_note = "Format check only. Verify the code on dugiac.com.vn."
        status_color = "#9A5B06"
    elif match_type in ("BARCODE", "NDC_MATCH"):
        status_text = f"LOCAL RECORD MATCH ({confidence}%)"
        status_note = "Matched by barcode or FDA NDC record. Check the official label."
        status_color = "#0E7C5A"
    else:
        status_text = "UNVERIFIED - NO MATCH IN LOCAL DATABASE"
        status_note = "Check official sources before you use this product."
        status_color = "#B42318"

    draw.rectangle([40, 88, W - 40, 178], fill="#F5F7F6", outline=BORDER, width=1)
    draw.rectangle([40, 88, 46, 178], fill=status_color)
    draw.text((66, 100), f"Product: {drug_name[:70]}", font=f_head, fill=TEXT)
    draw.text((66, 126), status_text, font=f_body, fill=status_color)
    draw.text((66, 152), status_note, font=f_small, fill=MUTED)

    y = 204
    draw.text((40, y), "FLAGGED PHRASES", font=f_head, fill=TEXT)
    y += 28
    if flagged_phrases:
        for ph in flagged_phrases[:5]:
            draw.text((54, y), f"- \"{ph}\"", font=f_body, fill="#B42318")
            y += 22
    else:
        draw.text((54, y), "No suspicious marketing claims detected.", font=f_body, fill="#0A5C44")

    draw.line([(40, H - 64), (W - 40, H - 64)], fill=BORDER, width=1)
    draw.text((40, H - 44), "MedGuard v2.0 - Reference only. Not for clinical use.", font=f_small, fill=MUTED)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf.read()


def generate_voice_summary(matched_med: dict, ocr_text: str, flagged: list, lang: str = "en", external_data: dict = None) -> bytes | None:
    """
    Generate a full gTTS audio summary for blind/low-vision users. Reads out
    everything a sighted user would see on screen: drug name, active
    ingredient, dosage, USES, CONTRAINDICATIONS (local DB), and official FDA
    WARNINGS/INTERACTIONS when available — not just the name and dosage.
    Returns audio bytes, or None if gTTS is unavailable or generation fails.
    """
    if not GTTS_AVAILABLE:
        return None
    try:
        drug_name = matched_med.get("drug_name", "Unknown") if matched_med else "Unknown"
        active = matched_med.get("active_ingredient", "N/A") if matched_med else "N/A"
        dosage = matched_med.get("dosage", "N/A") if matched_med else "N/A"
        uses = matched_med.get("uses", "") if matched_med else ""
        contraindications = matched_med.get("contraindications", "") if matched_med else ""

        fda = (external_data or {}).get("openfda") or {}
        fda_warnings = fda.get("warnings", "")
        fda_interactions = fda.get("interactions", "")

        if lang == "vi":
            parts = [
                f"Kết quả kiểm tra thuốc: {drug_name}.",
                f"Hoạt chất: {active}.",
                f"Liều dùng: {dosage}.",
            ]
            if uses:
                parts.append(f"Công dụng: {uses}.")
            if contraindications:
                parts.append(f"Chống chỉ định: {contraindications}.")
            if fda_warnings:
                parts.append(f"Cảnh báo từ FDA: {fda_warnings}.")
            if fda_interactions:
                parts.append(f"Tương tác thuốc: {fda_interactions}.")
            if flagged:
                parts.append(f"Cảnh báo: Phát hiện {len(flagged)} cụm từ đáng ngờ trong nhãn thuốc.")
            parts.append("Vui lòng tham khảo ý kiến bác sĩ hoặc dược sĩ trước khi sử dụng.")
            tts_lang = "vi"
        else:
            parts = [
                f"Medicine verification result: {drug_name}.",
                f"Active ingredient: {active}.",
                f"Dosage: {dosage}.",
            ]
            if uses:
                parts.append(f"Uses: {uses}.")
            if contraindications:
                parts.append(f"Contraindications: {contraindications}.")
            if fda_warnings:
                parts.append(f"FDA warnings: {fda_warnings}.")
            if fda_interactions:
                parts.append(f"Drug interactions: {fda_interactions}.")
            if flagged:
                parts.append(f"Warning: {len(flagged)} suspicious marketing claim(s) detected on the label.")
            parts.append("Please consult a pharmacist or doctor before use.")
            tts_lang = "en"

        summary = " ".join(parts)
        if len(summary) > 3000:
            cut = summary[:3000]
            last_stop = max(cut.rfind("."), cut.rfind("!"), cut.rfind("?"))
            if last_stop > 1500:
                cut = cut[: last_stop + 1]
            if lang == "vi":
                cut += " L\u01b0u \u00fd: b\u1ea3n \u0111\u1ecdc n\u00e0y \u0111\u00e3 \u0111\u01b0\u1ee3c r\u00fat g\u1ecdn. H\u00e3y \u0111\u1ecdc to\u00e0n b\u1ed9 c\u1ea3nh b\u00e1o tr\u00ean m\u00e0n h\u00ecnh."
            else:
                cut += " Note: this readout is shortened. Read the full warnings on screen."
            summary = cut

        tts = gTTS(text=summary, lang=tts_lang, slow=False)
        buf = io.BytesIO()
        tts.write_to_fp(buf)
        buf.seek(0)
        return buf.read()
    except Exception:
        return None


def render_debunk_feed(lang: str = "en"):
    """Render the community debunk feed tab, bilingual (EN/VI)."""
    title = "Community debunk feed" if lang == "en" else "B\u1ea3ng tin c\u1ed9ng \u0111\u1ed3ng v\u1ea1ch tr\u1ea7n"
    caption = (
        "Simulated sample feed of suspicious or unregistered products reported by the community."
        if lang == "en" else
        "B\u1ea3ng tin m\u1eabu m\u00f4 ph\u1ecfng v\u1ec1 c\u00e1c s\u1ea3n ph\u1ea9m \u0111\u00e1ng ng\u1edd ho\u1eb7c ch\u01b0a \u0111\u0103ng k\u00fd, do c\u1ed9ng \u0111\u1ed3ng b\u00e1o c\u00e1o."
    )
    claim_label = "Claim" if lang == "en" else "Tuy\u00ean b\u1ed1"
    reports_label = "community reports" if lang == "en" else "l\u01b0\u1ee3t b\u00e1o c\u00e1o t\u1eeb c\u1ed9ng \u0111\u1ed3ng"

    st.subheader(title)
    st.caption(caption)
    if not DEBUNK_FEED:
        st.info("No debunk reports yet.")
        return
    for item in DEBUNK_FEED:
        color = item["color"]
        drug = item["drug_en"] if lang == "en" else item["drug_vi"]
        claim = item["claim_en"] if lang == "en" else item["claim_vi"]
        reason = item["reason_en"] if lang == "en" else item["reason_vi"]
        verdict = DEBUNK_VERDICT_LABELS[item["verdict_code"]][lang]
        render_html_safely(f"""
        <div class="mg-list-item" style="border-left-color: {esc(color)};">
            <div class="mg-list-item-head">
                <span class="mg-list-title">{esc(drug)}</span>
                <span class="mg-badge" style="color: {esc(color)}; border-color: {esc(color)};">{esc(verdict)}</span>
            </div>
            <div class="mg-list-text"><strong>{esc(claim_label)}:</strong> &ldquo;{esc(claim)}&rdquo;</div>
            <div class="mg-list-text">{esc(reason)}</div>
            <div class="mg-list-meta">{esc(item['reports'])} {esc(reports_label)} &middot; {esc(item['date'])}</div>
        </div>
        """)


def render_interaction_simulator(key_prefix: str = "default"):
    """Render the Drug Interaction Simulator tab."""
    st.subheader("Drug interaction simulator")
    st.caption("Select two or more drugs to see interaction risk levels and clinical advice from the local database.")

    selected = st.multiselect(
        "Select drugs to check:",
        options=COMMON_DRUGS_FOR_SIMULATOR,
        default=["Paracetamol", "Warfarin"],
        key=f"drug_sim_{key_prefix}",
        max_selections=6,
    )

    if len(selected) < 2:
        st.info("Select at least two drugs to check for interactions.")
        return

    st.markdown("##### Interaction results")
    matrix_data = []
    found_any = False
    for i in range(len(selected)):
        for j in range(i + 1, len(selected)):
            d1, d2 = selected[i], selected[j]
            interaction = (
                DRUG_INTERACTION_DB.get((d1, d2))
                or DRUG_INTERACTION_DB.get((d2, d1))
            )
            if interaction:
                found_any = True
                risk = interaction["risk"]
                level = interaction["level"]
                advice = interaction["advice"]
                level_color = {
                    "VERY HIGH": "#B42318",
                    "HIGH": "#B45309",
                    "MODERATE": "#9A5B06",
                    "LOW": "#0E7C5A",
                }.get(level, "#5A6A64")
                matrix_data.append({
                    "Drug A": d1,
                    "Drug B": d2,
                    "Risk %": risk,
                    "Level": level,
                    "Clinical Advice": advice,
                })
                render_html_safely(f"""
                <div class="mg-list-item" style="border-left-color: {esc(level_color)};">
                    <div class="mg-list-item-head">
                        <span class="mg-list-title">{esc(d1)} + {esc(d2)}</span>
                        <span class="mg-badge" style="color: {esc(level_color)}; border-color: {esc(level_color)};">
                            {esc(level)} &middot; {esc(risk)}% risk
                        </span>
                    </div>
                    <div class="mg-list-text">{esc(advice)}</div>
                </div>
                """)
            else:
                matrix_data.append({
                    "Drug A": d1,
                    "Drug B": d2,
                    "Risk %": "N/A",
                    "Level": "Unknown",
                    "Clinical Advice": "No interaction data found in local database.",
                })

    if not found_any:
        st.info("No known interactions were found for the selected drugs in the local database.")

    with st.expander("View full matrix table"):
        st.dataframe(pd.DataFrame(matrix_data), use_container_width=True, hide_index=True)


# ==========================================
# MAIN APPLICATION INTERFACE
# ==========================================

def main():
    if "splash_shown" not in st.session_state:
        st.session_state["splash_shown"] = False

    if not st.session_state["splash_shown"]:
        splash_placeholder = st.empty()
        with splash_placeholder.container():
            render_html_safely("""
            <div class="splash-screen">
                <div class="splash-logo">
                    <svg viewBox="0 0 24 24" fill="none" xmlns="http://www.w3.org/2000/svg">
                        <path d="M12 2L4 5v6c0 5.25 3.4 9.74 8 11 4.6-1.26 8-5.75 8-11V5l-8-3z"
                              stroke="#FFFFFF" stroke-width="2" stroke-linejoin="round"/>
                        <path d="M12 8v8M8 12h8" stroke="#FFFFFF" stroke-width="2.5" stroke-linecap="round"/>
                    </svg>
                </div>
                <div class="splash-title">MedGuard</div>
                <div class="splash-subtitle">Medicine verification</div>
            </div>
            """)
        time.sleep(0.8)
        splash_placeholder.empty()
        st.session_state["splash_shown"] = True

    render_html_safely("""
    <div class="header-container">
        <div class="header-eyebrow">Medicine verification</div>
        <div class="header-title">MedGuard</div>
        <div class="header-subtitle">Check a medicine package, barcode or label against the local database and public drug sources. Results are for reference only.</div>
    </div>
    """)

    if "lang" not in st.session_state:
        st.session_state["lang"] = "en"

    with st.sidebar:
        st.markdown('<div class="sidebar-eyebrow">Preferences</div>', unsafe_allow_html=True)
        st.markdown("#### Language")
        lang_choice = st.radio(
            label="Choose language",
            options=["English", "Ti\u1ebfng Vi\u1ec7t"],
            index=0 if st.session_state["lang"] == "en" else 1,
            horizontal=True,
            key="lang_radio",
            label_visibility="collapsed",
        )
        st.session_state["lang"] = "en" if lang_choice == "English" else "vi"
        lang = st.session_state["lang"]

        st.divider()
        st.markdown('<div class="sidebar-eyebrow">Configuration</div>', unsafe_allow_html=True)
        st.markdown("#### Database source")

        remote_url_input = st.text_input(
            "Remote data URL (Google Sheets CSV or JSON API):",
            placeholder="https://docs.google.com/spreadsheets/d/.../export?format=csv",
            help="Enter a public Google Sheets CSV export link or a remote JSON API URL. Leave empty to use the local database.json file."
        )

        if st.button("Refresh cache"):
            st.cache_data.clear()
            st.rerun()

        database_df, source_name, status_msg, is_fallback = load_medicine_database(source_url=remote_url_input)
        _log_db_pipeline_diagnostics(database_df, _get_db_backend())

        if is_fallback:
            st.warning(status_msg)
        else:
            st.markdown(f'<span class="mg-badge">Source: {esc(source_name)}</span>', unsafe_allow_html=True)

        st.caption("Cache time: 3600 seconds (1 hour)")

        st.divider()
        st.markdown('<div class="sidebar-eyebrow">System</div>', unsafe_allow_html=True)
        st.markdown("#### Engine status")
        opencv_ok = bool(OPENCV_BARCODE_AVAILABLE) or hasattr(cv2, "QRCodeDetector")
        st.markdown(f"- OpenCV barcode engine: {'Ready' if opencv_ok else 'Unavailable'}")
        if EASYOCR_AVAILABLE:
            st.markdown("- EasyOCR text engine: Ready (CPU)")
        else:
            st.markdown(f"- EasyOCR text engine: Unavailable ({esc(EASYOCR_ERROR)})")
        st.markdown(f"- Fuzzy match engine: {'Ready' if THEFUZZ_AVAILABLE else 'Unavailable'}")
        st.markdown("- OpenFDA API: Active (cached)")

        st.divider()
        st.markdown('<div class="sidebar-eyebrow">Data</div>', unsafe_allow_html=True)
        st.markdown("#### Active dataset")
        st.metric("Indexed medicines", len(database_df))

        st.divider()
        st.markdown('<div class="sidebar-eyebrow">Optional</div>', unsafe_allow_html=True)
        st.markdown("#### AI assistant (optional)")
        st.caption(
            "Add your own API key to enable a Q&A and plain-language explainer. "
            "Answers use only the verified data shown for each medicine."
        )

        AI_PROVIDER_INFO = {
            "Google Gemini": {
                "placeholder": "AIza...",
                "help": "Free tier available at aistudio.google.com.",
            },
            "OpenAI": {
                "placeholder": "sk-...",
                "help": "Get a key at platform.openai.com (paid, usage-based).",
            },
            "Anthropic Claude": {
                "placeholder": "sk-ant-...",
                "help": "Get a key at console.anthropic.com (paid, usage-based).",
            },
            "Groq": {
                "placeholder": "gsk_...",
                "help": "Free tier available at console.groq.com.",
            },
        }

        ai_provider = st.selectbox(
            "AI provider",
            options=list(AI_PROVIDER_INFO.keys()),
            key="ai_provider_select",
        )
        st.session_state["ai_provider"] = ai_provider
        provider_info = AI_PROVIDER_INFO[ai_provider]

        ai_key_input = st.text_input(
            f"{ai_provider} API key",
            type="password",
            placeholder=provider_info["placeholder"],
            key="ai_api_key_input",
            help=provider_info["help"] + " The key is stored only for this browser "
                 "session and is never saved to disk."
        )
        st.session_state["ai_api_key"] = ai_key_input.strip() if ai_key_input else ""
        st.caption(
            "Free-tier requests may be used by some providers to improve their models. "
            "Do not enter personal health details in AI questions."
        )

        st.divider()
        st.markdown('<div class="sidebar-eyebrow">Health profile</div>', unsafe_allow_html=True)
        st.markdown("#### Allergies and conditions")
        st.caption("Select conditions to get personal risk warnings on scanned medicines.")
        selected_health_profiles = st.multiselect(
            "Active conditions / allergies:",
            options=list(ALLERGY_PROFILES.keys()),
            default=[],
            key="health_profiles",
        )

        st.divider()
        st.markdown('<div class="sidebar-eyebrow">Accessibility</div>', unsafe_allow_html=True)
        st.markdown("#### Display")
        senior_mode = st.toggle(
            "Large text and high contrast",
            value=st.session_state.get("senior_mode", False),
            key="senior_mode_toggle",
        )
        st.session_state["senior_mode"] = senior_mode
        if GTTS_AVAILABLE:
            st.caption("Voice readout is available. Use 'Read safety summary aloud' after a scan.")
        else:
            st.caption("Voice readout is unavailable. Install gTTS to enable it.")

        if senior_mode:
            st.markdown("""
<style>
  html, body, [class*="css"] { font-size: 19px !important; }
  .mg-field-value { font-size: 1.08rem !important; }
  .stButton > button, .stDownloadButton > button { font-size: 1rem !important; padding: 0.6rem 1.3rem !important; }
</style>""", unsafe_allow_html=True)

        st.divider()
        st.caption("MedGuard v2.0")

    tab_scan, tab_camera, tab_search, tab_interactions, tab_debunk, tab_admin = st.tabs(
        [
            "Scan image",
            "Camera scan",
            "Search and lookup",
            "Interaction checker",
            "Debunk feed",
            "Database admin",
        ],
        key="main_tabs",
        on_change="rerun",
    )

    # TAB 1: UPLOAD & SCAN
    with tab_scan:
        st.subheader("Upload a package or label image")
        st.caption("Upload a clear photo of the medicine box, barcode or label. MedGuard reads the barcode and label text, then checks them against the local database and public drug sources.")
        uploaded_file = st.file_uploader(
            "Medicine package image (JPG, PNG, WEBP)",
            type=["jpg", "jpeg", "png", "webp"],
            help="Upload a sharp photo of the barcode or active ingredient text in good light."
        )

        if not uploaded_file:
            st.info("No image uploaded. Choose a file to start the scan.")
        else:
            try:
                img = Image.open(uploaded_file).convert("RGB")

                col1, col2 = st.columns([1, 1])
                with col1:
                    st.markdown("**Original image**")
                    st.image(img, use_container_width=True)

                with st.spinner("Reading barcodes and label text..."):
                    barcodes, barcode_annotated_img = scan_barcode(img)
                    ocr_text, ocr_results, ocr_annotated_img = scan_ocr_text(img)

                    matched_med, match_type, confidence, match_reason = match_medicine_extended(
                        barcodes=barcodes,
                        ocr_text=ocr_text,
                        database_df=database_df
                    )

                    brand_query = ""
                    generic_query = ""
                    if matched_med:
                        brand_query = extract_brand_name(matched_med.get('drug_name', ''))
                        generic_query = extract_generic_name(matched_med.get('active_ingredient', ''))
                    elif ocr_text:
                        from ingestion.search import build_search_query

                        fallback_term = pick_lookup_term(ocr_text)
                        fields = build_search_query(ocr_text)
                        ingredient_names = [
                            item["canonical"] for item in fields.get("ingredients", [])
                        ]
                        brand_query = fallback_term or fields.get("brand_candidate") or ""
                        generic_query = ingredient_names[0] if ingredient_names else fallback_term

                    external_data = fetch_all_external_apis(brand_query, generic_query)

                    # Cache externally retrieved products into SQLite when no local match.
                    if not matched_med:
                        try:
                            from db.connection import connect as _connect_db
                            from ingestion.external_lookup import search_external_sources as _ses
                            _conn = _connect_db(_get_sqlite_db_path())
                            try:
                                _ses(
                                    conn=_conn,
                                    ocr_text=ocr_text,
                                    brand_query=brand_query,
                                    generic_query=generic_query,
                                    country_code=None,
                                    persist=True,
                                    max_results=5,
                                    concurrent=False,
                                )
                            finally:
                                _conn.close()
                        except Exception:
                            pass

                active_profiles = st.session_state.get("health_profiles", [])

                with col2:
                    st.markdown("**X-Ray Lens overlay**")
                    xray_img = annotate_xray_lens(
                        image=img,
                        barcodes=barcodes,
                        ocr_text=ocr_text,
                        ocr_results=ocr_results,
                        matched_med=matched_med,
                        allergy_profiles=active_profiles,
                    )
                    st.image(xray_img, use_container_width=True)
                    st.caption("Green box: detected code or barcode. Red box: suspicious claim. Yellow box: allergy match.")

                s = MIL_STRINGS[lang]
                vn_codes = extract_vietnam_registration_code(ocr_text)
                if vn_codes:
                    sdk_body = s["sdk_body"].format(codes=", ".join(vn_codes))
                    render_html_safely(f"""
                    <div class="mg-alert mg-alert-warn">
                        <div class="mg-alert-title">{esc(s['sdk_title'])}</div>
                        <div class="mg-alert-body">{esc(sdk_body)}<br/>
                            <a class="mg-link" href="https://dugiac.com.vn" target="_blank" rel="noopener noreferrer">{esc(s['sdk_link'])}</a>
                        </div>
                    </div>
                    """)

                allergy_risks = check_allergy_risk(matched_med, ocr_text, active_profiles)
                if allergy_risks:
                    risk_items = "".join(
                        f"<li><strong>{esc(p)}</strong> (matched: <code>{esc(kw)}</code>)</li>"
                        for p, kw in allergy_risks
                    )
                    render_html_safely(f"""
                    <div class="mg-alert mg-alert-danger">
                        <div class="mg-alert-title">Allergy or health risk detected</div>
                        <div class="mg-alert-body">This medicine may conflict with your health profile:
                            <ul>{risk_items}</ul>
                        </div>
                    </div>
                    """)

                st.divider()

                flagged_claims = run_claim_audit(ocr_text)
                drug_name_for_card = (matched_med or {}).get("drug_name", ocr_text[:40] or "Unknown")
                debunk_png = generate_debunk_card(
                    drug_name=drug_name_for_card,
                    match_type=match_type,
                    confidence=confidence,
                    flagged_phrases=flagged_claims,
                    vn_codes=vn_codes,
                )
                act_col1, act_col2 = st.columns([1, 1])
                with act_col1:
                    st.download_button(
                        label="Download audit report (PNG)",
                        data=debunk_png,
                        file_name=f"medguard_audit_{drug_name_for_card[:20].replace(' ', '_')}.png",
                        mime="image/png",
                        key="debunk_dl_scan",
                    )
                with act_col2:
                    if GTTS_AVAILABLE:
                        if st.button("Read safety summary aloud", key="voice_scan"):
                            with st.spinner("Creating audio summary..."):
                                audio_bytes = generate_voice_summary(
                                    matched_med, ocr_text, flagged_claims, lang=lang,
                                    external_data=external_data,
                                )
                            if audio_bytes:
                                st.audio(audio_bytes, format="audio/mp3")
                            else:
                                st.warning("Could not create audio. Check gTTS and the internet connection.")

                render_verification_results(
                    matched_med=matched_med,
                    match_type=match_type,
                    confidence=confidence,
                    match_reason=match_reason,
                    barcodes=barcodes,
                    ocr_text=ocr_text,
                    external_data=external_data,
                    lang=lang,
                    key_prefix="scan",
                )

                if not matched_med:
                    candidates = get_medicine_candidates(ocr_text, database_df)
                    if candidates:
                        st.markdown("**Possible candidates (not confirmed product identity)**")
                        st.dataframe(
                            pd.DataFrame([
                                {
                                    "Drug": c["drug_name"],
                                    "Barcode": c["barcode"],
                                    "Confidence (%)": c["confidence"],
                                    "Type": c["match_type"],
                                    "Verification": c.get("verification_status", "imported_unverified"),
                                    "Reason": c["reason"],
                                }
                                for c in candidates[:8]
                            ]),
                            use_container_width=True,
                            hide_index=True,
                        )

            except Exception:
                st.error("Could not process the image. The file may be damaged, or it is not a valid JPG, PNG or WEBP image. Try another file.")

    # TAB 2: LIVE CAMERA SCAN
    with tab_camera:
        st.subheader("Scan with the camera")
        st.caption("Take a photo of the barcode or label. Keep the text sharp and in good light.")
        camera_img = st.camera_input("Position the medicine barcode or label in clear view:")

        if not camera_img:
            st.info("No camera photo yet. Use the camera above to take a picture.")
        else:
            try:
                img = Image.open(camera_img).convert("RGB")

                with st.spinner("Decoding barcode, reading label text, and querying drug sources..."):
                    barcodes, barcode_annotated_img = scan_barcode(img)
                    ocr_text, ocr_results, ocr_annotated_img = scan_ocr_text(img)

                    matched_med, match_type, confidence, match_reason = match_medicine_extended(
                        barcodes=barcodes,
                        ocr_text=ocr_text,
                        database_df=database_df
                    )

                    brand_query = ""
                    generic_query = ""
                    if matched_med:
                        brand_query = extract_brand_name(matched_med.get('drug_name', ''))
                        generic_query = extract_generic_name(matched_med.get('active_ingredient', ''))
                    elif ocr_text:
                        from ingestion.search import build_search_query

                        fallback_term = pick_lookup_term(ocr_text)
                        fields = build_search_query(ocr_text)
                        ingredient_names = [
                            item["canonical"] for item in fields.get("ingredients", [])
                        ]
                        brand_query = fallback_term or fields.get("brand_candidate") or ""
                        generic_query = ingredient_names[0] if ingredient_names else fallback_term

                    external_data = fetch_all_external_apis(brand_query, generic_query)

                    # Cache externally retrieved products into SQLite when no local match.
                    if not matched_med:
                        try:
                            from db.connection import connect as _connect_db
                            from ingestion.external_lookup import search_external_sources as _ses
                            _conn = _connect_db(_get_sqlite_db_path())
                            try:
                                _ses(
                                    conn=_conn,
                                    ocr_text=ocr_text,
                                    brand_query=brand_query,
                                    generic_query=generic_query,
                                    country_code=None,
                                    persist=True,
                                    max_results=5,
                                    concurrent=False,
                                )
                            finally:
                                _conn.close()
                        except Exception:
                            pass

                col1, col2 = st.columns([1, 1])
                with col1:
                    st.markdown("**Detected regions**")
                    st.image(barcode_annotated_img if barcodes else ocr_annotated_img,
                             use_container_width=True)

                with col2:
                    st.markdown("**Detected elements**")
                    if barcodes:
                        for b in barcodes:
                            st.markdown(f"- **Barcode ({esc(b['type'])}):** `{esc(b['data'])}`", unsafe_allow_html=True)
                    else:
                        st.caption("No barcode detected in the camera photo.")

                    if ocr_text:
                        with st.expander("View raw OCR text"):
                            st.code(ocr_text, language="text")

                st.divider()

                flagged_claims_camera = run_claim_audit(ocr_text)
                if GTTS_AVAILABLE:
                    if st.button("Read safety summary aloud", key="voice_camera"):
                        with st.spinner("Creating audio summary..."):
                            audio_bytes = generate_voice_summary(
                                matched_med, ocr_text, flagged_claims_camera, lang=lang,
                                external_data=external_data,
                            )
                        if audio_bytes:
                            st.audio(audio_bytes, format="audio/mp3")
                        else:
                            st.warning("Could not create audio. Check gTTS and the internet connection.")

                render_verification_results(
                    matched_med=matched_med,
                    match_type=match_type,
                    confidence=confidence,
                    match_reason=match_reason,
                    barcodes=barcodes,
                    ocr_text=ocr_text,
                    external_data=external_data,
                    lang=lang,
                    key_prefix="camera",
                )

            except Exception:
                st.error("Could not process the camera photo. Take a new photo and try again.")

    # TAB 3: MANUAL SEARCH
    with tab_search:
        st.subheader("Search medicines and public drug sources")
        st.caption("Search by drug name, active ingredient, barcode or keyword. MedGuard checks the local database and queries OpenFDA, DailyMed, RxNav and Wikipedia.")

        search_query = st.text_input(
            "Search term",
            placeholder="e.g. Paracetamol, Amoxicillin, Ibuprofen",
            help="Enter a drug name, active ingredient, barcode or keyword."
        ).strip().lower()

        if search_query:
            with st.spinner("Querying public drug sources..."):
                external_direct = fetch_all_external_apis(search_query, search_query)

            render_external_data_cards(external_direct)
            render_ai_assistant_section(None, external_direct, lang=lang, key_prefix="search")

            if GTTS_AVAILABLE:
                if st.button("Read safety summary aloud", key="voice_search"):
                    with st.spinner("Creating audio summary..."):
                        audio_bytes = generate_voice_summary(
                            None, search_query, [], lang=lang,
                            external_data=external_direct,
                        )
                    if audio_bytes:
                        st.audio(audio_bytes, format="audio/mp3")
                    else:
                        st.warning("Could not create audio. Check gTTS and the internet connection.")

        st.divider()
        st.markdown("##### Local and remote medicine records")

        filtered_rows = []
        if not database_df.empty:
            for _, row in database_df.iterrows():
                med = row.to_dict()
                if not search_query:
                    filtered_rows.append(med)
                else:
                    searchable_str = f"{med['drug_name']} {med['active_ingredient']} {med['barcode']} {' '.join(med.get('keywords', []))}".lower()
                    if search_query in searchable_str or (THEFUZZ_AVAILABLE and fuzz.partial_ratio(search_query, searchable_str) >= 70):
                        filtered_rows.append(med)

        st.caption(f"Showing {len(filtered_rows)} of {len(database_df)} records")

        if not filtered_rows:
            st.info("No records match this search.")
        for med in filtered_rows:
            with st.expander(f"{med['drug_name']} - {med['active_ingredient']}", expanded=bool(search_query)):
                col_a, col_b = st.columns([1, 2])
                with col_a:
                    st.markdown(f"**Barcode:** `{med['barcode']}`")
                    st.markdown(f"**Keywords:** `{', '.join(med.get('keywords', []))}`")
                with col_b:
                    st.markdown(f"**Dosage:** {med['dosage']}")
                    st.markdown(f"**Uses:** {med['uses']}")
                    st.markdown(f"**Contraindications:** {med['contraindications']}")

        st.divider()
        with st.expander("View data table"):
            st.dataframe(database_df, use_container_width=True)

    render_disclaimer_banner(lang=lang)

    # TAB 4: DRUG INTERACTION SIMULATOR
    with tab_interactions:
        render_interaction_simulator(key_prefix="main")

    # TAB 5: COMMUNITY DEBUNK FEED
    with tab_debunk:
        render_debunk_feed(lang=lang)

    # TAB 6: DATABASE ADMINISTRATION
    with tab_admin:
        render_database_admin(lang=lang)


def render_database_admin(lang="en"):
    """SQLite statistics and explicit synchronization controls.

    Nothing is downloaded at application startup. Synchronization runs only
    when an administrator clicks the button. API keys stay in environment
    variables and are never shown.
    """
    st.subheader("Database administration")
    st.caption(
        "Local SQLite statistics and explicit synchronization. "
        "The app does not download medicine data during normal startup."
    )
    db_path = _get_sqlite_db_path()
    if not os.path.exists(db_path):
        st.info(
            "No local SQLite database exists yet. Run the sync tool from the project folder, "
            "for example: python -m scripts.sync_medicine_data --source openfda --limit 20"
        )
        return
    from db.connection import connect, init_db
    from db.admin import get_admin_stats, get_sync_history

    conn = connect(db_path)
    try:
        init_db(conn)
        stats = get_admin_stats(conn)
        history = get_sync_history(conn, limit=25)
    except Exception as exc:
        st.error(f"Cannot read the SQLite database: {exc}")
        return
    finally:
        conn.close()

    totals = stats["totals"]
    cols = st.columns(4)
    cols[0].metric("Total products", totals["products"])
    cols[1].metric("Total ingredients", totals["ingredients"])
    cols[2].metric("Total brands", totals["brands"])
    cols[3].metric("Total registrations", totals["registrations"])

    col_a, col_b, col_c = st.columns(3)
    with col_a:
        st.markdown("**Records by source**")
        st.dataframe(pd.DataFrame(stats["by_source"]), use_container_width=True, hide_index=True)
    with col_b:
        st.markdown("**Records by country**")
        st.dataframe(pd.DataFrame(stats["by_country"]), use_container_width=True, hide_index=True)
    with col_c:
        st.markdown("**Records by product category**")
        st.dataframe(pd.DataFrame(stats["by_category"]), use_container_width=True, hide_index=True)

    last = stats["last_success"]
    if last:
        st.caption(
            f"Last successful synchronization: {last.get('source_code')} at "
            f"{last.get('finished_at')} (fetched {last.get('records_fetched')}, "
            f"inserted {last.get('records_inserted')}, updated {last.get('records_updated')}, "
            f"skipped {last.get('records_skipped')})."
        )
    else:
        st.caption("No successful synchronization is recorded yet.")

    if stats["failed_jobs"]:
        st.markdown("**Failed or partial synchronization jobs**")
        failed_df = pd.DataFrame(stats["failed_jobs"])
        show_cols = [
            c for c in ["sync_id", "source_code", "status", "started_at", "finished_at",
                        "records_fetched", "error_text"] if c in failed_df.columns
        ]
        st.dataframe(failed_df[show_cols], use_container_width=True, hide_index=True)

    st.divider()
    with st.expander("Preview or run a synchronization", expanded=False):
        from ingestion.sources import SOURCE_CODES

        source_choice = st.selectbox(
            "Source", options=["all"] + SOURCE_CODES, key="admin_sync_source"
        )
        query_input = st.text_input("Optional search term or filter", key="admin_sync_query")
        resource_input = st.selectbox(
            "OpenFDA resource", options=["all", "label", "ndc", "recalls"],
            key="admin_sync_resource",
        )
        limit_input = st.number_input(
            "Record limit", min_value=1, max_value=5000, value=20, step=1,
            key="admin_sync_limit",
        )
        full_input = st.checkbox(
            "Full synchronization (ignore default limit)", value=False,
            key="admin_sync_full",
        )
        dry_input = st.checkbox(
            "Preview only (dry run, no database changes)", value=True,
            key="admin_sync_dry",
        )
        if st.button("Run synchronization", key="admin_sync_run"):
            from ingestion.runner import run_sync

            with st.spinner("Running synchronization..."):
                try:
                    outcome = run_sync(
                        db_path=db_path,
                        sources=[source_choice],
                        dry_run=dry_input,
                        query=query_input.strip() or None,
                        limit=int(limit_input),
                        full=full_input,
                        resource=resource_input if source_choice.upper() in ("OPENFDA", "ALL") else None,
                    )
                except Exception as exc:
                    outcome = None
                    st.error(f"Synchronization failed: {exc}")
            if outcome:
                st.session_state["admin_sync_outcome"] = outcome
                if not dry_input:
                    st.cache_data.clear()
                st.success(
                    f"Synchronization finished with status: {outcome.get('status')} "
                    f"({'preview only' if dry_input else 'database updated'})."
                )
        outcome = st.session_state.get("admin_sync_outcome")
        if outcome:
            st.json({
                "status": outcome.get("status"),
                "dry_run": outcome.get("dry_run"),
                "totals": outcome.get("totals"),
                "results": [
                    {
                        "source": r["source"],
                        "status": r["status"],
                        "fetched": r["records_fetched"],
                        "inserted": r["records_inserted"],
                        "updated": r["records_updated"],
                        "skipped": r["records_skipped"],
                        "errors": r["errors"][:3],
                    }
                    for r in outcome.get("results", [])
                ],
            })
        st.caption(
            "API keys come from environment variables (for example OPENFDA_API_KEY). "
            "They are never shown in this page or in logs."
        )

    if st.button("Refresh application cache", key="admin_refresh_cache"):
        st.cache_data.clear()
        st.rerun()

    st.markdown("**Synchronization history**")
    if history:
        history_rows = [
            {
                "sync_id": h["sync_id"],
                "source": h["source_code"],
                "action": h["action"],
                "status": h["status"],
                "started_at": h["started_at"],
                "finished_at": h["finished_at"],
                "fetched": h["records_fetched"],
                "inserted": h["records_inserted"],
                "updated": h["records_updated"],
                "skipped": h["records_skipped"],
                "error": (h.get("error_text") or "")[:200],
            }
            for h in history
        ]
        st.dataframe(pd.DataFrame(history_rows), use_container_width=True, hide_index=True)
    else:
        st.caption("No synchronization history yet.")


# ==========================================
# RENDER UI COMPONENTS
# ==========================================

# ==========================================
# OPTIONAL AI ASSISTANT (Gemini, user-supplied key, strictly grounded)
# ==========================================

def build_medicine_context(matched_med: dict, external_data: dict) -> str:
    """
    Assembles a plain-text context block from ONLY the data already fetched
    for this medicine (local verified DB + OpenFDA + DailyMed + RxNav +
    Wikipedia). This is the ONLY information the AI is allowed to draw on —
    it never answers from outside/general knowledge.
    """
    parts = []
    if matched_med:
        parts.append("=== VERIFIED LOCAL DATABASE RECORD ===")
        for key, label in [
            ("drug_name", "Drug Name"), ("active_ingredient", "Active Ingredient"),
            ("dosage", "Dosage"), ("uses", "Uses"),
            ("contraindications", "Contraindications"),
        ]:
            val = matched_med.get(key)
            if val:
                parts.append(f"{label}: {val}")

    if external_data:
        fda = external_data.get("openfda")
        if fda:
            parts.append("\n=== OPENFDA OFFICIAL LABEL ===")
            for key, label in [
                ("brand_name", "Brand Name"), ("generic_name", "Generic Name"),
                ("active_ingredient", "Active Ingredient"), ("usage", "Indications & Usage"),
                ("dosage", "Dosage & Administration"), ("warnings", "Warnings & Precautions"),
                ("interactions", "Drug Interactions"),
            ]:
                val = fda.get(key)
                if val:
                    parts.append(f"{label}: {val}")

        dailymed = external_data.get("dailymed")
        if dailymed:
            parts.append("\n=== DAILYMED PACKAGE INSERTS ===")
            for item in dailymed[:3]:
                if item.get("title"):
                    parts.append(f"- {item['title']}")

        rxnav = external_data.get("rxnav")
        if rxnav:
            parts.append(f"\n=== RXNAV RXCUI(S) === {', '.join(rxnav)}")

        wiki = external_data.get("wikipedia_en") or external_data.get("wikipedia")
        if wiki and wiki.get("extract"):
            parts.append(f"\n=== WIKIPEDIA SUMMARY ({wiki.get('title', '')}) ===\n{wiki['extract'][:900]}")

    return "\n".join(parts).strip()


def call_gemini(system_prompt: str, user_prompt: str, api_key: str, model: str = "gemini-2.5-flash"):
    """Minimal REST call to the Gemini API. Returns (text, error)."""
    if not api_key:
        return None, "No API key provided."
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    headers = {"x-goog-api-key": api_key}
    payload = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
        "generationConfig": {"maxOutputTokens": 500, "temperature": 0.2},
    }
    try:
        r = requests.post(url, headers=headers, json=payload, timeout=20)
        if r.status_code != 200:
            return None, f"Gemini API error ({r.status_code}): {r.text[:200]}"
        data = r.json()
        candidates = data.get("candidates", [])
        if not candidates:
            return None, "Gemini returned no response (possibly blocked by safety filters)."
        text_parts = candidates[0].get("content", {}).get("parts", [])
        text = "".join(p.get("text", "") for p in text_parts).strip()
        return (text, None) if text else (None, "Gemini returned an empty response.")
    except requests.exceptions.RequestException as e:
        return None, f"Network error contacting Gemini: {e}"
    except Exception as e:
        return None, f"Unexpected error: {e}"


def call_openai(system_prompt: str, user_prompt: str, api_key: str, model: str = "gpt-4o-mini"):
    """Minimal REST call to the OpenAI Chat Completions API. Returns (text, error)."""
    if not api_key:
        return None, "No API key provided."
    url = "https://api.openai.com/v1/chat/completions"
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "max_tokens": 500,
        "temperature": 0.2,
    }
    try:
        r = requests.post(url, headers=headers, json=payload, timeout=20)
        if r.status_code != 200:
            return None, f"OpenAI API error ({r.status_code}): {r.text[:200]}"
        data = r.json()
        choices = data.get("choices", [])
        if not choices:
            return None, "OpenAI returned no response."
        text = choices[0].get("message", {}).get("content", "").strip()
        return (text, None) if text else (None, "OpenAI returned an empty response.")
    except requests.exceptions.RequestException as e:
        return None, f"Network error contacting OpenAI: {e}"
    except Exception as e:
        return None, f"Unexpected error: {e}"


def call_anthropic(system_prompt: str, user_prompt: str, api_key: str, model: str = "claude-haiku-4-5-20251001"):
    """Minimal REST call to the Anthropic Messages API. Returns (text, error)."""
    if not api_key:
        return None, "No API key provided."
    url = "https://api.anthropic.com/v1/messages"
    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model,
        "max_tokens": 500,
        "system": system_prompt,
        "messages": [{"role": "user", "content": user_prompt}],
    }
    try:
        r = requests.post(url, headers=headers, json=payload, timeout=20)
        if r.status_code != 200:
            return None, f"Anthropic API error ({r.status_code}): {r.text[:200]}"
        data = r.json()
        content_blocks = data.get("content", [])
        text = "".join(b.get("text", "") for b in content_blocks if b.get("type") == "text").strip()
        return (text, None) if text else (None, "Anthropic returned an empty response.")
    except requests.exceptions.RequestException as e:
        return None, f"Network error contacting Anthropic: {e}"
    except Exception as e:
        return None, f"Unexpected error: {e}"


def call_groq(system_prompt: str, user_prompt: str, api_key: str, model: str = "openai/gpt-oss-20b"):
    """Minimal REST call to the Groq API (OpenAI-compatible format). Returns (text, error)."""
    if not api_key:
        return None, "No API key provided."
    url = "https://api.groq.com/openai/v1/chat/completions"
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "max_tokens": 500,
        "temperature": 0.2,
    }
    try:
        r = requests.post(url, headers=headers, json=payload, timeout=20)
        if r.status_code != 200:
            return None, f"Groq API error ({r.status_code}): {r.text[:200]}"
        data = r.json()
        choices = data.get("choices", [])
        if not choices:
            return None, "Groq returned no response."
        text = choices[0].get("message", {}).get("content", "").strip()
        return (text, None) if text else (None, "Groq returned an empty response.")
    except requests.exceptions.RequestException as e:
        return None, f"Network error contacting Groq: {e}"
    except Exception as e:
        return None, f"Unexpected error: {e}"


def call_ai(system_prompt: str, user_prompt: str, provider: str, api_key: str):
    """
    Dispatcher — routes to the correct provider-specific REST call based on
    the provider name selected in the sidebar. Each provider has its own
    endpoint, auth scheme, and request/response shape, so they cannot share
    a single implementation.
    """
    dispatch = {
        "Google Gemini": call_gemini,
        "OpenAI": call_openai,
        "Anthropic Claude": call_anthropic,
        "Groq": call_groq,
    }
    func = dispatch.get(provider)
    if not func:
        return None, f"Unknown AI provider: {provider}"
    return func(system_prompt, user_prompt, api_key)


def ask_ai_grounded(question: str, context: str, provider: str, api_key: str, lang: str = "en"):
    """Strictly grounded Q&A — answers ONLY from `context`, refuses otherwise."""
    lang_name = "Vietnamese" if lang == "vi" else "English"
    system_prompt = (
        "You are a strictly grounded medical-information assistant embedded in a "
        "medicine verification app called MedGuard. You must answer ONLY using the "
        "CONTEXT provided by the user message, which was retrieved live from FDA, "
        "RxNav, DailyMed, Wikipedia, or a verified local database for this specific "
        "medicine. Do NOT use any outside knowledge. Do NOT invent, guess, or infer "
        "any dosage, contraindication, interaction, or fact that is not explicitly "
        "present in the CONTEXT. If the answer is not contained in the CONTEXT, say "
        "clearly that this information was not found in the verified sources shown "
        "and recommend the user consult a licensed pharmacist or doctor. Keep answers "
        "concise (under 120 words). "
        f"Respond in {lang_name}. Always end with a short reminder that this is not a "
        "substitute for professional medical advice."
    )
    user_prompt = f"CONTEXT:\n{context}\n\nQUESTION: {question}"
    return call_ai(system_prompt, user_prompt, provider, api_key)


def simplify_ai_explanation(context: str, provider: str, api_key: str, lang: str = "en"):
    """Rewrites the given context into plain language — no new medical claims."""
    lang_name = "Vietnamese" if lang == "vi" else "English"
    system_prompt = (
        "You rewrite official FDA/medical label text into plain, easy-to-understand "
        "language for a general patient audience. You must NOT add any new medical "
        "facts, dosages, warnings, or claims beyond what is in the CONTEXT — only "
        "rephrase and simplify what is already there. Use short sentences, avoid "
        "jargon, and organize the explanation with brief headings if helpful. Keep it "
        f"under 180 words. Respond in {lang_name}."
    )
    user_prompt = f"CONTEXT:\n{context}\n\nPlease explain this medicine in simple terms."
    return call_ai(system_prompt, user_prompt, provider, api_key)


def render_ai_assistant_section(matched_med, external_data, lang="en", key_prefix="default"):
    """
    Renders the optional AI Q&A + simplify-explanation UI. Silently does
    nothing (no API calls, no hallucination risk) if there's no verified
    context to ground on, or no user-supplied API key.

    `key_prefix` must be a stable string unique per call site (e.g. "scan",
    "camera", "search") — NOT derived from id(), since id() of a freshly
    built string changes on every Streamlit rerun and would silently break
    button clicks (the click event stops matching the widget key).
    """
    context = build_medicine_context(matched_med, external_data)
    provider = st.session_state.get("ai_provider", "Google Gemini")
    api_key = st.session_state.get("ai_api_key", "")

    if not context:
        return  # nothing verified to ground AI answers on — skip entirely

    with st.expander(f"AI assistant - Ask about this medicine (optional, {provider})", expanded=False):
        if not api_key:
            st.info(
                f"Add a {provider} API key in the sidebar (under **AI Assistant**) "
                "to unlock this feature."
            )
            return

        st.caption(
            f"Answers are generated by {provider} using **only** the verified "
            "data shown above for this medicine — never outside knowledge."
        )

        col_a, col_b = st.columns([3, 1])
        with col_a:
            question = st.text_input(
                "Ask a question about this medicine:",
                key=f"ai_q_{key_prefix}",
                placeholder="e.g. Can I take this on an empty stomach?"
            )
        with col_b:
            st.write("")
            st.write("")
            ask_clicked = st.button("Ask", key=f"ai_ask_btn_{key_prefix}")

        if ask_clicked and question.strip():
            with st.spinner(f"Asking {provider} (grounded on verified data only)..."):
                answer, error = ask_ai_grounded(question.strip(), context, provider, api_key, lang=lang)
            if error:
                st.error(error)
            else:
                st.success(answer)

        st.divider()

        if st.button("Explain this medicine in simple terms", key=f"ai_simplify_btn_{key_prefix}"):
            with st.spinner(f"Simplifying with {provider}..."):
                simplified, error = simplify_ai_explanation(context, provider, api_key, lang=lang)
            if error:
                st.error(error)
            else:
                st.info(simplified)

        st.caption(
            "AI-generated content based only on the verified data above. "
            "This is not a substitute for professional medical advice."
        )


def render_verification_results(matched_med, match_type, confidence, match_reason, barcodes, ocr_text, external_data=None, lang="en", key_prefix="default"):
    s = MIL_STRINGS[lang]
    if matched_med:
        badge_by_type = {
            "BARCODE": f"EXACT BARCODE ({confidence}%)",
            "FUZZY_OCR": f"FUZZY OCR MATCH ({confidence}%)",
            "NDC_MATCH": f"FDA NDC DIRECTORY ({confidence}%)",
            "RXNORM_MATCH": f"RXNORM APPROXIMATE MATCH ({confidence}%)",
        }
        badge_text = badge_by_type.get(match_type, f"{match_type} ({confidence}%)")

        keywords = matched_med.get("keywords", [])
        kw_str = ", ".join(keywords) if isinstance(keywords, list) else str(keywords)

        html = f"""
        <div class="mg-card mg-card-ok">
            <div class="mg-card-header">
                <div>
                    <div class="mg-eyebrow">Matched medicine record</div>
                    <div class="mg-title">{esc(matched_med.get('drug_name', ''))}</div>
                    <div class="mg-subtitle">{esc(match_reason or '')}</div>
                </div>
                <span class="mg-badge">{esc(badge_text)}</span>
            </div>
            <div class="mg-field">
                <div class="mg-field-label">Active ingredient(s)</div>
                <div class="mg-field-value">{esc(matched_med.get('active_ingredient', ''))}</div>
            </div>
            <div class="mg-field">
                <div class="mg-field-label">Recommended dosage</div>
                <div class="mg-field-value">{esc(matched_med.get('dosage', ''))}</div>
            </div>
            <div class="mg-field">
                <div class="mg-field-label">Primary uses and indications</div>
                <div class="mg-field-value">{esc(matched_med.get('uses', ''))}</div>
            </div>
            <div class="mg-field">
                <div class="mg-field-label">Contraindications and safety warnings</div>
                <div class="mg-field-value mg-field-caution">{esc(matched_med.get('contraindications', ''))}</div>
            </div>
            <div class="mg-meta">
                Barcode: <code>{esc(matched_med.get('barcode', ''))}</code> &nbsp;|&nbsp; Keywords: <code>{esc(kw_str)}</code><br/>
                Verification status: <code>{esc(matched_med.get('verification_status', 'imported_unverified'))}</code>. A database match does not prove the physical package is authentic.
            </div>
        </div>
        """
        render_html_safely(html)

    else:
        if match_type == "INGREDIENT_ONLY":
            _title = "Ingredient identified, product not confirmed"
        elif match_type == "CONFLICT":
            _title = "Product data conflict"
        elif match_type == "UNCERTAIN":
            _title = "Product identity uncertain"
        else:
            _title = "No candidate found"
        _subtitle = match_reason or (
            "No matching barcode or active ingredient was found in the local database, "
            "including unverified imported records. This does not prove the product is counterfeit."
        )
        render_html_safely(f"""
        <div class="mg-card mg-card-warn">
            <div class="mg-eyebrow">Result</div>
            <div class="mg-title">{esc(_title)}</div>
            <div class="mg-subtitle">{esc(_subtitle)}</div>
        </div>
        """)

        col_u1, col_u2 = st.columns(2)
        with col_u1:
            st.markdown("##### Detected barcode")
            if barcodes:
                for b in barcodes:
                    st.code(f"Type: {b['type']}\nData: {b['data']}", language="text")
            else:
                st.info("No barcode detected in the image.")

        with col_u2:
            st.markdown("##### Detected OCR text")
            if ocr_text and ocr_text.strip():
                render_html_safely(f'<div class="raw-box">{esc(ocr_text)}</div>')
            else:
                st.info("No readable text was extracted by OCR.")

    if ocr_text and ocr_text.strip():
        flagged = run_claim_audit(ocr_text)
        if flagged:
            phrases_str = ", ".join([f"`{p}`" for p in flagged])
            st.warning(f"{s['claim_audit_title']}. {s['claim_audit_body'].format(phrases=phrases_str)}")

    render_credibility_badge(match_type, external_data, lang=lang, ocr_text=ocr_text, barcodes=barcodes)

    recall_kw = ""
    if matched_med and matched_med.get("drug_name"):
        recall_kw = matched_med["drug_name"].split("/")[0].split()[0]
    elif barcodes:
        recall_kw = barcodes[0]["data"][:30]
    render_recall_alert(recall_kw, lang=lang)

    if matched_med or (external_data and external_data.get("openfda")):
        render_cross_check_table(matched_med, ocr_text, external_data, lang=lang)

    if external_data:
        render_external_data_cards(external_data)

    render_ai_assistant_section(matched_med, external_data, lang=lang, key_prefix=key_prefix)

    render_mil_guide(lang=lang)


def _split_source_prose(text):
    """Split source text into paragraph and bullet blocks. Words are unchanged."""
    if not text:
        return []
    text = str(text).replace("\r\n", "\n").replace("\r", "\n")
    blocks = []
    for raw_para in re.split(r"\n+", text):
        para = raw_para.strip()
        if not para:
            continue
        if "•" in para:
            parts = [p.strip() for p in para.split("•")]
            parts = [p for p in parts if p]
            if len(parts) > 1:
                if parts[0]:
                    blocks.append(("p", parts[0]))
                blocks.append(("ul", parts[1:]))
                continue
            if parts:
                para = parts[0]
        blocks.append(("p", para))
    return blocks


def _blocks_to_html(blocks) -> str:
    out = []
    for kind, content in blocks:
        if kind == "ul":
            items = "".join(f"<li>{esc(item)}</li>" for item in content)
            out.append(f"<ul>{items}</ul>")
        else:
            out.append(f"<p>{esc(content)}</p>")
    return "".join(out)


def _render_source_prose(
    text,
    collapse: bool = False,
    collapse_label: str = "Show full section",
    empty_text: str = "Not specified in this source.",
    collapse_min_chars: int = 700,
) -> str:
    """Render plain source text as paragraphs and lists, with optional collapse."""
    blocks = _split_source_prose(text)
    if not blocks:
        return f'<p class="mg-muted">{esc(empty_text)}</p>'
    if not collapse or len(str(text)) <= collapse_min_chars or len(blocks) <= 1:
        return _blocks_to_html(blocks)
    # Keep a short labelled preview visible, and collapse the long remainder.
    first_blocks = []
    rest_blocks = []
    if (
        len(blocks) > 1
        and blocks[0][0] == "p"
        and len(blocks[0][1]) <= 80
        and blocks[1][0] == "ul"
    ):
        first_blocks = [blocks[0], ("ul", blocks[1][1][:3])]
        if len(blocks[1][1]) > 3:
            rest_blocks.append(("ul", blocks[1][1][3:]))
        rest_blocks.extend(blocks[2:])
    else:
        first_blocks = blocks[:1]
        rest_blocks = blocks[1:]
    if not rest_blocks:
        return _blocks_to_html(blocks)
    return (
        _blocks_to_html(first_blocks)
        + f'<details class="mg-expand"><summary>{esc(collapse_label)}</summary>'
        + f'<div class="mg-prose">{_blocks_to_html(rest_blocks)}</div></details>'
    )


def _render_article_paragraphs(extract: str, max_visible: int = 2) -> str:
    paras = [p.strip() for p in re.split(r"\n+", extract or "") if p.strip()]
    if not paras:
        return '<p class="mg-muted">No summary text is available from this source.</p>'
    visible = "".join(f"<p>{esc(p)}</p>" for p in paras[:max_visible])
    rest = paras[max_visible:]
    if rest:
        rest_html = "".join(f"<p>{esc(p)}</p>" for p in rest)
        visible += (
            '<details class="mg-expand"><summary>Show more from this source</summary>'
            f'<div class="mg-prose">{rest_html}</div></details>'
        )
    return visible


def render_rxnav_card(rxnav_data):
    if not rxnav_data:
        return
    badges = "".join(
        f'<span class="mg-badge" style="margin-right:6px;">RxCUI {esc(cui)}</span>'
        for cui in rxnav_data if cui
    )
    if not badges:
        return
    render_html_safely(f"""
    <div class="mg-card">
        <div class="mg-card-header">
            <div>
                <div class="mg-eyebrow">RxNav / RxNorm</div>
                <div class="mg-title" style="font-size:1.05rem;">Drug identifiers</div>
            </div>
            <span class="mg-source mg-source-official">NLM API</span>
        </div>
        <div>{badges}</div>
    </div>
    """)


def render_dailymed_card(dailymed_data):
    if not dailymed_data:
        return
    items_html = []
    for item in dailymed_data[:5]:
        if not isinstance(item, dict):
            continue
        title = clean_external_text(item.get("title", ""), 300) or "Untitled label"
        spl_id = clean_external_text(item.get("spl_id", ""), 120)
        link = safe_https_url(item.get("link", ""))
        if not link and spl_id and re.fullmatch(r"[A-Za-z0-9\-]+", spl_id):
            link = f"https://dailymed.nlm.nih.gov/dailymed/lookup.cfm?setid={urllib.parse.quote(spl_id)}"
        id_part = f'SPL ID: <code>{esc(spl_id)}</code>' if spl_id else ""
        link_part = (
            f'<a class="mg-link" href="{esc(link)}" target="_blank" rel="noopener noreferrer">View package insert</a>'
            if link else ""
        )
        meta = id_part + ("<br/>" if id_part and link_part else "") + link_part
        items_html.append(
            '<li><div class="mg-ref-title">' + esc(title) + '</div>'
            + f'<div class="mg-source-line">{meta}</div></li>'
        )
    if not items_html:
        return
    render_html_safely(f"""
    <div class="mg-card">
        <div class="mg-card-header">
            <div>
                <div class="mg-eyebrow">DailyMed</div>
                <div class="mg-title" style="font-size:1.05rem;">Package inserts</div>
            </div>
            <span class="mg-source mg-source-official">Official FDA labels</span>
        </div>
        <ul class="mg-ref-list">{''.join(items_html)}</ul>
    </div>
    """)


def render_wikipedia_card(wiki_data, lang: str = "vi"):
    if not wiki_data or not isinstance(wiki_data, dict):
        return
    article_lang = "vi" if lang == "vi" else "en"
    source_label = "Wikipedia (Vietnamese)" if article_lang == "vi" else "Wikipedia (English)"
    title = clean_external_text(wiki_data.get("title", ""), 200) or "General reference"
    extract = clean_external_text(wiki_data.get("extract", ""))
    article_url = f"https://{article_lang}.wikipedia.org/wiki/{urllib.parse.quote(title.replace(' ', '_'))}"
    paragraphs_html = _render_article_paragraphs(extract)
    render_html_safely(f"""
    <div class="mg-card">
        <div class="mg-card-header">
            <div class="mg-eyebrow">General reference summary</div>
            <span class="mg-source mg-source-reference">Not official medical data</span>
        </div>
        <div class="mg-title" style="font-size:1.15rem;">{esc(title)}</div>
        <div class="mg-source-line" style="margin:0.2rem 0 0.75rem;">Source: {esc(source_label)} &middot; for general reference only</div>
        <div class="mg-prose">{paragraphs_html}</div>
        <div class="mg-source-line" style="margin-top:0.65rem;">
            <a class="mg-link" href="{esc(article_url)}" target="_blank" rel="noopener noreferrer">Read the full article on Wikipedia</a>
        </div>
    </div>
    """)


def _truncated_source_note(text) -> str:
    """Show a clear note when the API text was shortened for display."""
    if str(text or "").rstrip().endswith("…"):
        return '<p class="mg-note">This source text was shortened here. Open the official label link in References to read the complete text.</p>'
    return ""


def render_openfda_card(openfda_data):
    """Render the official OpenFDA label as structured, full-width sections."""
    if not openfda_data or not isinstance(openfda_data, dict):
        return
    fda = openfda_data

    overview_rows = []
    if fda.get("generic_name"):
        overview_rows.append(("Generic name", fda.get("generic_name")))
    if fda.get("active_ingredient"):
        overview_rows.append(("Active ingredient(s)", fda.get("active_ingredient")))
    if fda.get("purpose"):
        overview_rows.append(("Purpose", fda.get("purpose")))

    if overview_rows:
        rows_html = "".join(
            f"<dt>{esc(label)}</dt><dd>{esc(value)}</dd>" for label, value in overview_rows
        )
        overview_html = f'<dl class="mg-rows">{rows_html}</dl>'
    else:
        overview_html = '<p class="mg-muted">No overview fields are listed in this record.</p>'

    uses_html = _render_source_prose(fda.get("usage")) + _truncated_source_note(fda.get("usage"))
    effectiveness_html = _render_source_prose(
        fda.get("effectiveness"),
        collapse_label="Show effectiveness details",
        empty_text="Not specified in this OpenFDA label record. Check the reference summary below.",
    ) + _truncated_source_note(fda.get("effectiveness"))
    dosage_html = _render_source_prose(
        fda.get("dosage"),
        collapse=True,
        collapse_label="Show full dosage instructions",
    ) + _truncated_source_note(fda.get("dosage"))
    warnings_html = _render_source_prose(fda.get("warnings")) + _truncated_source_note(fda.get("warnings"))
    interactions = fda.get("interactions")
    interactions_html = (
        '<div class="mg-subheading">Drug interactions</div>'
        f'<div class="mg-prose">{_render_source_prose(interactions)}</div>'
        + _truncated_source_note(interactions)
        if interactions else ""
    )

    set_id = fda.get("set_id", "")
    label_id = fda.get("label_id", "")
    source_url = safe_https_url(fda.get("source_url", ""), "https://open.fda.gov/apis/drug/label/")
    ref_detail_parts = []
    if set_id:
        ref_detail_parts.append(f"SPL set ID: <code>{esc(set_id)}</code>")
    if label_id:
        ref_detail_parts.append(f"OpenFDA label ID: <code>{esc(label_id)}</code>")
    ref_detail = " &middot; ".join(ref_detail_parts)
    ref_title = "View this label on DailyMed" if set_id else "OpenFDA drug label documentation"

    generic_line = fda.get("generic_name")
    sub_line = f"Generic name: {esc(generic_line)}" if generic_line else "Official drug label"
    dosage_section = (
        '<section class="mg-doc-section"><h3 class="mg-doc-heading">Dosage and administration</h3>'
        f'<div class="mg-prose">{dosage_html}</div></section>'
        if fda.get("dosage") else ""
    )

    render_html_safely(f"""
    <article class="mg-card mg-doc">
        <div class="mg-doc-head">
            <div>
                <div class="mg-eyebrow">OpenFDA drug label</div>
                <h2 class="mg-doc-title">{esc(fda.get('brand_name', '') or 'Medicine information')}</h2>
                <div class="mg-doc-sub">{sub_line}</div>
            </div>
            <span class="mg-source mg-source-official">Official label data</span>
        </div>

        <section class="mg-doc-section">
            <h3 class="mg-doc-heading">Overview</h3>
            {overview_html}
        </section>

        <section class="mg-doc-section">
            <h3 class="mg-doc-heading">Medical uses</h3>
            <div class="mg-prose">{uses_html}</div>
        </section>

        <section class="mg-doc-section">
            <h3 class="mg-doc-heading">Effectiveness</h3>
            <div class="mg-prose">{effectiveness_html}</div>
        </section>

        {dosage_section}

        <section class="mg-safety">
            <h3 class="mg-doc-heading">Safety information</h3>
            <div class="mg-prose">{warnings_html}</div>
            {interactions_html}
        </section>

        <section class="mg-doc-section">
            <h3 class="mg-doc-heading">References</h3>
            <ul class="mg-ref-list">
                <li>
                    <div class="mg-ref-title"><a class="mg-link" href="{esc(source_url)}" target="_blank" rel="noopener noreferrer">{esc(ref_title)}</a></div>
                    <div class="mg-source-line">Source: U.S. FDA OpenFDA drug label API. {ref_detail}</div>
                </li>
            </ul>
        </section>
    </article>
    """)


def render_external_data_cards(external_data):
    if not external_data:
        return

    if not any(external_data.values()):
        st.info("No results were found in the public drug reference databases for this search.")
        return

    ui_lang = st.session_state.get("lang", "en")
    st.markdown("#### Medicine information")
    st.caption("Official label data comes first. General reference sources are shown separately and are not a substitute for the official label or professional advice.")

    if external_data.get("openfda"):
        render_openfda_card(external_data["openfda"])

    wiki_selected = external_data.get("wikipedia_en") if ui_lang == "en" else external_data.get("wikipedia")
    wiki_other = external_data.get("wikipedia") if ui_lang == "en" else external_data.get("wikipedia_en")
    other_lang = "vi" if ui_lang == "en" else "en"
    wiki_data = wiki_selected or wiki_other
    wiki_lang = ui_lang if wiki_selected else other_lang
    has_secondary = bool(wiki_data or external_data.get("dailymed") or external_data.get("rxnav"))
    if not has_secondary:
        return

    st.markdown("#### Reference sources")
    if wiki_data and (external_data.get("dailymed") or external_data.get("rxnav")):
        col_ref, col_links = st.columns([3, 2])
        with col_ref:
            render_wikipedia_card(wiki_data, lang=wiki_lang)
        with col_links:
            if external_data.get("dailymed"):
                render_dailymed_card(external_data["dailymed"])
            if external_data.get("rxnav"):
                render_rxnav_card(external_data["rxnav"])
    elif wiki_data:
        render_wikipedia_card(wiki_data, lang=wiki_lang)
    else:
        if external_data.get("dailymed"):
            render_dailymed_card(external_data["dailymed"])
        if external_data.get("rxnav"):
            render_rxnav_card(external_data["rxnav"])


if __name__ == "__main__":
    main()