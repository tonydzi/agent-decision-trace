"""Tests for agent-decision-trace. Every test names the failure it guards against.

Run: python -m unittest discover -s tests -v
The hook is started as a real process with a temporary home, so your settings and journal are never touched.
All transcripts, prompts and "secrets" here are invented.
"""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import warnings
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "agent_decision_trace" / "decision_trace.py"
sys.path.insert(0, str(ROOT))
from agent_decision_trace import decision_trace as dt  # noqa: E402

SCOLD = "That's not what I asked"


def user(content, **flags):
    """A user entry as Claude Code writes it."""
    return dict({"type": "user", "message": {"role": "user", "content": content}}, **flags)


def agent(*blocks, model="model-a", **flags):
    """An assistant entry with the given content blocks."""
    return dict({"type": "assistant", "message": {"model": model, "content": list(blocks)}}, **flags)


def think(text):
    return {"type": "thinking", "thinking": text}


def say(text):
    return {"type": "text", "text": text}


def use(name, **inputs):
    return {"type": "tool_use", "name": name, "input": inputs}


class Base(unittest.TestCase):
    """Temporary home folder plus helpers to write a transcript and run the tool."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.transcript = self.home / "session.jsonl"
        self.dir = self.home / "journal"
        self.journal = self.dir / "journal.jsonl"
        self.spare = self.home / ".agent-decision-trace" / "journal.jsonl"
        self.settings = self.home / ".claude" / "settings.json"

    def write(self, *entries):
        lines = [e if isinstance(e, str) else json.dumps(e, ensure_ascii=False) for e in entries]
        self.transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def run_tool(self, *args, stdin=b"", script=SCRIPT, **env):
        full = {k: v for k, v in os.environ.items() if not k.startswith(("DECISION_TRACE", "CLAUDE"))}
        full.update(HOME=str(self.home), USERPROFILE=str(self.home), DECISION_TRACE_DIR=str(self.dir),
                    PYTHONIOENCODING="utf-8")
        full.update(env)
        return subprocess.run([sys.executable, "-B", str(script), *args], input=stdin, env=full,
                              cwd=str(self.home), capture_output=True, timeout=60)

    def hook(self, prompt, **env):
        """Send one prompt through the hook; the exit code must be 0 in every test."""
        payload = {"prompt": prompt, "session_id": "s1", "transcript_path": str(self.transcript)}
        result = self.run_tool("hook", stdin=json.dumps(payload).encode("utf-8"), **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def cards(self, path=None):
        path = path or self.journal
        return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def context(self, result):
        return json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]


class ShowFilterTest(Base):
    def test_filters_before_limit_in_both_formats(self):
        """Guards against filtering only the newest cards and losing matching older entries."""
        self.dir.mkdir()
        cards = [
            dict(ts="2026-11-30T23:59:00+0000", kind="praise", model="model-a", word="before"),
            dict(ts="2026-12-01T00:00:00+0000", kind="praise", model="model-a", word="boundary"),
            dict(ts="2026-12-02T00:00:00+0000", kind="praise", model="model-b", word="other"),
            dict(ts="2026-12-03T00:00:00+0000", kind="scold", model="model-a", word="later"),
        ]
        self.journal.write_text("\n".join(map(json.dumps, cards)) + "\n", encoding="utf-8")
        args = ("show", "1", "--kind", "praise", "--model", "model-a", "--since", "2026-12-01")
        result = self.run_tool(*args, "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([json.loads(line) for line in result.stdout.splitlines()], [cards[1]])
        human = self.run_tool(*args)
        self.assertEqual(human.returncode, 0, human.stderr)
        self.assertIn(b"boundary", human.stdout)
        self.assertNotIn(b"later", human.stdout)
        self.assertEqual(json.loads(self.run_tool("show", "1", "--json").stdout), cards[-1])
        self.assertEqual(self.run_tool("show", "--model", "missing", "--json").stdout, b"")
        self.assertEqual(self.run_tool("show", "--since", "2026-02-30").returncode, 2)


class WordsTest(unittest.TestCase):
    """The bundled word lists."""

    def check(self, kind, prompts, spec="en,ru"):
        words = dt.Words(spec)
        self.assertEqual(words.errors, [])
        for prompt in prompts:
            with self.subTest(prompt=prompt):
                hit = dt.classify(prompt, words)
                self.assertEqual(hit and hit[0], kind)

    def test_scolding_is_found(self):
        """Guards against a list that stops matching, a curly apostrophe, and a slash command prefix."""
        self.check("scold", ["You're wrong", "that\u2019s wrong", "No, not what I asked!", "/fix this is wrong",
                             "Nonsense.", "stop guessing", "ты опять ошибся", "это чушь", "опять не то",
                             "это не то, что я просил", "я же тебе говорил"])

    def test_english_repeat_failure_phrases(self):
        """Guards against missing direct complaints about repeated or unfixed mistakes."""
        self.check("scold", ["You did it again!", "That didn't fix it.", "Why did you delete that?",
                             "You've broken it.", "You're not listening.", "This still doesn't work.",
                             "You missed the point.", "You keep making the same mistake."], spec="en")

    def test_praise_is_found(self):
        """Guards against losing the positive half of the journal."""
        self.check("praise", ["Great job", "well done!", "Perfect, thanks", "молодец", "Отлично, дальше"])

    def test_talk_about_words_is_not_feedback(self):
        """Guards against false cards from negation, quoting, conditions, third persons and parts of words."""
        self.check(None, ["this is not nonsense", 'what does the word "nonsense" mean', "check whether it's wrong",
                          "find great job offers", "not a good job", "он молодец", "слово «чушь»", "это не бред",
                          "find a perfect hotel", "бредень", "", "   ", None, 42, ["nonsense"],
                          "<system-reminder>nonsense</system-reminder>", "[tag] nonsense", "Caveat: nonsense"])

        self.check(None, ['The phrase "you did it again" sounds positive.',
                          "Explain why that didn't fix it.",
                          'Translate "why did you delete that" into French.',
                          "Check if you've broken it in the simulation.",
                          "Assume you're not listening to the radio.",
                          "If this still doesn't work, try the sample.",
                          'The quote "you missed the point" appears in the book.',
                          "Ask whether you keep making the same mistake."], spec="en")
        self.check("praise", ["You did it again, great job!"], spec="en")

    def test_spanish_starter_list(self):
        """Spanish feedback is opt-in and ordinary or conditional phrases stay quiet."""
        self.check("scold", ["Eso está mal", "Te equivocaste otra vez", "No es lo que pedí",
                             "No seguiste mis instrucciones", "Deja de adivinar"], "es")
        self.check("praise", ["Bien hecho", "Excelente trabajo", "Eso es exactamente lo que quería",
                              "Lo hiciste bien", "Perfecto, gracias"], "es")
        self.check(None, ["Comprueba si eso está mal", "No está bien hecho",
                          "No es un buen trabajo", "Busca un buen trabajo de campo",
                          "La aplicación guarda los datos", "Prueba el código mañana",
                          "Perfecto estado de conservación", "Perfecto significa sin defectos"], "es")
        self.check(None, ["Eso está mal", "Bien hecho"], "en,ru")

    def test_scolding_wins_over_praise(self):
        """Guards against storing an ironic compliment as success."""
        self.check("scold", ["Great job, wrong again"])

    def test_cut_out_exception_does_not_glue_words(self):
        """Guards against a match that exists only because the text in the middle was removed."""
        words = dt.Words("en")
        words.scold, words.not_scold = [dt.re.compile(r"red\s+blue")], [dt.re.compile("green")]
        self.assertIsNone(dt.classify("red green blue", words))

    def test_length_borders(self):
        """Guards against off-by-one: 60 words are sure, 61 are not; praise stops at 12 words."""
        words = dt.Words("en")
        self.assertTrue(dt.classify("nonsense" + " x" * 59, words)[2])
        self.assertFalse(dt.classify("nonsense" + " x" * 60, words)[2])
        self.assertIsNotNone(dt.classify("perfect" + " x" * 11, words))
        self.assertIsNone(dt.classify("perfect" + " x" * 12, words))

    def test_own_list_with_a_typo_keeps_good_patterns(self):
        """Guards against one bad regex silently switching everything off."""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "mine.json"
            path.write_text(json.dumps({"scold": ["(broken", "", "x*", "a{4294967296}", "blimey"]}), encoding="utf-8")
            words = dt.Words(str(path))
            self.assertEqual(len(words.errors), 4)
            self.assertEqual(dt.classify("Blimey!", words), ("scold", "blimey", True))
            self.assertIsNone(dt.classify("nonsense", words))
        self.assertTrue(dt.Words("no-such-file.json").errors)

    def test_patterns_do_not_break_each_other(self):
        """Guards against groups or flags of one pattern changing or killing the next one."""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "mine.json"
            path.write_text(json.dumps({"scold": ["(?i)blimey", "(a)x", r"(b)\1"]}), encoding="utf-8")
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")  # Python 3.9 and 3.10 only warn about the misplaced flag
                words = dt.Words(str(path))
            self.assertEqual(dt.classify("bb", words), ("scold", "bb", True))

    def test_bundled_lists_are_fast_on_a_long_prompt(self):
        """Guards against a bundled pattern that makes the user wait."""
        words = dt.Words("en,ru")
        started = dt.time.time()
        dt.classify("not a very very \u044f \u0436\u0435 it's just " * 5000, words)
        self.assertLess(dt.time.time() - started, 5)


class ScrubTest(unittest.TestCase):
    """Masking. The samples are assembled from pieces so that no scanner takes them for real keys."""

    def test_known_shapes_are_hidden(self):
        """Guards against each supported shape leaking into the journal."""
        body = "Zz9" * 12
        for text in ("sk" + "-" + body, "gh" + "p_" + body, "password: " + body, "DB_PASS" + "WORD=" + body,
                     '{"api_key": "%s"}' % body, "postgres://bob:%s@db/x" % body, "tool --token " + body,
                     "sshpass -p " + body, "curl -u bob:" + body, "Authorization: Bearer " + body,
                     "пароль: " + body, "-----BEG" + "IN PRIVATE KEY-----\nabc\n" + body):
            with self.subTest(text=text[:20]):
                once = dt.scrub(text)
                self.assertNotIn(body, once)
                self.assertIn(dt.HIDDEN, once)
                self.assertEqual(dt.scrub(once), once)

    def test_yaml_secret_blocks_are_hidden_without_losing_siblings(self):
        """Guards against leaking multiline literal/folded YAML secret values."""
        first, second = "fictional-" + "value", "another-" + "value"
        for indicator in ("|", ">", "|-", ">+2", "|2-"):
            for indent in ("", "  ", "  - "):
                sibling = " " * len(indent)
                text = (indent + "password: " + indicator + " # note\r\n"
                        + sibling + "  " + first + "\r\n\r\n"
                        + sibling + "    " + second + "\r\n"
                        + sibling + "port: 80\r\n")
                with self.subTest(indicator=indicator, indent=indent):
                    masked = dt.scrub(text)
                    self.assertNotIn(first, masked)
                    self.assertNotIn(second, masked)
                    self.assertIn("port: 80", masked)
                    self.assertEqual(masked, dt.scrub(masked))
        ordinary = "description: |\n  ordinary text\nport: 80"
        self.assertEqual(dt.scrub(ordinary), ordinary)

    def test_ordinary_text_survives(self):
        """Guards against masking so greedy that cards become useless."""
        for text in ("used 1200 tokens: fine", "the author: Bob", "https://example.com/a:b", "pass the salt"):
            self.assertEqual(dt.scrub(text), text)

    def test_awkward_values_are_hidden_whole(self):
        """Guards against partial masking: a fake marker, a backslash, a token made only of letters."""
        for text, secret in (('{"password":"[REDACTED]tail123"}', "tail123"), (r"tool --password abc\def", "def"),
                             ("Bearer " + "abcd" * 4, "abcd"),
                             (r'tool --password "abc\"def"', "def"), ('tool --password "abc def', "def"),
                             ("ey" + "JhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0." + "Q" * 43, "QQ")):
            self.assertNotIn(secret, dt.scrub(text))

    def test_cut_does_not_strip_the_name_from_a_secret(self):
        """Guards against a long value whose "password:" label falls into the removed middle."""
        self.assertNotIn("ssss", dt.scrub("x" * 8001 + "password: " + "s" * 8000))
        self.assertNotIn("Z9", dt.scrub("x" * 7995 + " sk" + "-" + "Z9" * 20 + "\n" + "x" * 9000))
        self.assertTrue(dt.scrub("x" * 20000 + "\nthe end").endswith("the end"))

    def test_text_after_a_private_key_survives(self):
        """Guards against losing the rest of a message because it once contained a key."""
        key = "-----BEG" + "IN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----"
        self.assertEqual(dt.scrub("a\n" + key + "\nkeep"), "a\n[REDACTED]\nkeep")

    def test_huge_line_is_fast(self):
        """Guards against patterns that need minutes on one very long line."""
        started = dt.time.time()
        dt.scrub("password " * 200_000)
        self.assertLess(dt.time.time() - started, 5)


class HookTest(Base):
    """The hook as Claude Code runs it."""

    def test_concurrent_hook_writers_keep_every_card(self):
        """Guards against lost or interleaved journal lines when ten sessions write concurrently."""
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        self.write(user("invented request"), agent(say("invented answer")))
        count = 10
        barrier = Barrier(count)

        def run(i):
            payload = {"prompt": SCOLD, "session_id": "fixture-%d" % i,
                       "transcript_path": str(self.transcript)}
            barrier.wait(timeout=10)
            return self.run_tool("hook", stdin=json.dumps(payload).encode("utf-8"))

        with ThreadPoolExecutor(count) as pool:
            results = list(pool.map(run, range(count)))
        for result in results:
            self.assertEqual(result.returncode, 0, result.stderr)
        cards = self.cards()
        self.assertEqual(len(cards), count, [r.stderr for r in results])
        self.assertEqual({card["session_id"] for card in cards},
                         {"fixture-%d" % i for i in range(count)})

    def test_card_holds_the_previous_turn_only(self):
        """Guards against an older turn, the current prompt, a subagent or harness text getting into the card."""
        self.write(user("old request"), agent(think("old thought"), say("old answer")),
                   user([say("<ide_opened_file>a.py</ide_opened_file>"), say("new request")]),
                   agent(think("first"), use("Read", path="a.txt"), say("draft")),
                   user([{"type": "tool_result", "content": "data"}]), user("skill body", isMeta=True),
                   agent(think("subagent"), isSidechain=True),
                   agent(think("second"), think("  "), say("final")),
                   agent(say("placeholder"), model="<synthetic>"), user(SCOLD))
        result = self.hook(SCOLD)
        (card,) = self.cards()
        self.assertEqual((card["kind"], card["sure"], card["ask"], card["answer"], card["model"]),
                         ("scold", True, "new request", "final", "model-a"))
        self.assertEqual(card["thoughts"], ["first", "second"])
        self.assertEqual(card["actions"], ['Read {"path": "a.txt"}'])
        self.assertFalse(card["thoughts_missing"])
        context = self.context(result)
        self.assertIn("- second", context)
        self.assertNotIn("old thought", context)
        self.assertIn("repair the decision", context)

    def test_request_that_starts_with_a_bracket(self):
        """Guards against taking pasted HTML for harness text and merging two turns."""
        for request in ("<foo", "<div>x</div> why is it empty?"):
            self.write(user("old"), agent(think("old thought")), user(request), agent(think("new thought")))
            turn = dt.last_turn(str(self.transcript))
            self.assertEqual((turn["ask"], turn["thoughts"]), (request, ["new thought"]))

    def test_picture_without_text_starts_a_turn(self):
        """Guards against gluing two turns together when the request was only a screenshot."""
        self.write(user("old"), agent(think("old thought")), user([{"type": "image", "source": {}}]), agent(think("new")))
        turn = dt.last_turn(str(self.transcript))
        self.assertEqual((turn["ask"], turn["thoughts"]), ("[attachment without text]", ["new"]))

    def test_slash_command_is_a_request(self):
        """Guards against losing a turn that began with a command, and against /compact counting as one."""
        self.write(user("<command-name>/fix</command-name><command-args>the bug</command-args>"),
                   user("<command-name>/compact</command-name>"), agent(think("t")))
        self.hook(SCOLD)
        self.assertEqual(self.cards()[0]["ask"], "/fix the bug")

    def test_praise_gets_its_own_advice(self):
        """Guards against telling an agent to repair a decision that was just praised."""
        self.write(user("q"), agent(think("checked the log first")))
        context = self.context(self.hook("Great job!"))
        self.assertEqual(self.cards()[0]["kind"], "praise")
        self.assertIn("which decision worked", context)
        self.assertNotIn("repair", context)

    def test_no_match_or_switched_off_writes_nothing(self):
        """Guards against recording ordinary prompts and against an ignored off switch."""
        self.write(user("q"), agent(think("t")))
        self.assertEqual(self.hook("Please add a test").stdout, b"")
        self.assertEqual(self.hook(SCOLD, DECISION_TRACE="0").stdout, b"")
        self.assertEqual(self.cards(), [])

    def test_garbage_input_is_harmless(self):
        """Guards against blocking the user's prompt when the harness sends something odd."""
        for data in (b"", b"{", b"null", b"[]", b'"nonsense"', b"\xff\xfe", b'{"prompt": 5}'):
            result = self.run_tool("hook", stdin=data)
            self.assertEqual((result.returncode, result.stdout), (0, b""), data)

    def test_model_without_thoughts(self):
        """Guards against pretending there were thoughts; the actions are shown instead."""
        self.write(user("q"), agent(think(""), use("Bash", command="ls"), say("a")))
        context = self.context(self.hook(SCOLD))
        self.assertTrue(self.cards()[0]["thoughts_missing"])
        self.assertIn("no thoughts were stored", context)
        self.assertIn("Bash", context)

    def test_secrets_reach_neither_journal_nor_agent(self):
        """Guards against a leak, including a key that the 700 character cut would split in half."""
        key = "sk" + "-" + "Q7" * 15
        self.write(user("use " + key), agent(think("x" * 690 + " " + key), use("Bash", env={"password": "two words"}),
                                             say("done " + key)))
        result = self.hook("nonsense, the key is " + key)
        raw = self.journal.read_text(encoding="utf-8") + result.stdout.decode()
        self.assertNotIn("Q7Q7", raw)
        self.assertNotIn("two words", raw)

    def test_long_prompt_is_saved_silently(self):
        """Guards against bothering the agent on a weak signal, and against losing the card."""
        self.write(user("q"), agent(think("t")))
        self.assertEqual(self.hook("nonsense" + " x" * 80).stdout, b"")
        self.assertFalse(self.cards()[0]["sure"])

    def test_long_first_prompt_is_not_a_card(self):
        """Guards against an empty card when there is no previous turn to analyse."""
        self.hook("nonsense" + " x" * 80)
        self.assertEqual(self.cards(), [])

    def test_missing_and_broken_transcripts_are_named(self):
        """Guards against reporting "no thoughts" when the file could not be read."""
        self.hook(SCOLD)
        self.write("{broken")
        self.hook(SCOLD)
        self.write(user("q"), "{broken", agent(think("t")))
        self.hook(SCOLD)
        errors = [c["read_error"] for c in self.cards()]
        self.assertIn("FileNotFoundError", errors[0])
        self.assertIn("not a single valid", errors[1])
        self.assertIn("broken lines: 1", errors[2])

    def test_large_tool_result_does_not_hide_the_turn(self):
        """Guards against reading only the tail when one result is bigger than the tail."""
        self.write(user("the request"), agent(think("the thought")),
                   user([{"type": "tool_result", "content": "x" * (dt.TAIL_BYTES + 1000)}]))
        self.hook(SCOLD)
        self.assertEqual((self.cards()[0]["ask"], self.cards()[0]["thoughts"]), ("the request", ["the thought"]))

    def test_half_emoji_and_torn_last_line(self):
        """Guards against a crash on a lone surrogate and against gluing a card to a torn line."""
        self.dir.mkdir()
        self.journal.write_bytes(b'{"torn": ')
        self.write(user("q"), '{"type":"assistant","message":{"content":[{"type":"thinking","thinking":"\\ud83d"}]}}')
        self.hook(SCOLD)
        lines = self.journal.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(json.loads(lines[1])["thoughts_total"], 1)

    def test_unwritable_journal_uses_the_spare(self):
        """Guards against losing the card or hiding the reason; show must find the rescued card."""
        self.write(user("q"), agent(think("t")))
        self.journal.mkdir(parents=True)
        result = self.hook(SCOLD)
        self.assertIn(b"cannot write", result.stderr)
        self.assertEqual(len(self.cards(self.spare)), 1)
        shown = self.run_tool("show")
        self.assertEqual(shown.returncode, 1)  # one journal could not be read, and that is said
        self.assertIn(b"THOUGHT   t", shown.stdout)

    def test_no_journal_at_all_is_admitted(self):
        """Guards against telling the agent "saved" when nothing was saved."""
        self.write(user("q"), agent(think("t")))
        self.journal.mkdir(parents=True)
        self.spare.mkdir(parents=True)
        self.assertIn("NOT saved", self.context(self.hook(SCOLD)))

    @unittest.skipIf(os.name == "nt", "POSIX permissions")
    def test_journal_is_private(self):
        """Guards against other accounts on the machine reading your conversations."""
        self.write(user("q"), agent(think("t")))
        self.hook(SCOLD)
        self.assertEqual(self.journal.stat().st_mode & 0o077, 0)


