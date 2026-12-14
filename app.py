import os
import re
import time
import json
from datetime import date
from io import BytesIO
import pandas as pd
import streamlit as st
from pypdf import PdfReader
from groq import Groq

# --- Public App Limits (Adjust as needed) ---
MAX_PDF_SIZE_MB = 2.0
MAX_PDF_PAGES = 15
MAX_PROMPT_CHARS = 300
COOLDOWN_SECONDS = 15
MAX_GENERATIONS_PER_SESSION = 5
MAX_GLOBAL_GENERATIONS_PER_DAY = 100
MAX_SAVED_TABLES_PER_USER = 5

st.set_page_config(page_title="Slate", layout="wide")

st.markdown("""
    <style>
        .block-container { padding-top: 2rem; padding-bottom: 2rem; max-width: 1200px; }
        #MainMenu, footer, header { visibility: hidden; }
        div[data-testid="stDataEditor"] { border: 1px solid #30363D; border-radius: 8px; }
    </style>
""", unsafe_allow_html=True)

# --- Shared Global Daily Counter (Protects your API Key) ---
@st.cache_resource
def get_global_usage() -> dict:
    return {"date": str(date.today()), "count": 0}

def check_and_increment_limits():
    # 1. Check global daily budget
    usage = get_global_usage()
    today = str(date.today())
    if usage["date"] != today:
        usage["date"] = today
        usage["count"] = 0

    if usage["count"] >= MAX_GLOBAL_GENERATIONS_PER_DAY:
        raise RuntimeError("Daily public AI limit reached. Please try again tomorrow.")

    # 2. Check per-session generation cap
    session_gens = st.session_state.get("session_generations", 0)
    if session_gens >= MAX_GENERATIONS_PER_SESSION:
        raise RuntimeError(f"Demo limit reached ({MAX_GENERATIONS_PER_SESSION} generations per session).")

    # 3. Check cooldown timer
    last_time = st.session_state.get("last_gen_timestamp", 0.0)
    elapsed = time.time() - last_time
    if elapsed < COOLDOWN_SECONDS:
        wait = int(COOLDOWN_SECONDS - elapsed) + 1
        raise RuntimeError(f"Please wait {wait}s before generating again.")

    # Record usage
    usage["count"] += 1
    st.session_state["session_generations"] = session_gens + 1
    st.session_state["last_gen_timestamp"] = time.time()

# --- Helper Functions ---
def extract_text_from_pdf(pdf_bytes: bytes) -> str:
    size_mb = len(pdf_bytes) / (1024 * 1024)
    if size_mb > MAX_PDF_SIZE_MB:
        raise ValueError(f"PDF is too large ({size_mb:.1f} MB). Max allowed is {MAX_PDF_SIZE_MB:.0f} MB.")

    reader = PdfReader(BytesIO(pdf_bytes))
    if len(reader.pages) > MAX_PDF_PAGES:
        raise ValueError(f"PDF has {len(reader.pages)} pages. Max allowed is {MAX_PDF_PAGES} pages.")

    pages = [page.extract_text() or "" for page in reader.pages]
    raw = "\n".join(pages)
    cleaned = re.sub(r"[ \t]+", " ", raw)
    cleaned = re.sub(r"\n{2,}", "\n", cleaned)
    return cleaned.strip()

def format_multiline_cell(text: str) -> str:
    if not text or "\n" in text:
        return text
    parts = [p.strip() for p in text.split(";") if p.strip()]
    return "\n".join(parts)

