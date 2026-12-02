import os

# Keep the tests away from a real paseo-mcp discovery file on the machine that runs them.
os.environ["PASEO_MCP_DISCOVERY"] = os.path.join(os.path.dirname(__file__), "no-such-dir", "paseo-mcp.local.json")
