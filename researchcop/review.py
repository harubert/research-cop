"""The three model roles: review (first / blind second), verification of findings, reference extraction.

Two backends run the same prompts and schemas:
- "claude-code" (default): a headless Claude Code process per call, using the Claude Code login (subscription).
- "api": the Anthropic Messages API (API key, billed per token).
"""
from __future__ import annotations

import datetime as dt
import json
from importlib import resources
from pathlib import Path

from . import RUBRIC_VERSION, __version__, claude_code, llm, schema


def prompt(name: str) -> str:
    return resources.files("researchcop").joinpath(f"prompts/{name}.md").read_text(encoding="utf-8")


def doc_dir(cfg, doc_id: str) -> Path:
    return cfg.out / "docs" / doc_id


def result_dir(cfg, doc_id: str) -> Path:
    d = cfg.out / "results" / doc_id
    d.mkdir(parents=True, exist_ok=True)
    return d


def backend(cfg) -> str:
    return cfg["models"].get("backend", "claude-code")


def page_numbered_text(cfg, meta: dict) -> str:
    pdir = doc_dir(cfg, meta["id"]) / "pages"
    parts = []
    for i in range(1, meta["n_pages"] + 1):
        t = (pdir / f"p{i:03d}.txt").read_text(encoding="utf-8")
        parts.append(f"=== PAGE {i} ===\n{t}")
    return "\n\n".join(parts)


def _content(cfg, meta: dict, extra_text: str = "", with_pdf: bool = True) -> list[dict]:
    """API backend: the document travels inside the request."""
    blocks = []
    pdf = doc_dir(cfg, meta["id"]) / "source.pdf"
    if with_pdf and meta["kind"] == "pdf" and meta["n_pages"] <= cfg["review"]["max_pdf_pages"]:
        blocks.append(llm.pdf_block(pdf))
    src = f"Source: {meta['source']} ({meta['kind']}, {meta['n_pages']} pages)"
    blocks.append({"type": "text", "text": f"{src}\n\n{page_numbered_text(cfg, meta)}"})
    if extra_text:
        blocks.append({"type": "text", "text": extra_text})
    return blocks


def _file_prompt(cfg, meta: dict, extra_text: str = "", with_pdf: bool = True) -> str:
    """Claude Code backend: the model reads the document from disk with its own tools."""
    d = doc_dir(cfg, meta["id"])
    lines = [f"Source: {meta['source']} ({meta['kind']}, {meta['n_pages']} pages).",
             "In this run the document is not attached to the message. Read it from these files:",
             f"- Page texts: {d / 'pages'}/p001.txt … p{meta['n_pages']:03d}.txt. The number in the file name is the page "
             "number (`=== PAGE n ===` / page_pdf). Read all of them before you start; copy anchors from them."]
    if with_pdf and meta["kind"] == "pdf":
        lines.append(f"- Original PDF: {d / 'source.pdf'} (use the Read tool with the `pages` parameter to look at tables and figures).")
    lines += ["Wherever the instructions mention the code execution tool, recompute with local Python instead "
              "(shell tool, `python -c` or `py -c`). Do not open files outside this document folder.",
              "Return only the JSON object required by the output schema."]
    if extra_text:
        lines += ["", extra_text]
    return "\n".join(lines)


def _call(cfg, model_key: str, system: str, meta: dict, schema_: dict, *, extra: str = "", with_pdf: bool = True,
          effort: str | None = None, max_tokens: int = 64000, web_search: bool = False) -> tuple[dict, dict]:
    effort = effort or cfg["models"]["effort"]
    model = cfg["models"][model_key]
    if backend(cfg) == "api":
        tools = llm.tools_for(cfg["review"]["code_execution"] and model_key != "references", web_search)
        data, m = llm.structured(model, system, _content(cfg, meta, extra, with_pdf), schema_,
                                 tools=tools, effort=effort, max_tokens=max_tokens)
        m["backend"] = "api"
        return data, m
    d = doc_dir(cfg, meta["id"])
    return claude_code.structured(cfg, model, system, _file_prompt(cfg, meta, extra, with_pdf), schema_,
                                  cwd=d, add_dirs=[str(d)], effort=effort, web_search=web_search)


def _stamp(meta_llm: dict, role: str) -> dict:
    stamp = {"role": role, "model": meta_llm["model"], "request_id": meta_llm["request_id"],
             "usage": meta_llm["usage"], "backend": meta_llm.get("backend", "api"), "tool_version": __version__,
             "rubric_version": RUBRIC_VERSION, "date": dt.datetime.now().isoformat(timespec="seconds")}
    if meta_llm.get("api_equivalent_usd") is not None:
        stamp["api_equivalent_usd"] = meta_llm["api_equivalent_usd"]
    return stamp


def run_review(cfg, meta: dict, role: str = "first", force: bool = False) -> Path:
    """role 'second' is blind: a separate call that never sees the first review."""
    out = result_dir(cfg, meta["id"]) / ("review.json" if role == "first" else "second.json")
    if out.exists() and not force:
        return out
    system = prompt("rubric") + "\n\n" + prompt("review").replace("{language}", cfg["review"]["language"])
    data, m = _call(cfg, "review", system, meta, schema.REVIEW, web_search=cfg["review"]["web_search"])
    data["run"] = _stamp(m, role)
    out.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    return out


def run_verify(cfg, meta: dict, force: bool = False) -> Path | None:
    """Each finding is re-checked in its own call against the original."""
    rdir = result_dir(cfg, meta["id"])
    review_file = rdir / "review.json"
    if not review_file.exists():
        return None
    out = rdir / "verify.json"
    done = json.loads(out.read_text(encoding="utf-8")) if out.exists() and not force else {}
    findings = json.loads(review_file.read_text(encoding="utf-8"))["findings"]
    todo = [f for f in findings if f["s"] >= cfg["review"]["verify_min_severity"] and f["id"] not in done]
    if not todo:
        return out
    system = prompt("verify").replace("{language}", cfg["review"]["language"])
    for f in todo:
        finding = {k: f[k] for k in ("k", "s", "page_pdf", "quote", "problem", "reported", "expected", "calc", "evidence")}
        extra = "FINDING TO VERIFY:\n" + json.dumps(finding, ensure_ascii=False, indent=1)
        data, m = _call(cfg, "verify", system, meta, schema.VERIFY, extra=extra, max_tokens=32000)
        data["run"] = _stamp(m, "verify")
        done[f["id"]] = data
        out.write_text(json.dumps(done, ensure_ascii=False, indent=1), encoding="utf-8")  # save after each one
    return out


def run_references(cfg, meta: dict, force: bool = False, log=print) -> Path:
    """Reference list via the model; if no model is available, a heuristic extraction from the page texts."""
    out = result_dir(cfg, meta["id"]) / "references.json"
    if out.exists() and not force:
        return out
    try:
        data, m = _call(cfg, "references", prompt("references"), meta, schema.REFERENCES,
                        with_pdf=False, effort="low", max_tokens=32000)
        data["run"] = _stamp(m, "references")
    except Exception as e:
        from . import refparse
        log(f"  ! {meta['id']}: model extraction of references failed ({str(e)[:120]}); using heuristic parser")
        pdir = doc_dir(cfg, meta["id"]) / "pages"
        pages = [(pdir / f"p{i:03d}.txt").read_text(encoding="utf-8") for i in range(1, meta["n_pages"] + 1)]
        data = {"references": refparse.extract(pages),
                "run": {"role": "references", "model": "heuristic (no model)", "backend": "python",
                        "tool_version": __version__, "date": dt.datetime.now().isoformat(timespec="seconds")}}
    out.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    return out