class PruneTest(Base):
    def test_dry_run_and_atomic_apply_keep_boundary_and_invalid_lines(self):
        """Guards against accidental deletion in dry runs or losing unreadable lines."""
        from datetime import date, timedelta
        self.dir.mkdir()
        self.spare.parent.mkdir()
        cutoff = date.today() - timedelta(days=90)
        old = json.dumps({"ts": str(cutoff - timedelta(days=1)), "ask": "old"}).encode() + b"\n"
        boundary = json.dumps({"ts": str(cutoff), "ask": "boundary"}).encode() + b"\n"
        invalid = b"not-json\n" + b'{"ts":"unknown"}\n' + b"\xff\n"
        original = old + boundary + invalid
        for path in (self.journal, self.spare):
            path.write_bytes(original)
        dry = self.run_tool("prune", "--days", "90")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertEqual(dry.stdout.count(b"would remove 1 card(s)"), 2)
        self.assertEqual(dry.stdout.count(b"kept 3 unreadable"), 2)
        for path in (self.journal, self.spare):
            self.assertEqual(path.read_bytes(), original)
        result = self.run_tool("prune", "--days", "90", "--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        for path in (self.journal, self.spare):
            self.assertEqual(path.read_bytes(), boundary + invalid)
            if os.name != "nt":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.run_tool("prune", "--days", "-1").returncode, 2)
        self.assertEqual(self.run_tool("prune", "--days", "90", "--apply").returncode, 0)


