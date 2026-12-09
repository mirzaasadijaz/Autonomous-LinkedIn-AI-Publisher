"""Streamlit demo: generate a draft and preview it. It cannot publish.

Approval and publishing happen through the reviewer CLI (cli.py).
"""
import os

import streamlit as st
from dotenv import load_dotenv

from agent import run_generation
from nodes import DemoBackend, GeminiTavilyBackend
from publisher.config import load_settings
from publisher.store import Store

load_dotenv()
settings = load_settings()
store = Store(settings.db_path)

st.set_page_config(page_title="AI Content Publisher", layout="centered")
st.title("AI Content Publisher: Human-in-the-Loop")
st.write("Agents research a topic, draft a post and fact-check it against the recorded "
         "sources. The workflow stops at human review; nothing is published from this page.")
(st.error if settings.live_publishing_enabled else st.success)(settings.mode_banner())

demo = st.checkbox("Use offline demo backend (no API keys)", value=os.getenv("DEMO_BACKEND") == "1")

if st.button("Generate draft for review", use_container_width=True):
    backend = DemoBackend() if demo else GeminiTavilyBackend(model=settings.gemini_model)
    with st.status("Agent workflow running...", expanded=True) as status:
        run_id = run_generation(backend, store, settings,
                                on_step=lambda step: [st.write(f"{k} done") for k in step])
        status.update(label="Stopped at human review", state="complete", expanded=False)

    run = store.get_run(run_id)
    st.markdown(f"**Run** `{run.id}`: **{run.status.value}**")
    st.markdown(f"**Topic:** {run.topic}")
    st.text_area("Draft preview (exact text)", run.draft, height=260, disabled=True)
    st.markdown("**Sources**")
    for s in run.sources:
        st.markdown(f"- [{s.title or s.url}]({s.url})")
    issues = run.unresolved_issues()
    if issues:
        st.warning("Unresolved issues:\n\n" + "\n".join(f"- {i}" for i in issues))
    st.info(f"Reviewer next step: `python cli.py show {run.id}`")
