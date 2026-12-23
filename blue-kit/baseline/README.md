# Baselining process

`standard.sh` and `specific.sh` are read-only audits (run as root) — run them on the compromised system for findings; they change nothing:

```bash
/var/tmp/baseline/standard.sh
/var/tmp/baseline/specific.sh
```

The clean-system half (install scored services, then `backup.sh baseline`) references a `backup.sh` that is not tracked in this repo.
