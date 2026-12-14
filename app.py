import re
from pathlib import Path
import pandas as pd
import streamlit as st
from pydantic import BaseModel
from google import genai
from google.genai import types

# --- Setup & Storage ---
SAVE_DIR = Path("saved_tables")
SAVE_DIR.mkdir(exist_ok=True)

st.set_page_config(page_title="Timetable", layout="wide")

# Minimalist dark CSS tweaks
st.markdown("""
    <style>
        .block-container { padding-top: 2rem; padding-bottom: 2rem; max-width: 1100px; }
        #MainMenu, footer, header { visibility: hidden; }
        div[data-testid="stDataEditor"] { border: 1px solid #30363D; border-radius: 8px; }
    </style>
""", unsafe_allow_html=True)

# --- AI Schema ---
class TableRow(BaseModel):
    done: bool = False
    cells: list[str]

class GeneratedTimetable(BaseModel):
    suggested_name: str
    columns: list[str]
    rows: list[TableRow]

# --- Helper Functions ---
def parse_pdf_to_table(pdf_bytes: bytes) -> tuple[pd.DataFrame, str]:
    client = genai.Client()
    prompt = (
        "Analyze this PDF and extract an actionable daily schedule or timetable. "
        "Decide the best 2 to 4 column headers for this specific content (for example: "
        "['Time', 'Activity', 'Notes'] or ['Day', 'Task', 'Priority']). "
        "Break items into clear, individual rows. Every row's 'cells' list MUST have the "
        "exact same length and order as 'columns'. Set 'done' to false for all items."
    )
    response = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=[
            types.Part.from_bytes(data=pdf_bytes, mime_type="application/pdf"),
            prompt,
        ],
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=GeneratedTimetable,
        ),
    )
    data: GeneratedTimetable = response.parsed

    records = []
    for row in data.rows:
        padded = (row.cells + [""] * len(data.columns))[:len(data.columns)]
        record = {"Done": row.done}
        record.update(dict(zip(data.columns, padded)))
        records.append(record)

    df = pd.DataFrame(records)
    return df, data.suggested_name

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
    uploaded_pdf = st.file_uploader(
        "Drop a PDF to generate a timetable",
        type=["pdf"],
        label_visibility="collapsed"
    )

    if uploaded_pdf:
        if st.session_state.get("last_uploaded_name") != uploaded_pdf.name:
            with st.spinner("Building timetable..."):
                df, suggested_name = parse_pdf_to_table(uploaded_pdf.read())
                st.session_state["draft_df"] = df
                st.session_state["draft_name"] = suggested_name
                st.session_state["last_uploaded_name"] = uploaded_pdf.name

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
                del st.session_state["draft_df"]
                del st.session_state["last_uploaded_name"]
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