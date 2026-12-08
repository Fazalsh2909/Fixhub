"""Orchestration: plan, delegate, review and verify a task.

`service.run_multi_agent` is the entry point used by `tasks/service.py` when a
task's persisted `execution_mode` is `multi`. It never publishes: publication
stays in the single, shared code path that also honours `AUTO_PUBLISH` and the
human approval gate.
"""
