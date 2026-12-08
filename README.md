# citizen-platform

DE-owned rules for promoting citizen-built assets: the standards checks, the policy files they read, and (next) the reusable GitHub workflow that domain repos call.
Elevate demo; synthetic data only.

- `checks/` and `run_checks.py`: the standards checks (C01-C06 all assets, D01-D06 dashboards, A01-A05 apps)
- `policy/`: approved source catalogs, approved app scopes, column sensitivity (mock of Unity Catalog tags)
- `samples/`: one good and one bad example of a dashboard and an app, used by the tests
- `tests/`: `python -m unittest tests.test_checks`

Domains use a pinned version of this repo, so they cannot weaken the checks.
