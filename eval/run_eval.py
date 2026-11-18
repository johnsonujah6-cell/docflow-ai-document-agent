"""Evaluation harness: measure DocFlow against the golden set.

    uv run python eval/run_eval.py live                     # real Gemini calls, answers recorded
    uv run python eval/run_eval.py live --resume RUN_DIR    # continue a run (skips finished documents)
    uv run python eval/run_eval.py replay RUN_DIR           # re-score recorded answers, ZERO API calls
    uv run python eval/run_eval.py score RUN_DIR            # just rebuild the report of a run

RUN_DIR is a folder under data/eval_runs/ (or an older data/live_runs/<timestamp> folder).
Each run gets a fresh, private database, so earlier runs and your real data/docflow.db
never affect the scores (duplicate detection starts from zero, in file-name order).

Output: data/eval_runs/<run>/report.md + summary.json, and a copy of the report in
eval/reports/. Typical loop: run "live" once, then change a rule or threshold and run
"replay" to see the effect in seconds without spending quota.
"""

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

from docflow.config import get_settings
from docflow.evaluation import load_golden, render_markdown, score_document, summarize
from docflow.llm import GeminiClient
from docflow.logging_setup import configure_logging
from docflow.pipeline import Pipeline
from docflow.prompts import PROMPT_VERSION
from docflow.replay import RecordingClient, ReplayClient, calls_from_legacy_record
from docflow.schemas import ProcessingResult, Status
from docflow.store import Store

ROOT = Path(__file__).resolve().parent.parent
GOLDEN_DIRS = (ROOT / "samples", ROOT / "eval" / "golden")
RUNS_DIR = ROOT / "data" / "eval_runs"
REPORTS_DIR = ROOT / "eval" / "reports"


def new_run_dir(suffix: str = "") -> Path:
    run = RUNS_DIR / (datetime.now().strftime("%Y%m%d-%H%M%S") + suffix)
    for sub in ("raw", "results"):
        (run / sub).mkdir(parents=True, exist_ok=True)
    return run


def pipeline_for(run: Path, client) -> Pipeline:
    settings = get_settings().model_copy(update={"data_dir": run / "store"})
    return Pipeline(store=Store(settings.data_dir), client=client, settings=settings)


def load_recording(source: Path, name: str) -> list[dict] | None:
    """Recorded Gemini answers for one document, from an eval run or a legacy live run."""
    new_style = source / "raw" / f"{name}.json"
    if new_style.exists():
        return json.loads(new_style.read_text(encoding="utf-8"))["calls"]
    legacy = source / f"{name}.json"
    if legacy.exists():
        return calls_from_legacy_record(json.loads(legacy.read_text(encoding="utf-8")))
    return None


def save(run: Path, name: str, result: ProcessingResult, calls: list[dict] | None, mode: str) -> None:
    (run / "results" / f"{name}.json").write_text(result.model_dump_json(indent=2), encoding="utf-8")
    if calls is not None:
        (run / "raw" / f"{name}.json").write_text(
            json.dumps({"prompt_version": PROMPT_VERSION, "mode": mode, "calls": calls}, indent=2, ensure_ascii=False),
            encoding="utf-8")


def run_live(run: Path, only: list[str] | None = None) -> None:
    golden = load_golden(*GOLDEN_DIRS)
    if only:
        golden = [d for d in golden if d.name in only]
    real_client = GeminiClient(get_settings())
    store_pipeline = pipeline_for(run, None)
    for n, doc in enumerate(golden, start=1):
        done = run / "results" / f"{doc.name}.json"
        if done.exists() and ProcessingResult.model_validate_json(done.read_text(encoding="utf-8")).status != Status.ERROR:
            print(f"[{n}/{len(golden)}] {doc.name}: already done, skipped")
            continue
        recorder = RecordingClient(real_client)
        pipeline = Pipeline(store=store_pipeline.store, client=recorder, settings=store_pipeline.settings)
        print(f"[{n}/{len(golden)}] {doc.name} ...", end=" ", flush=True)
        result = pipeline.process_file(doc.path)
        save(run, doc.name, result, recorder.calls, "live")
        print(f"{result.status} ({(result.processing_ms or 0) / 1000:.0f} s)")
    store_pipeline.store.close()


def run_replay(source: Path, run: Path) -> None:
    golden = load_golden(*GOLDEN_DIRS)
    base = pipeline_for(run, None)
    for doc in golden:
        calls = load_recording(source, doc.name)
        pipeline = Pipeline(store=base.store, client=ReplayClient(calls or []), settings=base.settings)
        result = pipeline.process_file(doc.path)
        save(run, doc.name, result, calls, f"replay of {source.name}")
    base.store.close()


def score(run: Path, title: str) -> Path:
    golden = load_golden(*GOLDEN_DIRS)
    scores = []
    for doc in golden:
        path = run / "results" / f"{doc.name}.json"
        if not path.exists():
            print(f"  (no result for {doc.name}; not in this run)")
            continue
        scores.append(score_document(doc, ProcessingResult.model_validate_json(path.read_text(encoding="utf-8"))))
    summary = summarize(scores)
    settings = get_settings()
    meta = {"Run": run.name, "Prompt version": PROMPT_VERSION, "Generated": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "Settings": f"field threshold {settings.field_confidence_threshold}, classify threshold "
                        f"{settings.classify_confidence_threshold}, date order {settings.date_order or 'ask'}"}
    report = render_markdown(scores, summary, title, meta)
    (run / "report.md").write_text(report, encoding="utf-8")
    (run / "summary.json").write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    copy = REPORTS_DIR / f"{run.name}.md"
    copy.write_text(report, encoding="utf-8")

    print(f"\nfield accuracy {summary['field_accuracy'] or 0:.1%} | precision {summary['precision'] or 0:.1%} | "
          f"recall {summary['recall'] or 0:.1%} | routing {summary['routing_accuracy'] or 0:.1%} | "
          f"unsafe auto-approvals {len(summary['unsafe_auto_approvals'])} | not scored {len(summary['errors'])}")
    print(f"report: {copy.relative_to(ROOT)}")
    return copy


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description="DocFlow evaluation harness")
    p.add_argument("--verbose", action="store_true", help="show pipeline logs")
    sub = p.add_subparsers(dest="mode", required=True)
    live = sub.add_parser("live", help="process the golden set with real Gemini calls")
    live.add_argument("--resume", type=Path, help="continue this run folder")
    live.add_argument("--only", nargs="+", metavar="NAME",
                      help="process only these golden documents (e.g. after changing one document type)")
    replay = sub.add_parser("replay", help="re-run recorded answers through the current rules (no API calls)")
    replay.add_argument("source", type=Path)
    sc = sub.add_parser("score", help="rebuild the report of a run")
    sc.add_argument("run", type=Path)
    args = p.parse_args(argv)
    configure_logging("INFO" if args.verbose else "ERROR", "text")

    if args.mode == "live":
        run = args.resume or new_run_dir()
        run_live(run, args.only)
        score(run, "DocFlow evaluation (live)")
    elif args.mode == "replay":
        if not args.source.is_dir():
            print(f"No such run folder: {args.source}", file=sys.stderr)
            return 1
        run = new_run_dir("-replay")
        run_replay(args.source, run)
        score(run, f"DocFlow evaluation (replay of {args.source.name})")
    else:
        score(args.run, "DocFlow evaluation")
    return 0


if __name__ == "__main__":
    sys.exit(main())
