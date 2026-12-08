# Single-agent vs multi-agent (deterministic stubs)

```
scenario           mode   status      runs turns tools verify           secs  commit
01-off-by-one      single COMPLETED   0    1     1     -                1.53  True
01-off-by-one      multi  COMPLETED   2    2     3     PASSED           2.45  True
02-docs-typo       single COMPLETED   0    1     1     -                1.02  True
02-docs-typo       multi  COMPLETED   2    2     3     PASSED           1.94  True
```

{
  "single": {
    "scenarios": 2,
    "verified": 0,
    "mean_seconds": 1.27,
    "mean_model_turns": 1
  },
  "multi": {
    "scenarios": 2,
    "verified": 2,
    "mean_seconds": 2.2,
    "mean_model_turns": 2
  }
}