class CommandsTest(Base):
    """Commands for people."""

    def test_demo_saves_nothing(self):
        """Guards against a broken first impression and against a demo card in a real journal."""
        result = self.run_tool("demo")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b"[REDACTED]", result.stdout)
        self.assertFalse(self.journal.exists() or self.spare.exists())

    def test_check_exit_codes(self):
        """Guards against scripts reading a miss or a broken list as success."""
        self.assertEqual(self.run_tool("check", "nonsense").returncode, 0)
        self.assertEqual(self.run_tool("check", "hello").returncode, 1)
        self.assertEqual(self.run_tool("check", "hello", DECISION_TRACE_WORDS="absent.json").returncode, 2)

    def test_check_names_slow_custom_patterns_without_hanging(self):
        """Guards against a custom regex monopolising the check process."""
        path = self.home / "words.json"
        path.write_text(json.dumps({"scold": ["(a+)+b", "blimey"]}), encoding="utf-8")
        started = dt.time.monotonic()
        result = self.run_tool("check", "a" * 100, DECISION_TRACE_WORDS=str(path))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn(b"slow pattern", result.stderr)
        self.assertIn(b"(a+)+b", result.stderr)
        # The subprocess timeout also includes interpreter startup and scheduling.
        self.assertLess(dt.time.monotonic() - started, 45)
        path.write_text(json.dumps({"scold": ["blimey"]}), encoding="utf-8")
        fast = self.run_tool("check", "blimey", DECISION_TRACE_WORDS=str(path))
        self.assertEqual(fast.returncode, 0, fast.stderr)
        self.assertNotIn(b"slow pattern", fast.stderr)
        bundled = self.run_tool("check", "wrong again")
        self.assertEqual(bundled.returncode, 0, bundled.stderr)
        self.assertNotIn(b"slow pattern", bundled.stderr)

    def test_trace_and_show(self):
        """Guards against wrong order, a wrong count, and exit 0 on an unreadable transcript."""
        self.write(user("q"), agent(think("t"), say("a")))
        self.assertIn(b"THOUGHT   t", self.run_tool("trace", str(self.transcript)).stdout)
        self.assertEqual(self.run_tool("trace", "absent.jsonl").returncode, 1)
        self.assertIn(b"no cards yet", self.run_tool("show").stdout)
        for number in range(3):
            self.write(user("q%d" % number), agent(think("t")))
            self.hook(SCOLD)
        shown = [json.loads(x) for x in self.run_tool("show", "2", "--json").stdout.decode().splitlines()]
        self.assertEqual([c["ask"] for c in shown], ["q1", "q2"])

    def test_json_output_survives_a_windows_code_page(self):
        """Guards against broken JSON when the console cannot show an emoji."""
        self.dir.mkdir()
        self.journal.write_text('{"answer": "\U0001f600"}\n', encoding="utf-8")
        shown = self.run_tool("show", "--json", PYTHONIOENCODING="cp1252")
        self.assertEqual(json.loads(shown.stdout)["answer"], "\U0001f600")


