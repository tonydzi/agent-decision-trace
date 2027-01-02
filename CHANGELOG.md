# Changelog

## 0.2.0 (2027-01-02)

Almost all new features came from [@Devesh-Yadav10](https://github.com/Devesh-Yadav10). Thank you.

- `show` filters by `--kind`, `--model` and `--since` (#9).
- Sessions that write at the same moment no longer lose cards (#10).
- `install` keeps the indent, line endings and encoding of `settings.json` (#11).
- Secrets in multi-line YAML values are masked (#12).
- More English complaints are recognised (#13). An opt-in Spanish list, `es` (#16).
- `check` warns about very slow patterns in your own list (#14).
- `prune` removes old cards, with a preview first (#15).
- Fixed: one very long line of spaces or tabs made the hook hang. This bug was only in `main`, never in 0.1.0.
- Fixed: a YAML secret behind a tag or an anchor (`password: !!str |`) stayed readable.

## 0.1.0 (2026-12-26)

First public version: hook for scolding and praise, English and Russian starter lists, secret masking, `demo`, `check`, `trace`, `show`, `install`, `uninstall`.
