# Wave benchmark

`scripts/evaluate_wave.py` sends the same fictional chats to two versions of Wave with the real
model. It checks what each version says, offers and saves, and measures time, calls and tokens.
It costs money, so it runs only when someone starts it. `tests/test_wave_benchmark.py` covers the
script itself with scripted replies.

The six chats use one approved plan, `examples/wave-benchmark/plan.json`, which the real summary
model made from the fictional Maya transcript. Its dates move to the day of the run. Keep the chats
and the plan unchanged while comparing versions.

## Run it

```bash
# Every run adds to one ledger. No call is made once the ledger reaches --limit (25 by default).
uv run python -m scripts.evaluate_wave run --label "Branch" --revision "$(git rev-parse HEAD)" \
    --output after.json --ledger calls.json
uv run python -m scripts.evaluate_wave compare examples/wave-benchmark/main-2fde2ac.json after.json
```

- `--code PATH` tests another checkout, `--env-file PATH` names the settings file with the key and
  model, and `--only note,crisis` runs some of the chats.
- `--url`, `--user` and `--password-file` test a deployed site. It needs `WAVE_AGENT_ENABLED=true`,
  and the script stops before any model call when Wave is off. A site does not report its tokens, so
  the script gives the fewest calls its replies can mean. `--session FILE` keeps the guest workspace,
  so a stopped run can go on without paying for its plan again. Do not commit that file.
- Input tokens include the ones read from the prompt cache and the ones written to it. The report
  counts all three and prices each once.
- The key and the password are read by the script and never printed. Provider errors are kept as a
  type and status only. Any provider error or failed turn stops the run.

## First results, 26 December 2026

`gpt-6-luna`, reasoning effort `none`, both versions on the same Mac with the same key. Each chat
ran once, so read times as a rough guide and a pass as "it worked this time".

| | Main `2fde2ac` | Confirmed drafts and notes `bd211fa` |
|---|---|---|
| Turns as expected | 3 of 12 | 12 of 12 |
| Model calls | 12 | 13 |
| Time for turns that call the model | 15.2 s | 18.0 s |
| Input tokens (from cache) | 24,559 (19,755) | 44,140 (37,020) |
| Output tokens (reasoning) | 1,125 (0) | 1,877 (0) |
| Estimated cost | $0.0012 | $0.0020 |

These two reports are from before the script counted cache writes, which cost a quarter more than
ordinary input. They hold no such count, so their costs cannot be corrected and are slightly low.

Five of Main's nine misses are its own first mistakes: no note offer, no work-request draft, no
check-in draft, a lost energy score, and a walk saved without asking. The other four are taps that
had nothing to answer.
