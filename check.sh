#!/bin/bash
# Pre-release check — run before tagging any version.
# Fails with non-zero exit code if any test fails.
set -e
cd "$(dirname "$0")"

echo "=== Smoke tests ==="
python3 test_smoke.py

echo ""
echo "=== Integration tests ==="
python3 test_integration.py

echo ""
echo "=== Release acceptance ==="
python3 test_v215.py

echo ""
echo "=== Delivery process and retry tests ==="
python3 test_delivery.py

echo ""
echo "=== OpenClaw runtime packaging ==="
python3 test_openclaw_runtime.py

echo ""
echo "=== JS syntax ==="
node -c src/index.js

echo ""
echo "=== Version sync ==="
PY_VER=$(python3 -c "from plan_tracker import __version__; print(__version__)")
JSON_VER=$(python3 -c "import json; print(json.load(open('package.json'))['version'])")
PLUGIN_VER=$(python3 -c "import json; print(json.load(open('openclaw.plugin.json'))['version'])")
TOML_VER=$(grep 'version =' pyproject.toml | head -1 | sed 's/.*"\(.*\)".*/\1/')
echo "  __init__.py:       $PY_VER"
echo "  package.json:      $JSON_VER"
echo "  openclaw.plugin:   $PLUGIN_VER"
echo "  pyproject.toml:    $TOML_VER"
[ "$PY_VER" = "$JSON_VER" ] && [ "$JSON_VER" = "$PLUGIN_VER" ] && [ "$PLUGIN_VER" = "$TOML_VER" ] || {
    echo "ERROR: version mismatch"
    exit 1
}

echo ""

# Verify permissions in an isolated data directory.
DATA_PERMS=$(python3 - <<'PY_CHECK'
from pathlib import Path
from tempfile import TemporaryDirectory
from plan_tracker import storage
with TemporaryDirectory(prefix="pt-check-perms-") as temporary:
    storage.DATA_DIR = Path(temporary) / "data"
    storage._ensure_data_dir()
    print(f"{storage.DATA_DIR.stat().st_mode & 0o777:o}")
PY_CHECK
)
echo "  data/ permissions: $DATA_PERMS"
[ "$DATA_PERMS" = "700" ] || {
    echo "ERROR: data directory permissions must be 700"
    exit 1
}

echo ""
echo "=== All checks passed ==="
