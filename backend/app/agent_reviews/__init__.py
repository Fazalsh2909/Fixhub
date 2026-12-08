"""Gate 1: independent review of the integrated diff.

A reviewer is a separate agent run on a separate assignment. `policies` holds
the rules that stop self-review and require a structured verdict; `service`
runs the reviewer(s) and persists the findings.
"""
