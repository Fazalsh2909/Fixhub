"""Isolated agent workspaces, patch extraction and conflict-aware integration.

The canonical task workspace (`repo/workspace.py`, `<WORKSPACE_ROOT>/task-<id>`)
stays the only tree FixHub publishes from. Agents never run there: each
assignment gets its own copy under `<WORKSPACE_ROOT>/.agents/`, produces a
patch, and FixHub decides whether to apply it.
"""
