r"""From demo/: ..\.venv\Scripts\python.exe run_demo.py

Always runs the real BullsAI agent. The request comes from request.txt.
Use --reset-demo or --show-log to reset the generated copy or display its log.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from run_agent import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:] or ["--demo"]))
