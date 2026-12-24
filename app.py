import re
import streamlit as st
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import datetime
import gspread
import json
import base64
from google.oauth2 import service_account
from fpdf import FPDF
from kenat import Kenat
import os
import urllib.request
from collections import defaultdict
import time
import threading

LOGO_REMOVE_BG = True   # True = auto-remove a solid logo background (cleaner on dark UI). False = show logo exactly as the file.

# --- LOGO SUPPORT: put logo.png (or logo.jpg / logo.jpeg) in the same folder as this app ---
def fq(x):
    """Quantity as entered: 1.5 stays 1.5, 2 stays 2."""
    try:
        v = round(float(x), 4)
    except (TypeError, ValueError):
        return str(x)
    if v != v:
        return "0"
    t = f"{v:,.4f}".rstrip("0").rstrip(".")
    return "0" if t == "-0" else t


def find_logo_path():
    here = os.path.dirname(os.path.abspath(__file__)) if "__file__" in globals() else os.getcwd()
    for folder in (here, os.getcwd()):
        for fname in ("logo.png", "logo.jpg", "logo.jpeg", "Logo.png", "Logo.jpg", "Logo.jpeg", "LOGO.png", "LOGO.jpg"):
            fp = os.path.join(folder, fname)
            if os.path.exists(fp):
                return fp
    return None

def _logo_size_mm(path, max_h=14.0, max_w=36.0):
    """Keep the logo's true proportions inside the header badge."""
    try:
        from PIL import Image
        with Image.open(path) as im:
            w, h = im.size
        ratio = w / h if h else 1.0
        hh, ww = max_h, max_h * ratio
        if ww > max_w:
            ww, hh = max_w, max_w / ratio
        return ww, hh
    except Exception:
        return max_h, max_h

_LOGO_MEMO = {}

@st.cache_resource(show_spinner=False)
def get_clean_logo_path():
    """
    Returns a transparent-background copy of the logo (PNG) so it sits cleanly on dark/navy surfaces
    instead of showing as a coloured square. Works when the logo has a solid-colour background.
    Falls back to the original file if anything looks unsafe. Set LOGO_REMOVE_BG = False to disable.
    """
    if "clean" in _LOGO_MEMO:
        return _LOGO_MEMO["clean"]
    result = None
    src = find_logo_path()
    if src and LOGO_REMOVE_BG:
        try:
            import tempfile
            import numpy as np
            from PIL import Image
            im = Image.open(src).convert("RGBA")
            arr = np.array(im).astype(float)
            h, w = arr.shape[:2]
            _k0 = max(3, min(h, w) // 40)
            _corner_alpha = np.concatenate([arr[:_k0, :_k0, 3].ravel(), arr[:_k0, -_k0:, 3].ravel(),
                                            arr[-_k0:, :_k0, 3].ravel(), arr[-_k0:, -_k0:, 3].ravel()])
            if _corner_alpha.mean() < 40:                   # corners already transparent -> keep as is
                clean = im
            else:
                k = max(3, min(h, w) // 40)
                corners = np.concatenate([arr[:k, :k, :3].reshape(-1, 3), arr[:k, -k:, :3].reshape(-1, 3),
                                          arr[-k:, :k, :3].reshape(-1, 3), arr[-k:, -k:, :3].reshape(-1, 3)])
                if corners.std(axis=0).max() > 40:          # background not a flat colour -> do not touch
                    clean = None
                else:
                    bg = np.median(corners, axis=0)
                    dist = np.sqrt(((arr[..., :3] - bg) ** 2).sum(axis=2))
                    alpha = np.clip((dist - 28.0) / (85.0 - 28.0), 0.0, 1.0)
                    a = alpha[..., None]
                    rgb = np.where(a > 0.03, bg + (arr[..., :3] - bg) / np.maximum(a, 0.03), arr[..., :3])
                    arr[..., :3] = np.clip(rgb, 0, 255)
                    arr[..., 3] = alpha * 255
                    clean = Image.fromarray(arr.astype("uint8"), "RGBA")
            if clean is not None:
                bbox = clean.getchannel("A").point(lambda v: 255 if v > 20 else 0).getbbox()
                if bbox:
                    pad = int(0.05 * max(clean.size))
                    box = (max(bbox[0] - pad, 0), max(bbox[1] - pad, 0),
                           min(bbox[2] + pad, clean.size[0]), min(bbox[3] + pad, clean.size[1]))
                    clean = clean.crop(box)
                out = os.path.join(tempfile.gettempdir(), "bed_solution_logo_clean.png")
                clean.save(out, "PNG")
                result = out
        except Exception:
            result = None
    _LOGO_MEMO["clean"] = result
    return result

@st.cache_data(show_spinner=False)
def logo_html(width_px=150):
    """Logo as an inline <img> (clean version preferred) for the sidebar / login card."""
    path = get_clean_logo_path() or find_logo_path()
    if not path:
        return ""
    try:
        with open(path, "rb") as fh:
            b64 = base64.b64encode(fh.read()).decode()
        mime = "image/png" if path.lower().endswith(".png") else "image/jpeg"
        return f'<img src="data:{mime};base64,{b64}" style="max-width:{width_px}px;" alt="logo"/>'
    except Exception:
        return ""

def _page_icon():
    lp = find_logo_path()
    if lp:
        try:
            from PIL import Image
            return Image.open(lp)
        except Exception:
            pass
    return "🛋️"

st.set_page_config(
    page_title="bed solution | Executive Command",
    page_icon=_page_icon(),
    layout="wide",
    initial_sidebar_state="expanded"
)

# --- CONSTANTS & HEADERS ---
_REQ_HDRS = [
    "Request_ID", "Submitted_Date", "Submitted_By", "Supplier_Preference",
    "Material_ID", "Material_Name", "Requested_Qty", "Est_Unit_Cost", "Status", "Notes"
]

_ASSET_HEADERS = [
    "Date", "Asset_Type", "Asset_Name", "Movement",
    "Qty", "Value_ETB", "Employee", "Condition", "Notes"
]

_DMG_EXP_HEADERS = [
    "Date", "Asset_Type", "Asset_Name",
    "Qty", "Damage_Expense_ETB", "Employee", "Notes"
]

# --- AUTO-DOWNLOAD FONTS ---
@st.cache_resource(ttl=600, show_spinner=False)
def _ensure_fonts():
    """Download PDF fonts once per server process. Timeout so a slow network never freezes startup."""
    base = "https://unpkg.com/dejavu-fonts-ttf@2.37/ttf/"
    try:
        for fn in ("DejaVuSans.ttf", "DejaVuSans-Bold.ttf"):
            if not os.path.exists(fn):
                with urllib.request.urlopen(base + fn, timeout=8) as resp:
                    blob = resp.read()
                with open(fn, "wb") as fh:
                    fh.write(blob)
        return os.path.exists("DejaVuSans.ttf") and os.path.exists("DejaVuSans-Bold.ttf")
    except Exception:
        return False

font_ready = _ensure_fonts()

# --- REFINED EDITORIAL & EXECUTIVE INTERFACE CSS ---
st.markdown("""
    <style>
    @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800;900&family=Plus+Jakarta+Sans:wght@600;700;800&display=swap');

    html, body, [class*="css"] {
        font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif;
    }

    .stApp {
        background: radial-gradient(circle at 15% 10%, rgba(31, 56, 100, 0.22) 0%, rgba(11, 13, 18, 1) 52%);
    }

    /* Executive Top Banner */
    .exec-banner {
        background: linear-gradient(125deg, #121826 0%, #192844 55%, #11151f 100%);
        border: 1px solid rgba(212, 175, 55, 0.28);
        border-radius: 16px;
        padding: 26px 32px;
        margin-bottom: 22px;
        box-shadow: 0 14px 34px rgba(0, 0, 0, 0.45);
        position: relative;
        overflow: hidden;
    }
    .exec-banner::before {
        content: "";
        position: absolute;
        top: 0; left: 0; right: 0;
        height: 3px;
        background: linear-gradient(90deg, #D4AF37, #F3D26A, #1f3864);
    }
    .exec-kicker {
        font-size: 11px;
        font-weight: 700;
        letter-spacing: 2.4px;
        text-transform: uppercase;
        color: #E5C158;
        margin-bottom: 6px;
    }
    .golden-title {
        font-family: 'Plus Jakarta Sans', 'Inter', sans-serif;
        font-size: clamp(32px, 5vw, 56px) !important;
        font-weight: 800 !important;
        background: linear-gradient(135deg, #F7E199 0%, #D4AF37 55%, #B08A1E 100%);
        -webkit-background-clip: text;
        -webkit-text-fill-color: transparent;
        margin: 0 !important;
        padding: 0 !important;
        line-height: 1.08 !important;
        letter-spacing: -0.02em;
    }
    .sub-title {
        color: #9AA6BC;
        font-size: clamp(12px, 1.4vw, 15px);
        letter-spacing: 2.2px;
        text-transform: uppercase;
        margin-top: 6px;
        margin-bottom: 0;
        font-weight: 600;
    }

    /* Metric Cards */
    .stMetric {
        background: linear-gradient(145deg, rgba(24, 34, 54, 0.92) 0%, rgba(15, 19, 29, 0.96) 100%);
        padding: 18px 20px;
        border-radius: 14px;
        border: 1px solid rgba(255, 255, 255, 0.07);
        border-top: 3px solid #D4AF37;
        box-shadow: 0 8px 20px rgba(0, 0, 0, 0.28);
        transition: transform 0.16s ease, border-color 0.16s ease;
    }
    .stMetric:hover {
        transform: translateY(-2px);
        border-color: rgba(212, 175, 55, 0.45);
    }
    .stMetric label {
        color: #9AA6BC !important;
        font-size: 12px !important;
        font-weight: 600 !important;
        letter-spacing: 0.4px;
        text-transform: uppercase;
    }
    .stMetric [data-testid="stMetricValue"] {
        color: #F8FAFC !important;
        font-size: 24px !important;
        font-weight: 700 !important;
        letter-spacing: -0.01em;
    }

    /* Section Headers */
    .section-card {
        background: rgba(18, 23, 35, 0.78);
        border: 1px solid rgba(255, 255, 255, 0.06);
        border-radius: 12px;
        padding: 16px 20px;
        margin-bottom: 16px;
    }

    /* Expanders & Dataframes */
    div[data-testid="stExpander"] {
        background: rgba(17, 22, 33, 0.85);
        border: 1px solid rgba(212, 175, 55, 0.2);
        border-radius: 12px;
        margin-bottom: 12px;
    }
    div[data-testid="stDataFrame"] {
        border-radius: 10px;
        overflow: hidden;
        border: 1px solid rgba(255, 255, 255, 0.07);
    }

    /* Wrapping Tabs */
    div[data-baseweb="tab-list"] {
        display: flex !important;
        flex-wrap: wrap !important;
        gap: 8px !important;
        background: rgba(15, 19, 29, 0.75);
        padding: 8px;
        border-radius: 12px;
        border: 1px solid rgba(255, 255, 255, 0.06);
        margin-bottom: 16px;
    }
    .stTabs [data-baseweb="tab"] {
        height: auto !important;
        white-space: nowrap !important;
        background-color: transparent !important;
        color: #A7B3C7 !important;
        border-radius: 8px !important;
        padding: 8px 14px !important;
        font-size: 13px !important;
        font-weight: 600 !important;
    }
    .stTabs [data-baseweb="tab"]:hover {
        background-color: rgba(255, 255, 255, 0.05) !important;
        color: #FFFFFF !important;
    }
    .stTabs [aria-selected="true"] {
        background: linear-gradient(135deg, #1F3864 0%, #294982 100%) !important;
        color: #F5D77F !important;
        font-weight: 700 !important;
        box-shadow: 0 4px 12px rgba(31, 56, 100, 0.45);
    }

    /* Status & Callout Boxes */
    .info-box {
        background: rgba(31, 56, 100, 0.24);
        color: #DCE8FF;
        padding: 14px 16px;
        border-radius: 10px;
        border-left: 4px solid #4F8BF9;
        margin-bottom: 14px;
        font-size: 13.5px;
    }
    .warn-box {
        background: rgba(153, 27, 27, 0.22);
        color: #FECACA;
        padding: 14px 16px;
        border-radius: 10px;
        border-left: 4px solid #EF4444;
        margin-bottom: 16px;
        font-size: 13.5px;
    }
    .health-ok {
        background: rgba(20, 83, 45, 0.26);
        color: #BBF7D0;
        padding: 12px 16px;
        border-radius: 10px;
        border-left: 4px solid #22C55E;
        margin-bottom: 16px;
        font-size: 13.5px;
        font-weight: 500;
    }
    .user-badge {
        background: linear-gradient(135deg, #1A2E52 0%, #111927 100%);
        color: #F3D26A;
        padding: 14px;
        border-radius: 12px;
        text-align: center;
        font-weight: 700;
        margin-bottom: 12px;
        border: 1px solid rgba(212, 175, 55, 0.35);
    }
    .purchaser-card {
        background: rgba(20, 26, 38, 0.9);
        padding: 14px 16px;
        border-radius: 10px;
        border: 1px solid rgba(212, 175, 55, 0.22);
        margin-bottom: 10px;
    }
    .login-shell {
        max-width: 480px;
        margin: 36px auto;
        background: rgba(17, 22, 34, 0.92);
        border: 1px solid rgba(212, 175, 55, 0.28);
        border-radius: 16px;
        padding: 28px;
        box-shadow: 0 20px 45px rgba(0, 0, 0, 0.5);
    }
    </style>
""", unsafe_allow_html=True)

# --- PROFESSIONAL ERP THEME (loaded after the base CSS, so it overrides it) ---
st.markdown("""
    <style>
    /* ---- app chrome: look like a product, not a Streamlit demo ---- */
    /* hide only the Fork / GitHub / menu items - NOT the whole toolbar (it holds the open-sidebar arrow) */
    #MainMenu, footer, [data-testid="stDecoration"], .stDeployButton, [data-testid="stAppDeployButton"],
    [data-testid="stToolbarActions"], [data-testid="stMainMenu"] { display: none !important; }
    header[data-testid="stHeader"], [data-testid="stToolbar"] { background: transparent !important; }

    /* the sidebar holds the date window, refresh and module menu: its open-arrow must always be reachable */
    [data-testid="stExpandSidebarButton"], [data-testid="collapsedControl"], [data-testid="stSidebarCollapsedControl"] {
        display: flex !important; visibility: visible !important; opacity: 1 !important;
    }
    [data-testid="stExpandSidebarButton"] button, [data-testid="collapsedControl"] button, [data-testid="stSidebarCollapsedControl"] button {
        color: #D4AF37 !important; background: rgba(31,56,100,.75) !important; border: 1px solid rgba(212,175,55,.35) !important; border-radius: 9px !important;
    }
    /* sidebar opens and closes normally; the collapse arrow inside it and the reopen arrow outside it are gold and always visible */
    [data-testid="stSidebarCollapseButton"] button, [data-testid="stSidebarCollapseButton"] {
        visibility: visible !important; opacity: 1 !important; color: #D4AF37 !important;
    }
    .block-container { padding-top: 1.4rem !important; padding-bottom: 3rem !important; max-width: 1600px; }
    ::-webkit-scrollbar { width: 8px; height: 8px; }
    ::-webkit-scrollbar-thumb { background: rgba(148,163,184,.28); border-radius: 8px; }
    ::-webkit-scrollbar-track { background: transparent; }

    /* ---- sidebar ---- */
    section[data-testid="stSidebar"] { background: #0B101B !important; border-right: 1px solid rgba(255,255,255,.07); }
    section[data-testid="stSidebar"] .block-container, section[data-testid="stSidebar"] > div:first-child { padding-top: .6rem; }
    .brand-card {
        text-align: center; padding: 20px 16px 14px; border-radius: 18px; margin-bottom: 14px;
        background: linear-gradient(160deg, rgba(31,56,100,.55) 0%, rgba(14,18,28,.95) 100%);
        border: 1px solid rgba(212,175,55,.28); box-shadow: 0 10px 28px rgba(0,0,0,.35), inset 0 1px 0 rgba(255,255,255,.05);
    }
    .brand-card img { width: 78%; max-width: 190px; height: auto; display: block; margin: 0 auto 6px;
        border-radius: 14px; filter: drop-shadow(0 6px 14px rgba(0,0,0,.45)); }
    .brand-line { height: 1px; margin: 10px 0 8px; background: linear-gradient(90deg, transparent, rgba(212,175,55,.55), transparent); }
    .brand-sub { font-size: 10px; letter-spacing: 2.4px; text-transform: uppercase; color: #D4AF37; font-weight: 700; }
    .login-brand { margin-bottom: 18px; }
    .user-badge { padding: 11px 12px !important; border-radius: 10px !important; font-size: 13px; }
    section[data-testid="stSidebar"] h3 { font-size: 13px !important; letter-spacing: 1.2px; text-transform: uppercase; color: #8FA0BD; }

    /* ---- sidebar module navigation ---- */
    .nav-title { font-size: 10px; letter-spacing: 2.4px; color: #5E6E8C; font-weight: 700; margin: 4px 6px 0; }
    .nav-group { font-size: 10.5px; letter-spacing: 1.7px; text-transform: uppercase; color: #D4AF37; font-weight: 700; margin: 14px 6px 4px; opacity: .92; }
    section[data-testid="stSidebar"] div[class*="st-key-nav_"] { margin-bottom: -10px; }
    section[data-testid="stSidebar"] div[class*="st-key-nav_"] button {
        justify-content: flex-start !important; background: transparent !important; color: #AEBBD2 !important;
        border: 1px solid transparent !important; border-left: 3px solid transparent !important; box-shadow: none !important;
        padding: 6px 12px !important; min-height: 0 !important; border-radius: 8px !important; font-size: 13.5px !important; font-weight: 500 !important;
    }
    section[data-testid="stSidebar"] div[class*="st-key-nav_"] button p { text-align: left !important; width: 100%; font-size: 13.5px !important; }
    section[data-testid="stSidebar"] div[class*="st-key-nav_"] button:hover { background: rgba(255,255,255,.06) !important; color: #FFFFFF !important; }
    section[data-testid="stSidebar"] div[class*="st-key-nav_"] button[kind="primary"],
    section[data-testid="stSidebar"] div[class*="st-key-nav_"] button[data-testid="stBaseButton-primary"] {
        background: linear-gradient(90deg, rgba(41,73,130,.9) 0%, rgba(31,56,100,.25) 100%) !important; color: #F5D77F !important;
        border-left: 3px solid #D4AF37 !important; font-weight: 700 !important; filter: none !important;
    }
    section[data-testid="stSidebar"] div[class*="st-key-nav_"] button[kind="primary"] p { font-weight: 700 !important; }

    /* ---- top bar (replaces the oversized banner) ---- */
    .erp-topbar {
        display: flex; justify-content: space-between; align-items: center; gap: 14px; flex-wrap: wrap;
        padding: 16px 22px; margin-bottom: 16px; border-radius: 12px;
        background: linear-gradient(120deg, #101828 0%, #16254A 100%);
        border: 1px solid rgba(255,255,255,.07); border-left: 4px solid #D4AF37;
        box-shadow: 0 4px 18px rgba(0,0,0,.3);
    }
    .erp-crumb { font-size: 11px; letter-spacing: 1.8px; text-transform: uppercase; color: #8FA0BD; font-weight: 600; }
    .erp-title { font-family: 'Plus Jakarta Sans','Inter',sans-serif; font-size: clamp(20px, 2.3vw, 28px); font-weight: 800; color: #F8FAFC; margin-top: 3px; letter-spacing: -.01em; }
    .erp-chips { display: flex; gap: 8px; flex-wrap: wrap; }
    .erp-chip { font-size: 12px; font-weight: 600; padding: 5px 12px; border-radius: 999px; color: #C9D4E8;
                background: rgba(255,255,255,.06); border: 1px solid rgba(255,255,255,.1); white-space: nowrap; }
    .erp-chip.live i { display: inline-block; width: 7px; height: 7px; border-radius: 50%; background: #22C55E; margin-right: 7px;
                       box-shadow: 0 0 0 3px rgba(34,197,94,.2); }

    /* ---- module bar (tabs) ---- */
    div[data-baseweb="tab-list"] {
        background: #0F1624 !important; padding: 5px 6px 0 !important; gap: 2px !important;
        border: 1px solid rgba(255,255,255,.07) !important; border-bottom: none !important; border-radius: 10px 10px 0 0 !important;
        flex-wrap: wrap !important; overflow: visible !important; margin-bottom: 0 !important;
    }
    .stTabs [data-baseweb="tab"] {
        background: transparent !important; color: #93A3BF !important; font-size: 13px !important; font-weight: 600 !important;
        padding: 10px 14px !important; border-radius: 8px 8px 0 0 !important; border-bottom: 2px solid transparent !important;
    }
    .stTabs [data-baseweb="tab"]:hover { background: rgba(255,255,255,.05) !important; color: #FFFFFF !important; }
    .stTabs [aria-selected="true"] {
        background: rgba(31,56,100,.6) !important; color: #F5D77F !important; box-shadow: none !important; border-bottom: 2px solid #D4AF37 !important;
    }
    div[data-baseweb="tab-highlight"] { background-color: #D4AF37 !important; height: 2px !important; }
    div[data-baseweb="tab-border"] { background-color: rgba(255,255,255,.08) !important; }
    div[data-baseweb="tab-panel"] { padding-top: 18px !important; }

    /* ---- KPI cards: never truncate the numbers ---- */
    .stMetric { min-height: 112px; padding: 16px 18px !important; border-radius: 12px !important; box-shadow: 0 2px 10px rgba(0,0,0,.28) !important; }
    .stMetric:hover { transform: none !important; }
    .stMetric [data-testid="stMetricValue"] { font-size: clamp(17px, 1.5vw, 24px) !important; line-height: 1.25 !important; }
    .stMetric [data-testid="stMetricValue"] > div { overflow: visible !important; text-overflow: clip !important; white-space: normal !important; word-break: break-word; }
    [data-testid="stMetricDelta"] { font-size: 12px !important; }

    /* ---- headings, buttons, inputs ---- */
    [data-testid="stMain"] h3, section.main h3 { font-size: 1.12rem !important; font-weight: 700 !important; border-left: 3px solid #D4AF37; padding-left: 10px; margin-top: .6rem; }
    [data-testid="stMain"] h4, section.main h4 { font-size: 1rem !important; font-weight: 700 !important; color: #E2E8F0; }
    .stButton > button, .stDownloadButton > button { border-radius: 9px !important; font-weight: 600 !important; border: 1px solid rgba(255,255,255,.14) !important; }
    .stButton > button[kind="primary"], .stDownloadButton > button[kind="primary"], .stFormSubmitButton > button[kind="primary"] {
        background: linear-gradient(135deg, #D4AF37 0%, #B8962E 100%) !important; color: #101828 !important; border: none !important; font-weight: 700 !important;
    }
    .stButton > button[kind="primary"]:hover, .stDownloadButton > button[kind="primary"]:hover { filter: brightness(1.08); }
    div[data-baseweb="select"] > div, .stTextInput input, .stNumberInput input, .stDateInput input { border-radius: 9px !important; }
    div[data-testid="stDataFrame"] { box-shadow: 0 2px 10px rgba(0,0,0,.22); }
    hr { border-color: rgba(255,255,255,.07) !important; }
    </style>
""", unsafe_allow_html=True)

# --- VISUAL POLISH LAYER (glass cards, softer depth, smoother motion) ---
st.markdown("""
    <style>
    .stApp {
        background:
            radial-gradient(900px 500px at 8% -5%, rgba(74,137,220,.16) 0%, transparent 60%),
            radial-gradient(700px 420px at 100% 0%, rgba(212,175,55,.10) 0%, transparent 55%),
            linear-gradient(180deg, #0B0F18 0%, #0A0D14 100%) !important;
    }
    .block-container { animation: erpFade .35s ease both; }
    @keyframes erpFade { from { opacity: 0; transform: translateY(6px); } to { opacity: 1; transform: none; } }

    /* KPI cards */
    .stMetric {
        position: relative; overflow: hidden;
        background: linear-gradient(155deg, rgba(255,255,255,.055) 0%, rgba(255,255,255,.015) 100%) !important;
        border: 1px solid rgba(255,255,255,.09) !important;
        border-radius: 16px !important;
        box-shadow: 0 8px 26px rgba(0,0,0,.35), inset 0 1px 0 rgba(255,255,255,.06) !important;
        backdrop-filter: blur(8px);
        transition: transform .18s ease, border-color .18s ease, box-shadow .18s ease;
    }
    .stMetric::before {
        content: ""; position: absolute; left: 0; top: 0; bottom: 0; width: 3px;
        background: linear-gradient(180deg, #F3D26A, #D4AF37 55%, rgba(212,175,55,.15));
    }
    .stMetric:hover { transform: translateY(-2px) !important; border-color: rgba(212,175,55,.45) !important;
                      box-shadow: 0 14px 32px rgba(0,0,0,.45) !important; }
    .stMetric [data-testid="stMetricLabel"] p { font-size: 11.5px !important; letter-spacing: 1.3px; text-transform: uppercase;
                      color: #8FA0BD !important; font-weight: 700 !important; }
    .stMetric [data-testid="stMetricValue"] { font-family: 'Plus Jakarta Sans','Inter',sans-serif; font-weight: 800 !important;
                      color: #F8FAFC !important; letter-spacing: -.01em; }

    /* top bar */
    .erp-topbar { border-radius: 16px !important; border: 1px solid rgba(212,175,55,.22) !important; border-left: 4px solid #D4AF37 !important;
                  box-shadow: 0 10px 30px rgba(0,0,0,.4), inset 0 1px 0 rgba(255,255,255,.05) !important; }
    .erp-chip { backdrop-filter: blur(6px); }

    /* tables, expanders, inputs */
    div[data-testid="stDataFrame"] { border-radius: 14px; overflow: hidden; border: 1px solid rgba(255,255,255,.08); }
    div[data-testid="stExpander"] { border: 1px solid rgba(255,255,255,.08) !important; border-radius: 14px !important;
                      background: rgba(255,255,255,.025); overflow: hidden; }
    div[data-testid="stExpander"] summary:hover { background: rgba(212,175,55,.07); }
    div[data-testid="stPlotlyChart"] { background: rgba(255,255,255,.02); border: 1px solid rgba(255,255,255,.07);
                      border-radius: 16px; padding: 6px 6px 0; }
    .stButton > button, .stDownloadButton > button { transition: transform .15s ease, filter .15s ease, box-shadow .15s ease; }
    .stButton > button:hover, .stDownloadButton > button:hover { transform: translateY(-1px); box-shadow: 0 6px 16px rgba(0,0,0,.35); }
    .stButton > button[kind="primary"], .stDownloadButton > button[kind="primary"] { box-shadow: 0 6px 18px rgba(212,175,55,.25); }
    .stTextInput input, .stNumberInput input, .stDateInput input, div[data-baseweb="select"] > div {
        background: rgba(255,255,255,.04) !important; border: 1px solid rgba(255,255,255,.12) !important; }
    .stTextInput input:focus, .stNumberInput input:focus { border-color: #D4AF37 !important; box-shadow: 0 0 0 3px rgba(212,175,55,.18) !important; }
    div[data-testid="stProgress"] > div > div > div { background: linear-gradient(90deg, #4A89DC, #D4AF37) !important; border-radius: 99px; }
    [data-testid="stMain"] h3 { border-left: 4px solid #D4AF37 !important; background: linear-gradient(90deg, rgba(212,175,55,.10), transparent 60%);
                      padding: 6px 12px !important; border-radius: 0 10px 10px 0; }
    .info-box, .warn-box, .health-ok { border-radius: 14px !important; box-shadow: 0 4px 16px rgba(0,0,0,.25); }
    </style>
""", unsafe_allow_html=True)

# --- HELPERS ---
@st.cache_resource(show_spinner=False)
def _eth_store():
    return {}

def _eth_dict(x):
    """Ethiopian calendar conversion, remembered across reruns (the same dates repeat thousands of times)."""
    store = _eth_store()
    v = store.get(x)
    if v is None:
        v = Kenat(x).get_ethiopian()
        if len(store) > 30000:
            store.clear()
        store[x] = v
    return v

def _resolve_sheet_url():
    for key in ("bed_solution_url", "BED_SOLUTION_URL", "bed solution_url", "BED_SOLUTION_url", "sheet_url", "liq_url"):
        val = st.secrets.get(key)
        if val and str(val).strip():
            return str(val).strip()
    return ""

def to_ethiopian(date_val):
    if pd.isna(date_val):
        return ""
    try:
        k = Kenat(date_val.date() if hasattr(date_val, "date") else date_val)
        return k.format({"lang": "english"})
    except Exception:
        return str(date_val)

def get_eth_month_label(y, m):
    eth_months = [
        "Meskerem", "Tikimt", "Hidar", "Tahsas", "Tir", "Yekatit",
        "Megabit", "Miazia", "Ginbot", "Sene", "Hamle", "Nehase", "Pagume"
    ]
    try:
        y_int, m_int = int(y), int(m)
        if y_int > 0 and 1 <= m_int <= 13:
            return f"{eth_months[m_int - 1]} {y_int}"
    except Exception:
        pass
    return "Unknown Date"

def extract_id(val):
    if pd.isna(val):
        return ""
    s = str(val).strip()
    if not s or s.lower() in ("nan", "none"):
        return ""
    if "(" in s and ")" in s:
        return s.split("(")[-1].replace(")", "").strip()
    return s

def format_employee_name(val):
    if pd.isna(val):
        return "Unassigned"
    s = str(val).strip()
    if not s or s.lower() in ("nan", "none", "<na>", "unassigned"):
        return "Unassigned"
    if "(" in s:
        s = s.split("(")[0].strip()
    return s.title() if s else "Unassigned"

SISTER_COMPANIES = {"liq", "sofabet"}

def is_sister_company_borrow(emp_name):
    cleaned = format_employee_name(emp_name).strip().lower()
    return cleaned in SISTER_COMPANIES

def clean_numeric_col(series, default=0.0):
    if series is None:
        return pd.Series(dtype=float)
    cleaned = (
        series.astype(str)
        .str.replace(",", "", regex=False)
        .str.replace("ETB", "", regex=False)
        .str.replace("birr", "", case=False, regex=True)
        .str.strip()
    )
    return pd.to_numeric(cleaned, errors="coerce").fillna(default)

def safe_div(numerator, denominator, default=0.0):
    try:
        num = float(numerator)
        den = float(denominator)
        if pd.isna(num) or pd.isna(den) or den == 0.0:
            return float(default)
        return num / den
    except Exception:
        return float(default)

def normalize_payment_type(val):
    s = str(val or "").strip().title()
    return "Credit" if s == "Credit" else "Cash"

def get_material_category_map(df_mat):
    """Safely extracts Material_ID -> Category mapping from Materials tab."""
    if df_mat is None or df_mat.empty or "Material_ID" not in df_mat.columns:
        return {}
    cat_col = None
    for candidate in ["Category", "Material_Category", "Type", "Material_Type", "Group"]:
        if candidate in df_mat.columns:
            cat_col = candidate
            break
    if not cat_col:
        return {}
    cat_map = {}
    for _, row in df_mat.iterrows():
        m_id = str(row.get("Material_ID", "")).strip()
        c_val = str(row.get(cat_col, "")).strip()
        if m_id:
            cat_map[m_id] = c_val if (c_val and c_val.lower() not in ("nan", "none", "<na>")) else "Uncategorized"
    return cat_map

def style_plotly_chart(fig, height=360):
    fig.update_layout(
        template="plotly_dark",
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(16, 22, 34, 0.55)",
        font=dict(family="Inter, sans-serif", color="#E2E8F0", size=12),
        colorway=["#D4AF37", "#4A89DC", "#2DD4BF", "#A78BFA", "#F472B6", "#FB923C"],
        hoverlabel=dict(bgcolor="#101828", bordercolor="#D4AF37", font=dict(family="Inter, sans-serif", color="#F8FAFC")),
        bargap=0.28,
        height=height,
        margin=dict(l=16, r=16, t=42, b=16),
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1)
    )
    fig.update_xaxes(showgrid=False, linecolor="rgba(255,255,255,0.12)")
    fig.update_yaxes(gridcolor="rgba(255,255,255,0.08)", linecolor="rgba(255,255,255,0.12)", zeroline=False)
    fig.update_traces(marker_line_width=0, selector=dict(type="bar"))
    return fig

def get_google_creds():
    scope = ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]
    try:
        if "gcp_service_account" in st.secrets:
            secret_data = st.secrets["gcp_service_account"]
            if "key_base64" in secret_data:
                json_str = base64.b64decode(secret_data["key_base64"]).decode("utf-8")
                key_dict = json.loads(json_str)
                return service_account.Credentials.from_service_account_info(key_dict, scopes=scope)
            return service_account.Credentials.from_service_account_info(secret_data, scopes=scope)
    except Exception:
        pass
    return service_account.Credentials.from_service_account_file("key.json", scopes=scope)

