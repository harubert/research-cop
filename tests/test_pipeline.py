"""End-to-end run with a simulated model (no API calls): ingest -> review -> verify -> report."""
import json

from researchcop import config, ingest, llm, report, review

ARTICLE = """Eine kleine Studie

Befragt wurden 41 Lehrpersonen. Davon gaben 17 Personen an, digitale Medien täglich zu nutzen, das sind 47 %.

Die Ergebnisse zeigen, dass digitale Medien die Motivation erhöhen.

Literatur
Muster, A. (2020). Digitale Medien im Unterricht. Zeitschrift für Beispiele, 3, 1-10.
"""


def fake_structured(model, system, content, schema, **kw):
    if "verdict" in schema["properties"]:
        return ({"verdict": "confirmed", "corrected_severity": 0, "explanation": "17/41 = 41,5 %.", "calc": []},
                {"model": "fake", "request_id": None, "usage": {"input_tokens": 10, "output_tokens": 5}})
    data = {
        "article": {"title": "Eine kleine Studie", "authors": "N. N.", "venue": "Test", "year": "2026", "type": "empirical",
                    "design": "Befragung, n = 41", "profile": "Test.", "verdict": "Test.", "checked_count": 3,
                    "ok": [], "strengths": [], "limits": []},
        "findings": [
            {"id": "B1", "k": "K2", "s": 2, "c": "high", "page_pdf": 1, "page_print": "", "anchor": "das sind 47 %",
             "quote": "das sind 47 %", "problem": "17 von 41 sind 41,5 %, nicht 47 %.", "reported": "47 %", "expected": "41,5 %",
             "calc": ["17 / 41 = 0,4146"], "compare_page": 0, "compare_anchor": "", "compare_label": "", "evidence": "Nachgerechnet."},
            {"id": "B2", "k": "K4", "s": 1, "c": "medium", "page_pdf": 1, "page_print": "", "anchor": "", "quote": "erhöhen",
             "problem": "Kausale Sprache bei Querschnitt.", "reported": "", "expected": "", "calc": [], "compare_page": 0,
             "compare_anchor": "", "compare_label": "", "evidence": "Design."},
        ],
    }
    return data, {"model": "fake", "request_id": None, "usage": {"input_tokens": 100, "output_tokens": 50}}


def test_end_to_end(tmp_path, monkeypatch):
    (tmp_path / "input").mkdir()
    (tmp_path / "input" / "studie.md").write_text(ARTICLE, encoding="utf-8")
    (tmp_path / "input" / "manifest.csv").write_text("source,group,label\nstudie.md,Demo,Kleine Studie\n", encoding="utf-8")
    monkeypatch.setattr(llm, "structured", fake_structured)
    cfg = config.load(root=str(tmp_path), overrides={"models": {"backend": "api"}})
    metas = ingest.ingest(cfg, log=lambda *_: None)
    assert len(metas) == 1 and metas[0]["group"] == "Demo"
    review.run_review(cfg, metas[0])
    review.run_verify(cfg, metas[0])
    verify = json.loads((tmp_path / "output" / "results" / metas[0]["id"] / "verify.json").read_text(encoding="utf-8"))
    assert list(verify) == ["B1"]                       # only severity >= 2 is re-checked
    data = report.collect(cfg, crops=False, log=lambda *_: None)
    doc = data["docs"][0]
    assert doc["metrics"]["s2"] == 1 and doc["metrics"]["confirmed"] == 1
    out = report.write(cfg, data)
    html = out.read_text(encoding="utf-8")
    assert "Eine kleine Studie" in html and "/*__DATA__*/null" not in html


# ---------- backend "claude-code": simulated `claude -p` processes ----------
class FakeCLI:
    """Stands in for subprocess.run: answers like `claude -p --output-format json --json-schema ...`."""
    def __init__(self):
        self.calls = []

    def __call__(self, cmd, input=None, cwd=None, env=None, **kw):
        import subprocess
        self.calls.append({"cmd": cmd, "prompt": input, "cwd": cwd, "env": env})
        schema = json.loads(cmd[cmd.index("--json-schema") + 1])
        data, _ = fake_structured(None, None, None, schema)
        out = {"type": "result", "subtype": "success", "is_error": False, "structured_output": data,
               "session_id": f"sess-{len(self.calls)}", "total_cost_usd": 0.01,
               "usage": {"input_tokens": 10, "output_tokens": 5}, "modelUsage": {"claude-opus-5-5": {}}}
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(out), stderr="")


def test_end_to_end_claude_code(tmp_path, monkeypatch):
    from researchcop import claude_code
    (tmp_path / "input").mkdir()
    (tmp_path / "input" / "studie.md").write_text(ARTICLE, encoding="utf-8")
    fake = FakeCLI()
    monkeypatch.setattr(claude_code, "find_cli", lambda configured="": "claude")
    monkeypatch.setattr(claude_code.subprocess, "run", fake)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-be-used")
    cfg = config.load(root=str(tmp_path))
    assert cfg["models"]["backend"] == "claude-code"          # default
    meta = ingest.ingest(cfg, log=lambda *_: None)[0]
    review.run_review(cfg, meta, "first")
    review.run_review(cfg, meta, "second")
    review.run_verify(cfg, meta)
    rdir = tmp_path / "output" / "results" / meta["id"]
    first = json.loads((rdir / "review.json").read_text(encoding="utf-8"))
    assert first["run"]["backend"] == "claude-code" and first["run"]["request_id"] == "sess-1"
    assert len(fake.calls) == 3                                  # first, blind second, one verification: separate processes
    second_prompt = fake.calls[1]["prompt"]
    assert "review.json" not in second_prompt and "B1" not in second_prompt   # the second review is blind
    assert "FINDING TO VERIFY" in fake.calls[2]["prompt"]
    for c in fake.calls:
        assert "ANTHROPIC_API_KEY" not in c["env"]               # subscription login, never API billing
        assert "--json-schema" in c["cmd"] and "-p" in c["cmd"]
        assert c["cwd"] == str(tmp_path / "output" / "docs" / meta["id"])
    data = report.collect(cfg, crops=False, log=lambda *_: None)
    assert data["docs"][0]["metrics"]["confirmed"] == 1


def test_references_fallback_without_model(tmp_path, monkeypatch):
    from researchcop import claude_code
    (tmp_path / "input").mkdir()
    (tmp_path / "input" / "studie.md").write_text(ARTICLE, encoding="utf-8")

    def no_cli(configured=""):
        raise claude_code.ClaudeCodeError("Claude Code CLI not found")
    monkeypatch.setattr(claude_code, "find_cli", no_cli)
    cfg = config.load(root=str(tmp_path))
    meta = ingest.ingest(cfg, log=lambda *_: None)[0]
    refs = json.loads(review.run_references(cfg, meta, log=lambda *_: None).read_text(encoding="utf-8"))
    assert refs["run"]["backend"] == "python"
    assert refs["references"][0]["authors"].startswith("Muster") and refs["references"][0]["year"] == "2020"
