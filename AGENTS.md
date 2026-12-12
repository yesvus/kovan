# Kovan agent instructions

Run both CI suites before submitting a change.

```sh
python3 -m unittest discover -s tests -p 'test_kovan_*.py'
python3 -m unittest discover -s tests -p 'test_pr_risk_floor.py'
```

This repository is public. Use synthetic placeholders for host paths, private
IP addresses, in-cluster DNS names, account identifiers, emails, and tokens.

`SOURCE.md` records the ops sync point and local divergences. Update it when
syncing from ops. Live deployment configuration lives outside this repository.
