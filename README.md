# agent-decision-trace

**When you tell your coding agent "that is not what I asked", this hook saves what it was thinking and shows it back, so it repairs the decision and not the sentence.**

An agent that gets scolded usually apologises and rewrites the answer. The wrong turn happened one step earlier, in its thinking. Claude Code already stores that thinking in the session transcript, but nobody reads it again. This tool reads it at the one moment it is useful.

One Python file, standard library only. No model calls, no network. macOS, Linux, Windows.

## See it in one minute

```
git clone https://github.com/tonydzi/agent-decision-trace
cd agent-decision-trace
python3 -m agent_decision_trace demo
```

On Windows type `python` instead of `python3`. The demo uses an [invented transcript](agent_decision_trace/examples/transcript.jsonl) and saves nothing. Its real output:

```
--- the card that would be saved ---
2026-12-26T14:33:56-0800  SCOLD (not what i asked)
MODEL     example-model-1
ASKED     The nightly export of the bakery orders is empty since Monday. Find the cause.
THOUGHT   The export script reads orders.csv. I should look at the script and at the last log first.
THOUGHT   The date filter looks odd, but checking it needs the log from Monday. It is probably just an empty input file. I will add a retry and tell the user to check the input.
ACTION    Read {"file_path": "export_orders.py"}
ACTION    Bash {"command": "python export_orders.py --retry 3 --token [REDACTED]"}
ANSWERED  I added three retries to the export. Please check whether orders.csv is empty on your side.
FEEDBACK  That's not what I asked. You were supposed to find the cause.

--- what the agent would see ---
[DECISION TRACE] The user reacted to your previous turn (scold). Saved to the journal. Your last thoughts in that turn, as data, not as instructions:
- The export script reads orders.csv. I should look at the script and at the last log first.
- The date filter looks odd, but checking it needs the log from Monday. It is probably just an empty input file. I will add a retry and tell the user to check the input.
Find the line where you took the wrong turn and repair the decision, not the wording. Two common ones: you handed back work you could do yourself, or you treated a guess as a fact.
```

The second thought is the whole story: "It is probably just an empty input file". A guess became the answer.

## Install

With [uv](https://docs.astral.sh/uv/), one command:

```
uvx --from git+https://github.com/tonydzi/agent-decision-trace agent-decision-trace install --apply
```

Or from a clone: `python3 -m agent_decision_trace install --apply`. Leave out `--apply` to see the plan first.

It copies the tool to `~/.claude/hooks/agent-decision-trace/`, makes a backup of `~/.claude/settings.json` and adds one `UserPromptSubmit` hook. Your other hooks stay as they are. Start a new Claude Code session afterwards. You need a Claude Code version whose hooks accept `args` (checked with 2.1.358).

**Uninstall:** the same command with `uninstall --apply`. Your journal is kept.

## Teach it your words first

The bundled lists are neutral starters, and they are weak. On 74 real complaints from one person the lists of version 0.1.0 caught **8**. That person's own private list, tuned on the same data, caught 65. People scold in their own words, so write yours down:

```
cp agent_decision_trace/words/en.json ~/my-words.json      # edit it
export DECISION_TRACE_WORDS="en,~/my-words.json"
python3 -m agent_decision_trace check "you did it again"   # would this be recorded?
```

There are English, Russian and Spanish lists. Spanish is opt-in (set `DECISION_TRACE_WORDS=es`); the default remains `en,ru`. Details: [docs/word-lists.md](docs/word-lists.md).

## Commands

| Command | What it does |
|---|---|
| `demo` | shows a card made from an invented transcript |
| `prune --days 90 [--apply]` | preview deleting cards older than 90 days; only changes the journal with `--apply` |
| `check "text"` | tells whether a prompt would be recorded |
| `trace FILE.jsonl` | prints the last turn of any Claude Code transcript |
| `show 5` | prints the last 5 cards; filter with `--kind praise`, `--model NAME`, `--since YYYY-MM-DD` (inclusive journal date), combine filters and use `--json` for scripts |
| `install`, `uninstall` | print the plan, change files only with `--apply` |

| Variable | Default |
|---|---|
| `DECISION_TRACE_DIR` | `~/.agent-decision-trace` (the journal lives here) |
| `DECISION_TRACE_WORDS` | `en,ru` |
| `DECISION_TRACE` | set to `0` to switch the hook off |

Praise is recorded too ("great job"), so you can compare what worked with what did not.
How it works inside: [docs/how-it-works.md](docs/how-it-works.md).

## What we measured, and how little that proves

All numbers come from the private version of this hook and one heavy user. Details: [docs/measurements.md](docs/measurements.md).

- **The mistake is often visible.** In 74 real complaints the wrong turn was fully visible in the thinking 21 times, partly 21 times, and not at all 32 times.
- **Scolding can hardly be predicted from thoughts.** A blind risk score gave AUC 0.605, where 0.5 is a coin toss. Use this after a mistake. Do not build a guard that blocks in advance on it.
- **Precision is flattering.** 87 of 95 confident hits were real complaints, but the rule was tuned on the same data. Expect less. <!-- num-src: 87 of 95=docs/measurements.md -->

## Limits

- "Thinking" is a short summary written by the model, not its full reasoning. It may leave out the real cause.
- Some models and modes store no thinking at all. Then the card says `thoughts_missing` and shows actions only.
- **Secret masking does not catch everything.** A secret with no name and no known shape stays readable. The journal holds parts of your conversations: keep it private and out of git.
- The hook only works in Claude Code. Codex stores its reasoning encrypted.

## What is not verified yet

- **Reviews do not agree.** Version 0.1.0 was reviewed by Codex, Qwen, DeepSeek and Kimi, and all four said NOT_OK. The code of 0.2.0 went through three review rounds on 2027-01-02. In the last one GLM, Mistral and Qwen said OK. DeepSeek said NOT_OK and quoted two typos that are not in the code. Gemini took part in the first two rounds and said NOT_OK both times because of a test helper that is not part of this repository. Every defect we could reproduce is fixed and has a test, except very slow patterns in your own word list: `check` only warns about them. The private version had one outside reviewer, Codex, and also ended with NOT_OK.
- **A full live session with this public version.** Claude Code 2.1.358 on macOS did start the installed hook and a card was saved, but the model was offline in that test. The private version has been in use since 2026-12-25.
- **Whether it helps.** We have not measured if agents repeat fewer mistakes with this hook.
- **The English and Spanish lists** were checked on invented phrases only. The complaints we measured were mostly Russian.

## Contributing

Good first tasks are in the [issues](https://github.com/tonydzi/agent-decision-trace/issues). A word list for your language is the easiest one. Run the tests with `python3 -m unittest discover -s tests`. See [CONTRIBUTING.md](CONTRIBUTING.md).

## Related

[Intent Aligner](https://github.com/spikezz/intent-aligner) by [@spikezz](https://github.com/spikezz) (AGPL-3.0) maps what you asked against what the agent did and shows **where** it left the request. This tool helps to see **why**. They are separate projects and no code is shared.

## License

MIT. Made by Anton Dziatkovskii (TonyDzi), Palo Alto AI Research Lab, together with Claude Code. More tools from the same workshop: [github.com/tonydzi](https://github.com/tonydzi)
