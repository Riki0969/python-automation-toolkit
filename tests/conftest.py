import sys
from pathlib import Path

# Make the standalone scripts importable as modules in tests.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
