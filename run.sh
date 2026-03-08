#!/bin/bash
# Wrapper to run the Jira MCP server, suppressing uv warnings on stderr
unset VIRTUAL_ENV
exec /home/sbhatta/.local/bin/uv run --directory /home/sbhatta/Git/jira-mcp-server python server.py
