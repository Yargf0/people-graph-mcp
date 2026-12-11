from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "src" / "people_graph_mcp" / "telegram-demo.json"
sys.path.insert(0, str(ROOT / "src"))
