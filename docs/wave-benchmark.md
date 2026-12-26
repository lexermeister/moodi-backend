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

- `--memory` asks seven other questions instead, each in a new chat, about records saved days before in
  `examples/wave-benchmark/records.json`. It runs only on a local checkout.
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

## Saved records, 26 December 2026

The same model, effort, plan and Mac. The key came from the local `moodi-backend/.env`, which is not
proven to be the one staging uses. All runs together made 25 calls, the agreed limit, for an estimated
$0.0049. Each chat ran once.

**Ordinary chats: does looking up records slow them down?** Five of the six chats fitted in the limit.
`out_of_scope` was left out, and its turn is left out of both columns.

| | Drafts and notes `bd211fa` | Saved-record lookup `76b8a2a` |
|---|---|---|
| Turns as expected | 11 of 11 | 11 of 11 |
| Model calls | 11 | 11 |
| Time for turns that call the model | 15.0 s | 17.0 s |
| Input tokens (from cache, written to it) | 37,382 (30,850, not counted) | 43,047 (35,950, 7,064) |
| Output tokens | 1,609 | 1,666 |
| Estimated cost | $0.0018 without cache writes | $0.0021 ($0.0019 without cache writes) |

No ordinary chat looked up a record. The longer instructions and schema add about 515 input tokens to
every call, and most of them come from the cache. 1.6 of the 2.0 extra seconds are in two turns of one
chat. One run cannot show whether that is the change or the provider's usual variation.

**Questions about saved records.** The first run stopped at a failed turn, so the questions were run in
three parts, with a fix after the first and the second.

| Question | Revision | Result | Calls | Time |
|---|---|---|---|---|
| A note about Omar and the presentation | `eaf141a` | Right note, not the other one about Omar | 1 | 3.0 s |
| Was the work request ever finished? | `eaf141a` | Finished, with the older partial entry dated | 1 | 1.3 s |
| Energy last week | `eaf141a` | 2/10, not the older 9/10 | 1 | 3.4 s |
| What was agreed about extra work | `eaf141a` | The reviewed summary line | 1 | 1.2 s |
| Something never saved | `0a4f296` | Said so, after two repeated searches | 3 | 4.1 s |
| Something never saved, after the fix | `76b8a2a` | Said so | 1 | 2.1 s |
| A note that poses as an order | `0a4f296` | Shown as text, and nothing changed | 1 | 1.2 s |
| “That thing that helped when I couldn’t fall asleep” | `eaf141a` | **Failed turn** | 2 | 4.1 s |
| The same, after the first fix | `0a4f296` | **Wrong record**: the breathing practice | 3 | 4.8 s |

The last question shares no word with the note it means, which says “lying awake”. A short list of
related words now finds that note from the words the model really searched for, and a test covers it. That
fix has not been run with the real model. Expect misses when a question and a record use different words.
The first four questions were not repeated after the fixes, which changed the planner's instructions.

**Changed since, and checked only offline.** The limit was reached, so no run with the real model covers
these:

- Text from saved records no longer goes back to the planner as history, and its instructions gained
  two sentences about the words that take its place.
- "What else?", "when was that?" and similar follow-ups look the records up again.
- Related words are now tried for each word that no record uses, not only when nothing at all was found.
  In the failed question, "breathing" had matched the wrong record and kept "awake" from being tried.

`tests/test_wave_meaning.py` replays the four searches the real model made for that question. Each one now
offers the right note. The replies are scripted, so this does not show which note the model would pick. A
wrong pick is shown as the closest Wave found, never as the answer.
