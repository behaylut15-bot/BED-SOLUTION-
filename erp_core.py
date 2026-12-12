"""
erp_core.py  -  limits-aware engine for the bed solution ERP
=============================================================
Protects the app from the two real-world ceilings:

  GOOGLE SHEETS API   : 60 read + 60 write requests / minute / user, 300 / minute / project,
                        10,000,000 cells per spreadsheet (allocated cells, empty ones count).
  STREAMLIT CLOUD     : ~1 GB RAM, shared CPU, and the whole script re-runs on every click.

What it gives you
  * install_gspread_guard()   - counts EVERY Google call, retries 429/5xx with exponential back-off
  * ensure_worksheet_cached() - one header-check per worksheet per 30 min (was 3 API calls on every click)
  * refresh_allowed()         - 20 s cool-down on the Refresh button
  * fifo_engine()             - O(n) FIFO costing engine (identical results, ~50x faster than the row-by-row version)
  * eth_part()                - memoised Ethiopian-calendar conversion
  * health_snapshot()         - API usage, memory, sheet capacity for the System Health module
"""
import collections
import functools
import os
import random
import threading
import time

import pandas as pd

try:
    import gspread
except Exception:                      # allows unit-testing without gspread
    gspread = None

# ----------------------------------------------------------------------
# Limits (documented Google / Streamlit numbers)
# ----------------------------------------------------------------------
READS_PER_MIN_PER_USER = 60
PROJECT_PER_MIN = 300
SHEET_CELL_LIMIT = 10_000_000
STREAMLIT_RAM_MB = 1024

_LOCK = threading.Lock()
_CALLS = collections.deque()           # timestamps of every Google request
_STATS = {"retries": 0, "last_429": None, "total_calls": 0, "wait_seconds": 0.0}
_ENSURED = {}                          # (ws_name) -> (timestamp, worksheet)
_LAST_REFRESH = {"t": 0.0}


# ----------------------------------------------------------------------
# 1. Google API guard: count + retry with exponential back-off
# ----------------------------------------------------------------------
def _note_call():
    now = time.time()
    with _LOCK:
        _CALLS.append(now)
        _STATS["total_calls"] += 1
        while _CALLS and now - _CALLS[0] > 60:
            _CALLS.popleft()


def api_calls_last_minute():
    now = time.time()
    with _LOCK:
        while _CALLS and now - _CALLS[0] > 60:
            _CALLS.popleft()
        return len(_CALLS)


def _status_of(exc):
    resp = getattr(exc, "response", None)
    return getattr(resp, "status_code", None)


def install_gspread_guard(max_attempts=6, max_total_wait=45.0):
    """Wrap gspread's low-level request once. Safe to call on every rerun."""
    if gspread is None:
        return False
    target = None
    try:
        from gspread.http_client import HTTPClient          # gspread >= 6
        target = HTTPClient
    except Exception:
        try:
            from gspread.client import Client                # gspread 5.x
            target = Client
        except Exception:
            return False
    if getattr(target.request, "_erp_guard", False):
        return True
    original = target.request

    def guarded(self, *args, **kwargs):
        waited = 0.0
        for attempt in range(max_attempts):
            _note_call()
            try:
                return original(self, *args, **kwargs)
            except Exception as exc:                          # APIError or network error
                status = _status_of(exc)
                transient = status in (429, 500, 502, 503, 504) or (
                    status is None and exc.__class__.__name__ in ("ConnectionError", "Timeout", "ReadTimeout", "ChunkedEncodingError"))
                if not transient or attempt == max_attempts - 1 or waited >= max_total_wait:
                    raise
                if status == 429:
                    _STATS["last_429"] = time.time()
                delay = min(2 ** attempt + random.random(), max_total_wait - waited)
                _STATS["retries"] += 1
                _STATS["wait_seconds"] += delay
                waited += delay
                time.sleep(delay)

    guarded._erp_guard = True
    target.request = guarded
    return True


# ----------------------------------------------------------------------
# 2. Worksheet handle cache  (header check once per 30 min instead of every click)
# ----------------------------------------------------------------------
def ensure_worksheet_cached(get_spreadsheet, ws_name, headers, ttl=1800):
    hit = _ENSURED.get(ws_name)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    sh = get_spreadsheet()
    try:
        ws = sh.worksheet(ws_name)
        first_row = [str(h).strip() for h in ws.row_values(1)]
        if not first_row or first_row[0] != headers[0]:
            ws.insert_row(headers, index=1)
    except Exception as exc:
        if gspread is not None and isinstance(exc, gspread.WorksheetNotFound):
            ws = sh.add_worksheet(title=ws_name, rows=2000, cols=len(headers))
            ws.append_row(headers)
        else:
            _ENSURED.pop(ws_name, None)
            raise
    _ENSURED[ws_name] = (time.time(), ws)
    return ws


def clear_worksheet_cache():
    _ENSURED.clear()


def refresh_allowed(cooldown=20.0):
    """Protects the quota from refresh-spamming. True = go ahead."""
    now = time.time()
    if now - _LAST_REFRESH["t"] < cooldown:
        return False
    _LAST_REFRESH["t"] = now
    return True


# ----------------------------------------------------------------------
# 3. Ethiopian calendar memo (dates repeat a lot -> huge saving)
# ----------------------------------------------------------------------
def make_eth_part(Kenat):
    @functools.lru_cache(maxsize=50000)
    def _eth(x):
        return Kenat(x).get_ethiopian()

    def eth_part(x, part):
        return _eth(x)[part]
    return eth_part


