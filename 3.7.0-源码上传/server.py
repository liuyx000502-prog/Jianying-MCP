from pathlib import Path
import os, sys
root = Path(__file__).resolve().parent
if Path(sys.executable).resolve().parent == root / "runtime":
    os.environ["PATH"] = str(root / "runtime") + os.pathsep + os.environ.get("PATH", "")
sys.path.insert(0, str(root / "src"))
from local_jianying_mcp.server import *

if __name__ == "__main__":
    main()
