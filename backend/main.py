from __future__ import annotations

import sys
from pathlib import Path

# Ensure backend directory is importable and fall back to repository root or vendored packages (for isolated Vercel builds)
BACKEND_DIR = Path(__file__).resolve().parent
REPO_ROOT = BACKEND_DIR.parent
VENDOR_DIR = BACKEND_DIR / "_vendor"

for path in (str(BACKEND_DIR), str(REPO_ROOT)):
    if path not in sys.path:
        sys.path.insert(0, path)

if VENDOR_DIR.is_dir() and str(VENDOR_DIR) not in sys.path:
    sys.path.append(str(VENDOR_DIR))

from app.main import app, create_app

__all__ = ["app", "create_app"]
