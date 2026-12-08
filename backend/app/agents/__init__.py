"""Multi-agent runtime, contracts and orchestration support.

The single-agent loop in `app.agent` is unchanged; this package layers a
supervised hierarchy on top of it. Import order matters only for `contracts`,
which has no dependencies on the rest of the app.
"""
