"""
Deterministic Runlingo HTML builder.

Injects data/gold/studio_bundle.json and assets/sfx_wavs.json into
exports/runlingo_template.html and writes:
  - desktop/dist/parva_runalyze_studio.html   (served by Desktop App)
  - artifact copy (if running inside this Antigravity workspace)
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import os

STUDIO = Path(__file__).resolve().parent.parent
TEMPLATE = STUDIO / "exports" / "runlingo_template.html"
BUNDLE = STUDIO / "data" / "gold" / "studio_bundle.json"
SFX = STUDIO / "assets" / "sfx_wavs.json"
DIST_OUT = STUDIO / "desktop" / "dist" / "parva_runalyze_studio.html"
_ART_ENV = os.getenv("RUNLINGO_ARTIFACT_OUT", "").strip()
ARTIFACT_OUT = Path(_ART_ENV) if _ART_ENV else None


def rebuild(also_artifact: bool = True) -> Path:
    if not TEMPLATE.is_file():
        raise FileNotFoundError(f"Missing template: {TEMPLATE}")
    if not BUNDLE.is_file():
        raise FileNotFoundError(f"Missing bundle: {BUNDLE}")
    if not SFX.is_file():
        raise FileNotFoundError(f"Missing audio pack: {SFX}")

    tpl = TEMPLATE.read_text(encoding="utf-8")
    bundle_json = BUNDLE.read_text(encoding="utf-8")
    sfx_json = SFX.read_text(encoding="utf-8")

    # Sanity-check valid JSON before injecting
    b_obj = json.loads(bundle_json)
    json.loads(sfx_json)

    # Prevent accidental </script> breakout inside user notes/titles
    safe_bundle = bundle_json.replace("</script>", "<\\/script>")
    safe_sfx = sfx_json.replace("</script>", "<\\/script>")

    if "__STUDIO_DATA__" not in tpl or "__SFX_WAVS__" not in tpl:
        raise ValueError("Template missing __STUDIO_DATA__ or __SFX_WAVS__ placeholders.")

    html = tpl.replace("__STUDIO_DATA__", safe_bundle, 1).replace("__SFX_WAVS__", safe_sfx, 1)

    DIST_OUT.parent.mkdir(parents=True, exist_ok=True)
    DIST_OUT.write_text(html, encoding="utf-8")
    kb = DIST_OUT.stat().st_size / 1024
    thru = (b_obj.get("sync") or {}).get("last_data_date", "?")
    print(f"[OK] Built {DIST_OUT} ({kb:.1f} KB | data thru {thru})")

    if also_artifact and ARTIFACT_OUT is not None and ARTIFACT_OUT.parent.is_dir():
        ARTIFACT_OUT.write_text(html, encoding="utf-8")
        print(f"[OK] Updated artifact {ARTIFACT_OUT} ({ARTIFACT_OUT.stat().st_size / 1024:.1f} KB)")

    return DIST_OUT


if __name__ == "__main__":
    rebuild(also_artifact=("--no-artifact" not in sys.argv))
