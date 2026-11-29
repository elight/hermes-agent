import sys
from pathlib import Path

# Make the worktree's forget_sweep package importable regardless of editable-install
# state (this repo's .venv may be an editable install of a DIFFERENT checkout).
ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
