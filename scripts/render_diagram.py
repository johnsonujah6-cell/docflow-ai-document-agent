"""Draw docs/diagram.spec.json as an Excalidraw diagram in the brand style.

Reuses the AI Authority Engine's diagram parts (layout -> Excalidraw in headless Edge -> PNG + QA)
without its research gate, which is for brand posts, not for portfolio diagrams of real builds.

Run from PowerShell inside ai-authority-engine/ (headless Edge does not start from Git Bash):
  & ".venv/Scripts/python.exe" "../n8n/doc-processing-agent/scripts/render_diagram.py" [name]
[name] picks docs/<name>.spec.json (default "diagram"; "diagram-plain" = the business version).
Edit docs/diagram.spec.json to change the boxes; the engine allows at most 9 boxes, labels of
up to 4 words and job lines of up to 6 words, and QA fails if text gets too small to read.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent              # n8n/doc-processing-agent
ENGINE = HERE.parent.parent / "ai-authority-engine" / "backend"
sys.path.insert(0, str(ENGINE))

from app.core.config import get_settings  # noqa: E402
from app.modules.brand.service import load_tokens  # noqa: E402
from app.modules.diagrams import engine  # noqa: E402
from app.modules.diagrams.layout import build  # noqa: E402
from app.modules.diagrams.service import parse_spec, qa  # noqa: E402
from app.modules.graphics.renderer import Browser, find_browser  # noqa: E402


def main() -> None:
    docs = HERE / "docs"
    name = sys.argv[1] if len(sys.argv) > 1 else "diagram"   # e.g. diagram-plain (business version)
    spec = parse_spec(json.loads((docs / f"{name}.spec.json").read_text(encoding="utf-8")))
    colors = load_tokens().color
    lay = build(spec, colors, handle=None)
    with Browser(find_browser(get_settings().browser_path)) as browser:
        scene = engine.to_scene(browser, lay.elements, colors["bg"])
        png = engine.to_png(browser, scene, lay.size, colors["bg"])
    result = qa(scene, lay, png)
    engine.save_text(docs / f"{name}.excalidraw", scene.excalidraw)
    (docs / f"{name}.png").write_bytes(png)
    print(f"{lay.size[0]}x{lay.size[1]} {lay.orientation}; QA {'PASSED' if result['passed'] else 'FAILED'}")
    for check in result["checks"]:
        print(f"  {'ok ' if check['passed'] else 'BAD'} {check['check']}: {check['detail']}")


if __name__ == "__main__":
    main()