# ---------- Google Sheets access layer (quota-aware) ----------
_READ_LIMIT_PER_MIN = 60   # default per-user Sheets API quota; adjust if your Cloud project differs

@st.cache_resource(show_spinner=False)
def _api_log():
    return {"t": [], "lock": threading.Lock()}

def note_api(n=1):
    """Record real Google API requests (shared by all sessions) so the sidebar can show the live budget."""
    log = _api_log()
    now = time.time()
    with log["lock"]:
        log["t"] = [x for x in log["t"] if now - x < 60] + [now] * int(n)

def api_calls_last_minute():
    log = _api_log()
    now = time.time()
    with log["lock"]:
        log["t"] = [x for x in log["t"] if now - x < 60]
        return len(log["t"])

def gs_retry(fn, *args, tries=4, **kwargs):
    """Call a gspread function, backing off on 429 / 5xx instead of crashing."""
    delay = 1.5
    for attempt in range(tries):
        note_api()
        try:
            return fn(*args, **kwargs)
        except gspread.exceptions.APIError as e:
            code = getattr(getattr(e, "response", None), "status_code", 0)
            if code in (429, 500, 502, 503) and attempt < tries - 1:
                time.sleep(delay)
                delay *= 2
                continue
            raise

@st.cache_resource(ttl=1800, show_spinner=False)
def _spreadsheet_handle(url):
    return gspread.authorize(get_google_creds()).open_by_url(url)

def _get_sheets_global():
    sheet_url = _resolve_sheet_url()
    if not sheet_url:
        raise ValueError("Missing Google Sheet URL in Streamlit Secrets.")
    return _spreadsheet_handle(sheet_url)

@st.cache_resource(show_spinner=False)
def _ws_registry():
    return {"ws": {}, "ready": set()}

def _worksheet(ws_name):
    reg = _ws_registry()
    ws = reg["ws"].get(ws_name)
    if ws is None:
        ws = gs_retry(_get_sheets_global().worksheet, ws_name)
        reg["ws"][ws_name] = ws
    return ws

def _ensure_sheet(ws_name, headers):
    reg = _ws_registry()
    try:
        ws = _worksheet(ws_name)
    except gspread.WorksheetNotFound:
        ws = gs_retry(_get_sheets_global().add_worksheet, title=ws_name, rows=2000, cols=len(headers))
        gs_retry(ws.append_row, headers)
        reg["ws"][ws_name] = ws
        reg["ready"].add(ws_name)
        return ws
    if ws_name not in reg["ready"]:          # header check once per server process, not on every click
        first_row = [str(h).strip() for h in gs_retry(ws.row_values, 1)]
        if not first_row or (first_row[0] != headers[0] and not set(headers) <= set(first_row)):
            gs_retry(ws.insert_row, headers, index=1)
        reg["ready"].add(ws_name)
    return ws

@st.cache_data(ttl=45, show_spinner=False)
def read_sheet_records(ws_name):
    """Cached read of one worksheet as a list of dicts. Raises on API failure so callers can show it."""
    all_vals = gs_retry(_worksheet(ws_name).get_all_values)
    if not all_vals or len(all_vals) < 2:
        return []
    headers = [str(h).strip() for h in all_vals[0]]
    if not headers or headers[0] == "":
        return []
    data = []
    for row in all_vals[1:]:
        if not any(row):
            continue
        row = list(row) + [""] * (len(headers) - len(row)) if len(row) < len(headers) else list(row)[:len(headers)]
        data.append(dict(zip(headers, row)))
    return data

def append_purchases(ws, records):
    """Write each value under its own column name, whatever the column order."""
    vals = gs_retry(ws.get_all_values)
    hdr = [str(h).strip() for h in vals[0]] if vals else []
    second = [str(h).strip() for h in vals[1]] if len(vals) > 1 else []
    if "Purchase_ID" in second and "Purchase_ID" not in hdr:
        raise ValueError("Purchases sheet has an extra header in row 1. Delete row 1, then approve again.")
    missing = [k for k in records[0] if k not in hdr]
    if missing:
        raise ValueError(f"Purchases sheet is missing columns: {', '.join(missing)}")

    def _cell(row, name):
        i = hdr.index(name)
        return str(row[i]).strip() if i < len(row) else ""

    used = [n for n, r in enumerate(vals, start=1) if _cell(r, "Material_ID")]
    start = max(used, default=1) + 1
    last_no = 0
    if "Purchase_ID" in hdr:
        for r in vals[1:start - 1]:
            digits = "".join(c for c in _cell(r, "Purchase_ID") if c.isdigit())
            last_no = max(last_no, int(digits or 0))

    cells = []
    for row_no, rec in enumerate(records, start=start):
        rec = dict(rec)
        if "Purchase_ID" in hdr:
            current = _cell(vals[row_no - 1], "Purchase_ID") if row_no <= len(vals) else ""
            last_no = int("".join(c for c in current if c.isdigit()) or last_no + 1)
            rec["Purchase_ID"] = current or f"Pur-{last_no}"
        cells += [gspread.Cell(row_no, hdr.index(k) + 1, v) for k, v in rec.items()]

    end = start + len(records) - 1
    if end > ws.row_count:
        gs_retry(ws.add_rows, end - ws.row_count)
    gs_retry(ws.update_cells, cells, value_input_option="USER_ENTERED")


def _get_all_records_robust(ws):
    try:
        all_vals = ws.get_all_values()
        if not all_vals or len(all_vals) < 2:
            return []
        headers = [str(h).strip() for h in all_vals[0]]
        if not headers or headers[0] == "":
            return []
        data = []
        for row in all_vals[1:]:
            if not any(row):
                continue
            if len(row) < len(headers):
                row = list(row) + [""] * (len(headers) - len(row))
            elif len(row) > len(headers):
                row = list(row)[:len(headers)]
            data.append(dict(zip(headers, row)))
        return data
    except Exception:
        return []

def _find_all_matching_rows(ws, match_fn):
    out = []
    try:
        all_vals = ws.get_all_values()
        if not all_vals or len(all_vals) < 2:
            return out
        headers = [str(h).strip() for h in all_vals[0]]
        for i, row in enumerate(all_vals[1:], start=2):
            padded = list(row) + [""] * (len(headers) - len(row))
            rec = dict(zip(headers, padded))
            try:
                if match_fn(rec):
                    out.append(i)
            except Exception:
                continue
    except Exception:
        pass
    return out

# ============================================================
# ADVANCED ERP ENGINES (pure pandas - no Google API calls, safe to run on every rerun)
# ============================================================
import math as _math

def _id_set(df, col):
    if df is None or df.empty or col not in df.columns:
        return set()
    return {str(v).strip() for v in df[col].dropna() if str(v).strip() not in ("", "nan", "None", "<NA>")}

def compute_reorder_plan(df_mat, current_stock, issues_df, df_pur, df_sup,
                         lead_days=7, cover_days=30, window_days=60):
    """
    Suggest what to buy. Daily burn = qty issued in the last `window_days` of recorded activity.
    Target stock = burn x (lead_days + cover_days), never below the material's Reorder_Level.
    """
    cols = ["Priority", "Material_ID", "Material_Name", "On_Hand", "Reorder_Level", "Daily_Burn",
            "Days_Left", "Suggested_Qty", "Last_Supplier", "Last_Unit_Cost", "Est_Cost_ETB", "Why"]
    if df_mat is None or df_mat.empty or "Material_ID" not in df_mat.columns:
        return pd.DataFrame(columns=cols)

    burn = {}
    if issues_df is not None and not issues_df.empty and {"Date", "Material_ID", "Qty"} <= set(issues_df.columns):
        iss = issues_df[["Date", "Material_ID", "Qty"]].copy()
        iss["Date"] = pd.to_datetime(iss["Date"], errors="coerce")
        iss["Qty"] = pd.to_numeric(iss["Qty"], errors="coerce").fillna(0.0)
        iss = iss.dropna(subset=["Date"])
        if not iss.empty:
            anchor = min(iss["Date"].max().normalize(), pd.Timestamp.today().normalize())
            since = anchor - pd.Timedelta(days=int(window_days))
            recent = iss[(iss["Date"] > since) & (iss["Date"] <= anchor + pd.Timedelta(days=1))]
            burn = (recent.groupby("Material_ID")["Qty"].sum() / max(1, int(window_days))).to_dict()

    last_sup, last_cost = {}, {}
    if df_pur is not None and not df_pur.empty and "Material_ID" in df_pur.columns:
        p = df_pur.sort_values(by="Date") if "Date" in df_pur.columns else df_pur
        sup_name = dict(zip(df_sup["Supplier_ID"], df_sup["Supplier_Name"])) if (
            df_sup is not None and not df_sup.empty and {"Supplier_ID", "Supplier_Name"} <= set(df_sup.columns)) else {}
        for m_id, g in p.groupby("Material_ID"):
            lr = g.iloc[-1]
            sid = str(lr.get("Supplier_ID", "")).strip()
            last_sup[m_id] = sup_name.get(sid, sid)
            try:
                last_cost[m_id] = float(lr.get("Unit_Cost", 0.0) or 0.0)
            except Exception:
                last_cost[m_id] = 0.0

    rows = []
    for _, m in df_mat.iterrows():
        m_id = str(m.get("Material_ID", "")).strip()
        if not m_id:
            continue
        name = str(m.get("Material_Name", m_id)).strip()
        try:
            rl = float(m.get("Reorder_Level", 0) or 0)
        except Exception:
            rl = 0.0
        on_hand = float(current_stock.get(m_id, 0.0) or 0.0)
        b = float(burn.get(m_id, 0.0))
        days_left = (on_hand / b) if (b > 0 and on_hand > 0) else (0.0 if on_hand <= 0 and b > 0 else 999.0)
        target = max(b * (lead_days + cover_days), rl)
        need = target - on_hand
        if need <= 0.0001:
            continue
        qty = float(_math.ceil(need))
        if on_hand <= 0 and b > 0:
            prio, why = "1-Critical", "Out of stock but still being consumed"
        elif b > 0 and days_left <= lead_days:
            prio, why = "1-Critical", f"Runs out in {days_left:.1f}d - before a {lead_days}d delivery can arrive"
        elif rl > 0 and on_hand <= rl:
            prio, why = "2-High", "At or below reorder level"
        elif b > 0 and days_left <= lead_days + cover_days:
            prio, why = "3-Plan", f"Only {days_left:.0f}d of cover left"
        else:
            prio, why = "3-Plan", "Below target stock"
        uc = float(last_cost.get(m_id, 0.0))
        rows.append({"Priority": prio, "Material_ID": m_id, "Material_Name": name, "On_Hand": on_hand,
                     "Reorder_Level": rl, "Daily_Burn": b, "Days_Left": days_left, "Suggested_Qty": qty,
                     "Last_Supplier": last_sup.get(m_id, ""), "Last_Unit_Cost": uc,
                     "Est_Cost_ETB": qty * uc, "Why": why})
    if not rows:
        return pd.DataFrame(columns=cols)
    return pd.DataFrame(rows, columns=cols).sort_values(by=["Priority", "Days_Left"]).reset_index(drop=True)


def compute_ap_aging(df_op_pay, df_pur, df_pay, df_sup, as_of=None):
    """
    Supplier payables aging. Payments are applied to the OLDEST charges first (opening balance, then credit
    purchases by date). What is still unpaid is bucketed by the age of the charge.
    """
    as_of = pd.Timestamp(as_of if as_of is not None else pd.Timestamp.today()).normalize()
    bucket_cols = ["Opening_Unaged", "0-30", "31-60", "61-90", "90+"]
    opening, dated, paid = defaultdict(float), defaultdict(list), defaultdict(float)

    if df_op_pay is not None and not df_op_pay.empty and {"Supplier_ID", "Amount_Owed"} <= set(df_op_pay.columns):
        for _, r in df_op_pay.iterrows():
            sid = str(r["Supplier_ID"]).strip()
            if sid and sid not in ("nan", "None", "<NA>"):
                opening[sid] += float(r["Amount_Owed"] or 0.0)
    if df_pur is not None and not df_pur.empty and {"Supplier_ID", "Qty", "Unit_Cost", "Payment_Type"} <= set(df_pur.columns):
        cr = df_pur[df_pur["Payment_Type"] == "Credit"]
        for _, r in cr.iterrows():
            sid = str(r["Supplier_ID"]).strip()
            if sid and sid not in ("nan", "None", "<NA>"):
                dated[sid].append((r.get("Date"), float(r["Qty"]) * float(r["Unit_Cost"])))
    if df_pay is not None and not df_pay.empty and {"Supplier_ID", "Amount"} <= set(df_pay.columns):
        for _, r in df_pay.iterrows():
            sid = str(r["Supplier_ID"]).strip()
            if sid and sid not in ("nan", "None", "<NA>"):
                paid[sid] += float(r["Amount"] or 0.0)

    sup_name = dict(zip(df_sup["Supplier_ID"], df_sup["Supplier_Name"])) if (
        df_sup is not None and not df_sup.empty and {"Supplier_ID", "Supplier_Name"} <= set(df_sup.columns)) else {}

    out = []
    for sid in sorted(set(opening) | set(dated) | set(paid)):
        remaining_pay = paid.get(sid, 0.0)
        charges = []
        op = opening.get(sid, 0.0)
        if op < 0:                       # a negative opening balance is an advance we already hold
            remaining_pay += -op
        elif op > 0:
            charges.append((pd.NaT, op))
        ds = [(d if pd.notna(d) else pd.NaT, a) for d, a in dated.get(sid, [])]
        ds_ok = sorted([x for x in ds if pd.notna(x[0])], key=lambda x: x[0])
        ds_bad = [x for x in ds if pd.isna(x[0])]
        charges += ds_ok + ds_bad
        b = {c: 0.0 for c in bucket_cols}
        oldest = 0
        for d, amt in charges:
            take = min(remaining_pay, amt)
            remaining_pay -= take
            left = amt - take
            if left <= 0.005:
                continue
            if pd.isna(d):
                b["Opening_Unaged"] += left
                continue
            age = max(0, int((as_of - pd.Timestamp(d).normalize()).days))
            oldest = max(oldest, age)
            key = "0-30" if age <= 30 else "31-60" if age <= 60 else "61-90" if age <= 90 else "90+"
            b[key] += left
        total = sum(b.values())
        advance = max(0.0, remaining_pay)
        if total <= 0.005 and advance <= 0.005:
            continue
        row = {"Supplier_ID": sid, "Supplier_Name": sup_name.get(sid, sid)}
        row.update(b)
        row.update({"Total_Outstanding": total, "Advance_Credit": advance, "Oldest_Open_Days": oldest})
        out.append(row)
    cols = ["Supplier_ID", "Supplier_Name"] + bucket_cols + ["Total_Outstanding", "Advance_Credit", "Oldest_Open_Days"]
    if not out:
        return pd.DataFrame(columns=cols)
    return pd.DataFrame(out, columns=cols).sort_values(by="Total_Outstanding", ascending=False).reset_index(drop=True)


