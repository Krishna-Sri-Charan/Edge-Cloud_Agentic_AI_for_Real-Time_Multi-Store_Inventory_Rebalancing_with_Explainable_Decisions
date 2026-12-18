---
description: Full verification gate. Run after every phase.
---

Run each step and paste the real output. Never report PASS without having executed it.

1. `python scripts/smoke_test.py` — report the summary line.
2. If a `tests/` directory exists: `python -m pytest -q` — report the summary line.
3. Golden regression: `python -m simulation.generate_data`, then
   `python -m ml_models.train_forecaster`, then `python -m simulation.run_simulation --days 45 --no-plots`.
   Compare against the golden numbers in AGENTS.md: MAE 5.327; units lost 2,082 → 1,237;
   total cost 80,860 → 63,858; 17 transfers. Report each as MATCH or DRIFT with both values.
4. Start the cloud (`uvicorn cloud_service.main:app --port 8000`), request `/health`,
   confirm `forecaster_trained` is true, then stop it.
5. If a linter is configured, run it and report the summary.
6. Output a table: check | command | result | evidence. Use PASS, FAIL or NOT VERIFIED.

If anything FAILS or DRIFTS, stop and report. Do not edit tests or thresholds to make it pass.
