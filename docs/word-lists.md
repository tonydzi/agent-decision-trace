# Word lists

A list is a JSON file with four optional keys. Every item is a [Python regular expression](https://docs.python.org/3/library/re.html), case does not matter.

```json
{
  "scold": ["you did it again", "nope"],
  "not_scold": ["nope is fine"],
  "praise": ["spot on"],
  "not_praise": ["not spot on"]
}
```

- `scold`, `praise`: what to look for. A match starts and ends on a word border, so `bad` does not match `badge`.
- `not_scold`, `not_praise`: exceptions. They are cut out of the prompt before the search.
- Scolding wins: "Great job, wrong again" is recorded as scolding.

Point `DECISION_TRACE_WORDS` to your file. Items are separated by commas, and `en`, `ru` and `es` mean the bundled lists (English, Russian and Spanish): `en,~/my-words.json`. The default remains `en,ru`; set `DECISION_TRACE_WORDS=es` to opt in to Spanish. To set it for the hook, use the `env` section of `~/.claude/settings.json`:

```json
{ "env": { "DECISION_TRACE_WORDS": "en,~/my-words.json" } }
```

## Try it

```
$ python3 -m agent_decision_trace check "No, that's wrong"
scold: matched "that's wrong"
$ python3 -m agent_decision_trace check "check whether it's wrong"
no match, nothing would be recorded
```

A broken pattern is reported and skipped, the others keep working. The `check` command probes each custom pattern on its input and several long repeated strings in a subprocess. Each probe has a 10-second deadline including interpreter startup. If a probe times out, it names the suspect pattern and exits 2 without classifying the prompt. This is a heuristic, not a guarantee of safety. The hook does not run the probes: Claude Code still stops a slow hook after 15 seconds.

The bundled lists contain no swear words on purpose. If you swear at your agent, add your words to your own file.
