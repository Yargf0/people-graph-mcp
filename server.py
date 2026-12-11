"""Launch the standalone MCP server from any working directory."""

from pathlib import Path
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))
    from people_graph_mcp.mcp_server import main

    main()