class SetupTest(Base):
    """install and uninstall. They edit a file that belongs to the user, so they get the strictest checks."""

    OTHER = {"model": "x", "note": "привет", "hooks": {
        "Stop": [{"hooks": [{"type": "command", "command": "bye"}]}],
        "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "mine"}]}]}}

    def put(self, data):
        self.settings.parent.mkdir(exist_ok=True)
        self.settings.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")

    def get(self):
        return json.loads(self.settings.read_text(encoding="utf-8"))

    def test_plan_changes_nothing(self):
        """Guards against writing before the user said --apply."""
        self.put(self.OTHER)
        before = self.settings.read_bytes()
        for command in ("install", "uninstall"):
            self.assertIn(b"Nothing was changed", self.run_tool(command).stdout)
        self.assertEqual(self.settings.read_bytes(), before)
        self.assertEqual([p.name for p in self.settings.parent.iterdir()], ["settings.json"])

    def test_install_run_uninstall_round_trip(self):
        """Guards against a dead hook path, duplicates on reinstall, and damage to other hooks."""
        self.put(self.OTHER)
        for _ in range(2):
            self.assertEqual(self.run_tool("install", "--apply").returncode, 0)
        groups = self.get()["hooks"]["UserPromptSubmit"]
        self.assertEqual(len(groups), 2)
        handler = groups[1]["hooks"][0]
        self.write(user("q"), agent(think("t")))
        payload = json.dumps({"prompt": SCOLD, "transcript_path": str(self.transcript)}).encode()
        env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home), DECISION_TRACE_DIR=str(self.dir))
        ran = subprocess.run([handler["command"], *handler["args"]], input=payload, env=env,
                             capture_output=True, timeout=60)
        self.assertEqual((ran.returncode, ran.stderr), (0, b""))
        self.assertEqual(len(self.cards()), 1)

        self.assertEqual(self.run_tool("uninstall", "--apply").returncode, 0)
        self.assertEqual(self.get(), self.OTHER)
        self.assertFalse((self.home / ".claude" / "hooks" / "agent-decision-trace").exists())
        self.assertEqual(len(self.cards()), 1)  # the journal stays
        backups = [json.loads(p.read_text(encoding="utf-8")) for p in self.settings.parent.glob("settings.json.bak-*")]
        self.assertIn(self.OTHER, backups)  # the original file can be restored

    def test_settings_format_round_trip(self):
        """Guards against formatting churn in tab/space-indented settings using LF or CRLF."""
        self.settings.parent.mkdir(exist_ok=True)
        for indent in (4, "\t"):
            for newline in ("\n", "\r\n"):
                for ensure_ascii in (True, False):
                    with self.subTest(indent=indent, newline=newline, ensure_ascii=ensure_ascii):
                        before = (json.dumps(self.OTHER, indent=indent, ensure_ascii=ensure_ascii)
                                  .replace("\n", newline) + newline).encode("utf-8")
                        self.settings.write_bytes(before)
                        self.assertEqual(self.run_tool("install", "--apply").returncode, 0)
                        installed = self.settings.read_bytes().decode("utf-8")
                        self.assertIn(newline + (indent if isinstance(indent, str) else " " * indent)
                                      + '"model"', installed)
                        self.assertEqual(self.run_tool("uninstall", "--apply").returncode, 0)
                        self.assertEqual(self.settings.read_bytes(), before)

    def test_no_trailing_newline_is_preserved(self):
        """Guards the common json.dumps(indent=4) file with no final newline."""
        self.settings.parent.mkdir(exist_ok=True)
        before = json.dumps(self.OTHER, indent=4).encode("utf-8")
        self.settings.write_bytes(before)
        self.assertEqual(self.run_tool("install", "--apply").returncode, 0)
        self.assertEqual(self.run_tool("uninstall", "--apply").returncode, 0)
        self.assertEqual(self.settings.read_bytes(), before)

    def test_no_settings_yet(self):
        """Guards against failing on a fresh machine and against leaving empty sections behind."""
        self.assertEqual(self.run_tool("install", "--apply").returncode, 0)
        self.assertEqual(len(self.get()["hooks"]["UserPromptSubmit"]), 1)
        self.run_tool("uninstall", "--apply")
        self.assertEqual(self.get(), {})

    def test_strange_settings_are_left_alone(self):
        """Guards against overwriting a file we do not understand."""
        for text in ("{broken", "[]", '{"hooks": []}', '{"hooks": {"UserPromptSubmit": {}}}'):
            self.put(text)
            self.assertEqual(self.run_tool("install", "--apply").returncode, 1, text)
            self.assertEqual(self.settings.read_text(encoding="utf-8"), text)

    def test_foreign_hook_that_mentions_our_file_survives(self):
        """Guards against removing somebody else's hook because its text looks similar."""
        data = {"hooks": {"UserPromptSubmit": [{"hooks": [
            {"type": "command", "command": "echo /hooks/agent-decision-trace/decision_trace.py.bak"},
            {"type": "command", "command": "cat", "args": ["/hooks/agent-decision-trace/decision_trace.py"]},
            {"type": "command", "command": "cat", "args": ["/hooks/agent-decision-trace/decision_trace.py", "-n"]},
            {"type": "command", "command": "echo", "args": ["/other/hooks/agent-decision-trace/decision_trace.py", "hook"]}]}]}}
        self.put(data)
        self.run_tool("uninstall", "--apply")
        self.assertEqual(self.get(), data)

    def test_own_files_survive_uninstall(self):
        """Guards against deleting a word list the user put next to ours."""
        self.run_tool("install", "--apply")
        mine = self.home / ".claude" / "hooks" / "agent-decision-trace" / "words" / "mine.json"
        mine.write_text("{}", encoding="utf-8")
        self.run_tool("uninstall", "--apply")
        self.assertTrue(mine.exists())


