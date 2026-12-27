"""Start the LoomMode local browser console from a development checkout."""
from pathlib import Path
import sys

sys.dont_write_bytecode = True
root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / 'src'))

from loommode.host.web_console import main

if __name__ == '__main__':
    raise SystemExit(main(root / 'tools/loommode.py'))
