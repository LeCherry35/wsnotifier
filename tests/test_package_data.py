from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).parents[1]


def test_dedupe_resources_load_from_installed_package(tmp_path):
    target = tmp_path / "installed"
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--quiet",
            "--no-deps",
            "--no-build-isolation",
            "--target",
            str(target),
            str(ROOT),
        ],
        check=True,
        cwd=tmp_path,
    )
    script = f"""
import json
import sys
sys.path.insert(0, {str(target)!r})
from importlib.resources import files
root = files('wsnotifier.agents')
prompt = root.joinpath('dedupe/prompt.md').read_text(encoding='utf-8')
schema = json.loads(root.joinpath('dedupe/schema.json').read_text(encoding='utf-8'))
assert 'Wakesurf dedupe' in prompt
assert schema['title'] == 'Wakesurf dedupe output'
"""
    subprocess.run([sys.executable, "-I", "-c", script], check=True, cwd=tmp_path)


def test_package_and_legacy_schema_are_identical():
    package = ROOT / "wsnotifier" / "agents" / "dedupe" / "schema.json"
    legacy = ROOT / ".claude" / "skills" / "wakesurf-dedupe" / "reference" / "schema.json"
    assert json.loads(package.read_text(encoding="utf-8")) == json.loads(legacy.read_text(encoding="utf-8"))
    assert package.read_bytes() == legacy.read_bytes()