class RareCasesTest(Base):
    """Failures that are hard to meet by hand. Files, folders and errors are invented."""

    def call(self, function, *args):
        """Call a command in this process with the temporary journal. Return (result, stdout, stderr)."""
        out, err = io.StringIO(), io.StringIO()
        env = {"HOME": str(self.home), "USERPROFILE": str(self.home), "DECISION_TRACE_DIR": str(self.dir)}
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            return function(*args), out.getvalue(), err.getvalue()

    def test_blank_and_tabbed_lines_do_not_hang(self):
        """Guards against a pattern in which two parts compete for the same spaces."""
        for text in (" " * 200_000, "\t" * 200_000 + "x", "- " * 100_000, "password: " + "!a " * 70_000):
            started = dt.time.time()
            dt.scrub(text)
            self.assertLess(dt.time.time() - started, 5, repr(text[:10]))

    def test_yaml_block_with_tag_or_anchor_is_hidden(self):
        """Guards against a leak when a YAML tag stands between the name and the block sign."""
        for sign in ("!!str |", "&name >-", "&name !!str |"):
            self.assertEqual(dt.scrub("password: %s\n  hunter2\nport: 80" % sign).count("hunter2"), 0, sign)
            self.assertIn("port: 80", dt.scrub("password: %s\n  hunter2\nport: 80" % sign))

    def test_secret_inside_a_list_is_hidden(self):
        """Guards against masking only the top level of a tool input."""
        key = "sk" + "-" + "Q7" * 15
        self.assertEqual(dt.scrub_deep({"a": [key, 1]}), {"a": [dt.HIDDEN, 1]})

    def test_word_list_of_a_wrong_shape_is_reported(self):
        """Guards against a silent hook when the file is valid JSON but not a word list."""
        path = self.home / "mine.json"
        path.write_text("[]", encoding="utf-8")
        self.assertIn("expected a JSON object", dt.Words(str(path)).errors[0])
        path.write_text('{"scold": "nope", "praise": ["spot on"]}', encoding="utf-8")
        words = dt.Words(str(path))
        self.assertIn("must be a list", words.errors[0])
        self.assertEqual(dt.classify("spot on", words)[0], "praise")

    def test_hook_reports_a_broken_word_list(self):
        """Guards against hiding the reason why nothing is recorded."""
        self.assertIn(b"word list", self.hook(SCOLD, DECISION_TRACE_WORDS="absent.json").stderr)

    def test_request_beyond_the_reading_limit_is_named(self):
        """Guards against an endless read, and against a card that hides that its turn is cut."""
        self.write(user("far away"), *[agent(think("t" * 50)) for _ in range(40)])
        with mock.patch.object(dt, "TAIL_BYTES", 200), mock.patch.object(dt, "TAIL_MAX", 800):
            turn = dt.last_turn(str(self.transcript))
        self.assertEqual(turn["ask"], "")
        self.assertIn("no human request in the last", turn["error"])

    def test_valid_json_that_is_not_an_entry_is_skipped(self):
        """Guards against a crash on a bare number or list in the transcript."""
        self.write(user("q"), "5", "[1]", agent(think("t")))
        self.assertEqual(dt.last_turn(str(self.transcript))["ask"], "q")

    def test_readable_output_names_gaps(self):
        """Guards against show, trace and filters hiding that something is missing."""
        self.hook(SCOLD)
        self.assertIn("WARNING   FileNotFoundError", self.call(dt.cmd_show, 1, False)[1])
        self.assertIn("no matching cards", self.call(dt.cmd_show, 1, False, "praise")[1])
        with open(self.journal, "a", encoding="utf-8") as journal:
            journal.write("{torn\n")
        code, _, err = self.call(dt.cmd_show, 1, False)
        self.assertEqual(code, 1)
        self.assertIn("broken line 2", err)
        self.write(user("q"), agent(use("Bash", command="ls")))
        self.assertIn("ACTION    Bash", self.call(dt.cmd_trace, str(self.transcript))[1])

    def test_failed_prune_keeps_the_journal(self):
        """Guards against losing cards when the disk fails, and against leftover temporary files."""
        self.dir.mkdir()
        text = '{"ts": "2001-01-01"}\n{"no": "date"}\n'
        self.journal.write_text(text, encoding="utf-8")
        with mock.patch.object(dt.os, "replace", side_effect=OSError("disk")):
            code, _, err = self.call(dt.cmd_prune, 1, True)
        self.assertEqual(code, 1)
        self.assertIn("cannot prune", err)
        self.assertEqual(self.journal.read_text(encoding="utf-8"), text)
        self.assertEqual(list(self.dir.glob(".journal-*")), [])
        self.assertEqual(self.call(dt.cmd_prune, 1, True)[0], 0)
        self.assertEqual(self.journal.read_text(encoding="utf-8"), '{"no": "date"}\n')

    def test_probe_that_cannot_start_is_reported(self):
        """Guards against calling an unchecked pattern safe."""
        path = self.home / "mine.json"
        path.write_text('{"scold": ["nope"]}', encoding="utf-8")
        with mock.patch.object(dt.subprocess, "run", side_effect=OSError("no process")):
            self.assertIn("could not check", next(dt.slow_custom_patterns(dt.Words(str(path)), "x")))

    def test_shared_group_loses_only_our_handler(self):
        """Guards against removing a neighbour that the user put into the same group."""
        script = "/x/decision_trace.py"
        ours, others = {"args": [script, "hook"]}, [{"command": "mine"}, {"args": [script, "show"]}]
        self.assertEqual(dt.without_ours([{"hooks": [ours] + others}], script), [{"hooks": others}])

    def test_writer_waits_for_the_lock(self):
        """Guards against a card written while prune replaces the file: that card would be lost."""
        self.dir.mkdir()
        payload = json.dumps({"prompt": SCOLD, "transcript_path": "absent"}).encode()
        with ThreadPoolExecutor(1) as pool:
            with dt.journal_lock(str(self.journal)):
                writer = pool.submit(self.run_tool, "hook", stdin=payload)
                with self.assertRaises(FutureTimeout):
                    writer.result(timeout=3)
                self.assertEqual(self.cards(), [])
            self.assertEqual(writer.result(timeout=60).returncode, 0)
        self.assertEqual(len(self.cards()), 1)

    def test_failed_settings_write_keeps_the_original(self):
        """Guards against a half-written settings.json. The sample starts with a byte order mark, as on Windows."""
        path = self.home / "settings.json"
        original = b"\xef\xbb\xbf" + b'{"a": 1}'
        path.write_bytes(original)
        with mock.patch.object(dt.os, "replace", side_effect=OSError("disk")), self.assertRaises(OSError):
            dt.write_settings(str(path), {"a": 2})
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(list(self.home.glob(".settings-*")), [])
        dt.write_settings(str(path), {"a": 2})
        self.assertEqual(path.read_bytes(), b"\xef\xbb\xbf" + b'{"a": 2}')

    def test_unexpected_failure_never_blocks_the_prompt(self):
        """Guards against a non-zero exit: Claude Code could then refuse the user's prompt."""
        with mock.patch.object(dt, "run_hook", side_effect=RuntimeError("boom")):
            code, _, err = self.call(dt.main, ["hook"])
        self.assertEqual(code, 0)
        self.assertIn("RuntimeError: boom", err)

    def test_wrong_date_is_refused(self):
        """Guards against a filter that silently compares garbage."""
        for value in ("yesterday", "2026-02-31"):
            with self.assertRaises(SystemExit):
                self.call(dt.main, ["show", "--since", value])


if __name__ == "__main__":
    unittest.main()