def run_integrity_checks(df_mat, df_sup, df_pur, df_issues, df_pay, df_sales, df_prod, current_stock, missing_batches):
    """Cheap, in-memory data-quality audit. Returns a DataFrame: Severity, Area, Issue, Count, Examples."""
    found = []
    today = pd.Timestamp.today().normalize()

    def add(sev, area, issue, count, examples=""):
        if count:
            found.append({"Severity": sev, "Area": area, "Issue": issue, "Count": int(count), "Examples": str(examples)[:140]})

    def ex(vals, n=5):
        vals = [str(v) for v in list(vals)[:n]]
        return ", ".join(vals)

    mat_ids, sup_ids = _id_set(df_mat, "Material_ID"), _id_set(df_sup, "Supplier_ID")

    if df_pur is not None and not df_pur.empty:
        pm = _id_set(df_pur, "Material_ID") - mat_ids
        add("High", "Purchases", "Material_ID not found in Materials master", len(pm), ex(sorted(pm)))
        ps = _id_set(df_pur, "Supplier_ID") - sup_ids
        add("High", "Purchases", "Supplier_ID not found in Suppliers master", len(ps), ex(sorted(ps)))
        if {"Qty", "Unit_Cost"} <= set(df_pur.columns):
            bad = df_pur[(df_pur["Qty"] <= 0) | (df_pur["Unit_Cost"] <= 0)]
            add("High", "Purchases", "Rows with zero/negative quantity or unit cost", len(bad))
            key = [c for c in ["Date", "Supplier_ID", "Material_ID", "Qty", "Unit_Cost"] if c in df_pur.columns]
            if len(key) >= 4:
                dup = df_pur.duplicated(subset=key, keep=False)
                add("Medium", "Purchases", "Identical purchase rows (possible double entry)", int(dup.sum()) // 2 or int(dup.sum()))
            pos = df_pur[df_pur["Unit_Cost"] > 0]
            g = pos.groupby("Material_ID")["Unit_Cost"]
            med, cnt = g.transform("median"), g.transform("count")
            out = pos[(cnt >= 4) & ((pos["Unit_Cost"] > 3 * med) | (pos["Unit_Cost"] < med / 3.0))]
            add("Medium", "Purchases", "Unit cost >3x or <1/3 of that material's median (typo?)", len(out),
                ex(out["Material_ID"].unique()))
        if "Date" in df_pur.columns:
            add("Medium", "Purchases", "Missing or unreadable date", int(df_pur["Date"].isna().sum()))
            add("Medium", "Purchases", "Dated in the future", int((df_pur["Date"] > today + pd.Timedelta(days=1)).sum()))

    if df_issues is not None and not df_issues.empty:
        im = _id_set(df_issues, "Material_ID") - mat_ids
        add("High", "Material Issues", "Material_ID not found in Materials master", len(im), ex(sorted(im)))
        if "Qty" in df_issues.columns:
            add("Medium", "Material Issues", "Rows with zero/negative quantity", int((df_issues["Qty"] <= 0).sum()))
        if "Date" in df_issues.columns:
            add("Medium", "Material Issues", "Missing or unreadable date", int(df_issues["Date"].isna().sum()))
            add("Medium", "Material Issues", "Dated in the future", int((df_issues["Date"] > today + pd.Timedelta(days=1)).sum()))

    if df_pay is not None and not df_pay.empty:
        pp = _id_set(df_pay, "Supplier_ID") - sup_ids
        add("High", "Supplier Payments", "Supplier_ID not found in Suppliers master", len(pp), ex(sorted(pp)))
        if "Date" in df_pay.columns:
            add("Medium", "Supplier Payments", "Missing or unreadable date", int(df_pay["Date"].isna().sum()))

    if df_sales is not None and not df_sales.empty and "Date" in df_sales.columns:
        add("Medium", "Sales", "Missing or unreadable date", int(df_sales["Date"].isna().sum()))
    if missing_batches:
        add("High", "Sales", "Sales reference a Batch_ID with no production record (COGS = 0)", len(missing_batches), ex(missing_batches))

    if df_prod is not None and not df_prod.empty and "Batch_ID" in df_prod.columns:
        dup_b = df_prod[df_prod["Batch_ID"].duplicated(keep=False)]["Batch_ID"].unique()
        add("Medium", "Production", "Batch_ID appears on more than one production row", len(dup_b), ex(dup_b))

    neg = [k for k, v in (current_stock or {}).items() if float(v) < 0]
    add("High", "Inventory", "Negative stock balance (issued more than received)", len(neg), ex(sorted(neg)))

    cols = ["Severity", "Area", "Issue", "Count", "Examples"]
    if not found:
        return pd.DataFrame(columns=cols)
    order = {"High": 0, "Medium": 1, "Low": 2}
    return pd.DataFrame(found, columns=cols).sort_values(by="Severity", key=lambda s: s.map(order)).reset_index(drop=True)

# ============================================================
# PROFESSIONAL PDF REPORT ENGINE (bed solution BRANDING)
# ============================================================
class BEDSOLUTIONReportPDF(FPDF):
    def __init__(self, font_name="Helvetica"):
        super().__init__()
        self.font_name = font_name
        self.set_auto_page_break(auto=True, margin=22)
        self.set_margins(10, 10, 10)

    def footer(self):
        self.set_y(self.h - 15)
        self.set_draw_color(212, 175, 55)
        self.set_line_width(0.3)
        self.line(10, self.get_y(), self.w - 10, self.get_y())
        self.set_y(self.h - 12)
        self.set_font(self.font_name, "", 7)
        self.set_text_color(140, 140, 140)
        self.cell(0, 5, f"bed solution  |  Confidential Audit Report  |  Page {self.page_no()}", align="C")

def _init_pdf(fonts_available):
    if fonts_available:
        try:
            pdf = BEDSOLUTIONReportPDF("DejaVu")
            pdf.add_font("DejaVu", "", "DejaVuSans.ttf")
            pdf.add_font("DejaVu", "B", "DejaVuSans-Bold.ttf")
            return pdf
        except Exception:
            pass
    return BEDSOLUTIONReportPDF("Helvetica")

def _draw_report_header(pdf, f_name, title, subtitle):
    NAVY, GOLD = (31, 56, 100), (212, 175, 55)
    LIGHT_GRAY = (245, 247, 250)

    pdf.set_fill_color(*NAVY)
    pdf.rect(0, 0, pdf.w, 22, "F")
    pdf.set_fill_color(*GOLD)
    pdf.rect(0, 22, pdf.w, 1.5, "F")

    text_x = 10
    clean_logo = get_clean_logo_path()
    logo_path = clean_logo or find_logo_path()
    if logo_path:
        try:
            lw, lh = _logo_size_mm(logo_path, max_h=15.0, max_w=40.0)
            if not clean_logo:                                    # original file: put it on a white badge
                pdf.set_fill_color(255, 255, 255)
                pdf.rect(8, 2, lw + 4, 18, "F")
            pdf.image(logo_path, x=10, y=2 + (18 - lh) / 2, w=lw, h=lh)
            text_x = 10 + lw + 6
        except Exception:
            text_x = 10

    brand_name = "bed solution"

    pdf.set_xy(text_x, 5); pdf.set_font(f_name, "B", 16); pdf.set_text_color(*GOLD)
    pdf.cell(0, 8, brand_name, ln=True, align="L")

    pdf.set_xy(text_x, 13); pdf.set_font(f_name, "", 8); pdf.set_text_color(230, 230, 230)
    pdf.cell(0, 4, "Quality bed Manufacturing", align="L")

    pdf.set_y(7); pdf.set_x(10); pdf.set_font(f_name, "B", 9); pdf.set_text_color(*GOLD)
    pdf.cell(0, 8, "OFFICIAL AUDIT REPORT", align="R")

    pdf.set_y(30); pdf.set_font(f_name, "B", 13); pdf.set_text_color(*NAVY)
    pdf.cell(0, 8, title, ln=True, align="C")

    pdf.set_font(f_name, "", 9); pdf.set_text_color(110, 110, 110)
    pdf.cell(0, 5, subtitle, ln=True, align="C")
    pdf.ln(3)

    meta_y = pdf.get_y()
    pdf.set_fill_color(*LIGHT_GRAY); pdf.set_draw_color(*GOLD); pdf.set_line_width(0.3)
    pdf.rect(10, meta_y, pdf.w - 20, 8, "DF")

    pdf.set_y(meta_y + 2); pdf.set_x(10); pdf.set_font(f_name, "", 8); pdf.set_text_color(60, 60, 60)
    gen_eth = to_ethiopian(pd.Timestamp.now())
    gen_greg = datetime.datetime.now().strftime("%b %d, %Y  %H:%M")
    pdf.cell(0, 4, f"Generated: {gen_greg}     |     {gen_eth} EC", ln=True, align="C")
    pdf.ln(4)

def _draw_table(pdf, f_name, headers, rows, font_size=6):
    NAVY, WHITE = (31, 56, 100), (255, 255, 255)
    LIGHT_GRAY, DARK = (245, 247, 250), (50, 50, 50)
    col_w = (pdf.w - 20) / max(1, len(headers))

    def _header_row():
        pdf.set_fill_color(*NAVY); pdf.set_text_color(*WHITE); pdf.set_font(f_name, "B", font_size + 0.5)
        pdf.set_x(10)
        for h in headers:
            pdf.cell(col_w, 6, h, border=0, align="C", fill=True)
        pdf.ln()

    _header_row()

    if not rows:
        pdf.set_font(f_name, "", font_size + 1); pdf.set_text_color(150, 150, 150)
        pdf.cell(0, 10, "No records found for this period.", ln=True, align="C")
        return

    pdf.set_font(f_name, "", font_size); pdf.set_text_color(*DARK)

    def _fit(text):
        s = str(text).strip().replace("\n", " ").replace("\r", "")
        if not s or s.lower() in ("nan", "none"):
            return ""
        while pdf.get_string_width(s) > (col_w - 1) and len(s) > 1:
            s = s[:-1]
        return s

    for i, row in enumerate(rows):
        if pdf.get_y() + 5 > pdf.h - pdf.b_margin - 5:
            pdf.add_page()
            _header_row()
            pdf.set_font(f_name, "", font_size); pdf.set_text_color(*DARK)

        pdf.set_fill_color(*(LIGHT_GRAY if i % 2 == 0 else WHITE))
        pdf.set_x(10)
        for item in row:
            pdf.cell(col_w, 5, _fit(item), border=0, align="C", fill=True)
        pdf.ln()

def _draw_total_box(pdf, f_name, label, amount):
    NAVY, GOLD, WHITE = (31, 56, 100), (212, 175, 55), (255, 255, 255)
    pdf.ln(6)
    if pdf.get_y() + 20 > pdf.h - pdf.b_margin:
        pdf.add_page()

    box_w = 90; box_x = pdf.w - 10 - box_w; box_y = pdf.get_y()

    pdf.set_fill_color(*GOLD); pdf.rect(box_x, box_y, 3, 16, "F")
    pdf.set_fill_color(*NAVY); pdf.rect(box_x + 3, box_y, box_w - 3, 16, "F")

    pdf.set_xy(box_x + 8, box_y + 2); pdf.set_font(f_name, "B", 8); pdf.set_text_color(*GOLD)
    pdf.cell(box_w - 11, 5, label.upper(), ln=True, align="L")

    pdf.set_xy(box_x + 8, box_y + 8); pdf.set_font(f_name, "B", 13); pdf.set_text_color(*WHITE)
    pdf.cell(box_w - 11, 6, f"ETB {amount:,.2f}", ln=True, align="R")

# --- PDF GENERATORS ---
def _gsum_by_material(df, value_fn):
    """Sum a per-row value series grouped by Material_ID. Safe on empty frames."""
    if df is None or df.empty or "Material_ID" not in df.columns:
        return {}
    return value_fn(df).groupby(df["Material_ID"]).sum().to_dict()

def compute_stock_audit(df_mat, df_op_stock, pre_pur, cur_pur, pre_iss, cur_iss, mat_cat_map):
    """
    Cash-value stock reconciliation per material, with category.
    Opening (ETB) = opening-stock value + purchases before month - issue cost before month
    Closing (ETB) = Opening + In - Out   (always foots)
    Any entry without a valid Material_ID is shown as one extra line so totals match the books.
    """
    qty = lambda d: d["Qty"].astype(float)
    val = lambda d: d["Qty"].astype(float) * d["Unit_Cost"].astype(float)
    cost = lambda d: d["Cost"].astype(float)

    op_q, op_v = _gsum_by_material(df_op_stock, qty), _gsum_by_material(df_op_stock, val)
    pp_q, pp_v = _gsum_by_material(pre_pur, qty), _gsum_by_material(pre_pur, val)
    pi_q, pi_v = _gsum_by_material(pre_iss, qty), _gsum_by_material(pre_iss, cost)
    cp_q, cp_v = _gsum_by_material(cur_pur, qty), _gsum_by_material(cur_pur, val)
    ci_q, ci_v = _gsum_by_material(cur_iss, qty), _gsum_by_material(cur_iss, cost)

    names = {}
    if df_mat is not None and not df_mat.empty and "Material_Name" in df_mat.columns:
        names = dict(zip(df_mat["Material_ID"], df_mat["Material_Name"]))
    ids = set(names) | set(op_q) | set(pp_q) | set(pi_q) | set(cp_q) | set(ci_q)
    ids = {i for i in ids if str(i).strip() and str(i).lower() not in ("nan", "none")}

    rows = []
    for m in ids:
        o_q = op_q.get(m, 0.0) + pp_q.get(m, 0.0) - pi_q.get(m, 0.0)
        o_v = op_v.get(m, 0.0) + pp_v.get(m, 0.0) - pi_v.get(m, 0.0)
        i_q, i_v = cp_q.get(m, 0.0), cp_v.get(m, 0.0)
        u_q, u_v = ci_q.get(m, 0.0), ci_v.get(m, 0.0)
        if max(abs(o_q), abs(i_q), abs(u_q), abs(o_v), abs(i_v), abs(u_v)) < 1e-9:
            continue
        rows.append({
            "Category": mat_cat_map.get(m, "Uncategorized") or "Uncategorized",
            "Material_ID": m, "Material_Name": str(names.get(m, m)),
            "Open_Qty": o_q, "Open_Val": o_v, "In_Qty": i_q, "In_Val": i_v,
            "Out_Qty": u_q, "Out_Val": u_v,
            "Close_Qty": o_q + i_q - u_q, "Close_Val": o_v + i_v - u_v,
        })

    # book totals (same formulas the app has always used) -> catch entries without a Material_ID
    book_open = ((df_op_stock["Qty"] * df_op_stock["Unit_Cost"]).sum() if df_op_stock is not None and not df_op_stock.empty else 0.0) \
        + (val(pre_pur).sum() if pre_pur is not None and not pre_pur.empty else 0.0) \
        - (cost(pre_iss).sum() if pre_iss is not None and not pre_iss.empty else 0.0)
    book_in = val(cur_pur).sum() if cur_pur is not None and not cur_pur.empty else 0.0
    book_out = cost(cur_iss).sum() if cur_iss is not None and not cur_iss.empty else 0.0
    df = pd.DataFrame(rows)
    sums = {k: (df[k].sum() if not df.empty else 0.0) for k in ("Open_Val", "In_Val", "Out_Val")}
    r_o, r_i, r_u = book_open - sums["Open_Val"], book_in - sums["In_Val"], book_out - sums["Out_Val"]
    if max(abs(r_o), abs(r_i), abs(r_u)) > 0.5:
        rows.append({"Category": "Uncategorized", "Material_ID": "-", "Material_Name": "Entries without a valid Material ID",
                     "Open_Qty": 0.0, "Open_Val": r_o, "In_Qty": 0.0, "In_Val": r_i, "Out_Qty": 0.0, "Out_Val": r_u,
                     "Close_Qty": 0.0, "Close_Val": r_o + r_i - r_u})
        df = pd.DataFrame(rows)
    if df.empty:
        return df
    df["_u"] = (df["Category"].str.lower() == "uncategorized").astype(int)
    df = df.sort_values(["_u", "Category", "Material_Name"]).drop(columns="_u").reset_index(drop=True)
    return df

def summarize_by_category(per_mat_df):
    if per_mat_df is None or per_mat_df.empty:
        return pd.DataFrame(columns=["Category", "Items", "Open_Val", "In_Val", "Out_Val", "Close_Val"])
    g = per_mat_df.groupby("Category", sort=False).agg(
        Items=("Material_Name", "count"), Open_Val=("Open_Val", "sum"), In_Val=("In_Val", "sum"),
        Out_Val=("Out_Val", "sum"), Close_Val=("Close_Val", "sum")).reset_index()
    return g

def generate_stock_audit_pdf(month_label, per_mat_df, sig_stock_keeper, sig_manager):
    """Cash-value (ETB) stock audit: opening / in / out / closing by category, items listed under each category."""
    pdf = _init_pdf(font_ready)
    f_name = pdf.font_name
    pdf.add_page()
    _draw_report_header(pdf, f_name, "Stock Audit & Reconciliation (Cash Value)", f"Month: {month_label}   |   All amounts in ETB")

    NAVY, GOLD, WHITE = (31, 56, 100), (212, 175, 55), (255, 255, 255)
    LIGHT, DARK = (245, 247, 250), (50, 50, 50)
    BAND, SUBT = (252, 243, 214), (221, 229, 243)

    cat_df = summarize_by_category(per_mat_df)
    t_open, t_in = float(cat_df["Open_Val"].sum()), float(cat_df["In_Val"].sum())
    t_out, t_close = float(cat_df["Out_Val"].sum()), float(cat_df["Close_Val"].sum())

    def money(v):
        return f"{v:,.2f}"

    def fit(text, w):
        t = str(text).strip().replace("\n", " ").replace("\r", "")
        if t.lower() in ("nan", "none"):
            t = ""
        while pdf.get_string_width(t) > (w - 1.2) and len(t) > 1:
            t = t[:-1]
        return t

    limit = pdf.h - pdf.b_margin - 5

    def head_row(headers, widths, fs=6.5):
        pdf.set_fill_color(*NAVY); pdf.set_text_color(*WHITE); pdf.set_font(f_name, "B", fs); pdf.set_x(10)
        for h, w in zip(headers, widths):
            pdf.cell(w, 6.5, h, align="C", fill=True)
        pdf.ln()

    def data_row(cells, widths, fill, bold=False, fs=6.2, color=DARK, aligns=None, boxed_last=False):
        pdf.set_fill_color(*fill); pdf.set_text_color(*color); pdf.set_font(f_name, "B" if bold else "", fs); pdf.set_x(10)
        for i, (c, w) in enumerate(zip(cells, widths)):
            al = (aligns[i] if aligns else ("L" if i == 0 else "R"))
            if boxed_last and i == len(cells) - 1:
                pdf.set_draw_color(150, 150, 150); pdf.set_line_width(0.15)
                pdf.cell(w, 5, "", border=1, fill=False)
            else:
                pdf.cell(w, 5, fit(c, w), align=al, fill=True)
        pdf.ln()

    # ---------------- financial summary (cash) ----------------
    y0 = pdf.get_y()
    pdf.set_fill_color(*LIGHT); pdf.set_draw_color(*GOLD); pdf.set_line_width(0.4)
    pdf.rect(10, y0, pdf.w - 20, 28, "DF"); pdf.set_fill_color(*GOLD); pdf.rect(10, y0, 3, 28, "F")
    pdf.set_xy(18, y0 + 3); pdf.set_font(f_name, "B", 9); pdf.set_text_color(*NAVY); pdf.cell(0, 6, "CASH VALUE SUMMARY (ALL CATEGORIES)", align="L")
    pdf.set_draw_color(*GOLD); pdf.line(18, y0 + 10, pdf.w - 14, y0 + 10)
    pdf.set_font(f_name, "", 8.5); pdf.set_text_color(*DARK)
    pdf.set_xy(20, y0 + 12); pdf.cell(85, 5, f"Opening Balance:   ETB {money(t_open)}")
    pdf.set_xy(110, y0 + 12); pdf.cell(85, 5, f"Stock In (+):   ETB {money(t_in)}")
    pdf.set_xy(20, y0 + 18); pdf.cell(85, 5, f"Stock Out (-):   ETB {money(t_out)}")
    pdf.set_xy(110, y0 + 18); pdf.cell(85, 5, f"Closing Balance:   ETB {money(t_close)}")
    pdf.set_xy(20, y0 + 23.2); pdf.set_font(f_name, "", 6.5); pdf.set_text_color(110, 110, 110)
    pdf.cell(0, 4, "Check: Opening + In - Out = Closing")
    pdf.set_y(y0 + 31)
    _draw_total_box(pdf, f_name, "Closing Stock Value", t_close)
    pdf.ln(6)

    # ---------------- summary by category ----------------
    pdf.set_font(f_name, "B", 10); pdf.set_text_color(*NAVY)
    pdf.cell(0, 7, "Summary by Category (ETB)", ln=True)
    cw = [48, 12, 30, 30, 30, 30, 10]
    ch = ["Category", "Items", "Opening", "In (+)", "Out (-)", "Closing", "%"]
    head_row(ch, cw)
    for i, r in enumerate(cat_df.itertuples()):
        if pdf.get_y() + 5 > limit:
            pdf.add_page(); head_row(ch, cw)
        share = (r.Close_Val / t_close * 100) if t_close else 0.0
        data_row([r.Category, f"{int(r.Items)}", money(r.Open_Val), money(r.In_Val), money(r.Out_Val), money(r.Close_Val), f"{share:.0f}"],
                 cw, LIGHT if i % 2 == 0 else WHITE, aligns=["L", "C", "R", "R", "R", "R", "R"])
    data_row(["TOTAL", f"{int(cat_df['Items'].sum()) if not cat_df.empty else 0}", money(t_open), money(t_in), money(t_out), money(t_close), "100"],
             cw, NAVY, bold=True, color=WHITE, aligns=["L", "C", "R", "R", "R", "R", "R"])

    # ---------------- closing value by category (bars) ----------------
    pos = cat_df[cat_df["Close_Val"] > 0]
    if not pos.empty and t_close > 0:
        pdf.ln(7)
        if pdf.get_y() + 10 + 6 * len(pos) > limit:
            pdf.add_page()
        pdf.set_font(f_name, "B", 10); pdf.set_text_color(*NAVY)
        pdf.cell(0, 7, "Closing Value by Category", ln=True)
        palette = [NAVY, GOLD, (88, 120, 170), (160, 130, 40), (120, 140, 180), (60, 90, 140)]
        max_v = float(pos["Close_Val"].max())
        for i, r in enumerate(pos.itertuples()):
            y = pdf.get_y()
            pdf.set_font(f_name, "", 6.5); pdf.set_text_color(*DARK)
            pdf.set_xy(10, y); pdf.cell(48, 5, fit(r.Category, 48))
            bw = max(1.0, 95.0 * r.Close_Val / max_v)
            pdf.set_fill_color(*palette[i % len(palette)]); pdf.rect(60, y + 0.8, bw, 3.4, "F")
            pdf.set_xy(60 + bw + 2, y)
            pdf.cell(45, 5, f"{money(r.Close_Val)}  ({r.Close_Val / t_close * 100:.0f}%)")
            pdf.set_y(y + 6)

    # ---------------- detailed items by category ----------------
    pdf.ln(7)
    if pdf.get_y() > limit - 30:
        pdf.add_page()
    pdf.set_font(f_name, "B", 10); pdf.set_text_color(*NAVY)
    pdf.cell(0, 7, "Stock Items by Category (Qty and ETB) - For Physical Count", ln=True)
    dw = [37, 16, 17.5, 16, 17.5, 16, 17.5, 16, 17.5, 19]
    dh = ["Material", "Open Qty", "Open ETB", "In Qty", "In ETB", "Out Qty", "Out ETB", "Close Qty", "Close ETB", "Counted"]
    head_row(dh, dw, fs=6)

    if per_mat_df is None or per_mat_df.empty:
        pdf.set_font(f_name, "", 8); pdf.set_text_color(150, 150, 150)
        pdf.cell(0, 10, "No stock movements for this period.", ln=True, align="C")
    else:
        for cat, grp in per_mat_df.groupby("Category", sort=False):
            if pdf.get_y() + 6 + 10 > limit:
                pdf.add_page(); head_row(dh, dw, fs=6)
            pdf.set_fill_color(*BAND); pdf.set_text_color(*NAVY); pdf.set_font(f_name, "B", 7); pdf.set_x(10)
            pdf.cell(sum(dw), 5.5, fit(f"  {cat}   ({len(grp)} items)", sum(dw)), fill=True, ln=True)
            for i, r in enumerate(grp.itertuples()):
                if pdf.get_y() + 5 > limit:
                    pdf.add_page(); head_row(dh, dw, fs=6)
                data_row([r.Material_Name, f"{fq(r.Open_Qty)}", money(r.Open_Val), f"{fq(r.In_Qty)}", money(r.In_Val),
                          f"{fq(r.Out_Qty)}", money(r.Out_Val), f"{fq(r.Close_Qty)}", money(r.Close_Val), ""],
                         dw, LIGHT if i % 2 == 0 else WHITE, fs=5.8, boxed_last=True)
            if pdf.get_y() + 5 > limit:
                pdf.add_page(); head_row(dh, dw, fs=6)
            data_row([f"Subtotal - {cat}", "", money(grp["Open_Val"].sum()), "", money(grp["In_Val"].sum()), "",
                      money(grp["Out_Val"].sum()), "", money(grp["Close_Val"].sum()), ""], dw, SUBT, bold=True, fs=5.8)
        if pdf.get_y() + 6 > limit:
            pdf.add_page(); head_row(dh, dw, fs=6)
        data_row(["GRAND TOTAL", "", money(t_open), "", money(t_in), "", money(t_out), "", money(t_close), ""],
                 dw, NAVY, bold=True, color=WHITE, fs=6.2)

    # ---------------- signatures ----------------
    pdf.ln(15); pdf.set_font(f_name, "", 9); pdf.set_text_color(*DARK); sig_y = pdf.get_y()
    if sig_y > pdf.h - 40:
        pdf.add_page(); sig_y = pdf.get_y() + 10
    pdf.set_xy(15, sig_y); pdf.cell(70, 5, "Prepared By (Stock Keeper):", align="L")
    pdf.set_xy(15, sig_y + 10); pdf.cell(70, 5, f"Name: {sig_stock_keeper}", align="L")
    pdf.set_xy(15, sig_y + 15); pdf.cell(70, 5, "Signature: _______________________", align="L")
    pdf.set_xy(115, sig_y); pdf.cell(70, 5, "Audited By (Manager):", align="L")
    pdf.set_xy(115, sig_y + 10); pdf.cell(70, 5, f"Name: {sig_manager}", align="L")
    pdf.set_xy(115, sig_y + 15); pdf.cell(70, 5, "Signature: _______________________", align="L")
    return bytes(pdf.output())

def generate_supplier_audit_pdf(month_label, op_bal, credit_amt, pay_amt, clo_bal, sup_sum_df, details_df, sig_acc, sig_mgr):
    pdf = _init_pdf(font_ready)
    f_name = pdf.font_name
    pdf.add_page()
    _draw_report_header(pdf, f_name, "Supplier Credit Audit", f"Month: {month_label}")

    NAVY, GOLD = (31, 56, 100), (212, 175, 55)
    LIGHT_GRAY, DARK = (245, 247, 250), (50, 50, 50)

    info_y = pdf.get_y()
    pdf.set_fill_color(*LIGHT_GRAY); pdf.set_draw_color(*GOLD); pdf.set_line_width(0.4)
    pdf.rect(10, info_y, pdf.w - 20, 26, "DF")
    pdf.set_fill_color(*GOLD); pdf.rect(10, info_y, 3, 26, "F")

    pdf.set_xy(18, info_y + 4); pdf.set_font(f_name, "B", 9); pdf.set_text_color(*NAVY)
    pdf.cell(0, 6, "FINANCIAL SUMMARY", align="L")
    pdf.set_draw_color(*GOLD); pdf.line(18, info_y + 12, pdf.w - 14, info_y + 12)

    pdf.set_font(f_name, "", 8); pdf.set_text_color(*DARK)
    pdf.set_xy(20, info_y + 14); pdf.cell(80, 5, f"Opening Balance: ETB {op_bal:,.2f}")
    pdf.set_xy(20, info_y + 20); pdf.cell(80, 5, f"New Credit (+): ETB {credit_amt:,.2f}")
    pdf.set_xy(110, info_y + 14); pdf.cell(80, 5, f"Payments (-): ETB {pay_amt:,.2f}")
    pdf.set_xy(110, info_y + 20); pdf.cell(80, 5, f"Closing Balance: ETB {clo_bal:,.2f}")

    pdf.set_y(info_y + 30); _draw_total_box(pdf, f_name, "Closing Debt", clo_bal); pdf.ln(8)

    pdf.set_font(f_name, "B", 10); pdf.set_text_color(*NAVY)
    pdf.cell(0, 8, "Per-Supplier Summary (For Reconciliation)", ln=True)

    sup_headers = ["Supplier Name", "Opening Balance", "New Credit (+)", "Payments (-)", "Closing Balance"]
    sup_rows = []
    if not sup_sum_df.empty:
        for _, r in sup_sum_df.iterrows():
            sup_rows.append([
                str(r["Supplier_Name"]), f"{r['Opening_Bal']:,.2f}",
                f"{r['New_Credit']:,.2f}", f"{r['Payments']:,.2f}", f"{r['Closing_Bal']:,.2f}"
            ])
    _draw_table(pdf, f_name, sup_headers, sup_rows, font_size=6.5)

    pdf.ln(8)
    pdf.set_font(f_name, "B", 10); pdf.set_text_color(*NAVY)
    pdf.cell(0, 8, "Detailed Movements", ln=True)

    headers = ["Date (EC)", "Type", "Supplier", "Amount (ETB)"]
    rows = []
    if not details_df.empty:
        for _, r in details_df.iterrows():
            rows.append([
                str(to_ethiopian(r["Date"])), str(r["Type"]),
                str(r["Supplier_Name"])[:25], f"{r['Amount']:,.2f}"
            ])
    _draw_table(pdf, f_name, headers, rows, font_size=6.5)

    pdf.ln(15); pdf.set_font(f_name, "", 9); sig_y = pdf.get_y()
    if sig_y > pdf.h - 40:
        pdf.add_page(); sig_y = pdf.get_y() + 10

    pdf.set_xy(15, sig_y); pdf.cell(70, 5, "Prepared By (Accountant):", align="L")
    pdf.set_xy(15, sig_y + 10); pdf.cell(70, 5, f"Name: {sig_acc}", align="L")
    pdf.set_xy(15, sig_y + 15); pdf.cell(70, 5, "Signature: _______________________", align="L")

    pdf.set_xy(115, sig_y); pdf.cell(70, 5, "Audited By (Manager):", align="L")
    pdf.set_xy(115, sig_y + 10); pdf.cell(70, 5, f"Name: {sig_mgr}", align="L")
    pdf.set_xy(115, sig_y + 15); pdf.cell(70, 5, "Signature: _______________________", align="L")

    return bytes(pdf.output())

def generate_batch_pdf(batch_id, model_name, qty, total_cost, direct_cost, overhead, mat_df):
    pdf = _init_pdf(font_ready); f_name = pdf.font_name; pdf.add_page()
    _draw_report_header(pdf, f_name, "Batch Production Report", "Detailed Batch Cost Analysis")

    NAVY, GOLD = (31, 56, 100), (212, 175, 55)
    LIGHT_GRAY, DARK = (245, 247, 250), (50, 50, 50)

    info_y = pdf.get_y()
    pdf.set_fill_color(*LIGHT_GRAY); pdf.set_draw_color(*GOLD); pdf.set_line_width(0.3)
    pdf.rect(10, info_y, pdf.w - 20, 22, "DF")
    pdf.set_fill_color(*GOLD); pdf.rect(10, info_y, 3, 22, "F")

    fields = [("Batch ID", batch_id), ("bed Model", model_name), ("Quantity", qty)]
    pdf.set_y(info_y + 3)
    for label, value in fields:
        pdf.set_x(18); pdf.set_font(f_name, "B", 9); pdf.set_text_color(*NAVY)
        pdf.cell(30, 5, f"{label}:")
        pdf.set_font(f_name, "", 9); pdf.set_text_color(*DARK)
        pdf.cell(0, 5, str(value), ln=True)

    pdf.ln(4); _draw_total_box(pdf, f_name, "Total True Cost", total_cost); pdf.ln(4)

    summary_y = pdf.get_y()
    pdf.set_fill_color(*LIGHT_GRAY); pdf.set_draw_color(*GOLD)
    pdf.rect(10, summary_y, pdf.w - 20, 10, "DF")
    pdf.set_y(summary_y + 3); pdf.set_font(f_name, "", 9); pdf.set_text_color(*DARK)
    pdf.cell(0, 4, f"Direct Cost: ETB {direct_cost:,.2f}     |     Allocated Overhead: ETB {overhead:,.2f}", ln=True, align="C")
    pdf.ln(6)

    pdf.set_font(f_name, "B", 11); pdf.set_text_color(*NAVY)
    pdf.cell(0, 8, f"Material Usage by Category (Batch {batch_id})", ln=True)

    cat_headers = ["Category", "Items Issued", "Total Qty", "Total Cost (ETB)", "Share %"]
    cat_rows = []
    if not mat_df.empty:
        df_cat_tmp = mat_df.copy()
        if "Category" not in df_cat_tmp.columns:
            df_cat_tmp["Category"] = "Uncategorized"
        df_cat_tmp["Category"] = df_cat_tmp["Category"].fillna("Uncategorized").replace("", "Uncategorized")
        cat_grp = (
            df_cat_tmp.groupby("Category", as_index=False)
            .agg(Items=("Material_ID", "count"), Total_Qty=("Qty", "sum"), Total_Cost=("Cost", "sum"))
            .sort_values(by="Total_Cost", ascending=False)
        )
        tot_cat_cost = float(cat_grp["Total_Cost"].sum())
        for _, cr in cat_grp.iterrows():
            share_pct = safe_div(float(cr["Total_Cost"]) * 100.0, tot_cat_cost, 0.0)
            cat_rows.append([
                str(cr["Category"]),
                f"{int(cr['Items']):,}",
                f"{fq(float(cr['Total_Qty']))}",
                f"{float(cr['Total_Cost']):,.2f}",
                f"{share_pct:.1f}%"
            ])
    _draw_table(pdf, f_name, cat_headers, cat_rows, font_size=8)
    pdf.ln(6)

    pdf.set_font(f_name, "B", 11); pdf.set_text_color(*NAVY)
    pdf.cell(0, 8, "Detailed Material List", ln=True)

    mat_headers = ["Date (EC)", "Category", "Material", "Qty", "Cost (ETB)"]
    mat_rows = []
    if not mat_df.empty:
        for _, r in mat_df.iterrows():
            cat_label = str(r.get("Category", "Uncategorized")).strip() or "Uncategorized"
            mat_rows.append([
                str(to_ethiopian(r["Date"])),
                cat_label,
                str(r.get("Material_Name", r["Material_ID"])),
                f"{fq(float(r['Qty']))}",
                f"{float(r['Cost']):,.2f}"
            ])
    _draw_table(pdf, f_name, mat_headers, mat_rows, font_size=7.5)

    return bytes(pdf.output())

def generate_workshop_overhead_pdf(month_label, total_consumable, total_produced, oh_per_bed, cat_df, detail_df):
    pdf = _init_pdf(font_ready); f_name = pdf.font_name; pdf.add_page()
    _draw_report_header(pdf, f_name, "Workshop Overhead Cost Report", f"Period: {month_label} EC")

    NAVY, GOLD = (31, 56, 100), (212, 175, 55)
    LIGHT_GRAY, DARK = (245, 247, 250), (50, 50, 50)

    info_y = pdf.get_y()
    pdf.set_fill_color(*LIGHT_GRAY); pdf.set_draw_color(*GOLD); pdf.set_line_width(0.4)
    pdf.rect(10, info_y, pdf.w - 20, 24, "DF")
    pdf.set_fill_color(*GOLD); pdf.rect(10, info_y, 3, 24, "F")

    pdf.set_xy(18, info_y + 3); pdf.set_font(f_name, "B", 9); pdf.set_text_color(*NAVY)
    pdf.cell(0, 6, "WORKSHOP OVERHEAD ABSORPTION SUMMARY", align="L")
    pdf.set_draw_color(*GOLD); pdf.line(18, info_y + 10, pdf.w - 14, info_y + 10)

    pdf.set_font(f_name, "", 8.5); pdf.set_text_color(*DARK)
    pdf.set_xy(20, info_y + 13)
    pdf.cell(0, 5, f"Total Workshop Consumables: ETB {total_consumable:,.2f}   |   Units Produced: {total_produced:,.0f} beds   |   Overhead / Bed: ETB {oh_per_bed:,.2f}")

    pdf.set_y(info_y + 27); _draw_total_box(pdf, f_name, "Total Workshop Overhead", total_consumable); pdf.ln(6)

    pdf.set_font(f_name, "B", 11); pdf.set_text_color(*NAVY)
    pdf.cell(0, 8, "Categorized Workshop Overhead Breakdown", ln=True)

    cat_headers = ["Category", "Issues Count", "Total Qty", "Total Cost (ETB)", "Share %"]
    cat_rows = []
    if not cat_df.empty:
        for _, r in cat_df.iterrows():
            cat_rows.append([
                str(r["Category"]),
                f"{int(r['Issues_Count']):,}",
                f"{fq(float(r['Total_Qty']))}",
                f"{float(r['Total_Cost']):,.2f}",
                f"{float(r['Share_%']):.1f}%"
            ])
    _draw_table(pdf, f_name, cat_headers, cat_rows, font_size=8)
    pdf.ln(6)

    pdf.set_font(f_name, "B", 11); pdf.set_text_color(*NAVY)
    pdf.cell(0, 8, "Detailed Workshop Consumable Issues", ln=True)

    det_headers = ["Date (EC)", "Category", "Material ID", "Material Name", "Qty", "Cost (ETB)"]
    det_rows = []
    if not detail_df.empty:
        for _, r in detail_df.iterrows():
            det_rows.append([
                str(to_ethiopian(r["Date"])),
                str(r.get("Category", "Uncategorized")),
                str(r.get("Material_ID", "")),
                str(r.get("Material_Name", r.get("Material_ID", ""))),
                f"{fq(float(r['Qty']))}",
                f"{float(r['Cost']):,.2f}"
            ])
    _draw_table(pdf, f_name, det_headers, det_rows, font_size=7)

    return bytes(pdf.output())

def generate_income_statement_pdf(month_name, eth_year, revenue, direct_cogs, overhead_cogs, total_cogs, gross_profit, model_df, trans_df):
    pdf = _init_pdf(font_ready); f_name = pdf.font_name; pdf.add_page()
    _draw_report_header(pdf, f_name, f"Income Statement: {month_name} {eth_year}", "Monthly Financial Performance Report")

    NAVY, GOLD = (31, 56, 100), (212, 175, 55)
    LIGHT_GRAY, DARK = (245, 247, 250), (50, 50, 50)
    GREEN, RED = (22, 120, 45), (170, 40, 40)

    margin_pct = safe_div(gross_profit * 100.0, revenue, 0.0)

    box_h = 72
    info_y = pdf.get_y()
    pdf.set_fill_color(*LIGHT_GRAY); pdf.set_draw_color(*GOLD); pdf.set_line_width(0.4)
    pdf.rect(10, info_y, pdf.w - 20, box_h, "DF")
    pdf.set_fill_color(*GOLD); pdf.rect(10, info_y, 4, box_h, "F")

    pdf.set_xy(18, info_y + 4); pdf.set_font(f_name, "B", 10); pdf.set_text_color(*NAVY)
    pdf.cell(0, 6, "PROFIT & LOSS SUMMARY", align="L")
    pdf.set_draw_color(*GOLD); pdf.line(18, info_y + 12, pdf.w - 14, info_y + 12)

    line_items = [
        ("Revenue", f"ETB {revenue:,.2f}", DARK, True),
        ("Less: Direct Materials (FIFO)", f"(ETB {direct_cogs:,.2f})", RED, False),
        ("Less: Allocated Workshop Overhead", f"(ETB {overhead_cogs:,.2f})", RED, False),
        ("Total Cost of Goods Sold", f"(ETB {total_cogs:,.2f})", DARK, True),
        ("Gross Profit", f"ETB {gross_profit:,.2f}", GREEN, True),
        ("Gross Margin %", f"{margin_pct:.2f}%", GREEN, True),
    ]

    y = info_y + 16
    for label, value, color, bold in line_items:
        pdf.set_xy(20, y); pdf.set_font(f_name, "B" if bold else "", 10); pdf.set_text_color(*color)
        pdf.cell(120, 7, label, align="L")
        pdf.set_xy(pdf.w - 90, y); pdf.cell(76, 7, value, align="R")
        y += 8

    pdf.set_y(info_y + box_h + 6)

    pdf.set_font(f_name, "B", 12); pdf.set_text_color(*NAVY)
    pdf.cell(0, 8, "Sales Breakdown by Model", ln=True)
    pdf.ln(1)

    if not model_df.empty:
        _draw_table(pdf, f_name, list(model_df.columns), model_df.values.tolist(), font_size=8)
    else:
        pdf.cell(0, 8, "No model breakdown available.", ln=True, align="C")

    pdf.ln(6); pdf.set_font(f_name, "B", 12); pdf.set_text_color(*NAVY)
    pdf.cell(0, 8, "Transaction Details", ln=True)
    pdf.ln(1)

    if not trans_df.empty:
        _draw_table(pdf, f_name, list(trans_df.columns), trans_df.values.tolist(), font_size=6.5)
    else:
        pdf.cell(0, 8, "No transactions available.", ln=True, align="C")

    return bytes(pdf.output())

def generate_purchase_request_pdf(req_id, date_str, supplier_name, request_df, total_cost, req_name, appr_name, notes=""):
    pdf = _init_pdf(font_ready); f_name = pdf.font_name; pdf.add_page()
    _draw_report_header(pdf, f_name, "Purchase Request / Order", f"Request ID: {req_id}")

    NAVY, GOLD = (31, 56, 100), (212, 175, 55)
    LIGHT_GRAY, DARK = (245, 247, 250), (50, 50, 50)

    info_y = pdf.get_y()
    pdf.set_fill_color(*LIGHT_GRAY); pdf.set_draw_color(*GOLD); pdf.set_line_width(0.3)
    pdf.rect(10, info_y, pdf.w - 20, 22, "DF")
    pdf.set_fill_color(*GOLD); pdf.rect(10, info_y, 3, 22, "F")

    fields = [("Date", date_str), ("Supplier", supplier_name), ("Status", "Pending Approval")]
    pdf.set_y(info_y + 3)
    for label, value in fields:
        pdf.set_x(18); pdf.set_font(f_name, "B", 9); pdf.set_text_color(*NAVY)
        pdf.cell(30, 5, f"{label}:")
        pdf.set_font(f_name, "", 9); pdf.set_text_color(*DARK)
        pdf.cell(0, 5, str(value), ln=True)

    pdf.ln(4); _draw_total_box(pdf, f_name, "Total Estimated Cost", total_cost); pdf.ln(8)

    if notes:
        pdf.set_font(f_name, "B", 10); pdf.set_text_color(*NAVY)
        pdf.cell(0, 6, "Notes:", ln=True)
        pdf.set_font(f_name, "", 9); pdf.set_text_color(*DARK)
        pdf.multi_cell(0, 5, notes)
        pdf.ln(4)

    pdf.set_font(f_name, "B", 11); pdf.set_text_color(*NAVY)
    pdf.cell(0, 8, "Requested Items", ln=True)

    headers = ["#", "Material Name", "Qty", "Est. Unit Cost", "Total (ETB)"]
    rows = []
    for row_num, (_, r) in enumerate(request_df.iterrows(), start=1):
        rows.append([
            str(row_num), str(r["Material_Name"]), str(r["Qty"]),
            f"{float(r['Unit_Cost']):,.2f}", f"{float(r['Total_Cost']):,.2f}"
        ])

    _draw_table(pdf, f_name, headers, rows, font_size=8)

    pdf.ln(20); pdf.set_font(f_name, "", 10); sig_y = pdf.get_y()
    if sig_y > pdf.h - 40:
        pdf.add_page(); sig_y = pdf.get_y() + 10

    pdf.set_xy(15, sig_y); pdf.cell(70, 5, "Requested By:", align="L")
    pdf.set_xy(15, sig_y + 10); pdf.cell(70, 5, f"Name: {req_name}", align="L")
    pdf.set_xy(15, sig_y + 15); pdf.cell(70, 5, "Signature: _______________________", align="L")

    pdf.set_xy(115, sig_y); pdf.cell(70, 5, "Approved By:", align="L")
    pdf.set_xy(115, sig_y + 10); pdf.cell(70, 5, f"Name: {appr_name}", align="L")
    pdf.set_xy(115, sig_y + 15); pdf.cell(70, 5, "Signature: _______________________", align="L")

    return bytes(pdf.output())

def generate_purchase_report_pdf(batch_id, report_df, purchaser_name, notes=""):
    pdf = _init_pdf(font_ready); f_name = pdf.font_name; pdf.add_page()
    _draw_report_header(pdf, f_name, "Purchase Submission Report", f"Batch / Ref ID: {batch_id}")

    NAVY, GOLD = (31, 56, 100), (212, 175, 55)
    LIGHT_GRAY, DARK = (245, 247, 250), (50, 50, 50)

    info_y = pdf.get_y()
    pdf.set_fill_color(*LIGHT_GRAY); pdf.set_draw_color(*GOLD); pdf.set_line_width(0.3)
    pdf.rect(10, info_y, pdf.w - 20, 18, "DF")
    pdf.set_fill_color(*GOLD); pdf.rect(10, info_y, 3, 18, "F")

    pdf.set_xy(18, info_y + 3)
    pdf.set_font(f_name, "B", 9); pdf.set_text_color(*NAVY)
    pdf.cell(30, 5, "Submitted By:")
    pdf.set_font(f_name, "", 9); pdf.set_text_color(*DARK)
    pdf.cell(0, 5, purchaser_name, ln=True)

    total_amt = 0.0
    if "Total" in report_df.columns:
        total_amt = float(clean_numeric_col(report_df["Total"], 0.0).sum())

    pdf.ln(4); _draw_total_box(pdf, f_name, "Total Purchase Amount", total_amt); pdf.ln(6)

    if notes:
        pdf.set_font(f_name, "B", 10); pdf.set_text_color(*NAVY)
        pdf.cell(0, 6, "Purchaser Notes:", ln=True)
        pdf.set_font(f_name, "", 9); pdf.set_text_color(*DARK)
        pdf.multi_cell(0, 5, notes)
        pdf.ln(4)

    pdf.set_font(f_name, "B", 11); pdf.set_text_color(*NAVY)
    pdf.cell(0, 8, "Submitted Items Breakdown", ln=True)

    headers = ["Supplier", "Material", "Qty", "Unit Cost", "Payment", "Total (ETB)"]
    rows = []
    for _, r in report_df.iterrows():
        qty_val = pd.to_numeric(str(r.get("Qty", 0)).replace(",", ""), errors="coerce")
        uc_val = pd.to_numeric(str(r.get("Unit_Cost", 0)).replace(",", ""), errors="coerce")
        tot_val = pd.to_numeric(str(r.get("Total", 0)).replace(",", ""), errors="coerce")

        qty_str = f"{fq(qty_val)}" if pd.notna(qty_val) else "0"
        uc_str = f"{uc_val:,.2f}" if pd.notna(uc_val) else "0.00"
        tot_str = f"{tot_val:,.2f}" if pd.notna(tot_val) else "0.00"

        rows.append([
            str(r.get("Supplier_Name", "")), str(r.get("Material_Name", "")),
            qty_str, uc_str, str(r.get("Payment_Type", "Cash")), tot_str
        ])

    _draw_table(pdf, f_name, headers, rows, font_size=7)

    pdf.ln(20); pdf.set_font(f_name, "", 10); sig_y = pdf.get_y()
    if sig_y > pdf.h - 40:
        pdf.add_page(); sig_y = pdf.get_y() + 10

    pdf.set_xy(15, sig_y); pdf.cell(70, 5, "Submitted By (Purchaser):", align="L")
    pdf.set_xy(15, sig_y + 10); pdf.cell(70, 5, f"Name: {purchaser_name}", align="L")
    pdf.set_xy(15, sig_y + 15); pdf.cell(70, 5, "Signature: _______________________", align="L")

    return bytes(pdf.output())

def generate_material_issues_pdf(filter_summary, total_events, total_qty, total_cost, by_mat_df, issues_df):
    pdf = _init_pdf(font_ready)
    f_name = pdf.font_name
    pdf.add_page()
    _draw_report_header(pdf, f_name, "Material Issues Breakdown & Analysis", f"Filters: {filter_summary}")

    NAVY, GOLD = (31, 56, 100), (212, 175, 55)
    LIGHT_GRAY, DARK = (245, 247, 250), (50, 50, 50)

    info_y = pdf.get_y()
    pdf.set_fill_color(*LIGHT_GRAY); pdf.set_draw_color(*GOLD); pdf.set_line_width(0.4)
    pdf.rect(10, info_y, pdf.w - 20, 20, "DF")
    pdf.set_fill_color(*GOLD); pdf.rect(10, info_y, 3, 20, "F")

    pdf.set_xy(18, info_y + 4); pdf.set_font(f_name, "B", 9); pdf.set_text_color(*NAVY)
    pdf.cell(0, 5, "ISSUES SUMMARY", align="L")
    pdf.set_font(f_name, "", 8.5); pdf.set_text_color(*DARK)
    pdf.set_xy(18, info_y + 11)
    pdf.cell(0, 5, f"Total Issues: {int(total_events):,}   |   Total Qty: {fq(float(total_qty))}   |   Total FIFO Cost: ETB {float(total_cost):,.2f}", align="L")

    pdf.set_y(info_y + 24)
    pdf.set_font(f_name, "B", 10); pdf.set_text_color(*NAVY)
    pdf.cell(0, 7, "Summary by Material", ln=True)

    mat_headers = ["Material", "Category", "Issues", "Qty", "FIFO Cost (ETB)", "Share %"]
    mat_rows = []
    if by_mat_df is not None and not by_mat_df.empty:
        for _, r in by_mat_df.iterrows():
            mat_rows.append([
                str(r.get("Material_Name", "")),
                str(r.get("Category", "")),
                f"{int(r.get('Issue_Count', 0)):,}",
                f"{fq(float(r.get('Total_Qty_Issued', 0)))}",
                f"{float(r.get('Total_FIFO_Cost', 0)):,.2f}",
                f"{float(r.get('Cost_Share_%', 0)):.1f}%"
            ])
    _draw_table(pdf, f_name, mat_headers, mat_rows, font_size=6.5)

    pdf.ln(6)
    pdf.set_font(f_name, "B", 10); pdf.set_text_color(*NAVY)
    pdf.cell(0, 7, "Individual Issue Records", ln=True)

    iss_headers = ["#", "Date (EC)", "Material", "Employee", "Destination", "Qty", "Cost (ETB)"]
    iss_rows = []
    if issues_df is not None and not issues_df.empty:
        for _, r in issues_df.iterrows():
            iss_rows.append([
                str(r.get("Issue_Seq", "")),
                str(r.get("Date (EC)", "")),
                str(r.get("Material_Name", "")),
                str(r.get("Employee", "Unassigned")),
                str(r.get("Destination", "")),
                f"{fq(float(r.get('Qty', 0)))}",
                f"{float(r.get('Cost', 0)):,.2f}"
            ])
    _draw_table(pdf, f_name, iss_headers, iss_rows, font_size=6)

    return bytes(pdf.output())

# --- AUTHENTICATION (ROLE-BASED DROPDOWN) ---
def authenticate():
    if "user" in st.session_state:
        return True

    st.markdown('<div class="login-shell">', unsafe_allow_html=True)
    _lh = logo_html(170)
    if _lh:
        st.markdown(f'<div class="brand-card login-brand">{_lh}<div class="brand-sub">ERP Intelligence Suite</div></div>', unsafe_allow_html=True)
    st.markdown('<div class="exec-kicker">bed solution OPERATIONS</div>', unsafe_allow_html=True)
    st.markdown("### 🔒 Workspace Sign In")
    st.caption("Select your assigned workspace profile to continue.")

    users_secrets = None
    try:
        if "users" in st.secrets:
            users_secrets = st.secrets["users"]
    except Exception:
        users_secrets = None

    if not users_secrets:
        pwd = st.text_input("Master Password", type="password", key="legacy_pwd")
        if st.button("Login", type="primary", use_container_width=True):
            if pwd == st.secrets.get("app_password", "bed2026"):
                st.session_state.user = {"username": "manager", "name": "Manager", "role": "manager"}
                st.rerun()
            else:
                st.error("❌ Wrong password")
        st.markdown('</div>', unsafe_allow_html=True)
        return False

    user_options = {}
    for uname, udata in users_secrets.items():
        display = f"{udata.get('name', uname)} ({udata.get('role', 'viewer').title()})"
        user_options[display] = uname

    with st.form("login_form", clear_on_submit=True):
        selected_display = st.selectbox("Select Your Profile:", list(user_options.keys()))
        password = st.text_input("Password", type="password")
        submitted = st.form_submit_button("Sign In", type="primary", use_container_width=True)

    st.markdown('</div>', unsafe_allow_html=True)

    if submitted:
        uname = user_options[selected_display]
        user_data = users_secrets[uname]
        stored_pwd = user_data.get("password", "")
        stored_name = user_data.get("name", uname)
        stored_role = user_data.get("role", "viewer")

        if stored_pwd == password:
            st.session_state.user = {"username": uname, "name": stored_name, "role": stored_role}
            st.rerun()
        else:
            st.error("❌ Invalid password for this profile.")

    return False

# --- STYLER FOR NEGATIVE NUMBERS ---
# --- TELEGRAM PURCHASE ALERTS (background send, never blocks or breaks a save) ---
def tg_purchase(heading, items=(), footer=()):
    """items: (material, qty, total_etb). Uses only data already in memory: no Google calls."""
    try:
        token = str(st.secrets.get("TELEGRAM_BOT_TOKEN", "")).strip()
        chat = str(st.secrets.get("PURCHASE_CHAT_ID", "")).strip()
        if not (token and chat):
            return
        import urllib.parse

        def _n(v):
            try:
                return float(str(v).replace(",", "") or 0)
            except ValueError:
                return 0.0

        items = list(items)
        lines = ["BED SOLUTION", heading]
        for item in items[:10]:
            name, qty, total = item[:3]
            unit = _n(total) / _n(qty) if _n(qty) else 0.0
            lines.append(f"• {name}")
            lines.append(f"   {_n(qty):g} × {unit:,.2f} per unit = {_n(total):,.2f} ETB")
            if len(item) > 3:
                lines.append(f"   Supplier: {str(item[3]).strip() or 'Not specified'}")
        if len(items) > 10:
            lines.append(f"+ {len(items) - 10} more")
        if items:
            lines.append(f"Total: {sum(_n(i[2]) for i in items):,.2f} ETB")
        lines += [str(f) for f in footer if f]
        body = urllib.parse.urlencode({"chat_id": chat, "text": "\n".join(lines)[:4000]}).encode()
        url = f"https://api.telegram.org/bot{token}/sendMessage"

        def _send():
            try:
                urllib.request.urlopen(url, body, timeout=8)
            except Exception as e:
                print(f"[telegram] not sent: {type(e).__name__}")

        threading.Thread(target=_send, daemon=True).start()
    except Exception as e:
        print(f"[telegram] skipped: {type(e).__name__}")


def sheet_label(name, ident):
    """'largo (BED0163)' as typed in the sheet; the app reads the ID back from the brackets."""
    name, ident = str(name or "").strip(), str(ident or "").strip()
    if name.endswith(f"({ident})"):
        return name
    if ident and name and name != ident:
        return f"{name} ({ident})"
    return ident or name


# --- WEEKLY PURCHASE REPORT (Saturday 20:00 Addis Ababa time) ---
def send_weekly_report():
    token = str(st.secrets.get("TELEGRAM_BOT_TOKEN", "")).strip()
    chat = str(st.secrets.get("PURCHASE_CHAT_ID", "")).strip()
    if not (token and chat):
        return
    now = datetime.datetime.utcnow() + datetime.timedelta(hours=3)
    sat = (now - datetime.timedelta(days=(now.weekday() - 5) % 7)).replace(hour=20, minute=0, second=0, microsecond=0)
    if sat > now:
        sat -= datetime.timedelta(days=7)
    if now - sat > datetime.timedelta(days=3):
        return
    week = sat.strftime("%Y-%m-%d")
    log = _ensure_sheet("Report_Log", ["Week_Ending", "Sent_At"])
    if week in [str(v).strip() for v in gs_retry(log.col_values, 1)]:
        return

    def _n(v):
        try:
            return float(str(v).replace(",", "") or 0)
        except ValueError:
            return 0.0

    rows = []
    for r in _get_all_records_robust(_worksheet("Purchases")):
        d = pd.to_datetime(str(r.get("Date", "")).strip(), errors="coerce")
        if pd.notna(d) and 0 <= (sat.date() - d.date()).days < 7 and str(r.get("Material_ID", "")).strip():
            rows.append((str(r.get("Material_ID", "")), str(r.get("Supplier_ID", "")) or "Unknown",
                         str(r.get("Payment_Type", "")).strip().title(), _n(r.get("Qty")),
                         _n(r.get("Qty")) * _n(r.get("Unit_Cost"))))

    total = sum(x[4] for x in rows)
    credit = sum(x[4] for x in rows if x[2] == "Credit")
    lines = ["BED SOLUTION", f"📊 Weekly purchase report, week ending {week}",
             f"Items: {len(rows)}", f"Total: {total:,.2f} ETB",
             f"Credit: {credit:,.2f} ETB", f"Cash / other: {total - credit:,.2f} ETB"]
    rows = [(m, re.sub(r"\s*\(SUP[^)]*\)\s*$", "", sup), pay, q, t) for m, sup, pay, q, t in rows]
    by_sup = {}
    for x in rows:
        by_sup[x[1]] = by_sup.get(x[1], 0.0) + x[4]
    if by_sup:
        lines += ["", "By supplier:"] + [f"• {k}: {v:,.2f}" for k, v in sorted(by_sup.items(), key=lambda i: -i[1])]
        lines += ["", "Items:"] + [f"• {m}\n   {fq(q)} × {(t / q if q else 0):,.2f} per unit = {t:,.2f} ({pay})\n   Supplier: {sup}" for m, sup, pay, q, t in rows]
    text = "\n".join(lines)
    if len(text) > 4000:
        text = text[:3950].rsplit("\n", 1)[0] + "\n… more items in the Purchases sheet"
    import urllib.parse
    body = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
    urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", body, timeout=10)
    gs_retry(log.append_row, [week, now.strftime("%Y-%m-%d %H:%M")])


@st.cache_resource(show_spinner=False)
def start_weekly_report():
    """One checker per server process; it only runs while the app is awake."""
    def _loop():
        import time
        while True:
            try:
                send_weekly_report()
            except Exception as e:
                print(f"[weekly report] not sent: {type(e).__name__}")
            time.sleep(900)

    threading.Thread(target=_loop, daemon=True).start()
    return True


def color_negative_red(val):
    if pd.isna(val):
        return ""
    try:
        if float(val) < 0:
            return "color: #FF6B6B; font-weight: 700;"
        return ""
    except Exception:
        return ""

# =====================================================================
# MAIN APP
# =====================================================================
if authenticate():
    user = st.session_state.user
    role = str(user.get("role", "")).strip().lower()
    user_name = user.get("name", user.get("username", "Guest"))

    # --- ETHIOPIAN DATE FILTERS & SIDEBAR CONTROLS ---
    eth_months = [
        "Meskerem", "Tikimt", "Hidar", "Tahsas", "Tir", "Yekatit",
        "Megabit", "Miazia", "Ginbot", "Sene", "Hamle", "Nehase", "Pagume"
    ]

    eth_today = Kenat(datetime.date.today()).get_ethiopian()
    curr_eth_year, curr_eth_month, curr_eth_day = eth_today["year"], eth_today["month"], eth_today["day"]

    def get_greg_date(eth_y, eth_m, eth_d):
        try:
            g = Kenat(f"{eth_y}/{eth_m}/{eth_d}").get_gregorian()
            return pd.to_datetime(datetime.date(g["year"], g["month"], g["day"]))
        except Exception:
            return pd.NaT

    start_weekly_report()

    # =====================================================================
    # ERP MODULE REGISTRY (sidebar navigation) + ROLE-BASED ACCESS
    # =====================================================================
    NAV_GROUPS = [
        ("Command",        [("exec", "📊", "Executive Summary")]),
        ("Operations",     [("prod", "🏭", "Production"), ("issues", "📋", "Material Issues"), ("assets", "🛠️", "Assets & Machinery")]),
        ("Supply Chain",   [("inv", "📦", "Inventory"), ("mat_ledger", "📒", "Material Ledger"), ("request", "📝", "Purchase Request"),
                            ("purch", "🛒", "Purchaser & Approver"), ("sup", "🧾", "Suppliers"),
                            ("planner", "🧠", "Procurement Planner")]),
        ("Finance",        [("sales", "💰", "Sales & Income Statement"), ("sup_audit", "💳", "Supplier Audit"), ("aging", "⏳", "Payables Aging")]),
        ("Control & Insight", [("stock_audit", "🧮", "Stock Audit"), ("analytics", "📈", "Advanced Analytics"), ("ctrl", "🛰️", "Control Tower")]),
    ]
    NAV_INDEX = {k: (g, icon, label) for g, items in NAV_GROUPS for k, icon, label in items}
    ALL_TABS = [(k, f"{icon} {label}") for g, items in NAV_GROUPS for k, icon, label in items]
    if role == "manager":
        allowed_keys = [k for k, _ in ALL_TABS]
    elif role == "maker":
        allowed_keys = ["request", "assets", "stock_audit", "inv"]
    elif role in ("purchaser", "approver"):
        allowed_keys = ["purch"]
    else:
        st.error(f"❌ Unknown role: '{role}'. Contact Admin.")
        st.stop()
    visible = [(k, l) for k, l in ALL_TABS if k in allowed_keys]
    _visible_keys = [k for k, _ in visible]
    if st.session_state.get("active_module") not in _visible_keys:
        st.session_state["active_module"] = _visible_keys[0]
    _active_module = st.session_state["active_module"]

    with st.sidebar:
        _lh_side = logo_html(150)
        if _lh_side:
            st.markdown(f'<div class="brand-card">{_lh_side}<div class="brand-line"></div><div class="brand-sub">ERP Intelligence Suite</div></div>', unsafe_allow_html=True)
        st.markdown(
            f'<div class="user-badge">👤 {user_name}<br><span style="font-size:11px; letter-spacing:1.4px; opacity:0.85;">{role.upper()}</span></div>',
            unsafe_allow_html=True
        )
        b_col1, b_col2 = st.columns(2)
        if b_col1.button("🔄 Refresh", use_container_width=True):
            _since = time.time() - st.session_state.get("_last_refresh", 0.0)
            if _since < 20:
                st.toast(f"Please wait {int(20 - _since)}s - this protects the Google API quota.")
            else:
                st.session_state["_last_refresh"] = time.time()
                st.cache_data.clear()
                st.rerun()
        if b_col2.button("🚪 Logout", use_container_width=True):
            del st.session_state.user
            st.rerun()
        if role == "manager":
            _n_api = api_calls_last_minute()
            st.progress(min(1.0, _n_api / _READ_LIMIT_PER_MIN), text=f"🔌 Google API {_n_api}/{_READ_LIMIT_PER_MIN} per min")

        # ---- module navigation ----
        st.markdown('<div class="nav-title">MODULES</div>', unsafe_allow_html=True)
        for _gname, _items in NAV_GROUPS:
            _items = [it for it in _items if it[0] in _visible_keys]
            if not _items:
                continue
            st.markdown(f'<div class="nav-group">{_gname}</div>', unsafe_allow_html=True)
            for _k, _icon, _label in _items:
                if st.button(f"{_icon}  {_label}", key=f"nav_{_k}", use_container_width=True,
                             type="primary" if _k == _active_module else "secondary"):
                    st.session_state["active_module"] = _k
                    st.rerun()

        st.divider()
        st.markdown("### 📅 Ethiopian Date Window")
        filter_option = st.radio(
            "Select Range:",
            ["All Time", "This Month (EC)", "Last Month (EC)", "This Year (EC)", "Custom Range (EC)"]
        )

        if filter_option == "This Month (EC)":
            start_date = get_greg_date(curr_eth_year, curr_eth_month, 1)
            end_date = pd.to_datetime(datetime.date.today())
            filter_badge = f"{eth_months[curr_eth_month - 1]} {curr_eth_year} EC"
            st.caption(f"Active Window: **{filter_badge}**")
        elif filter_option == "Last Month (EC)":
            prev_y, prev_m = (curr_eth_year - 1, 13) if curr_eth_month == 1 else (curr_eth_year, curr_eth_month - 1)
            start_date = get_greg_date(prev_y, prev_m, 1)
            curr_start_greg = get_greg_date(curr_eth_year, curr_eth_month, 1)
            end_date = curr_start_greg - datetime.timedelta(days=1)
            filter_badge = f"{eth_months[prev_m - 1]} {prev_y} EC"
            st.caption(f"Active Window: **{filter_badge}**")
        elif filter_option == "This Year (EC)":
            start_date = get_greg_date(curr_eth_year, 1, 1)
            end_date = pd.to_datetime(datetime.date.today())
            filter_badge = f"Year {curr_eth_year} EC"
            st.caption(f"Active Window: **{filter_badge}**")
        elif filter_option == "Custom Range (EC)":
            day_choices = list(range(1, 31))
            safe_day_idx = min(max(0, int(curr_eth_day) - 1), len(day_choices) - 1)
            st.write("**From**")
            c1, c2, c3 = st.columns(3)
            start_y = c1.selectbox("Year", range(curr_eth_year - 5, curr_eth_year + 2), index=5, key="sy")
            start_m = c2.selectbox("Month", range(1, 14), index=curr_eth_month - 1, format_func=lambda x: eth_months[x - 1], key="sm")
            start_d = c3.selectbox("Day", day_choices, index=0, key="sd")
            st.write("**To**")
            c4, c5, c6 = st.columns(3)
            end_y = c4.selectbox("Year", range(curr_eth_year - 5, curr_eth_year + 2), index=5, key="ey")
            end_m = c5.selectbox("Month", range(1, 14), index=curr_eth_month - 1, format_func=lambda x: eth_months[x - 1], key="em")
            end_d = c6.selectbox("Day", day_choices, index=safe_day_idx, key="ed")
            start_date = get_greg_date(start_y, start_m, start_d)
            end_date = get_greg_date(end_y, end_m, end_d)
            filter_badge = f"{eth_months[start_m-1]} {start_y} → {eth_months[end_m-1]} {end_y} EC"
        else:
            start_date = pd.to_datetime("2000-01-01")
            end_date = pd.to_datetime("2100-01-01")
            filter_badge = "All Time"
            st.caption("Active Window: **All Time**")

    # --- ALWAYS-VISIBLE MENU (safety net: works even if the sidebar arrow is missing) ---
    with st.popover("☰ Modules & menu"):
        for _k, _lbl in visible:
            if st.button(_lbl, key=f"pop_nav_{_k}", use_container_width=True,
                         type="primary" if _k == _active_module else "secondary"):
                st.session_state["active_module"] = _k
                st.rerun()
        if st.button("🔄 Refresh data", key="pop_refresh", use_container_width=True):
            if time.time() - st.session_state.get("_last_refresh", 0.0) >= 20:
                st.session_state["_last_refresh"] = time.time()
                st.cache_data.clear()
                st.rerun()
            else:
                st.toast("Please wait a few seconds - this protects the Google API quota.")

    # --- EXECUTIVE HEADER BANNER ---
    st.markdown(f"""
        <div class="erp-topbar">
            <div>
                <div class="erp-crumb">bed solution &nbsp;/&nbsp; {NAV_INDEX[_active_module][0]}</div>
                <div class="erp-title">{NAV_INDEX[_active_module][1]}&nbsp; {NAV_INDEX[_active_module][2]}</div>
            </div>
            <div class="erp-chips">
                <span class="erp-chip">&#128197; {filter_badge}</span>
                <span class="erp-chip live"><i></i>Live ledger</span>
            </div>
        </div>
    """, unsafe_allow_html=True)

    if pd.isna(start_date):
        start_date = pd.to_datetime("2000-01-01")
    if pd.isna(end_date):
        end_date = pd.to_datetime("2100-01-01")

    @st.cache_data(ttl=300, show_spinner="Syncing bed solution ledger...")
    def load_data():
        url = _resolve_sheet_url()
        if not url:
            st.error("❌ Missing Google Sheet URL in Streamlit Secrets (e.g. 'bed_solution_url').")
            st.stop()

        tabs = [
            "Materials", "Suppliers", "Purchases", "bed_Models",
            "Production", "Material_Issues", "Sales", "Opening_Stock",
            "Opening_Payables", "Supplier_Payments"
        ]

        try:
            sheet = _get_sheets_global()
            ranges = [f"'{tab}'!A:Z" for tab in tabs]
            batch_res = gs_retry(sheet.values_batch_get, ranges)
            value_ranges = batch_res.get("valueRanges", [])

            result = {}
            for tab, vr in zip(tabs, value_ranges):
                raw = vr.get("values", [])
                if len(raw) > 1:
                    raw_headers = [str(h).strip() for h in raw[0]]
                    valid_cols = [(idx, h) for idx, h in enumerate(raw_headers) if h != ""]
                    if not valid_cols:
                        result[tab] = pd.DataFrame()
                        continue

                    headers = [h for _, h in valid_cols]
                    n_cols = len(headers)
                    normalized_rows = []
                    for r in raw[1:]:
                        if not any(r):
                            continue
                        extracted = [r[idx] if idx < len(r) else "" for idx, _ in valid_cols]
                        if len(extracted) < n_cols:
                            extracted += [""] * (n_cols - len(extracted))
                        elif len(extracted) > n_cols:
                            extracted = extracted[:n_cols]
                        normalized_rows.append(extracted)

                    if normalized_rows:
                        df = pd.DataFrame(normalized_rows, columns=headers).replace("", pd.NA).dropna(how="all")
                        result[tab] = df
                    else:
                        result[tab] = pd.DataFrame()
                else:
                    result[tab] = pd.DataFrame()
            result["_synced_at"] = datetime.datetime.now()
            return result

        except gspread.exceptions.APIError as e:
            status = getattr(e.response, "status_code", "Unknown")
            if status == 403:
                st.error("❌ Permission Denied (403): Share the Google Sheet with your service account email as Editor.")
            elif status == 429:
                st.warning("⚠️ Google Sheets Rate Limit (429): Too many requests. Please wait 60 seconds and refresh.")
            elif status == 404:
                st.error("❌ Spreadsheet Not Found (404): Check your Google Sheet URL in Streamlit Secrets.")
            else:
                st.error(f"❌ Google Sheets API Error ({status}): {e}")
            st.stop()

    data = load_data()
    df_mat, df_sup, df_pur = data["Materials"], data["Suppliers"], data["Purchases"]
    df_op_stock, df_op_pay, df_pay = data["Opening_Stock"], data["Opening_Payables"], data["Supplier_Payments"]
    df_models, df_prod, df_issues, df_sales = data["bed_Models"], data["Production"], data["Material_Issues"], data["Sales"]

    # --- BULLETPROOF DATAFRAMES & SCHEMA SAFETY ---
    if df_pur.empty:
        df_pur = pd.DataFrame(columns=["Date", "Supplier_ID", "Material_ID", "Qty", "Unit_Cost", "Payment_Type"])
    if df_issues.empty:
        df_issues = pd.DataFrame(columns=["Date", "Material_ID", "Batch_ID", "Qty", "Employee"])
    if df_pay.empty:
        df_pay = pd.DataFrame(columns=["Date", "Supplier_ID", "Amount"])
    if df_op_pay.empty:
        df_op_pay = pd.DataFrame(columns=["Supplier_ID", "Amount_Owed"])
    if df_op_stock.empty:
        df_op_stock = pd.DataFrame(columns=["Date", "Material_ID", "Qty", "Unit_Cost"])
    if df_sup.empty:
        df_sup = pd.DataFrame(columns=["Supplier_ID", "Supplier_Name"])
    if df_mat.empty:
        df_mat = pd.DataFrame(columns=["Material_ID", "Material_Name", "Reorder_Level"])
    if df_models.empty:
        df_models = pd.DataFrame(columns=["Model_ID", "Model_Name", "Type"])
    if df_prod.empty:
        df_prod = pd.DataFrame(columns=[
            "Date", "Batch_ID", "Model_ID", "Qty_Produced", "Status",
            "Direct_Mat_Cost", "Absorbed_Overhead_Cost", "Total_True_Cost", "True_Unit_Cost"
        ])
    if df_sales.empty:
        df_sales = pd.DataFrame(columns=["Date", "Batch_ID", "Model_ID", "Client_Name", "Qty_Sold", "Total_Sale_Price"])

    if "Supplier_Name" in df_sup.columns:
        df_sup["Supplier_Name"] = df_sup["Supplier_Name"].astype(str).str.strip()
    if "Material_Name" in df_mat.columns:
        df_mat["Material_Name"] = df_mat["Material_Name"].astype(str).str.strip()
    if "Model_Name" in df_models.columns:
        df_models["Model_Name"] = df_models["Model_Name"].astype(str).str.strip()

    for col in ["Supplier_ID", "Material_ID", "Model_ID", "Batch_ID"]:
        for df_target in [df_mat, df_sup, df_models, df_pur, df_issues, df_prod, df_sales, df_op_stock, df_op_pay, df_pay]:
            if col in df_target.columns:
                df_target[col] = df_target[col].apply(extract_id)

    for df_target in [df_pur, df_issues, df_prod, df_sales, df_op_stock, df_op_pay, df_pay]:
        if "Date" in df_target.columns:
            df_target["Date"] = pd.to_datetime(df_target["Date"], errors="coerce")

    if not df_pur.empty:
        df_pur["Qty"] = clean_numeric_col(df_pur.get("Qty"), 0.0)
        df_pur["Unit_Cost"] = clean_numeric_col(df_pur.get("Unit_Cost"), 0.0)
        df_pur["Payment_Type"] = df_pur.get("Payment_Type", pd.Series(["Cash"] * len(df_pur))).apply(normalize_payment_type)
    if not df_issues.empty:
        df_issues["Qty"] = clean_numeric_col(df_issues.get("Qty"), 0.0)
        emp_col_source = None
        for cand_emp in ["Employee", "Employee ID", "Employee_ID", "Issued_By", "Staff", "Worker"]:
            if cand_emp in df_issues.columns:
                emp_col_source = df_issues[cand_emp]
                break
        if emp_col_source is None:
            emp_col_source = pd.Series(["Unassigned"] * len(df_issues))
        df_issues["Employee"] = emp_col_source.apply(format_employee_name)
    if not df_op_stock.empty:
        df_op_stock["Qty"] = clean_numeric_col(df_op_stock.get("Qty"), 0.0)
        df_op_stock["Unit_Cost"] = clean_numeric_col(df_op_stock.get("Unit_Cost"), 0.0)
    if not df_pay.empty:
        df_pay["Amount"] = clean_numeric_col(df_pay.get("Amount"), 0.0)
    if not df_op_pay.empty:
        df_op_pay["Amount_Owed"] = clean_numeric_col(df_op_pay.get("Amount_Owed"), 0.0)
    if not df_mat.empty and "Reorder_Level" in df_mat.columns:
        df_mat["Reorder_Level"] = clean_numeric_col(df_mat.get("Reorder_Level"), 0.0)

    mat_cat_map = get_material_category_map(df_mat)

    # --- FIXED FIFO ENGINE ---
    layers = []
    if not df_op_stock.empty:
        for _, row in df_op_stock.iterrows():
            layers.append({
                "Date": row["Date"], "Material_ID": row["Material_ID"],
                "Qty": float(row["Qty"]), "Unit_Cost": float(row["Unit_Cost"])
            })
    if not df_pur.empty:
        for _, row in df_pur.iterrows():
            layers.append({
                "Date": row["Date"], "Material_ID": row["Material_ID"],
                "Qty": float(row["Qty"]), "Unit_Cost": float(row["Unit_Cost"])
            })

    df_layers = pd.DataFrame(layers).sort_values(by="Date", kind="mergesort", na_position="first") if layers else pd.DataFrame(columns=["Date", "Material_ID", "Qty", "Unit_Cost"])
    if not df_layers.empty:
        df_layers["Qty"] = df_layers["Qty"].astype(float)
        df_layers["Unit_Cost"] = df_layers["Unit_Cost"].astype(float)

    _layer_idx = {k: list(v) for k, v in df_layers.groupby("Material_ID").groups.items()} if not df_layers.empty else {}
    batch_costs, current_stock, batch_issue_details = {}, {}, []
    workshop_issues = []
    sister_borrows = []

    if not df_layers.empty:
        for _, layer in df_layers.iterrows():
            m_key = layer["Material_ID"]
            if m_key:
                current_stock[m_key] = current_stock.get(m_key, 0.0) + float(layer["Qty"])

    if not df_issues.empty:
        df_issues = df_issues.sort_values(by="Date", kind="mergesort")
        for _, issue in df_issues.iterrows():
            m_id = issue["Material_ID"]
            qty_needed = float(issue["Qty"])
            batch_id = issue["Batch_ID"]
            emp_val = format_employee_name(issue.get("Employee", "Unassigned"))
            cost = 0.0
            if m_id not in current_stock:
                current_stock[m_id] = 0.0
            if not df_layers.empty:
                for i in _layer_idx.get(m_id, ()):
                    avail = float(df_layers.at[i, "Qty"])
                    if avail > 0.0 and qty_needed > 0.0:
                        take = min(avail, qty_needed)
                        cost += take * float(df_layers.at[i, "Unit_Cost"])
                        df_layers.at[i, "Qty"] = avail - take
                        qty_needed -= take
                        current_stock[m_id] -= take
            if qty_needed > 0.0:
                current_stock[m_id] -= qty_needed

            m_cat = mat_cat_map.get(m_id, "Uncategorized")
            if is_sister_company_borrow(emp_val):
                sister_borrows.append({
                    "Date": issue["Date"],
                    "Batch_ID": str(batch_id).strip().upper() if pd.notna(batch_id) else "",
                    "Material_ID": m_id,
                    "Category": m_cat,
                    "Employee": emp_val,
                    "Sister_Company": emp_val.upper(),
                    "Qty": float(issue["Qty"]),
                    "Cost": cost
                })
            elif pd.notna(batch_id) and str(batch_id).strip() != "" and str(batch_id).strip().lower() != "workshop":
                b_key = str(batch_id).strip().upper()
                batch_costs[b_key] = batch_costs.get(b_key, 0.0) + cost
                batch_issue_details.append({
                    "Date": issue["Date"], "Batch_ID": b_key,
                    "Material_ID": m_id, "Category": m_cat,
                    "Employee": emp_val,
                    "Qty": float(issue["Qty"]), "Cost": cost
                })
            else:
                workshop_issues.append({
                    "Date": issue["Date"], "Cost": cost,
                    "Qty": float(issue["Qty"]), "Material_ID": m_id,
                    "Category": m_cat, "Employee": emp_val
                })

    # --- CALCULATE PRODUCTION ---
    monthly_overhead = pd.DataFrame(columns=["Eth_Year", "Eth_Month", "Monthly_Qty_Produced", "Monthly_Consumable_Cost", "Overhead_Per_Unit"])
    if not df_prod.empty:
        df_prod["Batch_ID"] = df_prod["Batch_ID"].astype(str).str.strip().str.upper()
        df_prod["Qty_Produced"] = clean_numeric_col(df_prod.get("Qty_Produced"), 0.0)
        # A batch can have several production rows. Split its material cost by quantity share
        # (the old code copied the FULL batch cost onto every row, so it was counted again and again).
        _b_total_cost = df_prod["Batch_ID"].map(lambda x: batch_costs.get(x, 0.0)).astype(float)
        _b_total_qty = df_prod.groupby("Batch_ID")["Qty_Produced"].transform("sum").astype(float)
        _b_rows = df_prod.groupby("Batch_ID")["Batch_ID"].transform("count").astype(float)
        _share = (df_prod["Qty_Produced"] / _b_total_qty.where(_b_total_qty > 0)).fillna(1.0 / _b_rows)
        df_prod["Direct_Mat_Cost"] = _b_total_cost * _share
        df_prod["Direct_Unit_Cost"] = df_prod.apply(
            lambda r: safe_div(r["Direct_Mat_Cost"], r["Qty_Produced"], 0.0), axis=1
        )
        if not df_models.empty and "Model_ID" in df_prod.columns:
            cols_m = [c for c in ["Model_ID", "Model_Name", "Type"] if c in df_models.columns]
            df_prod = df_prod.merge(df_models[cols_m].drop_duplicates(subset=["Model_ID"]), on="Model_ID", how="left")
        if "Model_Name" not in df_prod.columns:
            df_prod["Model_Name"] = df_prod["Model_ID"]
        else:
            df_prod["Model_Name"] = df_prod["Model_Name"].fillna(df_prod["Model_ID"])
        if "Status" not in df_prod.columns:
            df_prod["Status"] = "In Progress"

    # --- MONTHLY OVERHEAD ABSORPTION ---
    df_workshop = pd.DataFrame(workshop_issues) if workshop_issues else pd.DataFrame(columns=["Date", "Cost", "Qty", "Material_ID", "Category", "Employee"])
    if not df_workshop.empty:
        df_workshop["Eth_Year"] = df_workshop["Date"].apply(lambda x: _eth_dict(x)["year"] if pd.notna(x) else 0)
        df_workshop["Eth_Month"] = df_workshop["Date"].apply(lambda x: _eth_dict(x)["month"] if pd.notna(x) else 0)

    if not df_prod.empty:
        df_prod["Eth_Year"] = df_prod["Date"].apply(lambda x: _eth_dict(x)["year"] if pd.notna(x) else 0)
        df_prod["Eth_Month"] = df_prod["Date"].apply(lambda x: _eth_dict(x)["month"] if pd.notna(x) else 0)

        if not df_workshop.empty:
            monthly_consumables = df_workshop.groupby(["Eth_Year", "Eth_Month"])["Cost"].sum().reset_index()
            monthly_consumables.columns = ["Eth_Year", "Eth_Month", "Monthly_Consumable_Cost"]
        else:
            monthly_consumables = pd.DataFrame(columns=["Eth_Year", "Eth_Month", "Monthly_Consumable_Cost"])

        monthly_production = df_prod.groupby(["Eth_Year", "Eth_Month"])["Qty_Produced"].sum().reset_index()
        monthly_production.columns = ["Eth_Year", "Eth_Month", "Monthly_Qty_Produced"]

        monthly_overhead = monthly_production.merge(monthly_consumables, on=["Eth_Year", "Eth_Month"], how="left").fillna(0.0)
        monthly_overhead["Overhead_Per_Unit"] = monthly_overhead.apply(
            lambda r: safe_div(r["Monthly_Consumable_Cost"], r["Monthly_Qty_Produced"], 0.0), axis=1
        )

        df_prod = df_prod.merge(
            monthly_overhead[["Eth_Year", "Eth_Month", "Overhead_Per_Unit"]],
            on=["Eth_Year", "Eth_Month"],
            how="left"
        )
        df_prod["Overhead_Per_Unit"] = clean_numeric_col(df_prod.get("Overhead_Per_Unit"), 0.0)
        df_prod["Absorbed_Overhead_Cost"] = df_prod["Qty_Produced"] * df_prod["Overhead_Per_Unit"]
        df_prod["Total_True_Cost"] = df_prod["Direct_Mat_Cost"] + df_prod["Absorbed_Overhead_Cost"]
        df_prod["True_Unit_Cost"] = df_prod.apply(
            lambda r: safe_div(r["Total_True_Cost"], r["Qty_Produced"], 0.0), axis=1
        )

    # --- BATCH-LEVEL UNIT COSTS (weighted over every production row of the batch) ---
    batch_unit_true, batch_unit_direct, batch_unit_oh = {}, {}, {}
    if not df_prod.empty and "Total_True_Cost" in df_prod.columns:
        _bg = df_prod.groupby("Batch_ID").agg(Q=("Qty_Produced", "sum"), D=("Direct_Mat_Cost", "sum"),
                                              O=("Absorbed_Overhead_Cost", "sum"), T=("Total_True_Cost", "sum"))
        for _b, _r in _bg.iterrows():
            batch_unit_true[_b] = safe_div(_r["T"], _r["Q"], 0.0)
            batch_unit_direct[_b] = safe_div(_r["D"], _r["Q"], 0.0)
            batch_unit_oh[_b] = safe_div(_r["O"], _r["Q"], 0.0)

    # --- OPTIMIZED SALES & COGS LOOKUP ---
    missing_batches = []
    if not df_sales.empty:
        df_sales["Batch_ID"] = df_sales.get("Batch_ID", pd.Series([""] * len(df_sales))).astype(str).str.strip().str.upper()
        df_sales["Qty_Sold"] = clean_numeric_col(df_sales.get("Qty_Sold"), 0.0)
        df_sales["Total_Sale_Price"] = clean_numeric_col(df_sales.get("Total_Sale_Price"), 0.0)

        if not df_prod.empty:
            prod_dedup = df_prod.drop_duplicates(subset=["Batch_ID"], keep="last")
            true_unit_cost_map = batch_unit_true
            model_name_map = dict(zip(prod_dedup["Batch_ID"], prod_dedup["Model_Name"]))
            df_sales["True_Unit_Cost"] = df_sales["Batch_ID"].map(true_unit_cost_map)
            df_sales["Model_Name"] = df_sales["Batch_ID"].map(model_name_map).fillna(df_sales["Batch_ID"])
            missing_batches = df_sales[(df_sales["True_Unit_Cost"].isna()) & (df_sales["Batch_ID"] != "")]["Batch_ID"].unique().tolist()
        else:
            df_sales["True_Unit_Cost"] = 0.0
            df_sales["Model_Name"] = df_sales["Batch_ID"]

        df_sales["COGS"] = df_sales["Qty_Sold"] * clean_numeric_col(df_sales.get("True_Unit_Cost"), 0.0)
        df_sales["Gross_Profit"] = df_sales["Total_Sale_Price"] - df_sales["COGS"]

    # --- PAYABLES ---
    supplier_balances = {}
    if not df_op_pay.empty:
        for _, row in df_op_pay.iterrows():
            s_id = str(row.get("Supplier_ID", "")).strip()
            if s_id:
                supplier_balances[s_id] = supplier_balances.get(s_id, 0.0) + float(row.get("Amount_Owed", 0.0))
    if not df_pur.empty:
        for _, row in df_pur.iterrows():
            s_id = str(row.get("Supplier_ID", "")).strip()
            if s_id and row.get("Payment_Type") == "Credit":
                supplier_balances[s_id] = supplier_balances.get(s_id, 0.0) + float(row["Qty"]) * float(row["Unit_Cost"])
    if not df_pay.empty:
        for _, row in df_pay.iterrows():
            s_id = str(row.get("Supplier_ID", "")).strip()
            if s_id:
                supplier_balances[s_id] = supplier_balances.get(s_id, 0.0) - float(row.get("Amount", 0.0))

    # --- FILTERS ---
    if not df_sales.empty and "Date" in df_sales.columns:
        df_sales_filt = df_sales[(df_sales["Date"] >= start_date) & (df_sales["Date"] <= end_date)].copy()
    else:
        df_sales_filt = pd.DataFrame()

    if not df_prod.empty and "Date" in df_prod.columns:
        df_prod_filt = df_prod[(df_prod["Date"] >= start_date) & (df_prod["Date"] <= end_date)].copy()
    else:
        df_prod_filt = pd.DataFrame()

    # --- AUDIT DATA PREP ---
    if not df_pur.empty:
        df_pur["Eth_Year"] = df_pur["Date"].apply(lambda x: _eth_dict(x)["year"] if pd.notna(x) else 0)
        df_pur["Eth_Month"] = df_pur["Date"].apply(lambda x: _eth_dict(x)["month"] if pd.notna(x) else 0)
        df_pur["Total_Value"] = df_pur["Qty"] * df_pur["Unit_Cost"]
        df_pur["Credit_Value"] = df_pur.apply(
            lambda r: r["Total_Value"] if normalize_payment_type(r.get("Payment_Type", "")) == "Credit" else 0.0,
            axis=1
        )
    else:
        df_pur = pd.DataFrame(columns=[
            "Date", "Supplier_ID", "Material_ID", "Qty", "Unit_Cost",
            "Payment_Type", "Eth_Year", "Eth_Month", "Total_Value", "Credit_Value"
        ])

    if not df_pay.empty:
        df_pay["Eth_Year"] = df_pay["Date"].apply(lambda x: _eth_dict(x)["year"] if pd.notna(x) else 0)
        df_pay["Eth_Month"] = df_pay["Date"].apply(lambda x: _eth_dict(x)["month"] if pd.notna(x) else 0)
    else:
        df_pay = pd.DataFrame(columns=["Date", "Supplier_ID", "Amount", "Eth_Year", "Eth_Month"])

    all_issues = batch_issue_details + workshop_issues + sister_borrows
    if all_issues:
        df_issues_all = pd.DataFrame(all_issues)
        df_issues_all["Eth_Year"] = df_issues_all["Date"].apply(lambda x: _eth_dict(x)["year"] if pd.notna(x) else 0)
        df_issues_all["Eth_Month"] = df_issues_all["Date"].apply(lambda x: _eth_dict(x)["month"] if pd.notna(x) else 0)
    else:
        df_issues_all = pd.DataFrame(columns=["Date", "Batch_ID", "Material_ID", "Category", "Employee", "Qty", "Cost", "Eth_Year", "Eth_Month"])

    months_list = []
    if not df_pur.empty:
        months_list.extend(df_pur[["Eth_Year", "Eth_Month"]].values.tolist())
    if all_issues:
        months_list.extend(df_issues_all[["Eth_Year", "Eth_Month"]].values.tolist())
    if not df_pay.empty:
        months_list.extend(df_pay[["Eth_Year", "Eth_Month"]].values.tolist())

    unique_months = sorted({tuple(x) for x in months_list}, reverse=True)
    audit_month_opts = [
        (y, m, get_eth_month_label(y, m))
        for y, m in unique_months if get_eth_month_label(y, m) != "Unknown Date"
    ]

    # --- DATA HEALTH CHECK ---
    health_warnings = []
    if missing_batches:
        health_warnings.append(
            f"Sales reference unknown Batch IDs ({', '.join(missing_batches)}) — their COGS is currently ETB 0.00."
        )
    if not df_prod.empty and "Direct_Mat_Cost" in df_prod.columns:
        zero_mat_b = df_prod[df_prod["Direct_Mat_Cost"] == 0]["Batch_ID"].dropna().unique().tolist()
        if zero_mat_b:
            health_warnings.append(
                f"Production batches with ETB 0 direct material cost: {', '.join(zero_mat_b[:8])}."
            )
    neg_stock_items = [k for k, v in current_stock.items() if float(v) < 0]
    if neg_stock_items:
        health_warnings.append(
            f"Negative stock balance detected on {len(neg_stock_items)} material code(s) — check issue dates vs. purchases/opening stock."
        )

    # Sidebar navigation decides which module is drawn; only that module's code runs (faster, cleaner).
    tab_map = {k: None for k, _ in visible}

    # --- TAB: EXECUTIVE SUMMARY ---
    if "exec" in tab_map and _active_module == "exec":
        with st.container():
            if health_warnings:
                bullets = "<br>".join(f"• {w}" for w in health_warnings)
                st.markdown(
                    f'<div class="warn-box">🩺 <b>Data Health Check ({len(health_warnings)} item(s) to review):</b><br>{bullets}</div>',
                    unsafe_allow_html=True
                )
            else:
                st.markdown(
                    '<div class="health-ok">🩺 <b>Data Health Check:</b> All batch links, stock balances, and COGS mappings look clean.</div>',
                    unsafe_allow_html=True
                )

            total_rev = df_sales_filt["Total_Sale_Price"].sum() if not df_sales_filt.empty and "Total_Sale_Price" in df_sales_filt.columns else 0.0
            total_cogs = df_sales_filt["COGS"].sum() if not df_sales_filt.empty and "COGS" in df_sales_filt.columns else 0.0
            total_profit = df_sales_filt["Gross_Profit"].sum() if not df_sales_filt.empty and "Gross_Profit" in df_sales_filt.columns else 0.0
            margin = safe_div(total_profit * 100.0, total_rev, 0.0)
            total_payables = sum(v for v in supplier_balances.values() if v > 0)
            inv_value = sum(float(row["Qty"]) * float(row["Unit_Cost"]) for _, row in df_layers.iterrows() if float(row["Qty"]) > 0) if not df_layers.empty else 0.0

            c1, c2, c3, c4, c5 = st.columns(5)
            c1.metric("Revenue", f"ETB {total_rev:,.0f}")
            c2.metric("True COGS", f"ETB {total_cogs:,.0f}")
            c3.metric("Gross Profit", f"ETB {total_profit:,.0f}", delta=f"{margin:.1f}% Margin")
            c4.metric("Inventory Value", f"ETB {inv_value:,.0f}")
            c5.metric("Open Payables", f"ETB {total_payables:,.0f}")

            st.markdown("")
            c_left, c_right = st.columns(2)
            with c_left:
                st.markdown("#### Top Selling bed Models")
                if not df_sales_filt.empty and "Model_Name" in df_sales_filt.columns:
                    top_models = df_sales_filt.groupby("Model_Name")["Qty_Sold"].sum().reset_index().sort_values(by="Qty_Sold", ascending=False).head(5)
                    fig = px.bar(
                        top_models, x="Model_Name", y="Qty_Sold",
                        color="Qty_Sold", color_continuous_scale=["#1F3864", "#4A89DC", "#D4AF37"]
                    )
                    st.plotly_chart(style_plotly_chart(fig), use_container_width=True)
                else:
                    st.info("No sales volume data for this period.")
            with c_right:
                st.markdown("#### Production vs. Sales Volume")
                if not df_prod_filt.empty and not df_sales_filt.empty:
                    prod_vol = df_prod_filt.groupby("Model_Name")["Qty_Produced"].sum().reset_index()
                    sold_vol = df_sales_filt.groupby("Model_Name")["Qty_Sold"].sum().reset_index()
                    merged = pd.merge(prod_vol, sold_vol, on="Model_Name", how="outer").fillna(0)
                    fig = go.Figure(data=[
                        go.Bar(name="Produced", x=merged["Model_Name"], y=merged["Qty_Produced"], marker_color="#4A89DC"),
                        go.Bar(name="Sold", x=merged["Model_Name"], y=merged["Qty_Sold"], marker_color="#D4AF37")
                    ])
                    fig.update_layout(barmode="group")
                    st.plotly_chart(style_plotly_chart(fig), use_container_width=True)
                else:
                    st.info("Need both production and sales records in this range to compare.")

    # --- TAB: PRODUCTION ---
    if "prod" in tab_map and _active_module == "prod":
        with st.container():
            st.markdown("### 🏭 Production Performance & Batch Costing")
            if not df_prod_filt.empty:
                zero_cost_batches = df_prod_filt[df_prod_filt["Direct_Mat_Cost"] == 0]["Batch_ID"].unique()
                if len(zero_cost_batches) > 0:
                    st.info(f"ℹ️ Note: Batches {', '.join(zero_cost_batches)} have ETB 0 direct material cost. Make sure materials are issued with the matching Batch_ID in Material_Issues.")

                c1, c2, c3 = st.columns(3)
                c1.metric("Total Units Produced", f"{fq(df_prod_filt['Qty_Produced'].sum())}")
                c2.metric("Direct Material Cost", f"ETB {df_prod_filt['Direct_Mat_Cost'].sum():,.2f}")
                c3.metric("Absorbed Workshop Overhead", f"ETB {df_prod_filt['Absorbed_Overhead_Cost'].sum():,.2f}")

                df_prod_disp = df_prod_filt.copy()
                df_prod_disp["Date (EC)"] = df_prod_disp["Date"].apply(to_ethiopian)
                st.dataframe(
                    df_prod_disp[[
                        "Date (EC)", "Batch_ID", "Model_Name", "Qty_Produced",
                        "Status", "Direct_Mat_Cost", "Absorbed_Overhead_Cost",
                        "Total_True_Cost", "True_Unit_Cost"
                    ]].style.format({
                        "Qty_Produced": fq,
                        "Direct_Mat_Cost": "ETB {:,.2f}",
                        "Absorbed_Overhead_Cost": "ETB {:,.2f}",
                        "Total_True_Cost": "ETB {:,.2f}",
                        "True_Unit_Cost": "ETB {:,.2f}"
                    }),
                    use_container_width=True,
                    hide_index=True
                )

                st.divider()
                if batch_issue_details:
                    df_batch_details = pd.DataFrame(batch_issue_details)
                    if not df_mat.empty:
                        df_batch_details = df_batch_details.merge(
                            df_mat[["Material_ID", "Material_Name"]].drop_duplicates(subset=["Material_ID"]),
                            on="Material_ID",
                            how="left"
                        )
                        df_batch_details["Material_Name"] = df_batch_details["Material_Name"].fillna(df_batch_details["Material_ID"])
                    if "Category" not in df_batch_details.columns:
                        df_batch_details["Category"] = df_batch_details["Material_ID"].map(lambda x: mat_cat_map.get(x, "Uncategorized"))
                    df_batch_details["Category"] = df_batch_details["Category"].fillna("Uncategorized")

                    batch_options = df_prod_filt["Batch_ID"].unique().tolist()
                    selected_batch = st.selectbox("Inspect Batch Material Breakdown:", batch_options)

                    if selected_batch:
                        df_selected = df_batch_details[df_batch_details["Batch_ID"] == selected_batch].copy()
                        if not df_selected.empty:
                            df_selected["Date (EC)"] = df_selected["Date"].apply(to_ethiopian)

                            st.markdown(f"**📊 Material Usage by Category — Batch {selected_batch}**")
                            df_batch_cat = (
                                df_selected.groupby("Category", as_index=False)
                                .agg(Items_Issued=("Material_ID", "count"), Total_Qty=("Qty", "sum"), Total_Cost=("Cost", "sum"))
                                .sort_values(by="Total_Cost", ascending=False)
                            )
                            tot_b_mat_cost = float(df_batch_cat["Total_Cost"].sum())
                            df_batch_cat["Share_%"] = df_batch_cat["Total_Cost"].apply(
                                lambda c: safe_div(float(c) * 100.0, tot_b_mat_cost, 0.0)
                            )
                            st.dataframe(
                                df_batch_cat.style.format({
                                    "Items_Issued": fq,
                                    "Total_Qty": fq,
                                    "Total_Cost": "ETB {:,.2f}",
                                    "Share_%": "{:.1f}%"
                                }),
                                use_container_width=True,
                                hide_index=True
                            )

                            st.markdown(f"**📋 Detailed Material Issues — Batch {selected_batch}**")
                            st.dataframe(
                                df_selected[["Date (EC)", "Category", "Material_Name", "Qty", "Cost"]].style.format({
                                    "Qty": fq, "Cost": "ETB {:,.2f}"
                                }),
                                use_container_width=True,
                                hide_index=True
                            )

                            b_slice = df_prod_filt[df_prod_filt["Batch_ID"] == selected_batch]
                            batch_overhead = b_slice["Absorbed_Overhead_Cost"].sum()
                            direct_cost = df_selected["Cost"].sum()
                            total_b_cost = direct_cost + batch_overhead

                            c_direct, c_overhead, c_total = st.columns(3)
                            c_direct.metric("Direct Material Cost", f"ETB {direct_cost:,.2f}")
                            c_overhead.metric("Allocated Workshop Overhead", f"ETB {batch_overhead:,.2f}")
                            c_total.metric("Total Batch Cost", f"ETB {total_b_cost:,.2f}")

                            model_n = b_slice["Model_Name"].values[0] if not b_slice.empty else "Unknown"
                            qty_p = b_slice["Qty_Produced"].sum() if not b_slice.empty else 0

                            batch_pdf_bytes = generate_batch_pdf(selected_batch, model_n, qty_p, total_b_cost, direct_cost, batch_overhead, df_selected)
                            st.download_button(
                                f"📥 Download Categorized PDF for Batch {selected_batch}",
                                data=batch_pdf_bytes,
                                file_name=f"bed_solution_Batch_{selected_batch}.pdf",
                                mime="application/pdf",
                                type="primary"
                            )
                        else:
                            st.info(f"No direct material issues recorded for batch {selected_batch}.")
            else:
                st.info("No production records in this range.")

    # =====================================================================
    # TAB: MATERIAL ISSUES (ONE-BY-ONE BREAKDOWN + ANALYSIS + EMPLOYEE FILTER + PDF)
    # =====================================================================
    if "issues" in tab_map and _active_module == "issues":
        with st.container():
            st.markdown("### 📋 Material Issues Breakdown & Analysis")
            st.caption("Inspect every individual material issue record one by one alongside material, employee, category, and batch/workshop analysis.")

            if not df_issues_all.empty:
                df_iss_work = df_issues_all.copy()
                mat_name_map = dict(zip(df_mat["Material_ID"], df_mat["Material_Name"])) if not df_mat.empty else {}
                df_iss_work["Material_Name"] = df_iss_work["Material_ID"].map(lambda x: mat_name_map.get(x, x))
                df_iss_work["Category"] = df_iss_work.apply(
                    lambda r: str(r.get("Category", "")).strip() or mat_cat_map.get(r["Material_ID"], "Uncategorized"),
                    axis=1
                )
                if "Employee" not in df_iss_work.columns:
                    df_iss_work["Employee"] = "Unassigned"
                df_iss_work["Employee_Display"] = df_iss_work["Employee"].apply(format_employee_name)

                def _classify_destination(r):
                    emp_clean = format_employee_name(r.get("Employee", "Unassigned"))
                    if is_sister_company_borrow(emp_clean):
                        return f"Sister Borrow ({emp_clean.upper()})"
                    b_raw = str(r.get("Batch_ID", "")).strip()
                    if pd.notna(r.get("Batch_ID")) and b_raw != "" and b_raw.lower() != "workshop":
                        return f"Batch {b_raw.upper()}"
                    return "Workshop Overhead"

                def _classify_issue_type(r):
                    emp_clean = format_employee_name(r.get("Employee", "Unassigned"))
                    if is_sister_company_borrow(emp_clean):
                        return "Sister Company Borrow (LIQ / SOFABET)"
                    b_raw = str(r.get("Batch_ID", "")).strip()
                    if pd.notna(r.get("Batch_ID")) and b_raw != "" and b_raw.lower() != "workshop":
                        return "Batch Production"
                    return "Workshop Overhead"

                df_iss_work["Destination"] = df_iss_work.apply(_classify_destination, axis=1)
                df_iss_work["Issue_Type"] = df_iss_work.apply(_classify_issue_type, axis=1)
                df_iss_work["Date"] = pd.to_datetime(df_iss_work["Date"], errors="coerce")
                df_iss_work = df_iss_work.sort_values(by="Date", ascending=True).reset_index(drop=True)
                df_iss_work["Issue_Seq"] = df_iss_work.index + 1

                use_date_win = st.checkbox("Apply Sidebar Ethiopian Date Window to Material Issues", value=False, key="iss_use_date_win")
                if use_date_win:
                    df_iss_work = df_iss_work[(df_iss_work["Date"] >= start_date) & (df_iss_work["Date"] <= end_date)].copy()

                excl_sister_ops = st.checkbox(
                    "Exclude Sister-Company Borrows (LIQ / SOFABET) from Operational View",
                    value=False,
                    key="iss_excl_sister_ops"
                )
                if excl_sister_ops:
                    df_iss_work = df_iss_work[df_iss_work["Issue_Type"] != "Sister Company Borrow (LIQ / SOFABET)"].copy()

                f1, f2, f3, f4 = st.columns(4)
                mat_filter_opts = ["All Materials"] + sorted(df_iss_work["Material_Name"].dropna().unique().tolist())
                emp_filter_opts = ["All Employees"] + sorted(df_iss_work["Employee_Display"].dropna().unique().tolist())
                cat_filter_opts = ["All Categories"] + sorted(df_iss_work["Category"].dropna().unique().tolist())
                dest_filter_opts = [
                    "All Destinations",
                    "Batch Production",
                    "Workshop Overhead",
                    "Sister Company Borrow (LIQ / SOFABET)"
                ]

                sel_mat_f = f1.selectbox("Filter by Material:", mat_filter_opts, key="iss_f_mat")
                sel_emp_f = f2.selectbox("Filter by Employee:", emp_filter_opts, key="iss_f_emp")
                sel_cat_f = f3.selectbox("Filter by Category:", cat_filter_opts, key="iss_f_cat")
                sel_dest_f = f4.selectbox("Filter by Destination:", dest_filter_opts, key="iss_f_dest")

                df_iss_view = df_iss_work.copy()
                if sel_mat_f != "All Materials":
                    df_iss_view = df_iss_view[df_iss_view["Material_Name"] == sel_mat_f]
                if sel_emp_f != "All Employees":
                    df_iss_view = df_iss_view[df_iss_view["Employee_Display"] == sel_emp_f]
                if sel_cat_f != "All Categories":
                    df_iss_view = df_iss_view[df_iss_view["Category"] == sel_cat_f]
                if sel_dest_f != "All Destinations":
                    df_iss_view = df_iss_view[df_iss_view["Issue_Type"] == sel_dest_f]

                if df_iss_view.empty:
                    st.info("No material issue records match the selected filters.")
                else:
                    tot_iss_events = len(df_iss_view)
                    tot_iss_qty = float(df_iss_view["Qty"].sum())
                    tot_iss_cost = float(df_iss_view["Cost"].sum())
                    batch_iss_cost = float(df_iss_view[df_iss_view["Issue_Type"] == "Batch Production"]["Cost"].sum())
                    ws_iss_cost = float(df_iss_view[df_iss_view["Issue_Type"] == "Workshop Overhead"]["Cost"].sum())
                    sister_iss_cost = float(df_iss_view[df_iss_view["Issue_Type"] == "Sister Company Borrow (LIQ / SOFABET)"]["Cost"].sum())
                    ops_iss_cost = batch_iss_cost + ws_iss_cost

                    df_iss_view = df_iss_view.copy()
                    df_iss_view["Date (EC)"] = df_iss_view["Date"].apply(to_ethiopian)
                    df_iss_view["Unit_FIFO_Cost"] = df_iss_view.apply(
                        lambda r: safe_div(r["Cost"], r["Qty"], 0.0), axis=1
                    )
                    df_iss_view["Cost_Share_%"] = df_iss_view["Cost"].apply(
                        lambda c: safe_div(float(c) * 100.0, tot_iss_cost, 0.0)
                    )

                    m1, m2, m3, m4, m5 = st.columns(5)
                    m1.metric("Individual Issues", f"{tot_iss_events:,}")
                    m2.metric("Total Qty Issued", f"{fq(tot_iss_qty)}")
                    m3.metric("Own Ops FIFO Cost", f"ETB {ops_iss_cost:,.2f}")
                    m4.metric("Sister Borrow (LIQ/SOFABET)", f"ETB {sister_iss_cost:,.2f}")
                    m5.metric("Batch vs. Workshop", f"{safe_div(batch_iss_cost*100, ops_iss_cost, 0):.0f}% / {safe_div(ws_iss_cost*100, ops_iss_cost, 0):.0f}%")

                    # --- 1. ONE-BY-ONE ISSUE INSPECTOR ---
                    st.markdown("#### 🔎 One-by-One Issue Inspector")
                    issue_labels = [
                        f"#{int(r['Issue_Seq'])} | {r['Date (EC)']} | {r['Material_Name']} | {r['Employee_Display']} | {fq(float(r['Qty']))} units | {r['Destination']} | ETB {float(r['Cost']):,.2f}"
                        for _, r in df_iss_view.iterrows()
                    ]
                    picked_idx = st.selectbox(
                        "Step through individual issue records one by one:",
                        range(len(issue_labels)),
                        format_func=lambda i: issue_labels[i],
                        key="iss_one_by_one_picker"
                    )
                    picked_row = df_iss_view.iloc[picked_idx]
                    mat_total_qty_all = float(df_iss_work[df_iss_work["Material_ID"] == picked_row["Material_ID"]]["Qty"].sum())
                    mat_share_this_issue = safe_div(float(picked_row["Qty"]) * 100.0, mat_total_qty_all, 0.0)

                    st.markdown(f"""
                    <div class="info-box">
                        <b>Issue #{int(picked_row['Issue_Seq'])} — {picked_row['Material_Name']}</b> ({picked_row['Material_ID']}) &bull; <i>{picked_row['Category']}</i><br>
                        <b>Date (EC):</b> {picked_row['Date (EC)']} &nbsp;|&nbsp;
                        <b>Employee:</b> {picked_row['Employee_Display']} &nbsp;|&nbsp;
                        <b>Destination:</b> {picked_row['Destination']}<br>
                        <b>Issued Qty:</b> {fq(float(picked_row['Qty']))} ({mat_share_this_issue:.1f}% of this material's total issued qty) &nbsp;|&nbsp;
                        <b>FIFO Cost:</b> ETB {float(picked_row['Cost']):,.2f} (Avg ETB {float(picked_row['Unit_FIFO_Cost']):,.2f}/unit) &nbsp;|&nbsp;
                        <b>Share of Filtered Cost:</b> {float(picked_row['Cost_Share_%']):.1f}%
                    </div>
                    """, unsafe_allow_html=True)

                    # --- 2. FULL ONE-BY-ONE ISSUE BREAKDOWN TABLE ---
                    st.markdown("#### 📜 Complete One-by-One Material Issues Breakdown")
                    st.dataframe(
                        df_iss_view[[
                            "Issue_Seq", "Date (EC)", "Material_ID", "Material_Name",
                            "Employee_Display", "Category", "Destination", "Qty",
                            "Unit_FIFO_Cost", "Cost", "Cost_Share_%"
                        ]].rename(columns={"Employee_Display": "Employee"}).style.format({
                            "Issue_Seq": "#{:d}",
                            "Qty": fq,
                            "Unit_FIFO_Cost": "ETB {:,.2f}",
                            "Cost": "ETB {:,.2f}",
                            "Cost_Share_%": "{:.1f}%"
                        }),
                        use_container_width=True,
                        hide_index=True
                    )

                    # --- 3. MATERIAL ISSUES ANALYSIS ---
                    st.divider()
                    st.markdown("#### 📊 Material Issues Analysis")

                    df_by_mat = (
                        df_iss_view.groupby(["Material_ID", "Material_Name", "Category"], as_index=False)
                        .agg(
                            Issue_Count=("Qty", "count"),
                            Total_Qty_Issued=("Qty", "sum"),
                            Total_FIFO_Cost=("Cost", "sum")
                        )
                        .sort_values(by="Total_FIFO_Cost", ascending=False)
                    )
                    df_by_mat["Avg_Qty_Per_Issue"] = df_by_mat.apply(
                        lambda r: safe_div(r["Total_Qty_Issued"], r["Issue_Count"], 0.0), axis=1
                    )
                    df_by_mat["Cost_Share_%"] = df_by_mat["Total_FIFO_Cost"].apply(
                        lambda c: safe_div(float(c) * 100.0, tot_iss_cost, 0.0)
                    )

                    top_cost_mat = df_by_mat.iloc[0]
                    most_freq_mat = df_by_mat.sort_values(by="Issue_Count", ascending=False).iloc[0]
                    st.markdown(f"""
                    <div class="section-card">
                        <b>Key Analytical Takeaways:</b><br>
                        • <b>Highest Cost Driver:</b> <b>{top_cost_mat['Material_Name']}</b> accounts for <b>ETB {float(top_cost_mat['Total_FIFO_Cost']):,.2f}</b> (<b>{float(top_cost_mat['Cost_Share_%']):.1f}%</b>) across <b>{int(top_cost_mat['Issue_Count'])}</b> issue(s).<br>
                        • <b>Most Frequently Issued:</b> <b>{most_freq_mat['Material_Name']}</b> was issued <b>{int(most_freq_mat['Issue_Count'])}</b> time(s) (avg <b>{float(most_freq_mat['Avg_Qty_Per_Issue']):,.1f}</b> units/issue).<br>
                        • <b>Allocation Split:</b> Direct Batch Production accounts for <b>ETB {batch_iss_cost:,.2f}</b>, Workshop Overhead accounts for <b>ETB {ws_iss_cost:,.2f}</b>, and Intercompany Borrows (LIQ / SOFABET — excluded from own COGS/Overhead) account for <b>ETB {sister_iss_cost:,.2f}</b>.
                    </div>
                    """, unsafe_allow_html=True)

                    ch1, ch2 = st.columns(2)
                    with ch1:
                        fig_m_cost = px.bar(
                            df_by_mat.head(12),
                            x="Total_FIFO_Cost",
                            y="Material_Name",
                            orientation="h",
                            color="Total_FIFO_Cost",
                            color_continuous_scale=["#1F3864", "#4A89DC", "#D4AF37"],
                            title="Top Materials by FIFO Issue Cost (ETB)"
                        )
                        fig_m_cost.update_layout(yaxis={"categoryorder": "total ascending"})
                        st.plotly_chart(style_plotly_chart(fig_m_cost), use_container_width=True)

                    with ch2:
                        df_by_dest = (
                            df_iss_view.groupby("Issue_Type", as_index=False)
                            .agg(Issues=("Qty", "count"), Qty=("Qty", "sum"), Cost=("Cost", "sum"))
                        )
                        fig_dest = px.pie(
                            df_by_dest,
                            values="Cost",
                            names="Issue_Type",
                            title="Issue Cost Share: Batch vs. Workshop vs. Sister Borrow",
                            color_discrete_sequence=["#D4AF37", "#4A89DC", "#22C55E"]
                        )
                        st.plotly_chart(style_plotly_chart(fig_dest), use_container_width=True)

                    # --- SISTER-COMPANY BORROW INTERCOMPANY LEDGER ---
                    if sister_borrows:
                        with st.expander("🤝 Intercompany Borrowed Stock Ledger (LIQ & SOFABET — Excluded from Own COGS & Overhead)", expanded=True):
                            df_sb = pd.DataFrame(sister_borrows).copy()
                            df_sb["Material_Name"] = df_sb["Material_ID"].map(lambda x: mat_name_map.get(x, x))
                            df_sb["Date (EC)"] = df_sb["Date"].apply(to_ethiopian)
                            df_sb = df_sb.sort_values(by="Date", ascending=False)

                            sb_sum = (
                                df_sb.groupby("Sister_Company", as_index=False)
                                .agg(
                                    Borrow_Count=("Qty", "count"),
                                    Total_Qty_Borrowed=("Qty", "sum"),
                                    Receivable_Value_ETB=("Cost", "sum")
                                )
                                .sort_values(by="Receivable_Value_ETB", ascending=False)
                            )
                            st.markdown("**Summary Receivable by Sister Company (To Be Settled in Cash or Returned in Material):**")
                            st.dataframe(
                                sb_sum.style.format({
                                    "Borrow_Count": "{:,.0f}",
                                    "Total_Qty_Borrowed": fq,
                                    "Receivable_Value_ETB": "ETB {:,.2f}"
                                }),
                                use_container_width=True,
                                hide_index=True
                            )

                            st.markdown("**Itemized Intercompany Borrow Log:**")
                            st.dataframe(
                                df_sb[["Date (EC)", "Sister_Company", "Material_ID", "Material_Name", "Category", "Qty", "Cost"]].style.format({
                                    "Qty": fq,
                                    "Cost": "ETB {:,.2f}"
                                }),
                                use_container_width=True,
                                hide_index=True
                            )

                    st.markdown("**Per-Material Analytical Summary:**")
                    st.dataframe(
                        df_by_mat[[
                            "Material_Name", "Category", "Issue_Count",
                            "Total_Qty_Issued", "Avg_Qty_Per_Issue",
                            "Total_FIFO_Cost", "Cost_Share_%"
                        ]].style.format({
                            "Issue_Count": "{:,.0f}",
                            "Total_Qty_Issued": fq,
                            "Avg_Qty_Per_Issue": "{:,.1f}",
                            "Total_FIFO_Cost": "ETB {:,.2f}",
                            "Cost_Share_%": "{:.1f}%"
                        }),
                        use_container_width=True,
                        hide_index=True
                    )

                    # --- PDF DOWNLOAD ---
                    active_filters_desc = f"{sel_mat_f} | {sel_emp_f} | {sel_cat_f} | {sel_dest_f}"
                    if use_date_win:
                        active_filters_desc += f" ({filter_badge})"

                    df_pdf_iss = df_iss_view.copy()
                    df_pdf_iss["Employee"] = df_pdf_iss["Employee_Display"]
                    issues_pdf_bytes = generate_material_issues_pdf(
                        filter_summary=active_filters_desc,
                        total_events=tot_iss_events,
                        total_qty=tot_iss_qty,
                        total_cost=tot_iss_cost,
                        by_mat_df=df_by_mat,
                        issues_df=df_pdf_iss
                    )
                    st.download_button(
                        "📥 Download Material Issues Breakdown & Analysis (PDF)",
                        data=issues_pdf_bytes,
                        file_name="bed_solution_Material_Issues_Report.pdf",
                        mime="application/pdf",
                        type="primary",
                        key="dl_mat_issues_pdf"
                    )
            else:
                st.info("No material issue records found in Material_Issues.")

    # --- TAB: SALES & COGS ---
    if "sales" in tab_map and _active_module == "sales":
        with st.container():
            if not df_sales_filt.empty:
                df_sales_filt["Eth_Year"] = df_sales_filt["Date"].apply(lambda x: _eth_dict(x)["year"] if pd.notna(x) else 0)
                df_sales_filt["Eth_Month"] = df_sales_filt["Date"].apply(lambda x: _eth_dict(x)["month"] if pd.notna(x) else 0)
                monthly = (
                    df_sales_filt.groupby(["Eth_Year", "Eth_Month"])
                    .agg({"Total_Sale_Price": "sum", "COGS": "sum", "Gross_Profit": "sum"})
                    .reset_index()
                    .sort_values(["Eth_Year", "Eth_Month"], ascending=False)
                )

                for idx_m, (_, row) in enumerate(monthly.iterrows()):
                    m_name = get_eth_month_label(row["Eth_Year"], row["Eth_Month"])
                    with st.expander(
                        f"📅 {m_name}  •  Revenue: ETB {row['Total_Sale_Price']:,.0f}  •  Gross Profit: ETB {row['Gross_Profit']:,.0f}",
                        expanded=(idx_m == 0)
                    ):
                        df_m = df_sales_filt[(df_sales_filt["Eth_Year"] == row["Eth_Year"]) & (df_sales_filt["Eth_Month"] == row["Eth_Month"])]
                        df_m_calc = df_m.copy()

                        if not df_prod.empty:
                            dir_unit_cost_map = batch_unit_direct
                            oh_unit_cost_map = batch_unit_oh
                        else:
                            dir_unit_cost_map, oh_unit_cost_map = {}, {}

                        df_m_calc["Direct_Unit_Cost"] = df_m_calc["Batch_ID"].map(dir_unit_cost_map).fillna(0.0)
                        df_m_calc["Overhead_Unit_Cost"] = df_m_calc["Batch_ID"].map(oh_unit_cost_map).fillna(0.0)

                        direct_cogs = (df_m_calc["Qty_Sold"] * df_m_calc["Direct_Unit_Cost"]).sum()
                        absorbed_overhead_cogs = (df_m_calc["Qty_Sold"] * df_m_calc["Overhead_Unit_Cost"]).sum()

                        this_month_oh = monthly_overhead[
                            (monthly_overhead["Eth_Year"] == row["Eth_Year"]) & (monthly_overhead["Eth_Month"] == row["Eth_Month"])
                        ] if not monthly_overhead.empty else pd.DataFrame()

                        if not this_month_oh.empty:
                            month_consumable = float(this_month_oh["Monthly_Consumable_Cost"].values[0])
                            month_produced = float(this_month_oh["Monthly_Qty_Produced"].values[0])
                            month_oh_per_bed = float(this_month_oh["Overhead_Per_Unit"].values[0])
                        else:
                            month_consumable, month_produced, month_oh_per_bed = 0.0, 0.0, 0.0

                        st.markdown(f"""
                        <div class="info-box">
                        <b>Workshop Overhead Allocation Formula:</b><br>
                        Total Month Workshop Consumables ÷ Total Month Production = Overhead per bed<br>
                        <b>ETB {month_consumable:,.2f}</b> ÷ <b>{month_produced:,.0f} beds</b> = <b>ETB {month_oh_per_bed:,.2f} per bed</b>
                        </div>
                        """, unsafe_allow_html=True)

                        with st.expander("🔍 View Categorized Workshop Consumables & Overhead"):
                            if not df_workshop.empty:
                                df_ws_month = df_workshop[
                                    (df_workshop["Eth_Year"] == row["Eth_Year"]) & (df_workshop["Eth_Month"] == row["Eth_Month"])
                                ].copy()
                                if not df_ws_month.empty:
                                    if not df_mat.empty:
                                        df_ws_month = df_ws_month.merge(
                                            df_mat[["Material_ID", "Material_Name"]].drop_duplicates(subset=["Material_ID"]),
                                            on="Material_ID",
                                            how="left"
                                        )
                                        df_ws_month["Material_Name"] = df_ws_month["Material_Name"].fillna(df_ws_month["Material_ID"])
                                    else:
                                        df_ws_month["Material_Name"] = df_ws_month["Material_ID"]

                                    if "Category" not in df_ws_month.columns:
                                        df_ws_month["Category"] = df_ws_month["Material_ID"].map(lambda x: mat_cat_map.get(x, "Uncategorized"))
                                    df_ws_month["Category"] = df_ws_month["Category"].fillna("Uncategorized")

                                    df_ws_cat = (
                                        df_ws_month.groupby("Category", as_index=False)
                                        .agg(Issues_Count=("Material_ID", "count"), Total_Qty=("Qty", "sum"), Total_Cost=("Cost", "sum"))
                                        .sort_values(by="Total_Cost", ascending=False)
                                    )
                                    tot_ws_cost = float(df_ws_cat["Total_Cost"].sum())
                                    df_ws_cat["Share_%"] = df_ws_cat["Total_Cost"].apply(
                                        lambda c: safe_div(float(c) * 100.0, tot_ws_cost, 0.0)
                                    )

                                    st.markdown("**📊 Categorized Workshop Overhead Summary**")
                                    st.dataframe(
                                        df_ws_cat.style.format({
                                            "Issues_Count": "{:,.0f}",
                                            "Total_Qty": fq,
                                            "Total_Cost": "ETB {:,.2f}",
                                            "Share_%": "{:.1f}%"
                                        }),
                                        use_container_width=True,
                                        hide_index=True
                                    )

                                    st.markdown("**📋 Detailed Workshop Consumable Items**")
                                    st.dataframe(
                                        df_ws_month[["Category", "Material_ID", "Material_Name", "Qty", "Cost"]].style.format({
                                            "Qty": fq, "Cost": "ETB {:,.2f}"
                                        }),
                                        use_container_width=True,
                                        hide_index=True
                                    )

                                    ws_oh_pdf_bytes = generate_workshop_overhead_pdf(
                                        month_label=m_name,
                                        total_consumable=month_consumable,
                                        total_produced=month_produced,
                                        oh_per_bed=month_oh_per_bed,
                                        cat_df=df_ws_cat,
                                        detail_df=df_ws_month
                                    )
                                    st.download_button(
                                        "📥 Download Categorized Workshop Overhead (PDF)",
                                        data=ws_oh_pdf_bytes,
                                        file_name=f"Workshop_Overhead_{m_name.replace(' ', '_')}.pdf",
                                        mime="application/pdf",
                                        type="primary",
                                        key=f"dl_ws_oh_{m_name}_{int(row['Eth_Year'])}"
                                    )
                                else:
                                    st.write("No workshop consumables for this month.")
                            else:
                                st.write("No workshop consumables recorded.")

                        margin_pct = safe_div(row["Gross_Profit"] * 100.0, row["Total_Sale_Price"], 0.0)
                        st.markdown("**Profit & Loss Summary:**")
                        st.markdown(f"""
| Line Item | Amount (ETB) |
|---|---:|
| **Revenue** | **{row['Total_Sale_Price']:,.2f}** |
| Less: Direct Materials (FIFO) | ({direct_cogs:,.2f}) |
| Less: Allocated Workshop Overhead | ({absorbed_overhead_cogs:,.2f}) |
| **Total Cost of Goods Sold** | **({direct_cogs + absorbed_overhead_cogs:,.2f})** |
| **Gross Profit** | **{row['Gross_Profit']:,.2f}** |
| **Gross Margin** | **{margin_pct:.2f}%** |
""")

                        model_summary = (
                            df_m_calc.groupby("Model_Name")
                            .agg(Qty_Sold=("Qty_Sold", "sum"), Revenue=("Total_Sale_Price", "sum"), COGS=("COGS", "sum"), Profit=("Gross_Profit", "sum"))
                            .reset_index()
                        )
                        model_summary["Margin %"] = model_summary.apply(
                            lambda r: safe_div(r["Profit"] * 100.0, r["Revenue"], 0.0), axis=1
                        )
                        st.dataframe(
                            model_summary[["Model_Name", "Qty_Sold", "Revenue", "COGS", "Profit", "Margin %"]].style.format({
                                "Qty_Sold": fq, "Revenue": "ETB {:,.2f}", "COGS": "ETB {:,.2f}",
                                "Profit": "ETB {:,.2f}", "Margin %": "{:.1f}%"
                            }),
                            use_container_width=True,
                            hide_index=True
                        )

                        df_m_calc["Date (EC)"] = df_m_calc["Date"].apply(to_ethiopian)
                        st.dataframe(
                            df_m_calc[[
                                "Date (EC)", "Client_Name", "Model_Name", "Qty_Sold",
                                "Total_Sale_Price", "Direct_Unit_Cost", "Overhead_Unit_Cost", "COGS", "Gross_Profit"
                            ]].style.format({
                                "Qty_Sold": fq, "Total_Sale_Price": "ETB {:,.2f}",
                                "Direct_Unit_Cost": "ETB {:,.2f}", "Overhead_Unit_Cost": "ETB {:,.2f}",
                                "COGS": "ETB {:,.2f}", "Gross_Profit": "ETB {:,.2f}"
                            }),
                            use_container_width=True,
                            hide_index=True
                        )

                        model_df_for_pdf = pd.DataFrame({
                            "Model": model_summary["Model_Name"],
                            "Qty": model_summary["Qty_Sold"].apply(lambda x: f"{x:,.0f}"),
                            "Revenue (ETB)": model_summary["Revenue"].apply(lambda x: f"{x:,.2f}"),
                            "COGS (ETB)": model_summary["COGS"].apply(lambda x: f"{x:,.2f}"),
                            "Profit (ETB)": model_summary["Profit"].apply(lambda x: f"{x:,.2f}"),
                            "Margin": model_summary["Margin %"].apply(lambda x: f"{x:.1f}%")
                        })
                        trans_df_for_pdf = pd.DataFrame({
                            "Date (EC)": df_m_calc["Date (EC)"],
                            "Client": df_m_calc["Client_Name"],
                            "Model": df_m_calc["Model_Name"],
                            "Qty": df_m_calc["Qty_Sold"].apply(lambda x: f"{x:,.0f}"),
                            "Revenue": df_m_calc["Total_Sale_Price"].apply(lambda x: f"{x:,.2f}"),
                            "COGS": df_m_calc["COGS"].apply(lambda x: f"{x:,.2f}"),
                            "Profit": df_m_calc["Gross_Profit"].apply(lambda x: f"{x:,.2f}")
                        })

                        income_pdf_bytes = generate_income_statement_pdf(
                            m_name, int(row["Eth_Year"]), row["Total_Sale_Price"],
                            direct_cogs, absorbed_overhead_cogs, direct_cogs + absorbed_overhead_cogs,
                            row["Gross_Profit"], model_df_for_pdf, trans_df_for_pdf
                        )
                        st.download_button(
                            "📥 Download Income Statement PDF",
                            data=income_pdf_bytes,
                            file_name=f"Income_Statement_{m_name}_{int(row['Eth_Year'])}.pdf",
                            mime="application/pdf",
                            type="primary",
                            key=f"dl_income_{m_name}_{int(row['Eth_Year'])}"
                        )
            else:
                st.info("No sales data in this range.")

    # --- TAB: INVENTORY ---
    if "inv" in tab_map and _active_module == "inv":
        with st.container():
            t1, t2 = st.tabs(["🧱 Raw Materials", "🛋️ Finished Goods"])
            with t1:
                if current_stock:
                    mat_lookup = dict(zip(df_mat["Material_ID"], df_mat["Material_Name"])) if not df_mat.empty else {}
                    raw_data = [
                        {
                            "Material_ID": k,
                            "Material_Name": mat_lookup.get(k, k),
                            "Qty_In_Stock": 0.0 if pd.isna(v) else float(v)
                        }
                        for k, v in current_stock.items()
                    ]
                    df_raw = pd.DataFrame(raw_data).sort_values(by="Material_Name")
                    st.dataframe(
                        df_raw.style.format({"Qty_In_Stock": fq}).map(color_negative_red, subset=["Qty_In_Stock"]),
                        use_container_width=True,
                        hide_index=True
                    )
                else:
                    st.info("No raw material stock records found.")
            with t2:
                if not df_prod.empty:
                    prod = df_prod.groupby("Model_Name")["Qty_Produced"].sum().reset_index()
                    sold = df_sales.groupby("Model_Name")["Qty_Sold"].sum().reset_index() if (not df_sales.empty and "Model_Name" in df_sales.columns) else pd.DataFrame(columns=["Model_Name", "Qty_Sold"])
                    inv = prod.merge(sold, on="Model_Name", how="left").fillna(0)
                    inv["Remaining_Qty"] = inv["Qty_Produced"] - inv["Qty_Sold"]
                    st.dataframe(
                        inv[["Model_Name", "Qty_Produced", "Qty_Sold", "Remaining_Qty"]].style.format({
                            "Qty_Produced": fq, "Qty_Sold": fq, "Remaining_Qty": fq
                        }),
                        use_container_width=True,
                        hide_index=True
                    )
                else:
                    st.info("No finished goods production records found.")

    # --- TAB: MATERIAL LEDGER (OPENING, PURCHASE & ISSUE HISTORY PER MATERIAL) ---
    if "mat_ledger" in tab_map and _active_module == "mat_ledger":
        with st.container():
            st.subheader("Per-Material Detailed History")
            st.write("Select a material to see when it was bought, from which supplier, and who used it.")
            if df_mat.empty:
                st.info("No materials found.")
            else:
                names = dict(zip(df_mat["Material_ID"], df_mat["Material_Name"]))
                opts = [m for m in dict.fromkeys(df_mat["Material_ID"].astype(str)) if m]
                sel = st.selectbox("Select Material:", opts, key="mat_ledger_selector",
                                   format_func=lambda m: f"{names.get(m, m)} ({m})")
                m_name = names.get(sel, sel)
                sups = dict(zip(df_sup["Supplier_ID"], df_sup["Supplier_Name"]))

                def _rows_for(df):
                    if df.empty or "Material_ID" not in df.columns:
                        return []
                    return df[df["Material_ID"] == sel].to_dict("records")

                def _txt(v, default="-"):
                    v = "" if pd.isna(v) else str(v).strip()
                    return default if v.lower() in ("", "nan", "none") else v

                def _event(r, kind, q_in, q_out, cost, party, ref, emp):
                    return {"Date": r.get("Date"), "Type": kind, "In_Qty": q_in, "Out_Qty": q_out,
                            "Unit_Cost": cost, "Total_ETB": q_in * cost, "Supplier / Batch": party,
                            "Invoice / Payment": ref, "Employee": emp, "Notes": _txt(r.get("Notes"), "")}

                events = []
                for r in _rows_for(df_op_stock):
                    if float(r["Qty"]) != 0:
                        events.append(_event(r, "🟢 Opening Stock", float(r["Qty"]), 0.0,
                                             float(r["Unit_Cost"]), "Initial Inventory", "-", "-"))
                for r in _rows_for(df_pur):
                    sid = _txt(r.get("Supplier_ID"), "")
                    ref = _txt(r.get("Invoice_No"), "")
                    events.append(_event(r, "🔵 Purchase (In)", float(r["Qty"]), 0.0, float(r["Unit_Cost"]),
                                         f"Supplier: {sups.get(sid, sid) or 'Unknown'}",
                                         f"Inv: {ref}" if ref else _txt(r.get("Payment_Type")), "-"))
                for r in _rows_for(df_issues):
                    batch = _txt(r.get("Batch_ID"), "")
                    used = "Workshop General" if batch.lower() in ("", "workshop") else f"Batch: {batch.upper()}"
                    events.append(_event(r, "🟠 Used (Out)", 0.0, float(r["Qty"]), 0.0, used, "-",
                                         _txt(r.get("Employee"))))

                if not events:
                    st.info(f"No history found for {m_name}.")
                else:
                    led = pd.DataFrame(events)
                    led["Date"] = pd.to_datetime(led["Date"], errors="coerce")
                    led = led.sort_values("Date", kind="mergesort", na_position="first").reset_index(drop=True)
                    led["Running_Balance"] = (led["In_Qty"] - led["Out_Qty"]).cumsum().round(4)
                    led["Date (EC)"] = led["Date"].apply(lambda d: str(to_ethiopian(d)) if pd.notna(d) else "-")

                    c1, c2, c3 = st.columns(3)
                    c1.metric("Total Stock In (Open + Purchases)", f"{led['In_Qty'].sum():,.2f}")
                    c2.metric("Total Stock Out (Used)", f"{led['Out_Qty'].sum():,.2f}")
                    c3.metric("Current Balance on Hand", f"{current_stock.get(sel, led['Running_Balance'].iloc[-1]):,.2f}")

                    cols = ["Date (EC)", "Type", "Supplier / Batch", "Invoice / Payment", "Employee",
                            "In_Qty", "Out_Qty", "Running_Balance", "Unit_Cost", "Total_ETB", "Notes"]
                    st.dataframe(
                        led[cols].style.format({"In_Qty": "{:,.4f}", "Out_Qty": "{:,.4f}",
                                                "Running_Balance": "{:,.4f}", "Unit_Cost": "{:,.2f}",
                                                "Total_ETB": "{:,.2f}"}).map(color_negative_red, subset=["Running_Balance"]),
                        use_container_width=True, hide_index=True)

                    pdf = _init_pdf(font_ready)
                    pdf.add_page()
                    _draw_report_header(pdf, pdf.font_name, f"Material Movement Report: {m_name}", f"Material ID: {sel}")
                    _draw_table(pdf, pdf.font_name,
                                ["Date (EC)", "Type", "Supplier / Batch", "Ref", "Employee", "In", "Out", "Balance"],
                                [[r["Date (EC)"], r["Type"].split(" ", 1)[-1], r["Supplier / Batch"],
                                  r["Invoice / Payment"], r["Employee"], f"{r['In_Qty']:,.2f}",
                                  f"{r['Out_Qty']:,.2f}", f"{r['Running_Balance']:,.2f}"]
                                 for r in led.to_dict("records")], font_size=6)
                    st.download_button("📥 Download Material Ledger PDF", data=bytes(pdf.output()),
                                       file_name=f"bed_solution_Material_Ledger_{sel}.pdf", mime="application/pdf")

    # --- TAB: ASSETS & MACHINERY ---
    if "assets" in tab_map and _active_module == "assets":
        with st.container():
            st.markdown("### 🛠️ Assets & Machinery Command")
            st.caption("Track machinery and fixed asset movements (`In` / `Out`), damage expenses, and purchase requests.")

            emp_choices = []
            try:
                emp_recs = read_sheet_records("Employees")
                emp_choices = sorted({
                    str(r.get("Employee_Name", "")).strip()
                    for r in emp_recs
                    if str(r.get("Employee_Name", "")).strip()
                })
            except Exception:
                emp_choices = []

            if user_name and user_name not in emp_choices:
                emp_choices = [user_name] + emp_choices
            if not emp_choices:
                emp_choices = [user_name or "Employee"]

            asset_ws = None
            dmg_ws = None
            asset_recs, dmg_recs = [], []
            try:
                asset_ws = _ensure_sheet("Fixed_Assets_Log", _ASSET_HEADERS)
                dmg_ws = _ensure_sheet("Asset_Damage_Expenses", _DMG_EXP_HEADERS)
                asset_recs = read_sheet_records("Fixed_Assets_Log")
                dmg_recs = read_sheet_records("Asset_Damage_Expenses")
            except Exception as e:
                st.error(f"Could not load Assets & Machinery sheets: {e}")

            with st.form("bed_asset_movement_form", clear_on_submit=True):
                c1, c2, c3, c4 = st.columns(4)
                a_type = c1.selectbox("Category:", ["Machinery", "Fixed Asset"])
                a_name = c2.text_input("Asset / Machinery Name:", placeholder="e.g. Industrial Sewing Machine")
                a_move = c3.selectbox("Movement:", ["In", "Out"])
                a_cond = c4.selectbox("Condition:", ["Good", "Damaged"])

                c5, c6, c7 = st.columns(3)
                a_qty = c5.number_input("Quantity:", min_value=0.0, value=1.0, step=1.0)
                a_val = c6.number_input("Value (ETB):", min_value=0.0, value=0.0, step=100.0)
                a_emp = c7.selectbox("Employee:", emp_choices)

                a_notes = st.text_input("Notes / Damage Details:", placeholder="Optional notes or reason if damaged")
                save_asset = st.form_submit_button("💾 Record Asset Movement", type="primary", use_container_width=True)

            if save_asset:
                if not a_name.strip():
                    st.error("Please enter an Asset / Machinery Name.")
                elif a_qty <= 0:
                    st.error("Quantity must be greater than 0.")
                elif asset_ws is None or dmg_ws is None:
                    st.error("Sheets are not available right now.")
                else:
                    try:
                        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                        clean_q = float(a_qty)
                        clean_v = float(a_val)
                        asset_ws.append_row([
                            now_str, a_type, a_name.strip(), a_move,
                            clean_q, clean_v, a_emp, a_cond, a_notes.strip()
                        ], value_input_option="USER_ENTERED")

                        if a_cond == "Damaged":
                            dmg_ws.append_row([
                                now_str, a_type, a_name.strip(),
                                clean_q, clean_v, a_emp, a_notes.strip() or f"Damaged during {a_move}"
                            ], value_input_option="USER_ENTERED")
                            st.warning(f"⚠️ Registered damage expense of ETB {clean_v:,.2f} for '{a_name.strip()}'.")
                        else:
                            st.success(f"✅ Recorded {a_move} ({fq(clean_q)}) for '{a_name.strip()}' by {a_emp}.")
                        read_sheet_records.clear()
                        st.rerun()
                    except Exception as e:
                        st.error(f"Failed to save asset record: {e}")

            st.divider()
            st.markdown("#### 📤 Request Purchase for Asset / Machinery")
            with st.form("bed_asset_to_pr_form", clear_on_submit=True):
                p1, p2, p3, p4 = st.columns(4)
                pr_a_name = p1.text_input("Asset / Machinery to Buy:", placeholder="e.g. Foam Cutting Machine")
                pr_a_qty = p2.number_input("Qty:", min_value=1.0, value=1.0, step=1.0)
                pr_a_cost = p3.number_input("Est. Unit Cost (ETB):", min_value=0.0, value=0.0, step=100.0)
                pr_a_sup = p4.text_input("Preferred Supplier (Optional):", "")
                pr_a_notes = st.text_input("Purchase Request Notes:", placeholder="e.g. Needed for bed production")
                send_asset_req = st.form_submit_button("📤 Send to Purchase Requests", type="primary", use_container_width=True)

            if send_asset_req:
                if not pr_a_name.strip():
                    st.error("Please enter an Asset / Machinery name to request.")
                else:
                    try:
                        req_ws_a = _ensure_sheet("Purchase_Requests", _REQ_HDRS)
                        rid_a = f"REQ-{datetime.datetime.now().strftime('%Y%m%d%H%M%S')}"
                        clean_aid = "ASSET-" + "".join(ch if ch.isalnum() else "_" for ch in pr_a_name.strip().upper())[:20]
                        req_ws_a.append_row([
                            rid_a,
                            datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                            user_name,
                            pr_a_sup.strip(),
                            clean_aid,
                            pr_a_name.strip(),
                            float(pr_a_qty),
                            float(pr_a_cost),
                            "Pending",
                            pr_a_notes.strip()
                        ], value_input_option="USER_ENTERED")
                        tg_purchase(f"📝 New asset purchase request\nRequest: {rid_a}",
                                    [(pr_a_name.strip(), pr_a_qty, float(pr_a_qty) * float(pr_a_cost))],
                                    ["(estimated price)", f"By: {user_name}"])
                        st.success(f"✅ Sent purchase request {rid_a} for '{pr_a_name.strip()}' to Purchase Requests.")
                    except Exception as e:
                        st.error(f"Could not send purchase request: {e}")

            df_assets = pd.DataFrame(asset_recs) if asset_recs else pd.DataFrame(columns=_ASSET_HEADERS)
            df_dmg = pd.DataFrame(dmg_recs) if dmg_recs else pd.DataFrame(columns=_DMG_EXP_HEADERS)

            for col in _ASSET_HEADERS:
                if col not in df_assets.columns:
                    df_assets[col] = ""
            for col in _DMG_EXP_HEADERS:
                if col not in df_dmg.columns:
                    df_dmg[col] = ""

            if not df_assets.empty:
                df_assets["Val_Num"] = clean_numeric_col(df_assets["Value_ETB"], 0.0)
                in_val = float(df_assets[df_assets["Movement"].astype(str).str.strip().str.lower() == "in"]["Val_Num"].sum())
                out_val = float(df_assets[df_assets["Movement"].astype(str).str.strip().str.lower() == "out"]["Val_Num"].sum())
            else:
                in_val = out_val = 0.0

            dmg_exp_total = float(clean_numeric_col(df_dmg["Damage_Expense_ETB"], 0.0).sum()) if not df_dmg.empty else 0.0

            m1, m2, m3 = st.columns(3)
            m1.metric("Assets / Machinery In Value", f"ETB {in_val:,.2f}")
            m2.metric("Assets / Machinery Out Value", f"ETB {out_val:,.2f}")
            m3.metric("Total Damage Expenses", f"ETB {dmg_exp_total:,.2f}")

            st.markdown("#### 📋 Asset & Machinery In / Out Log")
            if not df_assets.empty:
                st.dataframe(df_assets[_ASSET_HEADERS], use_container_width=True, hide_index=True)
            else:
                st.info("No asset/machinery movements recorded yet.")

            st.markdown("#### 🔥 Damaged Asset Expenses")
            if not df_dmg.empty:
                st.dataframe(df_dmg[_DMG_EXP_HEADERS], use_container_width=True, hide_index=True)
            else:
                st.info("No damaged asset expenses registered.")

    # --- TAB: SUPPLIERS ---
    if "sup" in tab_map and _active_module == "sup":
        with st.container():
            if supplier_balances:
                df_sup_bal = pd.DataFrame(list(supplier_balances.items()), columns=["Supplier_ID", "Balance"])
                df_sup_bal = df_sup_bal[df_sup_bal["Balance"] > 0]
                if not df_sup_bal.empty:
                    sup_name_dict = {}
                    if not df_sup.empty:
                        for _, row in df_sup.iterrows():
                            s_id = str(row.get("Supplier_ID", "")).strip().upper()
                            s_name = str(row.get("Supplier_Name", "")).strip()
                            if s_id and s_name:
                                sup_name_dict[s_id] = s_name

                    df_sup_bal["Supplier_Name"] = df_sup_bal["Supplier_ID"].apply(lambda x: sup_name_dict.get(str(x).strip().upper(), str(x)))
                    st.dataframe(df_sup_bal[["Supplier_Name", "Balance"]].style.format({"Balance": "ETB {:,.2f}"}), use_container_width=True, hide_index=True)
                else:
                    st.success("All supplier balances are settled!")
            else:
                st.info("No supplier balance records found.")

    # --- TAB: STOCK AUDIT ---
    if "stock_audit" in tab_map and _active_module == "stock_audit":
        with st.container():
            if audit_month_opts:
                selected_month = st.selectbox("Select Month to Audit:", audit_month_opts, format_func=lambda x: x[2])
                sel_y, sel_m, sel_label = selected_month

                start_of_month = get_greg_date(sel_y, sel_m, 1)
                end_of_month = get_greg_date(sel_y + (1 if sel_m == 13 else 0), 1 if sel_m == 13 else sel_m + 1, 1) - datetime.timedelta(days=1)

                pre_pur = df_pur[df_pur["Date"] < start_of_month] if not df_pur.empty else pd.DataFrame()
                cur_pur = df_pur[(df_pur["Date"] >= start_of_month) & (df_pur["Date"] <= end_of_month)] if not df_pur.empty else pd.DataFrame()
                pre_iss = df_issues_all[df_issues_all["Date"] < start_of_month] if all_issues else pd.DataFrame()
                cur_iss = df_issues_all[(df_issues_all["Date"] >= start_of_month) & (df_issues_all["Date"] <= end_of_month)] if all_issues else pd.DataFrame()

                df_per_mat = compute_stock_audit(df_mat, df_op_stock, pre_pur, cur_pur, pre_iss, cur_iss, mat_cat_map)
                df_cat = summarize_by_category(df_per_mat)
                tot_op_val = float(df_cat["Open_Val"].sum())
                tot_in_val = float(df_cat["In_Val"].sum())
                tot_out_val = float(df_cat["Out_Val"].sum())
                tot_clo_val = float(df_cat["Close_Val"].sum())

                c1, c2, c3, c4 = st.columns(4)
                c1.metric("Opening Balance", f"ETB {tot_op_val:,.2f}")
                c2.metric("Stock In (+)", f"ETB {tot_in_val:,.2f}")
                c3.metric("Stock Out (-)", f"ETB {tot_out_val:,.2f}")
                c4.metric("Closing Balance", f"ETB {tot_clo_val:,.2f}")

                if not df_per_mat.empty:
                    st.markdown("**Summary by Category (ETB):**")
                    df_cat_show = df_cat.copy()
                    df_cat_show.loc[len(df_cat_show)] = ["TOTAL", int(df_cat["Items"].sum()), tot_op_val, tot_in_val, tot_out_val, tot_clo_val]
                    st.dataframe(
                        df_cat_show.rename(columns={"Open_Val": "Opening", "In_Val": "In (+)", "Out_Val": "Out (-)", "Close_Val": "Closing"})
                        .style.format({"Opening": "{:,.2f}", "In (+)": "{:,.2f}", "Out (-)": "{:,.2f}", "Closing": "{:,.2f}"})
                        .map(color_negative_red, subset=["Closing"]),
                        use_container_width=True, hide_index=True
                    )
                    n_unc = int((df_per_mat["Category"].str.lower() == "uncategorized").sum())
                    if n_unc:
                        st.info(f"{n_unc} item(s) have no category. Fill the 'Category' column in the Materials sheet so they are grouped correctly.")

                    st.markdown("**Stock Items by Category:**")
                    cat_opts = ["All Categories"] + df_cat["Category"].tolist()
                    sel_cat_a = st.selectbox("Show category:", cat_opts, key="audit_cat_view")
                    df_show = df_per_mat if sel_cat_a == "All Categories" else df_per_mat[df_per_mat["Category"] == sel_cat_a]
                    st.dataframe(
                        df_show[["Category", "Material_Name", "Open_Qty", "Open_Val", "In_Qty", "In_Val", "Out_Qty", "Out_Val", "Close_Qty", "Close_Val"]]
                        .style.format({
                            "Open_Qty": fq, "In_Qty": fq, "Out_Qty": fq, "Close_Qty": fq,
                            "Open_Val": "{:,.2f}", "In_Val": "{:,.2f}", "Out_Val": "{:,.2f}", "Close_Val": "{:,.2f}"
                        })
                        .map(color_negative_red, subset=["Close_Qty", "Close_Val"]),
                        use_container_width=True, hide_index=True
                    )

                    col_sig1, col_sig2 = st.columns(2)
                    sig_sk = col_sig1.text_input("Prepared By (Stock Keeper Name):", "_________________")
                    sig_mgr = col_sig2.text_input("Audited By (Manager Name):", "_________________")

                    pdf_bytes = generate_stock_audit_pdf(sel_label, df_per_mat, sig_sk, sig_mgr)
                    st.download_button(
                        "📥 Download Stock Audit by Category (PDF)",
                        data=pdf_bytes,
                        file_name=f"bed_solution_Stock_Audit_{sel_label.replace(' ', '_')}.pdf",
                        mime="application/pdf",
                        type="primary"
                    )
                else:
                    st.info("No movements this month.")
            else:
                st.info("No data available.")

    # --- TAB: SUPPLIER AUDIT ---
    if "sup_audit" in tab_map and _active_module == "sup_audit":
        with st.container():
            if audit_month_opts:
                selected_month_sup = st.selectbox("Select Month to Audit Suppliers:", audit_month_opts, format_func=lambda x: x[2], key="sup_audit")
                sel_y_s, sel_m_s, sel_label_s = selected_month_sup

                op_bal_global = float(df_op_pay["Amount_Owed"].sum()) if not df_op_pay.empty else 0.0
                start_of_month = get_greg_date(sel_y_s, sel_m_s, 1)

                for y, m, _ in reversed(audit_month_opts):
                    if y == sel_y_s and m == sel_m_s:
                        break
                    m_cr = df_pur[(df_pur["Eth_Year"] == y) & (df_pur["Eth_Month"] == m)]["Credit_Value"].sum() if not df_pur.empty else 0.0
                    m_pay = df_pay[(df_pay["Eth_Year"] == y) & (df_pay["Eth_Month"] == m)]["Amount"].sum() if not df_pay.empty else 0.0
                    op_bal_global += float(m_cr) - float(m_pay)

                cur_cr = df_pur[(df_pur["Eth_Year"] == sel_y_s) & (df_pur["Eth_Month"] == sel_m_s) & (df_pur["Credit_Value"] > 0)] if not df_pur.empty else pd.DataFrame()
                cur_pay = df_pay[(df_pay["Eth_Year"] == sel_y_s) & (df_pay["Eth_Month"] == sel_m_s)] if not df_pay.empty else pd.DataFrame()

                cr_val_global = float(cur_cr["Credit_Value"].sum()) if not cur_cr.empty else 0.0
                pay_val_global = float(cur_pay["Amount"].sum()) if not cur_pay.empty else 0.0
                clo_bal_global = op_bal_global + cr_val_global - pay_val_global

                sup_sum_data = []
                all_sup_ids = set(
                    (df_op_pay["Supplier_ID"].dropna().unique().tolist() if not df_op_pay.empty else []) +
                    (df_pur["Supplier_ID"].dropna().unique().tolist() if not df_pur.empty else []) +
                    (df_pay["Supplier_ID"].dropna().unique().tolist() if not df_pay.empty else [])
                )
                for s_id in all_sup_ids:
                    if not s_id:
                        continue
                    s_match = df_sup[df_sup["Supplier_ID"] == s_id] if not df_sup.empty else pd.DataFrame()
                    s_name = s_match["Supplier_Name"].values[0] if not s_match.empty else s_id
                    s_op = float(df_op_pay[df_op_pay["Supplier_ID"] == s_id]["Amount_Owed"].sum()) if not df_op_pay.empty else 0.0
                    h_cr = float(df_pur[(df_pur["Supplier_ID"] == s_id) & (df_pur["Date"] < start_of_month)]["Credit_Value"].sum()) if not df_pur.empty else 0.0
                    h_pay = float(df_pay[(df_pay["Supplier_ID"] == s_id) & (df_pay["Date"] < start_of_month)]["Amount"].sum()) if not df_pay.empty else 0.0
                    s_opening = s_op + h_cr - h_pay
                    s_cr = float(cur_cr[cur_cr["Supplier_ID"] == s_id]["Credit_Value"].sum()) if not cur_cr.empty else 0.0
                    s_pay = float(cur_pay[cur_pay["Supplier_ID"] == s_id]["Amount"].sum()) if not cur_pay.empty else 0.0
                    s_closing = s_opening + s_cr - s_pay
                    if s_opening == 0 and s_cr == 0 and s_pay == 0:
                        continue
                    sup_sum_data.append({
                        "Supplier_ID": s_id, "Supplier_Name": s_name,
                        "Opening_Bal": s_opening, "New_Credit": s_cr,
                        "Payments": s_pay, "Closing_Bal": s_closing
                    })

                df_sup_sum = pd.DataFrame(sup_sum_data).sort_values(by="Supplier_Name") if sup_sum_data else pd.DataFrame(columns=[
                    "Supplier_ID", "Supplier_Name", "Opening_Bal", "New_Credit", "Payments", "Closing_Bal"
                ])

                c1, c2, c3, c4 = st.columns(4)
                c1.metric("Opening Payable", f"ETB {op_bal_global:,.2f}")
                c2.metric("New Credit", f"ETB {cr_val_global:,.2f}")
                c3.metric("Payments", f"ETB {pay_val_global:,.2f}")
                c4.metric("Closing Payable", f"ETB {clo_bal_global:,.2f}")

                if not df_sup_sum.empty:
                    st.markdown("**Per-Supplier Summary:**")
                    st.dataframe(
                        df_sup_sum[["Supplier_Name", "Opening_Bal", "New_Credit", "Payments", "Closing_Bal"]].style.format({
                            "Opening_Bal": "ETB {:,.2f}", "New_Credit": "ETB {:,.2f}",
                            "Payments": "ETB {:,.2f}", "Closing_Bal": "ETB {:,.2f}"
                        }),
                        use_container_width=True,
                        hide_index=True
                    )

                details_sup = []
                if not cur_cr.empty:
                    for _, r in cur_cr.iterrows():
                        s_match = df_sup[df_sup["Supplier_ID"] == r["Supplier_ID"]] if not df_sup.empty else pd.DataFrame()
                        s_name = s_match["Supplier_Name"].values[0] if not s_match.empty else r["Supplier_ID"]
                        details_sup.append({"Date": r["Date"], "Type": "Credit Purchase (+)", "Supplier_Name": s_name, "Amount": r["Credit_Value"]})
                if not cur_pay.empty:
                    for _, r in cur_pay.iterrows():
                        s_match = df_sup[df_sup["Supplier_ID"] == r["Supplier_ID"]] if not df_sup.empty else pd.DataFrame()
                        s_name = s_match["Supplier_Name"].values[0] if not s_match.empty else r["Supplier_ID"]
                        details_sup.append({"Date": r["Date"], "Type": "Payment Made (-)", "Supplier_Name": s_name, "Amount": r["Amount"]})

                df_details_sup = pd.DataFrame(details_sup).sort_values(by="Date") if details_sup else pd.DataFrame(columns=["Date", "Type", "Supplier_Name", "Amount"])
                if not df_details_sup.empty:
                    df_details_sup["Date (EC)"] = df_details_sup["Date"].apply(to_ethiopian)
                    st.markdown("**Detailed Movements:**")
                    st.dataframe(
                        df_details_sup[["Date (EC)", "Type", "Supplier_Name", "Amount"]].style.format({"Amount": "ETB {:,.2f}"}),
                        use_container_width=True,
                        hide_index=True
                    )

                col_sig1_sup, col_sig2_sup = st.columns(2)
                sig_acc = col_sig1_sup.text_input("Prepared By (Accountant):", "_________________")
                sig_mgr_sup = col_sig2_sup.text_input("Audited By (Manager):", "_________________")

                pdf_bytes_sup = generate_supplier_audit_pdf(
                    sel_label_s, op_bal_global, cr_val_global, pay_val_global,
                    clo_bal_global, df_sup_sum, df_details_sup, sig_acc, sig_mgr_sup
                )
                st.download_button(
                    "📥 Download Detailed Supplier Audit (PDF)",
                    data=pdf_bytes_sup,
                    file_name=f"bed_solution_Supplier_Audit_{sel_label_s.replace(' ', '_')}.pdf",
                    mime="application/pdf",
                    type="primary"
                )
            else:
                st.info("No data available.")

    # =====================================================================
    # TAB: PURCHASE REQUEST (MAKER)
    # =====================================================================
    if "request" in tab_map and _active_module == "request":
        with st.container():
            st.markdown("### 📝 Purchase Request Workspace")
            st.caption(f"Signed in as **{user_name}** • Build and submit material or asset purchase requests.")

            try:
                _req_ws_view = _ensure_sheet("Purchase_Requests", _REQ_HDRS)
                _req_data = read_sheet_records("Purchase_Requests")
                my_reqs = [r for r in _req_data if str(r.get("Submitted_By", "")).strip() == user_name]
                if my_reqs:
                    st.markdown("#### 📋 My Sent Requests")
                    req_groups = defaultdict(list)
                    for r in my_reqs:
                        req_groups[str(r.get("Request_ID", ""))].append(r)

                    for rid in sorted(req_groups.keys(), reverse=True):
                        items_r = req_groups[rid]
                        first_r = items_r[0]
                        sub_dt = first_r.get("Submitted_Date", "")
                        st_val = first_r.get("Status", "Pending")
                        est_tot = 0.0
                        for it_r in items_r:
                            q_v = pd.to_numeric(str(it_r.get("Requested_Qty", 0)).replace(",", ""), errors="coerce") or 0.0
                            c_v = pd.to_numeric(str(it_r.get("Est_Unit_Cost", 0)).replace(",", ""), errors="coerce") or 0.0
                            est_tot += float(q_v) * float(c_v)

                        with st.expander(f"📄 {rid}  •  {sub_dt}  •  {len(items_r)} item(s)  •  Est. ETB {est_tot:,.2f}  •  [{st_val}]", expanded=False):
                            df_r_items = pd.DataFrame(items_r)
                            cols_show = [c for c in ["Material_Name", "Requested_Qty", "Est_Unit_Cost", "Supplier_Preference", "Notes"] if c in df_r_items.columns]
                            st.dataframe(df_r_items[cols_show], use_container_width=True, hide_index=True)
                            sent_pdf = generate_purchase_request_pdf(
                                req_id=rid,
                                date_str=str(sub_dt),
                                supplier_name=str(first_r.get("Supplier_Preference") or "General Supplier"),
                                request_df=pd.DataFrame([
                                    {
                                        "Material_Name": x.get("Material_Name", ""),
                                        "Qty": x.get("Requested_Qty", 0),
                                        "Unit_Cost": float(pd.to_numeric(str(x.get("Est_Unit_Cost", 0)).replace(",", ""), errors="coerce") or 0.0),
                                        "Total_Cost": float(pd.to_numeric(str(x.get("Requested_Qty", 0)).replace(",", ""), errors="coerce") or 0.0) * float(pd.to_numeric(str(x.get("Est_Unit_Cost", 0)).replace(",", ""), errors="coerce") or 0.0)
                                    }
                                    for x in items_r
                                ]),
                                total_cost=est_tot,
                                req_name=user_name,
                                appr_name="Manager",
                                notes=str(first_r.get("Notes", ""))
                            )
                            st.download_button(
                                f"📥 Download {rid} PDF",
                                data=sent_pdf,
                                file_name=f"{rid}.pdf",
                                mime="application/pdf",
                                key=f"dl_sent_{rid}"
                            )
                    st.divider()
            except Exception:
                pass

            if "pr_cart" not in st.session_state:
                st.session_state.pr_cart = []

            unit_cost_lookup = {}
            if not df_layers.empty:
                for _, _r in df_layers.iterrows():
                    _mid = _r["Material_ID"]
                    _uc = float(_r["Unit_Cost"]) if pd.notna(_r["Unit_Cost"]) else 0.0
                    if _uc > 0:
                        unit_cost_lookup[_mid] = _uc

            st.markdown("#### 🔍 Auto-Suggested Items (Below Reorder Level)")
            if not df_mat.empty and current_stock:
                suggested = []
                for _, row in df_mat.iterrows():
                    m_id = row["Material_ID"]
                    min_lvl = float(row.get("Reorder_Level", 0) or 0)
                    qty = float(current_stock.get(m_id, 0) or 0)
                    if min_lvl > 0 and qty <= min_lvl:
                        suggest_qty = max(1.0, (min_lvl * 2.0) - qty)
                        est_cost = unit_cost_lookup.get(m_id, 0.0)
                        suggested.append({
                            "Material_ID": m_id, "Material_Name": row["Material_Name"],
                            "Current_Stock": qty, "Suggested_Qty": suggest_qty, "Unit_Cost": est_cost
                        })
                if suggested:
                    st.dataframe(pd.DataFrame(suggested), use_container_width=True, hide_index=True)
                else:
                    st.success("All materials are sufficiently stocked! No auto-suggestions.")
            else:
                st.info("No material or stock data available.")

            st.divider()
            st.markdown("#### ➕ Bulk Add Items to Request")
            search_mat = st.text_input("🔍 Filter materials by name:", "", placeholder="Type material name...")

            df_mat_filtered = df_mat.copy()
            if search_mat and not df_mat_filtered.empty:
                df_mat_filtered = df_mat_filtered[df_mat_filtered["Material_Name"].str.contains(search_mat, case=False, na=False)]

            if not df_mat_filtered.empty:
                df_bulk = pd.DataFrame({
                    "Material": df_mat_filtered["Material_Name"].values,
                    "Current Stock": df_mat_filtered["Material_ID"].apply(lambda x: current_stock.get(x, 0)).values,
                    "Select": [False] * len(df_mat_filtered),
                    "Qty to Request": [1] * len(df_mat_filtered)
                })

                edited_bulk = st.data_editor(
                    df_bulk,
                    column_config={
                        "Select": st.column_config.CheckboxColumn("Select", default=False),
                        "Material": st.column_config.TextColumn("Material", disabled=True, width="large"),
                        "Current Stock": st.column_config.NumberColumn("Stock", disabled=True),
                        "Qty to Request": st.column_config.NumberColumn("Request Qty", min_value=0.01, step=0.01, default=1.0),
                    },
                    hide_index=True,
                    use_container_width=True,
                    num_rows="fixed",
                    key="bed_bulk_editor"
                )

                if st.button("➕ Add Selected to Cart", type="primary"):
                    added_count = 0
                    for idx, row in edited_bulk.iterrows():
                        if row["Select"]:
                            m_id = df_mat_filtered.iloc[idx]["Material_ID"]
                            m_name = row["Material"]
                            qty = float(row["Qty to Request"])
                            est_cost = float(unit_cost_lookup.get(m_id, 0.0))

                            existing = next((item for item in st.session_state.pr_cart if item["Material_ID"] == m_id), None)
                            if existing:
                                existing["Qty"] += qty
                                existing["Total_Cost"] = existing["Qty"] * existing["Unit_Cost"]
                            else:
                                st.session_state.pr_cart.append({
                                    "Material_ID": m_id,
                                    "Material_Name": m_name,
                                    "Qty": qty,
                                    "Unit_Cost": est_cost,
                                    "Total_Cost": qty * est_cost
                                })
                            added_count += 1

                    if added_count > 0:
                        st.session_state.pop("pr_pdf", None)
                        st.success(f"Added {added_count} item(s) to request.")
                        st.rerun()
                    else:
                        st.warning("No items selected.")

            if st.session_state.pr_cart:
                st.markdown("#### 🛒 Current Request Cart")
                df_cart = pd.DataFrame(st.session_state.pr_cart)
                st.dataframe(
                    df_cart[["Material_Name", "Qty", "Unit_Cost", "Total_Cost"]].style.format({
                        "Qty": fq, "Unit_Cost": "ETB {:,.2f}", "Total_Cost": "ETB {:,.2f}"
                    }),
                    use_container_width=True,
                    hide_index=True
                )

                total_pr_cost = float(df_cart["Total_Cost"].sum())
                st.metric("Total Estimated Purchase Cost", f"ETB {total_pr_cost:,.2f}")
                st.divider()

                c_form1, c_form2 = st.columns(2)
                supplier_opt = df_sup["Supplier_Name"].dropna().tolist() if not df_sup.empty else ["General Supplier"]
                selected_supplier = c_form1.selectbox("Select Supplier (Optional):", ["Unknown"] + supplier_opt)
                req_name = c_form2.text_input("Requested By (Your Name):", user_name)
                appr_name = c_form2.text_input("Manager Approval Name:", "Manager")

                _req_notes_for_pdf = st.text_area("Notes (for PDF & Purchaser):", key="pr_notes_pdf", height=80, placeholder="e.g. Urgent for Batch X...")

                act1, act2 = st.columns(2)
                if act1.button("Generate Purchase Request PDF", type="primary", use_container_width=True):
                    req_id = f"PR-{datetime.datetime.now().strftime('%Y%m%d-%H%M')}"
                    date_str = datetime.datetime.now().strftime("%b %d, %Y")
                    st.session_state.pr_pdf = generate_purchase_request_pdf(
                        req_id=req_id, date_str=date_str, supplier_name=selected_supplier,
                        request_df=df_cart, total_cost=total_pr_cost, req_name=req_name,
                        appr_name=appr_name, notes=_req_notes_for_pdf
                    )

                if act2.button("Clear Cart", use_container_width=True):
                    st.session_state.pr_cart = []
                    st.session_state.pop("pr_pdf", None)
                    st.rerun()

                if "pr_pdf" in st.session_state:
                    st.download_button(
                        "📥 Download Purchase Request PDF",
                        data=st.session_state["pr_pdf"],
                        file_name="bed_solution_Request.pdf",
                        mime="application/pdf"
                    )

                st.divider()
                with st.form("send_req_form_bed"):
                    req_sup_pref = st.text_input("Preferred supplier (optional):", "")
                    req_notes_txt = st.session_state.get("pr_notes_pdf", "")
                    send_it = st.form_submit_button("📤 Submit Request to Approver", type="primary")

                if send_it:
                    try:
                        _req_ws = _ensure_sheet("Purchase_Requests", _REQ_HDRS)
                        _rid = f"REQ-{datetime.datetime.now().strftime('%Y%m%d%H%M%S')}"
                        _rows = []
                        for _, _r in df_cart.iterrows():
                            _rows.append([
                                _rid, datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                user_name, req_sup_pref, extract_id(_r["Material_ID"]), _r["Material_Name"],
                                float(_r["Qty"]), float(_r["Unit_Cost"]), "Pending", req_notes_txt
                            ])
                        _req_ws.append_rows(_rows, value_input_option="USER_ENTERED")
                        tg_purchase(f"📝 Purchase request waiting for approval\nRequest: {_rid}",
                                    [(x[5], x[6], x[6] * x[7], x[3]) for x in _rows],
                                    ["(estimated prices)", f"By: {user_name}",
                                     f"Notes: {req_notes_txt}" if req_notes_txt else ""])
                        st.success(f"✅ Request {_rid} sent to Approver ({len(_rows)} items).")
                        st.session_state.pr_cart = []
                        st.session_state.pop("pr_pdf", None)
                        load_data.clear(); read_sheet_records.clear()
                        st.rerun()
                    except Exception as _e:
                        st.error(f"Submit failed: {_e}")
            else:
                st.info("Cart is empty. Add items above to create a request.")

    # =====================================================================
    # TAB: PURCHASER & APPROVER
    # =====================================================================
    if "purch" in tab_map and _active_module == "purch":
        with st.container():
            REP_SHEET = "Purchase_Reports"
            REQ_SHEET = "Purchase_Requests"
            REP_HEADERS = [
                "Report_ID", "Submitted_Date", "Supplier_ID", "Supplier_Name",
                "Payment_Type", "Material_ID", "Material_Name",
                "Qty", "Unit_Cost", "Total", "Status", "Approver", "Approved_Date", "Notes"
            ]

            if role == "purchaser":
                mode = "purch"
            elif role == "approver":
                mode = "appr"
            else:
                _sel = st.radio("Select mode:", ["🛒 Purchaser", "✅ Approver"], horizontal=True, key="bed_t9_mode")
                mode = "purch" if _sel.startswith("🛒") else "appr"

            if mode == "purch":
                st.markdown("### 📱 Purchaser Hub")
                st.caption(f"Logged in as **{user_name}**. Process requests item-by-item below.")

                if "purch_flash" in st.session_state:
                    st.success(st.session_state.pop("purch_flash"))

                def _safe_float(v):
                    try:
                        return float(str(v).replace(",", "").strip() or 0)
                    except Exception:
                        return 0.0

                @st.cache_data(ttl=60, show_spinner=False)
                def get_purchaser_data(req_sheet_name, rep_sheet_name):
                    try:
                        sh = _get_sheets_global()
                        req_ws = sh.worksheet(req_sheet_name)
                        rep_ws = sh.worksheet(rep_sheet_name)
                        return _get_all_records_robust(req_ws), _get_all_records_robust(rep_ws)
                    except Exception as e:
                        return str(e), []

                req_data_raw, rep_data_raw = get_purchaser_data(REQ_SHEET, REP_SHEET)

                if isinstance(req_data_raw, str):
                    if "429" in req_data_raw or "Quota exceeded" in req_data_raw:
                        st.warning("⚠️ Google API limit reached. Please wait 1 minute and click 'Refresh Data'.")
                    else:
                        st.error(f"Could not load requests: {req_data_raw}")
                    all_req, all_reps, _submitted_pairs = [], [], set()
                else:
                    all_req = req_data_raw
                    all_reps = rep_data_raw
                    _submitted_pairs = set()
                    for rep in all_reps:
                        if str(rep.get("Status", "")).strip().lower() == "rejected":
                            continue
                        note = str(rep.get("Notes", ""))
                        if note.startswith("From "):
                            req_id_part = note.split(" | ")[0].replace("From ", "").strip()
                            mat_id = extract_id(rep.get("Material_ID", ""))
                            _submitted_pairs.add((req_id_part, mat_id))

                pend_reqs = [
                    r for r in all_req
                    if str(r.get("Status", "")).strip().lower() == "approved"
                    and (r.get("Request_ID", ""), extract_id(r.get("Material_ID", ""))) not in _submitted_pairs
                ]

                if not pend_reqs:
                    st.info("📭 No approved requests to buy right now.")
                else:
                    _grp = defaultdict(list)
                    for r in pend_reqs:
                        _grp[r.get("Request_ID", "")].append(r)

                    st.markdown(f"#### 📋 Pending Requests ({len(_grp)})")
                    sel_req = st.selectbox(
                        "Select Request ID:",
                        sorted(_grp.keys(), reverse=True),
                        format_func=lambda x: f"{x} ({len(_grp[x])} items)",
                        key="sel_req_bed_mob"
                    )

                    if sel_req:
                        _items = _grp[sel_req]
                        sup_names_all = df_sup["Supplier_Name"].dropna().tolist() if not df_sup.empty else []
                        sup_options_dropdown = ["(Unknown / Other - Type Below)"] + sup_names_all

                        with st.form(f"submit_req_mobile_{sel_req}"):
                            st.caption("Review items below. Uncheck to **drop**, update actual counts, and select individual payment methods.")
                            _purch_notes = st.text_input("General notes for this submission:", key=f"pn_mob_{sel_req}")
                            st.divider()

                            _inputs = {}
                            for _idx, it in enumerate(_items):
                                m_name = it.get("Material_Name", "")
                                req_qty = _safe_float(it.get("Requested_Qty", 0))
                                est_c = _safe_float(it.get("Est_Unit_Cost", 0))

                                st.markdown(f"""
                                <div class="purchaser-card">
                                    <b>📦 {m_name}</b><br>
                                    <span style="font-size:12px; color:#9AA6BC;">Requested Qty: {fq(req_qty)} | Est. Cost: ETB {est_c:,.2f}</span>
                                </div>
                                """, unsafe_allow_html=True)

                                keep_item = st.checkbox(f"Include '{m_name}'", value=True, key=f"keep_mob_{sel_req}_{_idx}")
                                c1, c2 = st.columns(2)
                                _aq = c1.number_input("Actual Qty", min_value=0.0, value=req_qty, step=1.0, key=f"aq_mob_{sel_req}_{_idx}")
                                _ac = c2.number_input("Unit Cost", min_value=0.0, value=est_c, step=1.0, key=f"ac_mob_{sel_req}_{_idx}")

                                c3, c4 = st.columns(2)
                                _pay_method = c3.selectbox("Payment Method", ["Cash", "Credit"], key=f"pay_mob_{sel_req}_{_idx}")
                                _sup = c4.selectbox("Supplier", sup_options_dropdown, key=f"sup_mob_{sel_req}_{_idx}")

                                _custom_sup = ""
                                if _sup == "(Unknown / Other - Type Below)":
                                    _custom_sup = st.text_input(f"Type Custom Supplier Name for '{m_name}':", key=f"csup_mob_{sel_req}_{_idx}")

                                st.markdown("---")
                                _inputs[_idx] = {
                                    "keep": keep_item, "aq": _aq, "ac": _ac,
                                    "pay": _pay_method, "sup": _sup, "custom_sup": _custom_sup, "orig": it
                                }

                            submit_now = st.form_submit_button("🚀 Record Purchase", type="primary", use_container_width=True)

                        if submit_now:
                            try:
                                _rep_ws = _ensure_sheet(REP_SHEET, REP_HEADERS)
                                _name2id = {}
                                if not df_sup.empty:
                                    for _, s_row in df_sup.iterrows():
                                        if pd.notna(s_row.get("Supplier_Name")):
                                            _name2id[str(s_row["Supplier_Name"]).strip().lower()] = s_row.get("Supplier_ID", "")

                                _batch = f"RPT-{datetime.datetime.now().strftime('%Y%m%d%H%M%S')}"
                                _rows = []

                                for _idx, _data in _inputs.items():
                                    if not _data["keep"]:
                                        continue
                                    _sname = str(_data["sup"]).strip()
                                    if _sname == "(Unknown / Other - Type Below)":
                                        _sname = str(_data["custom_sup"]).strip() or "Unknown Supplier"
                                    _sid = _name2id.get(_sname.lower(), "")
                                    _aq = float(_data["aq"])
                                    _ac = float(_data["ac"])
                                    if _aq <= 0:
                                        continue
                                    _orig = _data["orig"]
                                    _rows.append([
                                        f"{_batch}-{len(_rows) + 1:03d}",
                                        datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                        _sid, _sname, _data["pay"],
                                        extract_id(_orig.get("Material_ID", "")),
                                        _orig.get("Material_Name", ""),
                                        float(_aq), float(_ac), float(_aq * _ac),
                                        "Pending", "", "",
                                        f"From {sel_req} | {_purch_notes} | By {user_name}"
                                    ])

                                if not _rows:
                                    st.error("Nothing to submit — please include at least one item with Qty > 0.")
                                else:
                                    done = {(str(r.get("Notes", "")).split(" | ")[0], extract_id(r.get("Material_ID", "")))
                                            for r in _get_all_records_robust(_rep_ws)
                                            if str(r.get("Status", "")).strip().lower() != "rejected"}
                                    _rows = [x for x in _rows if (f"From {sel_req}", x[5]) not in done]
                                    if not _rows:
                                        raise ValueError("These items were already recorded. Please refresh.")
                                    for x in _rows:
                                        x[10], x[12] = "Approved", x[1]
                                    pur_ws = _ensure_sheet("Purchases", ["Date", "Supplier_ID", "Material_ID", "Qty", "Unit_Cost", "Payment_Type"])
                                    append_purchases(pur_ws, [{
                                        "Date": x[1][:10], "Supplier_ID": sheet_label(x[3], x[2]),
                                        "Material_ID": sheet_label(x[6], x[5]), "Qty": x[7], "Unit_Cost": x[8],
                                        "Payment_Type": normalize_payment_type(x[4])} for x in _rows])
                                    _rep_ws.append_rows(_rows, value_input_option="USER_ENTERED")
                                    try:
                                        req_ws = _worksheet(REQ_SHEET)
                                        col = [str(h).strip() for h in req_ws.row_values(1)].index("Status") + 1
                                        bought = {x[5] for x in _rows}
                                        found = _find_all_matching_rows(req_ws, lambda rec: rec.get("Request_ID") == sel_req
                                                                        and extract_id(rec.get("Material_ID", "")) in bought)
                                        if found:
                                            req_ws.update_cells([gspread.Cell(r, col, "Purchased") for r in found])
                                    except Exception as e:
                                        print(f"[request status] not updated: {type(e).__name__}")
                                    tg_purchase("🛒 Purchase completed",
                                                [(f"{x[6]} ({x[4]})", x[7], x[9], x[3]) for x in _rows],
                                                [f"By: {user_name}"])
                                    st.session_state.purch_flash = f"✅ Recorded {len(_rows)} item(s) in Purchases."
                                    get_purchaser_data.clear()
                                    load_data.clear(); read_sheet_records.clear()
                                    st.rerun()
                            except Exception as e:
                                if "429" in str(e):
                                    st.error("⚠️ Google API limit reached. Please wait 1 minute and try submitting again.")
                                else:
                                    st.error(f"Submit failed: {e}")

                st.divider()
                st.markdown("#### 📥 Download PDF Report")
                my_reps = [r for r in all_reps if user_name in str(r.get("Notes", ""))]
                if my_reps:
                    rep_groups = defaultdict(list)
                    for r in my_reps:
                        rep_groups[str(r.get("Report_ID", ""))[:19]].append(r)

                    sel_rep_id = st.selectbox("Select Report ID to Download:", sorted(rep_groups.keys(), reverse=True))
                    if sel_rep_id:
                        df_rep_sel = pd.DataFrame(rep_groups[sel_rep_id])
                        st.dataframe(df_rep_sel[["Supplier_Name", "Material_Name", "Qty", "Unit_Cost", "Payment_Type", "Total"]], use_container_width=True, hide_index=True)

                        rep_pdf_bytes = generate_purchase_report_pdf(sel_rep_id, df_rep_sel, user_name, notes=df_rep_sel.iloc[0].get("Notes", ""))
                        st.download_button(
                            "📥 Download PDF Report",
                            data=rep_pdf_bytes,
                            file_name=f"bed_solution_Purchase_Report_{sel_rep_id}.pdf",
                            mime="application/pdf",
                            type="primary",
                            use_container_width=True
                        )
                else:
                    st.info("No purchase reports found under your name yet.")

            else:
                st.markdown("### ✅ Approver — Review & Post")
                if "appr_flash" in st.session_state:
                    st.success(st.session_state.pop("appr_flash"))

                approver = st.text_input("Approver name:", value=user_name, key="appr_name_bed")

                st.markdown("#### 📝 Requests waiting for approval")
                if "req_flash" in st.session_state:
                    st.success(st.session_state.pop("req_flash"))
                waiting = defaultdict(list)
                try:
                    req_ws = _ensure_sheet(REQ_SHEET, _REQ_HDRS)
                    for r in _get_all_records_robust(req_ws):
                        if str(r.get("Status", "")).strip().lower() == "pending":
                            waiting[str(r.get("Request_ID", ""))].append(r)
                except Exception as e:
                    st.error(f"Could not load requests: {e}")
                if not waiting:
                    st.info("No requests waiting.")
                for rid, req_items in waiting.items():
                    with st.expander(f"📄 {rid} — {len(req_items)} item(s) — {req_items[0].get('Submitted_By', '')}", expanded=True):
                        cols = [c for c in ["Material_Name", "Requested_Qty", "Est_Unit_Cost", "Supplier_Preference", "Notes"] if c in req_items[0]]
                        st.dataframe(pd.DataFrame(req_items)[cols], use_container_width=True, hide_index=True)
                        b1, b2 = st.columns(2)
                        ok = b1.button("✅ Approve", key=f"req_ok_{rid}", type="primary", use_container_width=True)
                        no = b2.button("❌ Reject", key=f"req_no_{rid}", use_container_width=True)
                        if ok or no:
                            try:
                                new_status = "Approved" if ok else "Rejected"
                                col = [str(h).strip() for h in req_ws.row_values(1)].index("Status") + 1
                                found = _find_all_matching_rows(req_ws, lambda rec: rec.get("Request_ID") == rid
                                                                and str(rec.get("Status", "")).strip().lower() == "pending")
                                if found:
                                    req_ws.update_cells([gspread.Cell(r, col, new_status) for r in found])
                                    lines = []
                                    for x in req_items:
                                        q = pd.to_numeric(str(x.get("Requested_Qty", 0)).replace(",", ""), errors="coerce")
                                        c = pd.to_numeric(str(x.get("Est_Unit_Cost", 0)).replace(",", ""), errors="coerce")
                                        q, c = (0 if pd.isna(q) else q), (0 if pd.isna(c) else c)
                                        lines.append((x.get("Material_Name", ""), q, q * c, x.get("Supplier_Preference", "")))
                                    tg_purchase((f"✅ Request approved, sent to purchaser" if ok else "❌ Request rejected") + f"\nRequest: {rid}",
                                                lines, ["(estimated prices)", f"By: {user_name}"])
                                    st.session_state.req_flash = f"{rid}: {new_status}"
                                st.cache_data.clear()
                                st.rerun()
                            except Exception as e:
                                st.error(f"Failed: {e}")
                st.divider()

                try:
                    rep_ws = _ensure_sheet(REP_SHEET, REP_HEADERS)
                    recs = _get_all_records_robust(rep_ws)
                except Exception as e:
                    if "429" in str(e):
                        st.warning("⚠️ Google API limit reached. Please wait 1 minute and click 'Refresh Data'.")
                    else:
                        st.error(f"Could not load reports: {e}")
                    recs = []

                pend = [r for r in recs if str(r.get("Status", "")).strip().lower() == "pending"]

                if not pend:
                    st.info("No older purchase reports waiting.")
                else:
                    groups = defaultdict(list)
                    for r in pend:
                        groups[str(r.get("Report_ID", ""))[:19]].append(r)

                    st.markdown(f"#### Pending ({len(pend)} items in {len(groups)} batch(es))")

                    for batch_id, items in groups.items():
                        with st.expander(f"📦 Batch {batch_id} — {len(items)} item(s)", expanded=True):
                            df_b = pd.DataFrame(items)
                            st.dataframe(df_b[["Supplier_Name", "Material_Name", "Qty", "Unit_Cost", "Payment_Type", "Total"]], use_container_width=True, hide_index=True)
                            appr_notes = st.text_input("Approver notes (optional):", key=f"notes_bed_{batch_id}")
                            ac1, ac2 = st.columns(2)

                            if ac1.button("✅ Approve", key=f"ok_bed_{batch_id}", type="primary", use_container_width=True):
                                try:
                                    pur_ws = _ensure_sheet("Purchases", ["Date", "Supplier_ID", "Material_ID", "Qty", "Unit_Cost", "Payment_Type"])
                                    pur_rows = []
                                    for it in items:
                                        pur_rows.append([
                                            datetime.datetime.now().strftime("%Y-%m-%d"),
                                            sheet_label(it.get("Supplier_Name", ""), extract_id(it.get("Supplier_ID", ""))),
                                            sheet_label(it.get("Material_Name", ""), extract_id(it.get("Material_ID", ""))),
                                            float(str(it.get("Qty", 0)).replace(",", "") or 0),
                                            float(str(it.get("Unit_Cost", 0)).replace(",", "") or 0),
                                            normalize_payment_type(it.get("Payment_Type", "Cash"))
                                        ])
                                    pur_cols = ["Date", "Supplier_ID", "Material_ID", "Qty", "Unit_Cost", "Payment_Type"]
                                    append_purchases(pur_ws, [dict(zip(pur_cols, r)) for r in pur_rows])

                                    hdr = [str(h).strip() for h in rep_ws.row_values(1)]
                                    c_status = hdr.index("Status") + 1
                                    c_appr = hdr.index("Approver") + 1
                                    c_date = hdr.index("Approved_Date") + 1 if "Approved_Date" in hdr else None
                                    c_notes = hdr.index("Notes") + 1 if "Notes" in hdr else None
                                    target_ids = {it.get("Report_ID", "") for it in items}
                                    target_rows = _find_all_matching_rows(rep_ws, lambda rec: rec.get("Report_ID", "") in target_ids)
                                    now_ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                                    updates = []
                                    for r in target_rows:
                                        updates.append(gspread.Cell(r, c_status, "Approved"))
                                        updates.append(gspread.Cell(r, c_appr, approver))
                                        if c_date:
                                            updates.append(gspread.Cell(r, c_date, now_ts))
                                        if c_notes and appr_notes.strip():
                                            prev_n = str(rep_ws.cell(r, c_notes).value or "")
                                            merged_n = f"{prev_n} | Appr: {appr_notes.strip()}" if prev_n else f"Appr: {appr_notes.strip()}"
                                            updates.append(gspread.Cell(r, c_notes, merged_n))
                                    if updates:
                                        rep_ws.update_cells(updates)

                                    tg_purchase(f"✅ Purchase approved\nBatch: {batch_id}",
                                                [(x.get("Material_Name", ""), x.get("Qty", 0), x.get("Total", 0), x.get("Supplier_Name", "")) for x in items],
                                                [f"Approved by: {approver}", f"Notes: {appr_notes.strip()}" if appr_notes.strip() else ""])
                                    st.session_state.appr_flash = f"✅ Approved {len(items)} item(s)."
                                    load_data.clear(); read_sheet_records.clear()
                                    st.rerun()
                                except Exception as e:
                                    st.error(f"Failed: {e}")

                            if ac2.button("❌ Reject", key=f"no_bed_{batch_id}", use_container_width=True):
                                try:
                                    hdr = [str(h).strip() for h in rep_ws.row_values(1)]
                                    c_status = hdr.index("Status") + 1
                                    c_appr = hdr.index("Approver") + 1
                                    c_date = hdr.index("Approved_Date") + 1 if "Approved_Date" in hdr else None
                                    c_notes = hdr.index("Notes") + 1 if "Notes" in hdr else None
                                    target_ids = {it.get("Report_ID", "") for it in items}
                                    target_rows = _find_all_matching_rows(rep_ws, lambda rec: rec.get("Report_ID", "") in target_ids)
                                    now_ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                                    updates = []
                                    for r in target_rows:
                                        updates.append(gspread.Cell(r, c_status, "Rejected"))
                                        updates.append(gspread.Cell(r, c_appr, approver))
                                        if c_date:
                                            updates.append(gspread.Cell(r, c_date, now_ts))
                                        if c_notes and appr_notes.strip():
                                            prev_n = str(rep_ws.cell(r, c_notes).value or "")
                                            merged_n = f"{prev_n} | Rej: {appr_notes.strip()}" if prev_n else f"Rej: {appr_notes.strip()}"
                                            updates.append(gspread.Cell(r, c_notes, merged_n))
                                    if updates:
                                        rep_ws.update_cells(updates)
                                    tg_purchase(f"❌ Purchase rejected\nBatch: {batch_id}",
                                                [(x.get("Material_Name", ""), x.get("Qty", 0), x.get("Total", 0), x.get("Supplier_Name", "")) for x in items],
                                                [f"Rejected by: {approver}", f"Notes: {appr_notes.strip()}" if appr_notes.strip() else ""])
                                    st.session_state.appr_flash = f"❌ Rejected {len(items)} item(s)."
                                    load_data.clear(); read_sheet_records.clear()
                                    st.rerun()
                                except Exception as e:
                                    st.error(f"Failed: {e}")

    # =====================================================================
    # TAB: ADVANCED ANALYTICS (MANAGER EXCLUSIVE)
    # =====================================================================
    if "analytics" in tab_map and _active_module == "analytics":
        with st.container():
            st.markdown("### 📈 Operational & Financial Intelligence")
            st.caption("Unit economics, stock runway, supplier cost behavior, and tied-up capital.")

            an_tab1, an_tab2, an_tab3, an_tab4 = st.tabs([
                "🛋️ Model Economics",
                "⏳ Stock Runway",
                "🧾 Supplier & Price Intel",
                "🧊 Tied-Up Capital"
            ])

            with an_tab1:
                st.markdown("#### 🛋️ bed Model Profitability & Unit Economics")
                if not df_sales_filt.empty and "Model_Name" in df_sales_filt.columns:
                    df_econ = df_sales_filt.copy()
                    model_econ = (
                        df_econ.groupby("Model_Name")
                        .agg(Units_Sold=("Qty_Sold", "sum"), Revenue=("Total_Sale_Price", "sum"), Total_COGS=("COGS", "sum"), Gross_Profit=("Gross_Profit", "sum"))
                        .reset_index()
                    )
                    model_econ["Avg_Unit_Price"] = model_econ.apply(lambda r: safe_div(r["Revenue"], r["Units_Sold"], 0.0), axis=1)
                    model_econ["Avg_Unit_Cost"] = model_econ.apply(lambda r: safe_div(r["Total_COGS"], r["Units_Sold"], 0.0), axis=1)
                    model_econ["Profit_Per_Unit"] = model_econ["Avg_Unit_Price"] - model_econ["Avg_Unit_Cost"]
                    model_econ["Margin_%"] = model_econ.apply(lambda r: safe_div(r["Gross_Profit"] * 100.0, r["Revenue"], 0.0), axis=1)
                    model_econ = model_econ.sort_values(by="Gross_Profit", ascending=False)

                    best_model = model_econ.iloc[0]
                    worst_margin_row = model_econ.sort_values(by="Margin_%", ascending=True).iloc[0]

                    k1, k2, k3 = st.columns(3)
                    k1.metric("Top Profit Driver", str(best_model["Model_Name"]), f"ETB {best_model['Gross_Profit']:,.0f}")
                    k2.metric("Highest Unit Profit", f"ETB {model_econ['Profit_Per_Unit'].max():,.2f}", "Per bed")
                    k3.metric("Tightest Margin Model", str(worst_margin_row["Model_Name"]), f"{worst_margin_row['Margin_%']:.1f}% margin")

                    fig_econ = go.Figure()
                    fig_econ.add_trace(go.Bar(x=model_econ["Model_Name"], y=model_econ["Gross_Profit"], name="Gross Profit (ETB)", marker_color="#D4AF37"))
                    fig_econ.add_trace(go.Scatter(x=model_econ["Model_Name"], y=model_econ["Margin_%"], name="Gross Margin %", yaxis="y2", mode="lines+markers", line=dict(color="#4FC3F7", width=3)))
                    fig_econ.update_layout(
                        title="Profit Contribution vs. Gross Margin % by Model",
                        yaxis=dict(title="Gross Profit (ETB)"),
                        yaxis2=dict(title="Gross Margin (%)", overlaying="y", side="right", showgrid=False),
                        barmode="group"
                    )
                    st.plotly_chart(style_plotly_chart(fig_econ), use_container_width=True)

                    st.dataframe(
                        model_econ[[
                            "Model_Name", "Units_Sold", "Avg_Unit_Price",
                            "Avg_Unit_Cost", "Profit_Per_Unit", "Margin_%", "Revenue", "Gross_Profit"
                        ]].style.format({
                            "Units_Sold": "{:,.0f}", "Avg_Unit_Price": "ETB {:,.2f}",
                            "Avg_Unit_Cost": "ETB {:,.2f}", "Profit_Per_Unit": "ETB {:,.2f}",
                            "Margin_%": "{:.1f}%", "Revenue": "ETB {:,.2f}", "Gross_Profit": "ETB {:,.2f}"
                        }),
                        use_container_width=True,
                        hide_index=True
                    )
                else:
                    st.info("No sales data in the selected range to compute model unit economics.")

            with an_tab2:
                st.markdown("#### ⏳ Stock Runway & Reorder Urgency")
                st.caption("Estimates how many days current stock will last based on recorded issue pace.")

                if not df_mat.empty and current_stock:
                    runway_rows = []
                    df_iss_hist = pd.DataFrame(all_issues) if all_issues else pd.DataFrame(columns=["Date", "Material_ID", "Qty", "Cost"])
                    if not df_iss_hist.empty:
                        df_iss_hist["Date"] = pd.to_datetime(df_iss_hist["Date"], errors="coerce")
                        valid_dates = df_iss_hist["Date"].dropna()
                        span_days = max(1, (valid_dates.max() - valid_dates.min()).days + 1) if not valid_dates.empty else 30
                    else:
                        span_days = 30

                    for _, m_row in df_mat.iterrows():
                        m_id = str(m_row.get("Material_ID", "")).strip()
                        m_name = str(m_row.get("Material_Name", m_id)).strip()
                        reorder_lvl = float(m_row.get("Reorder_Level", 0) or 0)
                        on_hand = float(current_stock.get(m_id, 0) or 0)

                        used_qty = float(df_iss_hist[df_iss_hist["Material_ID"] == m_id]["Qty"].sum()) if not df_iss_hist.empty else 0.0
                        daily_burn = safe_div(used_qty, span_days, 0.0)

                        if on_hand <= 0:
                            days_left = 0.0
                            status = "🔴 Out / Negative"
                        elif daily_burn > 0:
                            days_left = on_hand / daily_burn
                            if reorder_lvl > 0 and on_hand <= reorder_lvl:
                                status = "🟠 Reorder Now"
                            elif days_left <= 14:
                                status = "🟡 Low Runway (<=14d)"
                            else:
                                status = "🟢 Healthy"
                        else:
                            days_left = 999.0
                            status = "🟠 Reorder Now" if (reorder_lvl > 0 and on_hand <= reorder_lvl) else "⚪ No Usage Yet"

                        runway_rows.append({
                            "Material_Name": m_name, "On_Hand_Qty": on_hand,
                            "Reorder_Level": reorder_lvl, "Daily_Usage": daily_burn,
                            "Est_Days_Left": days_left, "Status": status
                        })

                    df_runway = pd.DataFrame(runway_rows)
                    urgent_count = df_runway[df_runway["Status"].str.contains("Out|Reorder|Low", regex=True)].shape[0]
                    st.metric("Materials Needing Attention", f"{urgent_count} of {len(df_runway)}")

                    df_runway_sorted = df_runway.sort_values(by=["Est_Days_Left", "On_Hand_Qty"], ascending=[True, True])
                    chart_runway = df_runway_sorted[df_runway_sorted["Est_Days_Left"] < 999.0].head(15)
                    if not chart_runway.empty:
                        fig_run = px.bar(
                            chart_runway, x="Est_Days_Left", y="Material_Name", orientation="h",
                            color="Est_Days_Left", color_continuous_scale="RdYlGn",
                            title="Estimated Days of Stock Remaining (Lower = More Urgent)"
                        )
                        fig_run.update_layout(yaxis={"categoryorder": "total ascending"})
                        st.plotly_chart(style_plotly_chart(fig_run), use_container_width=True)

                    st.dataframe(
                        df_runway_sorted.style.format({
                            "On_Hand_Qty": fq, "Reorder_Level": fq,
                            "Daily_Usage": "{:,.2f}/day",
                            "Est_Days_Left": lambda v: "N/A" if v >= 999.0 else f"{v:,.1f} days"
                        }).map(color_negative_red, subset=["On_Hand_Qty"]),
                        use_container_width=True,
                        hide_index=True
                    )
                else:
                    st.info("No material stock data available.")

            with an_tab3:
                st.markdown("#### 🧾 Weighted Cost Drift & Supplier Spend")
                if not df_pur.empty:
                    pur_calc = df_pur.copy()
                    pur_calc["Line_Total"] = pur_calc["Qty"] * pur_calc["Unit_Cost"]
                    pur_calc = pur_calc.sort_values(by="Date")

                    mat_lookup = dict(zip(df_mat["Material_ID"], df_mat["Material_Name"])) if not df_mat.empty else {}
                    mat_price_rows = []
                    for m_id, grp in pur_calc.groupby("Material_ID"):
                        m_name = mat_lookup.get(m_id, m_id)
                        tot_qty = float(grp["Qty"].sum())
                        tot_spend = float(grp["Line_Total"].sum())
                        w_avg = safe_div(tot_spend, tot_qty, 0.0)
                        latest_cost = float(grp.iloc[-1]["Unit_Cost"])
                        drift_pct = safe_div((latest_cost - w_avg) * 100.0, w_avg, 0.0)
                        mat_price_rows.append({
                            "Material_Name": m_name, "Weighted_Avg_Cost": w_avg,
                            "Latest_Unit_Cost": latest_cost, "Latest_vs_Avg_%": drift_pct,
                            "Total_Purchased_ETB": tot_spend
                        })

                    df_mprice = pd.DataFrame(mat_price_rows).sort_values(by="Latest_vs_Avg_%", ascending=False)
                    st.markdown("##### Latest Cost vs. Weighted Average Cost")
                    st.dataframe(
                        df_mprice.head(20).style.format({
                            "Weighted_Avg_Cost": "ETB {:,.2f}", "Latest_Unit_Cost": "ETB {:,.2f}",
                            "Latest_vs_Avg_%": "{:+.1f}%", "Total_Purchased_ETB": "ETB {:,.2f}"
                        }),
                        use_container_width=True,
                        hide_index=True
                    )

                    st.divider()
                    st.markdown("##### Supplier Spend & Open Credit Exposure")
                    sup_name_map = dict(zip(df_sup["Supplier_ID"], df_sup["Supplier_Name"])) if not df_sup.empty else {}
                    sup_spend = (
                        pur_calc.groupby("Supplier_ID")
                        .agg(Total_Purchases_ETB=("Line_Total", "sum"), Credit_Purchases_ETB=("Credit_Value", "sum"), Orders_Count=("Qty", "count"))
                        .reset_index()
                    )
                    sup_spend["Supplier_Name"] = sup_spend["Supplier_ID"].apply(lambda s: sup_name_map.get(s, s))
                    sup_spend["Open_Balance_ETB"] = sup_spend["Supplier_ID"].apply(lambda s: float(supplier_balances.get(s, 0.0)))
                    sup_spend = sup_spend.sort_values(by="Total_Purchases_ETB", ascending=False)

                    fig_sup = px.bar(
                        sup_spend.head(12), x="Supplier_Name",
                        y=["Total_Purchases_ETB", "Open_Balance_ETB"],
                        barmode="group",
                        title="Top Suppliers: Total Purchases vs. Open Credit Balance (ETB)"
                    )
                    st.plotly_chart(style_plotly_chart(fig_sup), use_container_width=True)

                    st.dataframe(
                        sup_spend[["Supplier_Name", "Orders_Count", "Total_Purchases_ETB", "Credit_Purchases_ETB", "Open_Balance_ETB"]].style.format({
                            "Orders_Count": "{:,.0f}", "Total_Purchases_ETB": "ETB {:,.2f}",
                            "Credit_Purchases_ETB": "ETB {:,.2f}", "Open_Balance_ETB": "ETB {:,.2f}"
                        }),
                        use_container_width=True,
                        hide_index=True
                    )
                else:
                    st.info("No purchase records available for supplier and price analysis.")

            with an_tab4:
                st.markdown("#### 🧊 Cash Tied Up in Inventory (FIFO)")
                st.caption("Highlights where your working capital is sitting and how long since each material was last issued.")

                if not df_layers.empty:
                    active = df_layers[df_layers["Qty"] > 0].copy()
                    if not active.empty:
                        active["Layer_Value"] = active["Qty"] * active["Unit_Cost"]
                        df_iss_last = pd.DataFrame(all_issues) if all_issues else pd.DataFrame(columns=["Date", "Material_ID", "Qty", "Cost"])
                        last_issue_map = {}
                        if not df_iss_last.empty:
                            df_iss_last["Date"] = pd.to_datetime(df_iss_last["Date"], errors="coerce")
                            last_issue_map = df_iss_last.groupby("Material_ID")["Date"].max().to_dict()

                        mat_lookup = dict(zip(df_mat["Material_ID"], df_mat["Material_Name"])) if not df_mat.empty else {}
                        now_ts = pd.Timestamp.now()
                        cap_rows = []
                        for m_id, grp in active.groupby("Material_ID"):
                            m_name = mat_lookup.get(m_id, m_id)
                            qty_val = float(grp["Qty"].sum())
                            fifo_val = float(grp["Layer_Value"].sum())
                            last_used = last_issue_map.get(m_id, pd.NaT)
                            days_idle = int((now_ts - last_used).days) if pd.notna(last_used) else 999
                            cap_rows.append({
                                "Material_Name": m_name, "Qty_On_Hand": qty_val,
                                "FIFO_Value_ETB": fifo_val, "Days_Since_Last_Issue": days_idle
                            })

                        df_cap = pd.DataFrame(cap_rows).sort_values(by="FIFO_Value_ETB", ascending=False)
                        st.metric("Total Active FIFO Stock Value", f"ETB {df_cap['FIFO_Value_ETB'].sum():,.2f}")

                        fig_cap = px.bar(
                            df_cap.head(15), x="FIFO_Value_ETB", y="Material_Name", orientation="h",
                            color="Days_Since_Last_Issue", color_continuous_scale="OrRd",
                            title="Top 15 Materials by Capital Tied Up (Color = Days Since Last Issue)"
                        )
                        fig_cap.update_layout(yaxis={"categoryorder": "total ascending"})
                        st.plotly_chart(style_plotly_chart(fig_cap), use_container_width=True)

                        st.dataframe(
                            df_cap.style.format({
                                "Qty_On_Hand": fq, "FIFO_Value_ETB": "ETB {:,.2f}",
                                "Days_Since_Last_Issue": lambda d: "Never Issued" if d >= 999 else f"{d} days"
                            }),
                            use_container_width=True,
                            hide_index=True
                        )
                    else:
                        st.success("No positive stock layers on hand.")
                else:
                    st.info("No inventory layer data available.")

    # =====================================================================
    # TAB: PROCUREMENT PLANNER (MANAGER) - usage pace + stock -> buy list -> one-click Purchase Requests
    # =====================================================================
    if "planner" in tab_map and _active_module == "planner":
        with st.container():
            st.markdown("### 🧠 Procurement Planner")
            st.caption("Turns real usage pace and current FIFO stock into a buy list. Sending is ONE Google write for the whole list.")

            with st.form("planner_params"):
                _pc1, _pc2, _pc3 = st.columns(3)
                p_lead = _pc1.number_input("Supplier lead time (days)", min_value=0, max_value=120, value=7)
                p_cover = _pc2.number_input("Days of usage to buy cover for", min_value=1, max_value=365, value=30)
                p_window = _pc3.number_input("Usage window to measure pace (days)", min_value=7, max_value=365, value=60)
                st.form_submit_button("🔁 Recalculate", use_container_width=True)

            _plan = compute_reorder_plan(
                df_mat, current_stock, pd.DataFrame(all_issues) if all_issues else None,
                df_pur, df_sup, int(p_lead), int(p_cover), int(p_window)
            )

            if _plan.empty:
                st.success("✅ Nothing needs ordering with these settings.")
            else:
                _plan = _plan.head(300)  # keeps the browser payload small
                _k1, _k2, _k3, _k4 = st.columns(4)
                _k1.metric("Materials to order", f"{len(_plan):,}")
                _k2.metric("Critical", f"{int((_plan['Priority'] == '1-Critical').sum()):,}")
                _k3.metric("Est. cash needed", f"ETB {_plan['Est_Cost_ETB'].sum():,.0f}")
                _k4.metric("Suppliers involved", f"{_plan['Last_Supplier'].replace('', pd.NA).nunique():,}")

                _edit_src = _plan.copy()
                _edit_src.insert(0, "Order", _edit_src["Priority"].isin(["1-Critical", "2-High"]))
                _locked = [c for c in _edit_src.columns if c not in ("Order", "Suggested_Qty", "Last_Supplier")]
                _edited = st.data_editor(
                    _edit_src, hide_index=True, use_container_width=True, key="planner_editor", disabled=_locked,
                    column_config={
                        "Order": st.column_config.CheckboxColumn("Order?"),
                        "Suggested_Qty": st.column_config.NumberColumn("Qty to order", min_value=0.0, step=0.01),
                        "On_Hand": st.column_config.NumberColumn(),
                        "Reorder_Level": st.column_config.NumberColumn(),
                        "Daily_Burn": st.column_config.NumberColumn("Daily use", format="%.2f"),
                        "Days_Left": st.column_config.NumberColumn("Days left", format="%.1f"),
                        "Last_Unit_Cost": st.column_config.NumberColumn("Last cost", format="%.2f"),
                        "Est_Cost_ETB": st.column_config.NumberColumn("Est. cost (ETB)", format="%.0f"),
                    }
                )
                _edited["Est_Cost_ETB"] = _edited["Suggested_Qty"] * _edited["Last_Unit_Cost"]
                _sel = _edited[_edited["Order"] & (_edited["Suggested_Qty"] > 0)]
                st.caption(f"Selected: **{len(_sel)}** item(s) • ETB **{_sel['Est_Cost_ETB'].sum():,.0f}**. Tick/untick rows and edit quantities before sending.")

                _pa, _pb = st.columns(2)
                _pa.download_button(
                    "⬇️ Download plan (CSV)", data=_plan.to_csv(index=False).encode("utf-8-sig"),
                    file_name="procurement_plan.csv", mime="text/csv", use_container_width=True
                )
                if _pb.button(f"📤 Send {len(_sel)} item(s) to Purchase Requests", type="primary",
                              use_container_width=True, disabled=_sel.empty):
                    _sig = "|".join(sorted(f"{r.Material_ID}:{fq(r.Suggested_Qty)}" for r in _sel.itertuples()))
                    _prev = st.session_state.get("_planner_sent", (None, 0.0))
                    if _prev[0] == _sig and time.time() - _prev[1] < 120:
                        st.warning("This exact list was just sent. Wait 2 minutes if you really want to send it again.")
                    else:
                        try:
                            _ws = _ensure_sheet("Purchase_Requests", _REQ_HDRS)
                            _now = datetime.datetime.now()
                            _rows, _ids = [], []
                            for _i, (_sup_name, _grp) in enumerate(_sel.groupby("Last_Supplier", dropna=False)):
                                _rid = f"REQ-{(_now + datetime.timedelta(seconds=_i)).strftime('%Y%m%d%H%M%S')}"
                                _ids.append(_rid)
                                for _r in _grp.itertuples():
                                    _rows.append([
                                        _rid, _now.strftime("%Y-%m-%d %H:%M:%S"), user_name, str(_sup_name or ""),
                                        _r.Material_ID, _r.Material_Name, float(_r.Suggested_Qty), float(_r.Last_Unit_Cost),
                                        "Pending", f"Auto-suggested by Procurement Planner ({int(p_lead)}d lead, {int(p_cover)}d cover)"
                                    ])
                            gs_retry(_ws.append_rows, _rows, value_input_option="USER_ENTERED")
                            st.session_state["_planner_sent"] = (_sig, time.time())
                            st.cache_data.clear()
                            st.success(f"✅ Sent {len(_rows)} line(s) as {len(_ids)} request(s): {', '.join(_ids)}")
                        except Exception as _e:
                            st.error(f"Could not send: {_e}")

    # =====================================================================
    # TAB: PAYABLES AGING (MANAGER)
    # =====================================================================
    if "aging" in tab_map and _active_module == "aging":
        with st.container():
            st.markdown("### ⏳ Supplier Payables Aging")
            st.caption("Payments are applied to the OLDEST charges first (opening balance, then credit purchases by date). What is left is aged by purchase date.")
            _ag = compute_ap_aging(df_op_pay, df_pur, df_pay, df_sup)
            if _ag.empty:
                st.success("✅ No open supplier balances.")
            else:
                _tot = float(_ag["Total_Outstanding"].sum())
                _old = float(_ag[["61-90", "90+"]].sum().sum())
                _m1, _m2, _m3, _m4 = st.columns(4)
                _m1.metric("Total outstanding", f"ETB {_tot:,.0f}")
                _m2.metric("Older than 60 days", f"ETB {_old:,.0f}", f"{safe_div(_old * 100.0, _tot, 0.0):.0f}% of total", delta_color="inverse")
                _m3.metric("Suppliers owed", f"{len(_ag):,}")
                _m4.metric("Oldest open item", f"{int(_ag['Oldest_Open_Days'].max())} days")

                _net = _tot - float(_ag["Advance_Credit"].sum())
                _ledger = float(sum(supplier_balances.values()))
                if abs(_net - _ledger) <= 1.0:
                    st.caption("✅ Reconciles with the Supplier Ledger balance.")
                else:
                    st.warning(f"Aging total (ETB {_net:,.2f}) differs from Supplier Ledger (ETB {_ledger:,.2f}). Check payments/purchases with a missing Supplier_ID or date.")

                _bcols = ["Opening_Unaged", "0-30", "31-60", "61-90", "90+"]
                _fig_ag = px.bar(_ag.head(12), x="Supplier_Name", y=_bcols, barmode="stack",
                                 title="Open balance by age bucket (top 12 suppliers, ETB)")
                st.plotly_chart(style_plotly_chart(_fig_ag), use_container_width=True)
                _fmt = {c: "ETB {:,.0f}" for c in _bcols + ["Total_Outstanding", "Advance_Credit"]}
                st.dataframe(_ag.drop(columns=["Supplier_ID"]).style.format(_fmt), use_container_width=True, hide_index=True)
                st.download_button("⬇️ Download aging (CSV)", data=_ag.to_csv(index=False).encode("utf-8-sig"),
                                   file_name="payables_aging.csv", mime="text/csv")

    # =====================================================================
    # TAB: CONTROL TOWER (MANAGER) - API budget, data volume vs limits, data-quality audit
    # =====================================================================
    if "ctrl" in tab_map and _active_module == "ctrl":
        with st.container():
            st.markdown("### 🛰️ Control Tower")
            st.caption("Watches the two things that break a Streamlit + Google Sheets ERP first: API quota and data growth.")

            _frames = {k: v for k, v in data.items() if isinstance(v, pd.DataFrame)}
            _rows_by_tab = {k: len(v) for k, v in _frames.items()}
            _cells = sum(len(v) * max(1, len(v.columns)) for v in _frames.values())
            _mb = sum(float(v.memory_usage(deep=True).sum()) for v in _frames.values()) / 1e6
            _used = api_calls_last_minute()
            _synced = data.get("_synced_at")
            _age = int((datetime.datetime.now() - _synced).total_seconds()) if isinstance(_synced, datetime.datetime) else None

            _c1, _c2, _c3, _c4 = st.columns(4)
            _c1.metric("Google calls (last 60s)", f"{_used} / {_READ_LIMIT_PER_MIN}")
            _c2.metric("Ledger age", f"{_age}s" if _age is not None else "n/a", "auto-refresh every 5 min", delta_color="off")
            _c3.metric("Loaded rows", f"{sum(_rows_by_tab.values()):,}")
            _c4.metric("Ledger memory", f"{_mb:,.1f} MB")
            st.progress(min(1.0, _used / _READ_LIMIT_PER_MIN), text="API budget (shared by every user of this app)")

            _t1, _t2, _t3 = st.tabs(["🧪 Data-quality audit", "📦 Data volume", "📘 Limits & how this app stays inside them"])
            with _t1:
                _chk = run_integrity_checks(df_mat, df_sup, df_pur, df_issues, df_pay, df_sales, df_prod, current_stock, missing_batches)
                if _chk.empty:
                    st.success("✅ No data-quality problems found.")
                else:
                    _view = _chk.copy()
                    _view["Severity"] = _view["Severity"].map({"High": "🔴 High", "Medium": "🟠 Medium", "Low": "🟡 Low"})
                    st.warning(f"{len(_chk)} issue type(s) found. Fix the source rows in Google Sheets, then press Refresh.")
                    st.dataframe(_view, use_container_width=True, hide_index=True)
                    st.download_button("⬇️ Download audit (CSV)", data=_chk.to_csv(index=False).encode("utf-8-sig"),
                                       file_name="data_quality_audit.csv", mime="text/csv")
            with _t2:
                _vol = pd.DataFrame([{"Tab": k, "Rows": len(v), "Columns": len(v.columns), "Cells": len(v) * len(v.columns)}
                                     for k, v in _frames.items()]).sort_values("Rows", ascending=False)
                st.dataframe(_vol, use_container_width=True, hide_index=True)
                st.progress(min(1.0, _cells / 10_000_000), text=f"{_cells:,} of 10,000,000 cells (Google Sheets per-file cell cap, all tabs of the file count)")
                if _vol["Rows"].max() > 20000:
                    st.warning("A tab passed 20,000 rows. Archive closed years into a separate spreadsheet: every refresh reads every row.")
            with _t3:
                st.markdown(
                    "- **Google Sheets API quota** - the default is about 60 read and 60 write requests per minute per user (300 per project). "
                    "Confirm your own numbers in Google Cloud Console > APIs & Services > Quotas.\n"
                    "- **One batch read** loads all 10 ledger tabs in a single request, cached for 5 minutes.\n"
                    "- **Cached form sheets** (Purchase Requests, Assets, Employees) are cached for 45 s and cleared right after a write, instead of being re-read on every click.\n"
                    "- **Retry with back-off** on 429/500/503, and a 20 s cool-down on the Refresh button.\n"
                    "- **Writes are batched** (`append_rows`): the Planner sends a whole list in one call.\n"
                    "- **Streamlit hosting** - free hosting gives each app roughly 1 GB RAM and sleeps idle apps; keep loaded data small (see Data volume) and avoid huge `st.dataframe` payloads (tables here are capped).\n"
                    "- **Every widget click re-runs the script** - heavy lookups (FIFO layers, Ethiopian dates, logo) are indexed or cached for that reason."
                )
