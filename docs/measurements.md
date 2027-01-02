# Measurements

Measured on 2026-12-25 and 2026-12-26 with the private version of this hook. The data is one person's real conversations with Claude Code, mostly in Russian, so it is not published and you cannot repeat these numbers. Treat them as a report, not as proof.

## Is the mistake visible in the thinking?

Sample: 99 turns after which the user scolded, and 99 turns with a similar number of actions after which they did not. Eight Claude judges: four saw only the turn, four also saw the complaint. 74 of the 99 were real complaints about the agent.

| Root cause | Cases | Visible: yes / partly / no |
|---|---|---|
| Handed back work it could do itself | 20 | 9 / 4 / 7 |
| Took a guess for a fact | 16 | 5 / 7 / 4 |
| Other | 13 | 0 / 0 / 13 |
| Narrowed the task | 10 | 2 / 4 / 4 |
| Lacked information | 6 | 0 / 4 / 2 |
| A tool broke | 4 | 1 / 1 / 2 |
| Knew the rule and broke it | 2 | 2 / 0 / 0 |
| Misunderstood | 2 | 1 / 1 / 0 |
| Doubted and went on | 1 | 1 / 0 / 0 |
| **Total** | **74** | **21 / 21 / 32** |

Weak points: judges and agent belong to the same model family. The judges who named the root cause knew about the complaint and could fit the story to it.

## Can thoughts predict scolding?

Hardly. The blind risk score gave AUC 0.605 (p = 0.009), where 0.5 is a coin toss. No single sign was significant.

## How exact are the word lists?

| List | Real complaints caught, of 74 | False hits, of 99 calm turns |
|---|---|---|
| Private, one person's own words | 65 | 3 |
| Bundled `en,ru`, version 0.1.0 | 8 | 1 |

The private list was tuned on data that includes these turns, so 65 is too good. The bundled lists were written without looking at them. The English list has grown since, and was not measured again.

A separate check of the private list on 1502 prompts: 87 of 95 confident hits were real complaints. Same warning: the rule was tuned on the same prompts.

## Which models store readable thinking?

Share of thinking blocks with text, Claude Code 2.1.335, interactive use: Opus 5.6 94%, Fable 5.2 90%, Sonnet 5.5 81%, Opus 5.5 58%, Haiku 0%. Runs without a window (`claude -p`): 0 to 1%. In 150 Codex sessions all 163 reasoning blocks were encrypted.