def collapse_repeated_groups(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    data_cols = [c for c in df.columns if c != "Done"]
    group_cols = data_cols[:-2] if len(data_cols) >= 3 else []
    if not group_cols:
        return df

    last_vals = {col: None for col in group_cols}
    for idx in df.index:
        is_new_group = any(
            str(df.at[idx, col]).strip() != "" and str(df.at[idx, col]).strip() != last_vals[col]
            for col in group_cols
        )
        if is_new_group:
            for col in group_cols:
                val = str(df.at[idx, col]).strip()
                if val != "":
                    last_vals[col] = val
        else:
            for col in group_cols:
                df.at[idx, col] = ""
    return df

def build_column_config(df: pd.DataFrame) -> dict:
    config = {
        "Done": st.column_config.CheckboxColumn("✓", default=False, width="small")
    }
    data_cols = [c for c in df.columns if c != "Done"]
    for i, col in enumerate(data_cols):
        if i == len(data_cols) - 1:
            config[col] = st.column_config.TextColumn(col, width="large")
        elif len(data_cols) >= 3 and i < len(data_cols) - 2:
            config[col] = st.column_config.TextColumn(col, width="small")
        else:
            config[col] = st.column_config.TextColumn(col, width="medium")
    return config

def parse_pdf_to_table(pdf_bytes: bytes, custom_prompt: str = "") -> tuple[pd.DataFrame, str]:
    pdf_text = extract_text_from_pdf(pdf_bytes)
    if not pdf_text:
        raise ValueError("Could not extract text from this PDF (it might be a scanned image).")

    # Enforce rate & quota limits right before calling the API
    check_and_increment_limits()

    # Support both local env var and Streamlit Cloud Secrets
    api_key = os.environ.get("GROQ_API_KEY") or st.secrets.get("GROQ_API_KEY", "")
    client = Groq(api_key=api_key)

    safe_prompt = custom_prompt.strip()[:MAX_PROMPT_CHARS]
    extra_rules = (
        f"\nUser Custom Instructions (HIGHEST PRIORITY — follow these strictly):\n{safe_prompt}\n"
        if safe_prompt
        else ""
    )

    system_prompt = f"""
    You are a precision schedule parser. Convert the provided document text into a clean, actionable timetable.
    Output ONLY using this exact pipe-delimited format (no markdown code fences, no intro or outro text):

    TITLE: Short Schedule Title
    COLUMNS: Col1 | Col2 | Col3
    ROW: val1 | val2 | val3
    ROW: val1 | val2 | val3

    Rules:
    - Order columns from broadest grouping to specific action (e.g., Week | Dates | Subject | Topics).
    - Every ROW line MUST have the exact same number of '|' separated values as COLUMNS.
    - Never put '|' inside a cell value (use ';' to separate distinct sub-sections within a cell).
    - Keep consecutive rows belonging to the same Week/Day grouped together in order.
    {extra_rules}
    """

    models_to_try = ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]
    response = None
    last_err = None

    for model_name in models_to_try:
        try:
            response = client.chat.completions.create(
                model=model_name,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": f"Document content:\n\n{pdf_text[:18000]}"},
                ],
                reasoning_effort="low",
                max_tokens=3500,
                temperature=0.1,
            )
            break
        except Exception as e:
            last_err = e
            if "413" in str(e) or "rate_limit_exceeded" in str(e):
                continue
            raise

    if response is None:
        raise last_err

    raw_text = (response.choices[0].message.content or "").strip()

    suggested_name = "Daily Schedule"
    columns = ["Week", "Dates", "Subject", "Topics"]
    records = []

    for line in raw_text.splitlines():
        line = line.strip()
        if line.startswith("TITLE:"):
            suggested_name = line.replace("TITLE:", "", 1).strip() or suggested_name
        elif line.startswith("COLUMNS:"):
            cols = [c.strip() for c in line.replace("COLUMNS:", "", 1).split("|") if c.strip()]
            if cols:
                columns = cols
        elif line.startswith("ROW:"):
            vals = [format_multiline_cell(v.strip()) for v in line.replace("ROW:", "", 1).split("|")]
            padded = (vals + [""] * len(columns))[:len(columns)]
            record = {"Done": False}
            record.update(dict(zip(columns, padded)))
            records.append(record)

    if not records:
        raise ValueError("Could not parse rows from AI response. Try adjusting your prompt.")

    df = pd.DataFrame(records)
    df = collapse_repeated_groups(df)
    return df, suggested_name

# --- Isolated Per-User Table Storage (In Session State) ---
if "saved_tables" not in st.session_state:
    st.session_state["saved_tables"] = {}

saved_tables: dict[str, pd.DataFrame] = st.session_state["saved_tables"]
tab_titles = ["+ Create New"] + list(saved_tables.keys())
tabs = st.tabs(tab_titles)

