import os
import re
from io import BytesIO
from pathlib import Path
import pandas as pd
import streamlit as st
from pypdf import PdfReader
from groq import Groq

# --- Setup & Storage ---
SAVE_DIR = Path("saved_tables")
SAVE_DIR.mkdir(exist_ok=True)

st.set_page_config(page_title="Slate", layout="wide")

st.markdown("""
    <style>
        .block-container { padding-top: 2rem; padding-bottom: 2rem; max-width: 1100px; }
        #MainMenu, footer, header { visibility: hidden; }
        div[data-testid="stDataEditor"] { border: 1px solid #30363D; border-radius: 8px; }
    </style>
""", unsafe_allow_html=True)

# --- Helper Functions ---
def extract_text_from_pdf(pdf_bytes: bytes) -> str:
    reader = PdfReader(BytesIO(pdf_bytes))
    pages = [page.extract_text() or "" for page in reader.pages]
    return "\n".join(pages).strip()

def parse_pdf_to_table(pdf_bytes: bytes, custom_prompt: str = "") -> tuple[pd.DataFrame, str]:
    pdf_text = extract_text_from_pdf(pdf_bytes)
    if not pdf_text:
        raise ValueError("Could not extract text from this PDF (it might be a scanned image).")

    client = Groq(api_key=os.environ.get("GROQ_API_KEY"))

    extra_rules = (
        f"\nUser Custom Instructions (HIGHEST PRIORITY — follow these strictly):\n{custom_prompt.strip()}\n"
        if custom_prompt.strip()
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
    - Choose 2 to 5 logical column headers best suited for the document (unless the user specifies exact columns).
    - Every ROW line MUST have the exact same number of '|' separated values as COLUMNS.
    - Never put '|' inside a cell value (use '/' or '-' instead).
    - Keep cell text concise and actionable so every item in the document is included.
    {extra_rules}
    """

    response = client.chat.completions.create(
        model="openai/gpt-oss-120b",
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"Document content:\n\n{pdf_text[:30000]}"},
        ],
        reasoning_effort="low",
        max_tokens=16384,
        temperature=0.1,
    )

    raw_text = (response.choices[0].message.content or "").strip()

    suggested_name = "Daily Schedule"
    columns = ["Week", "Day", "Subject", "Task"]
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
            vals = [v.strip() for v in line.replace("ROW:", "", 1).split("|")]
            padded = (vals + [""] * len(columns))[:len(columns)]
            record = {"Done": False}
            record.update(dict(zip(columns, padded)))
            records.append(record)

    if not records:
        raise ValueError("Could not parse rows from AI response. Try adjusting your prompt.")

    return pd.DataFrame(records), suggested_name

def sanitize_filename(name: str) -> str:
    clean = re.sub(r'[^\w\s-]', '', name).strip()
    return clean or "Untitled_Schedule"

def save_table(name: str, df: pd.DataFrame):
    filename = sanitize_filename(name)
    filepath = SAVE_DIR / f"{filename}.json"
    df.to_json(filepath, orient="records", indent=2)

def load_all_saved_tables() -> dict[str, pd.DataFrame]:
    tables = {}
    for file in sorted(SAVE_DIR.glob("*.json")):
        try:
            df = pd.read_json(file, orient="records")
            if "Done" in df.columns:
                df["Done"] = df["Done"].astype(bool)
            tables[file.stem] = df
        except Exception:
            pass
    return tables

def delete_table(name: str):
    filepath = SAVE_DIR / f"{name}.json"
    if filepath.exists():
        filepath.unlink()

# --- Main App UI ---
saved_tables = load_all_saved_tables()
tab_titles = ["+ Create New"] + list(saved_tables.keys())
tabs = st.tabs(tab_titles)

# ==========================================
# TAB 1: CREATE NEW TABLE FROM PDF
# ==========================================
with tabs[0]:
    custom_prompt = st.text_area(
        "Custom Prompt (Optional)",
        placeholder="e.g., Group each by day, week number, and divide into 3 subjects: ICT, MATHS, and PHYSICS",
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
            with st.spinner("Generating table..."):
                df, suggested_name = parse_pdf_to_table(pdf_bytes, custom_prompt)
                st.session_state["draft_df"] = df
                st.session_state["draft_name"] = suggested_name
                st.session_state["last_uploaded_name"] = uploaded_pdf.name

    if "current_pdf_bytes" in st.session_state and "draft_df" in st.session_state:
        if st.button("Regenerate with Prompt", use_container_width=False):
            with st.spinner("Regenerating table..."):
                df, suggested_name = parse_pdf_to_table(
                    st.session_state["current_pdf_bytes"], custom_prompt
                )
                st.session_state["draft_df"] = df
                st.session_state["draft_name"] = suggested_name
                st.rerun()

    if "draft_df" in st.session_state:
        st.caption("Click any cell to edit, use the bottom row to add items, or check boxes off.")

        edited_draft = st.data_editor(
            st.session_state["draft_df"],
            column_config={
                "Done": st.column_config.CheckboxColumn("✓", default=False, width="small")
            },
            num_rows="dynamic",
            use_container_width=True,
            hide_index=True,
            key="draft_editor"
        )

        col1, col2 = st.columns([3, 1], vertical_alignment="bottom")
        with col1:
            table_name = st.text_input(
                "Table Name",
                value=st.session_state.get("draft_name", "Daily Schedule"),
                placeholder="Enter schedule name..."
            )
        with col2:
            if st.button("Save Table", type="primary", use_container_width=True):
                save_table(table_name, edited_draft)
                for key in ["draft_df", "draft_name", "last_uploaded_name", "current_pdf_bytes"]:
                    st.session_state.pop(key, None)
                st.rerun()

# ==========================================
# SAVED TIMETABLE TABS
# ==========================================
for idx, (name, df) in enumerate(saved_tables.items(), start=1):
    with tabs[idx]:
        updated_df = st.data_editor(
            df,
            column_config={
                "Done": st.column_config.CheckboxColumn("✓", default=False, width="small")
            },
            num_rows="dynamic",
            use_container_width=True,
            hide_index=True,
            key=f"editor_{name}"
        )

        if not updated_df.equals(df):
            save_table(name, updated_df)
            st.rerun()

        c1, c2, c3 = st.columns([4, 1, 1])
        with c1:
            completed = int(updated_df["Done"].sum()) if "Done" in updated_df else 0
            total = len(updated_df)
            st.caption(f"{completed} of {total} completed")
        with c3:
            if st.button("Delete", key=f"del_{name}", use_container_width=True):
                delete_table(name)
                st.rerun()