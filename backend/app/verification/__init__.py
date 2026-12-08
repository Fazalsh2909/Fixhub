"""Deterministic verification (Gate 2).

FixHub — never an agent — runs these checks against the integrated workspace.
A check that did not execute is reported as SKIPPED with the reason, never as a
pass, and a failed mandatory check blocks READY_FOR_PR.
"""
