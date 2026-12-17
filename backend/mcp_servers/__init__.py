"""MCP servers that ship with AlphaDesk.

Each subpackage is a standalone Model Context Protocol server that runs as a
local process (stdio) and exposes read-only tools. They are deliberately
separate from ``tools/`` (which wraps *remote* MCP servers the app consumes):
these are the servers we host ourselves.
"""