# ==========================================
# TAB 1: CREATE NEW TABLE FROM PDF
# ==========================================
with tabs[0]:
    remaining = MAX_GENERATIONS_PER_SESSION - st.session_state.get("session_generations", 0)
    st.caption(f"Max {MAX_PDF_SIZE_MB:.0f} MB / {MAX_PDF_PAGES} pages • {remaining} generations left this session")

    custom_prompt = st.text_area(
        "Custom Prompt (Optional)",
        placeholder="e.g., Group by week number and subject (ICT, Maths, Physics)",
        max_chars=MAX_PROMPT_CHARS,
        height=80,
    )

    uploaded_pdf = st.file_uploader(
        "Drop a PDF to generate a timetable",
        type=["pdf"],
        label_visibility="collapsed"
    )

    if uploaded_pdf:
        pdf_bytes = uploaded_pdf.getvalue()
        st.session_state["current_pdf_bytes"] = pdf_bytes

        if st.session_state.get("last_uploaded_name") != uploaded_pdf.name:
            try:
                with st.spinner("Generating table..."):
                    df, suggested_name = parse_pdf_to_table(pdf_bytes, custom_prompt)
                    st.session_state["draft_df"] = df
                    st.session_state["draft_name"] = suggested_name
                    st.session_state["last_uploaded_name"] = uploaded_pdf.name
            except Exception as e:
                st.error(str(e))

    if "current_pdf_bytes" in st.session_state and "draft_df" in st.session_state:
        if st.button("Regenerate with Prompt", use_container_width=False):
            try:
                with st.spinner("Regenerating table..."):
                    df, suggested_name = parse_pdf_to_table(
                        st.session_state["current_pdf_bytes"], custom_prompt
                    )
                    st.session_state["draft_df"] = df
                    st.session_state["draft_name"] = suggested_name
                    st.rerun()
            except Exception as e:
                st.error(str(e))

    if "draft_df" in st.session_state:
        st.caption("Click any cell to edit, use the bottom row to add items, or check boxes off.")

        edited_draft = st.data_editor(
            st.session_state["draft_df"],
            column_config=build_column_config(st.session_state["draft_df"]),
            num_rows="dynamic",
            use_container_width=True,
            hide_index=True,
            row_height=58,
            key="draft_editor"
        )

        col1, col2 = st.columns([3, 1], vertical_alignment="bottom")
        with col1:
            table_name = st.text_input(
                "Table Name",
                value=st.session_state.get("draft_name", "Daily Schedule"),
                max_chars=40,
                placeholder="Enter schedule name..."
            ).strip() or "Untitled Schedule"
        with col2:
            if st.button("Save Table", type="primary", use_container_width=True):
                if len(saved_tables) >= MAX_SAVED_TABLES_PER_USER and table_name not in saved_tables:
                    st.error(f"Max {MAX_SAVED_TABLES_PER_USER} saved tabs allowed. Delete an old tab first.")
                else:
                    saved_tables[table_name] = edited_draft.copy()
                    for key in ["draft_df", "draft_name", "last_uploaded_name", "current_pdf_bytes"]:
                        st.session_state.pop(key, None)
                    st.rerun()

# ==========================================
# SAVED TIMETABLE TABS
# ==========================================
for idx, (name, df) in enumerate(list(saved_tables.items()), start=1):
    with tabs[idx]:
        updated_df = st.data_editor(
            df,
            column_config=build_column_config(df),
            num_rows="dynamic",
            use_container_width=True,
            hide_index=True,
            row_height=58,
            key=f"editor_{name}"
        )

        if not updated_df.equals(df):
            saved_tables[name] = updated_df.copy()
            st.rerun()

        c1, c2, c3 = st.columns([4, 1, 1])
        with c1:
            completed = int(updated_df["Done"].sum()) if "Done" in updated_df else 0
            total = len(updated_df)
            st.caption(f"{completed} of {total} completed")
        with c2:
            # Let users export their schedule locally as CSV since server storage is isolated
            csv_data = updated_df.to_csv(index=False).encode("utf-8")
            st.download_button(
                "Export CSV",
                data=csv_data,
                file_name=f"{name}.csv",
                mime="text/csv",
                key=f"dl_{name}",
                use_container_width=True
            )
        with c3:
            if st.button("Delete", key=f"del_{name}", use_container_width=True):
                del saved_tables[name]
                st.rerun()