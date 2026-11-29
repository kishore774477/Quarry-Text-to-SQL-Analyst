"""Start Quarry:  python run.py   then open http://127.0.0.1:8077"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    from dotenv import load_dotenv  # optional
    load_dotenv()
except ImportError:
    pass

import uvicorn

if __name__ == "__main__":
    port = int(os.getenv("QUARRY_PORT", "8077"))
    print(f"\n  Quarry is running at http://127.0.0.1:{port}\n")
    uvicorn.run("quarry.server:app", host="127.0.0.1", port=port, reload=False)
