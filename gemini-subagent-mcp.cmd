@echo off
setlocal DisableDelayedExpansion
set "GEMINI_BUS_MCP=1"
"%~dp0gemini-bus.cmd" mcp