# ----------------------------------------------------------------------
# 4. FIFO engine - same maths as the original row-by-row loop, O(n)
# ----------------------------------------------------------------------
def fifo_engine(df_op_stock, df_pur, df_issues, mat_cat_map, format_employee_name, is_sister_company_borrow):
    layers = []
    if df_op_stock is not None and not df_op_stock.empty:
        for _, row in df_op_stock.iterrows():
            layers.append({"Date": row["Date"], "Material_ID": row["Material_ID"],
                           "Qty": float(row["Qty"]), "Unit_Cost": float(row["Unit_Cost"])})
    if df_pur is not None and not df_pur.empty:
        for _, row in df_pur.iterrows():
            layers.append({"Date": row["Date"], "Material_ID": row["Material_ID"],
                           "Qty": float(row["Qty"]), "Unit_Cost": float(row["Unit_Cost"])})

    df_layers = (pd.DataFrame(layers).sort_values(by="Date") if layers
                 else pd.DataFrame(columns=["Date", "Material_ID", "Qty", "Unit_Cost"]))
    if not df_layers.empty:
        df_layers["Qty"] = df_layers["Qty"].astype(float)
        df_layers["Unit_Cost"] = df_layers["Unit_Cost"].astype(float)

    batch_costs, current_stock, batch_issue_details = {}, {}, []
    workshop_issues, sister_borrows = [], []

    # layer table: material -> list of [row_position, available_qty, unit_cost]
    by_mat, ptr = {}, {}
    mats = df_layers["Material_ID"].tolist()
    qtys = df_layers["Qty"].tolist()
    costs = df_layers["Unit_Cost"].tolist()
    for pos, (m, q, c) in enumerate(zip(mats, qtys, costs)):
        if m:
            current_stock[m] = current_stock.get(m, 0.0) + float(q)
        if pd.isna(m):
            continue                                   # NaN ids never matched in the original
        by_mat.setdefault(m, []).append([pos, q, c])

    if df_issues is not None and not df_issues.empty:
        df_issues = df_issues.sort_values(by="Date")
        for issue in df_issues.to_dict("records"):
            m_id = issue["Material_ID"]
            qty_needed = float(issue["Qty"])
            batch_id = issue["Batch_ID"]
            emp_val = format_employee_name(issue.get("Employee", "Unassigned"))
            cost = 0.0
            if m_id not in current_stock:
                current_stock[m_id] = 0.0
            rows = None if pd.isna(m_id) else by_mat.get(m_id)
            if rows:
                i = ptr.get(m_id, 0)
                while i < len(rows) and rows[i][1] <= 0.0:       # exhausted layers stay <= 0 forever
                    i += 1
                ptr[m_id] = i
                for r in rows[i:]:
                    avail = r[1]
                    if avail > 0.0 and qty_needed > 0.0:
                        take = min(avail, qty_needed)
                        cost += take * float(r[2])
                        r[1] = avail - take
                        qty_needed -= take
                        current_stock[m_id] -= take
                    if qty_needed <= 0.0:
                        break
            if qty_needed > 0.0:
                current_stock[m_id] -= qty_needed

            m_cat = mat_cat_map.get(m_id, "Uncategorized")
            if is_sister_company_borrow(emp_val):
                sister_borrows.append({
                    "Date": issue["Date"], "Batch_ID": str(batch_id).strip().upper() if pd.notna(batch_id) else "",
                    "Material_ID": m_id, "Category": m_cat, "Employee": emp_val,
                    "Sister_Company": emp_val.upper(), "Qty": float(issue["Qty"]), "Cost": cost})
            elif pd.notna(batch_id) and str(batch_id).strip() != "" and str(batch_id).strip().lower() != "workshop":
                b_key = str(batch_id).strip().upper()
                batch_costs[b_key] = batch_costs.get(b_key, 0.0) + cost
                batch_issue_details.append({
                    "Date": issue["Date"], "Batch_ID": b_key, "Material_ID": m_id, "Category": m_cat,
                    "Employee": emp_val, "Qty": float(issue["Qty"]), "Cost": cost})
            else:
                workshop_issues.append({
                    "Date": issue["Date"], "Cost": cost, "Qty": float(issue["Qty"]), "Material_ID": m_id,
                    "Category": m_cat, "Employee": emp_val})

    if not df_layers.empty:                                     # write remaining quantities back
        new_q = qtys[:]
        for rows in by_mat.values():
            for pos, q, _c in rows:
                new_q[pos] = q
        df_layers["Qty"] = new_q

    return {"df_layers": df_layers, "current_stock": current_stock, "batch_costs": batch_costs,
            "batch_issue_details": batch_issue_details, "workshop_issues": workshop_issues,
            "sister_borrows": sister_borrows, "df_issues": df_issues}


# ----------------------------------------------------------------------
# 5. Health snapshot
# ----------------------------------------------------------------------
def memory_mb():
    try:
        with open("/proc/self/status") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return float(line.split()[1]) / 1024.0
    except Exception:
        pass
    try:
        import resource
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0
    except Exception:
        return None


def sheet_capacity(spreadsheet):
    """Allocated cells per worksheet (Google counts allocated, not filled, cells). 1 API call."""
    meta = spreadsheet.fetch_sheet_metadata()
    rows = []
    for sh in meta.get("sheets", []):
        p = sh.get("properties", {})
        g = p.get("gridProperties", {})
        r, c = int(g.get("rowCount", 0)), int(g.get("columnCount", 0))
        rows.append({"Sheet": p.get("title", "?"), "Rows": r, "Cols": c, "Cells": r * c})
    return pd.DataFrame(rows).sort_values("Cells", ascending=False).reset_index(drop=True) if rows else pd.DataFrame()


def health_snapshot():
    return {"calls_last_min": api_calls_last_minute(), "retries": _STATS["retries"],
            "total_calls": _STATS["total_calls"], "wait_seconds": round(_STATS["wait_seconds"], 1),
            "last_429": _STATS["last_429"], "memory_mb": memory_mb()}
