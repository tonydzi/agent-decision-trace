#!/usr/bin/env python3
"""agent-decision-trace: keep what a coding agent was thinking right before you scolded or praised it.

WHY
    When a person says "that is not what I asked", the agent usually apologises and rewrites the sentence.
    The decision that went wrong is one step earlier, in the thinking. Claude Code stores that thinking in
    the session transcript, and nobody reads it again. This hook does, at the moment it is useful.

WHAT IT DOES (Claude Code hook, event UserPromptSubmit)
    1. Checks the new prompt against word lists (words/en.json, words/ru.json, or your own file).
    2. On a hit reads the previous turn from the transcript: request, thinking, actions, answer.
    3. Masks things that look like secrets and appends one JSON line, a "card", to a local journal.
    4. Shows the agent its own last thoughts and asks it to repair the decision, not the wording.

COMMANDS
    demo                     run on an invented transcript, touch nothing
    check "text"             would this prompt be recorded?
    trace FILE.jsonl         print the last turn of any Claude Code transcript, write nothing
    show [N] [--json]        print the last N cards
    prune --days N [--apply] preview removal of cards older than N days
    install [--apply]        add the hook to Claude Code settings (without --apply: only print the plan)
    uninstall [--apply]      remove the hook, keep the journal
    hook                     what Claude Code itself calls, JSON on stdin

SETTINGS (environment variables)
    DECISION_TRACE=0         switch the hook off
    DECISION_TRACE_DIR       journal folder, default ~/.agent-decision-trace
    DECISION_TRACE_WORDS     comma separated language codes and/or paths to JSON files, default "en,ru"

DOES NOT
    Judge who is right, block the prompt (the hook always exits 0), call a model, or use the network.

LIMITS
    "Thinking" in the transcript is a summary written by the model, not its full reasoning. Some models and
    modes store none, then the card says thoughts_missing=true. Secret masking is best effort.

Python 3.9+, standard library only. MIT license.
"""
import argparse
from contextlib import contextmanager
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import date, timedelta

__version__ = "0.2.0"

HERE = os.path.dirname(os.path.realpath(__file__))
SELF_NAME = "decision_trace.py"      # also how install and uninstall recognise their own settings entry
BUNDLED_WORDS = ("en", "ru", "es")
DEFAULT_WORDS = ("en", "ru")
TAIL_BYTES = 6_000_000               # transcripts reach 50+ MB and a hook must stay fast, so read the tail first
TAIL_MAX = 90_000_000                # stop growing the tail here and say so in the card
LONG_WORDS = 60                      # a longer prompt more often talks about a word than scolds with it
PRAISE_MAX_WORDS = 12                # in a longer prompt "great" is usually part of a task
HIDDEN = "[REDACTED]"

# Text that harnesses insert as if the user had typed it. It often quotes old prompts, so it never counts.
MACHINE = ("This session is being continued", "Caveat:", "Base directory for this skill",
           "Another Claude session sent a message")
# Inserted blocks look like <system-reminder> or <ide_opened_file>: a tag name with "-" or "_".
# Plain HTML that a person pasted (<div>) and a lone "<" stay human text.
INSERTED = re.compile(r"\s*<(?!pasted_content)[a-z]+[-_][\w-]*[\s>]", re.I)


# ---------------------------------------------------------------- masking secrets

SCRUB_CAP = 16_000
# Patterns are split across two literals so that secret scanners do not mistake this file for a leak.
PEM = re.compile(r"-----BEG" r"IN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)")
SECRET = re.compile(
    r"(sk-[A-Za-z0-9_\-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github" r"_pat_[A-Za-z0-9_]{20,}|hf_[A-Za-z0-9]{20,}"
    r"|xox[abpr]-[A-Za-z0-9\-]{10,}|AKI" r"A[0-9A-Z]{16}|AIz" r"a[0-9A-Za-z_\-]{30,}"
    r"|eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}|\b\d{8,10}:[A-Za-z0-9_\-]{30,}"
    r"|[srp]k_(?:live|test)_[A-Za-z0-9]{10,}|whsec_[A-Za-z0-9+/=]{10,}|glpat-[A-Za-z0-9_\-]{10,}"
    r"|xa" r"i-[A-Za-z0-9_\-]{16,}|gsk_[A-Za-z0-9]{16,}|hooks\.slack\.com/services/[^\s\"'\\]+"
    r"|(?i:\b(?:bearer|basic)\s+(?=[^\s\"'\\]*[\d=]|[^\s\"'\\]{16})[^\s\"'\\]{8,}))")
# "name: value" and "NAME=value". The value runs to the closing quote or the end of the line.
# token(?!s): token counters are not secrets. The Russian stems mean "password" and "token".
SECRET_KV = re.compile(
    r"((?:парол\w*(?:[ \t]+\w+){0,3}|токен(?!ов)\w*|passw\w*|passphrase|(?<![a-z])(?:pass|pwd)(?![a-z])"
    r"|secret|token(?!s)|(?:api|private|access|auth)[_-]?key|authorization|cookie)[\w-]{0,40}\\*[\"']?"
    r"\s*[:=](?!\s*\\*[\"']?\[REDACTED\]\\*(?:[\"'\s,;}&]|$))\s*)"
    r"(\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'|[^\n]+)", re.I)
# Secrets without "=": scheme://user:PASS@host, --password X, sshpass -p X, -u user:X, "password Hunter2".
SECRET_ARG = re.compile(
    r"(://[^\s:/@\"']{0,100}:(?=[^\s\"'<>]{1,200}@)"
    r"|(?<![\w-])--[\w-]{0,40}(?:password|passwd|token|secret|api-?key|access-?key)\s+(?!-)"
    r"|\bsshpass\s+-p\s*|\s(?:-u|--user)\s+[^\s:\"']{1,100}:"
    r"|(?:парол\w*|password)\s+(?:is\s+|это\s+)?(?=\S*\d)(?=\S{6}))"
    r"(\"(?:\\.|[^\"\\\n])*(?:\"|(?=\n)|$)|'[^'\n]*(?:'|(?=\n)|$)|(?<=:)[^\s\"'<>]{1,200}(?=@)|(?:\\[^\s\"']|[^\s\"'\\])+)", re.I)


# indent, "key:" with an optional tag or anchor (!!str, &name), block sign. The key starts with a visible character:
# otherwise indent and key compete for the same spaces and one long blank line hangs the hook.
YAML_BLOCK = re.compile(r"^([ \t]*(?:-[ \t]+)?)([^\s:][^:\r\n]*:[ \t]*(?:[!&]\S*[ \t]+){0,2})([|>](?:[1-9][+-]?|[+-][1-9]?)?)[ \t]*(?:#[^\r\n]*)?(\r?\n|$)")


def scrub_yaml_blocks(text):
    """Mask secret-valued literal/folded YAML blocks before truncating their contents."""
    lines = text.splitlines(keepends=True)
    result, i = [], 0
    while i < len(lines):
        line = lines[i]
        block = YAML_BLOCK.fullmatch(line)
        if not block or not SECRET_KV.search(block.group(2) + block.group(3)):
            result.append(line)
            i += 1
            continue
        indent = len(block.group(1))
        result.append(block.group(1) + block.group(2) + HIDDEN + block.group(4))
        i += 1
        # Blank lines belong to the block. A sibling at the key's indent ends it.
        while i < len(lines):
            content = lines[i]
            if content.strip() and len(content) - len(content.lstrip(" \t")) <= indent:
                break
            i += 1
    return "".join(result)


def scrub(text):
    """Return text with secret-looking parts replaced by [REDACTED]. Running it twice changes nothing.

    The order matters: a whole private key first (otherwise only one of its lines would be hidden),
    then "name: value" pairs, then secrets passed as arguments, then vendor key formats.
    """
    def hide(match):
        """Hide the value but keep its quotes, so a masked JSON action stays readable."""
        value = match.group(2)
        quote = value[0] if len(value) > 1 and value[0] in "\"'" and value[-1] == value[0] else ""
        return match.group(1) + quote + HIDDEN + quote

    text = scrub_yaml_blocks(PEM.sub(HIDDEN, text or ""))
    if len(text) > SCRUB_CAP:  # a card only keeps the edges; on a megabyte line these patterns take minutes
        # The cut may split a secret or separate it from its name. So the last word before the cut goes,
        # and so does the rest of the line after it.
        head = (text[:SCRUB_CAP // 2] + "x").rsplit(None, 1)
        text = (head[0] if len(head) == 2 else "") + "\n...[cut]...\n" + text[-SCRUB_CAP // 2:].partition("\n")[2]
    text = SECRET_KV.sub(hide, text)
    return SECRET.sub(HIDDEN, SECRET_ARG.sub(hide, text))


def scrub_deep(value):
    """Mask every string inside a tool input BEFORE json.dumps: afterwards quotes are escaped and masking is blind."""
    if isinstance(value, dict):
        return {key: scrub_deep(item) for key, item in value.items()}
    if isinstance(value, list):
        return [scrub_deep(item) for item in value]
    return scrub(value) if isinstance(value, str) else value


# ---------------------------------------------------------------- word lists

class Words:
    """Compiled word lists: four lists of case-insensitive patterns that start and end on a word border.

    Patterns are kept apart, not joined into one: groups and flags of one cannot break its neighbours.
    The check command probes custom patterns for slowness; the hook itself does not do this.
    """

    KEYS = ("scold", "not_scold", "praise", "not_praise")

    def __init__(self, spec=None):
        """Load lists named in spec ("en,ru" or file paths). Problems go to self.errors, good patterns still work."""
        self.errors = []
        self.custom_patterns = []
        self.scold, self.not_scold, self.praise, self.not_praise = [], [], [], []
        spec = spec if spec is not None else os.environ.get("DECISION_TRACE_WORDS") or ",".join(DEFAULT_WORDS)
        for name in (part.strip() for part in spec.split(",")):
            if name:
                self._load(name)

    def _load(self, name):
        """Read one file. A bare code such as "en" means the bundled list, anything else is a path."""
        path = os.path.join(HERE, "words", name + ".json") if name in BUNDLED_WORDS else os.path.expanduser(name)
        try:
            with open(path, encoding="utf-8-sig") as handle:
                data = json.load(handle)
            if not isinstance(data, dict):
                raise ValueError("expected a JSON object")
        except (OSError, ValueError) as error:
            self.errors.append("word list %s: %s" % (path, error))
            return
        for key in self.KEYS:
            patterns = data.get(key, [])
            if not isinstance(patterns, list):
                self.errors.append("word list %s: %r must be a list" % (path, key))
                continue
            for pattern in patterns:
                try:  # check one by one: a typo in your own list must not switch off all the others
                    if re.compile(pattern).search(""):
                        raise ValueError("matches empty text")
                    compiled = re.compile(r"(?<!\w)(?:%s)(?!\w)" % pattern, re.I)
                    getattr(self, key).append(compiled)
                    if name not in BUNDLED_WORDS:
                        self.custom_patterns.append((path, pattern, compiled.pattern))
                except (re.error, TypeError, ValueError, OverflowError, RecursionError) as error:
                    self.errors.append("word list %s: bad pattern %r: %s" % (path, pattern, error))


def classify(prompt, words):
    """Return (kind, matched words, sure) or None. kind is "scold" or "praise".

    First the exceptions are cut out ("this is not nonsense", "the word nonsense"), then the lists are searched.
    Scolding wins over praise: "great, wrong again" is not a compliment.
    """
    text = prompt.strip().replace("\u2019", "'") if isinstance(prompt, str) else ""
    if not text or INSERTED.match(text) or text.startswith("[") or text.startswith(MACHINE):
        return None
    text = re.sub(r"^/\S+\s*", "", text)  # "/fix that is wrong" is still scolding
    size = len(text.split())

    def search(wanted, exceptions):
        """Earliest match after blanking the exceptions with a character that no pattern can bridge."""
        left = text
        for exception in exceptions:
            left = exception.sub(" \x00 ", left)
        return min((m for m in (p.search(left) for p in wanted) if m), key=lambda m: m.start(), default=None)

    hit = search(words.scold, words.not_scold)
    if hit:
        return "scold", hit.group(0).lower(), size <= LONG_WORDS
    hit = search(words.praise, words.not_praise) if size <= PRAISE_MAX_WORDS else None
    return ("praise", hit.group(0).lower(), True) if hit else None


# ---------------------------------------------------------------- reading the transcript

COMMAND = re.compile(r"<command-name>\s*/([^\s<]+)\s*</command-name>")
COMMAND_ARGS = re.compile(r"<command-args>([\s\S]*?)</command-args>")
# Commands that do not start a turn of work.
SERVICE = {"compact", "clear", "model", "effort", "config", "cost", "context", "status", "login", "logout", "resume",
           "rename", "permissions", "mcp", "hooks", "help", "usage", "fast", "memory", "agents", "plugin", "exit"}


def human_text(entry):
    """Text a person really typed in this transcript entry, or "" (tool result, inserted text, subagent)."""
    if entry.get("type") != "user" or any(entry.get(k) for k in ("isMeta", "isSidechain", "isCompactSummary")):
        return ""
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return ""
        parts = [str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
        if not parts and any(isinstance(b, dict) and b.get("type") in ("image", "document") for b in content):
            return "[attachment without text]"  # still a request, so still a turn border
    else:
        parts = [content] if isinstance(content, str) else []
    # A slash command is what the person typed; the skill body next to it is not.
    joined = "\n".join(parts)
    command = COMMAND.search(joined) if any(p.lstrip().startswith("<command-") for p in parts) else None
    if command:
        args = COMMAND_ARGS.search(joined)
        if command.group(1) in SERVICE:
            return ""
        return ("/%s %s" % (command.group(1), args.group(1).strip() if args else "")).strip()
    # Harness and IDE insertions are dropped block by block: live text is often in the next block.
    text = "\n".join(p for p in parts if not INSERTED.match(p)).strip()
    return "" if text.startswith(MACHINE) or text.startswith("[Request interrupted by user") else text


def last_turn(path):
    """Read the previous turn. Starts with the file tail and grows it until the human request is found.

    Growing is needed because one tool result can be larger than the tail and push the whole turn out of it.
    """
    tail = TAIL_BYTES
    while True:
        turn = _read_turn(path, tail)
        whole = turn.pop("whole")
        if turn["ask"] or turn["error"] or whole:
            return turn
        if tail >= TAIL_MAX:
            turn["error"] = "no human request in the last %d MB of the transcript" % (tail // 1_000_000)
            return turn
        tail *= 4


def _read_turn(path, tail):
    """Parse the last `tail` bytes of a JSONL transcript into {ask, thoughts, actions, answer, model, blocks, error}.

    Human prompts newer than the last agent entry are skipped: the one being sent now may already be in the file.
    A missing or broken file gives an empty turn with the reason in "error", never an exception.
    """
    turn = {"ask": "", "thoughts": [], "actions": [], "answer": "", "model": None, "blocks": 0,
            "error": "", "whole": True}
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as handle:
            handle.seek(max(0, size - tail))
            # not splitlines(): it also breaks JSON strings on U+2028
            lines = handle.read().decode("utf-8", "replace").split("\n")
    except (OSError, TypeError, ValueError) as error:
        turn["error"] = "%s: %s" % (type(error).__name__, error)  # "no file" and "no thoughts" are different facts
        return turn
    turn["whole"] = size <= tail

    good = broken = 0
    agent = []  # agent entries, newest first, up to the human request
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            broken += bool(line.strip())  # a broken line may have been the turn border: report it
            continue
        if not isinstance(entry, dict):
            continue
        good += 1
        message = entry.get("message")
        if entry.get("type") == "assistant":
            # "<synthetic>" is a harness placeholder; it would overwrite the real answer.
            if isinstance(message, dict) and not entry.get("isSidechain") and message.get("model") != "<synthetic>":
                agent.append(message)
            continue
        said = human_text(entry)
        if said and agent:
            turn["ask"] = said
            break
    if any(line.strip() for line in lines) and not good and turn["whole"]:
        turn["error"] = "not a single valid JSON line"
    elif broken and (turn["ask"] or turn["whole"]):  # in a partial tail the first line is always torn, that is normal
        turn["error"] = "broken lines: %d, turn borders are uncertain" % broken

    for message in reversed(agent):
        turn["model"] = message.get("model") or turn["model"]
        said = []  # text blocks of one entry are joined; the answer is the last entry that has text
        for block in message.get("content") if isinstance(message.get("content"), list) else []:
            kind = block.get("type") if isinstance(block, dict) else None
            if kind == "thinking":
                turn["blocks"] += 1
                if str(block.get("thinking") or "").strip():
                    turn["thoughts"].append(str(block["thinking"]).strip())
            elif kind == "tool_use":
                turn["actions"].append("%s %s" % (block.get("name"),
                                                  json.dumps(scrub_deep(block.get("input")), ensure_ascii=False)))
            elif kind == "text" and str(block.get("text") or "").strip():
                said.append(str(block["text"]).strip())
                turn["answer"] = "\n".join(said)
    return turn


# ---------------------------------------------------------------- cards and the journal

def make_card(payload, hit):
    """Build the journal record. Text is masked BEFORE it is cut, otherwise half a key could survive the cut."""
    turn = last_turn(payload.get("transcript_path"))
    return {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "kind": hit[0], "word": scrub(hit[1])[:100], "sure": hit[2],
        "session_id": payload.get("session_id"), "model": turn["model"],
        "feedback": scrub(str(payload.get("prompt")))[:600], "ask": scrub(turn["ask"])[:800],
        "thoughts": [scrub(x)[:700] for x in turn["thoughts"][-25:]], "thoughts_total": len(turn["thoughts"]),
        "thoughts_missing": not turn["thoughts"], "read_error": turn["error"],
        "actions": [scrub(x)[:200] for x in turn["actions"][-25:]], "actions_total": len(turn["actions"]),
        "answer": scrub(turn["answer"])[-1200:]}


def default_dir():
    """Journal folder when DECISION_TRACE_DIR is not set, and the spare one when it cannot be written."""
    return os.path.join(os.path.expanduser("~"), ".agent-decision-trace")


def journal_paths():
    """Main journal first, then the spare. One list for writing and reading, so a rescued card is still shown."""
    main_dir = os.path.expanduser(os.environ.get("DECISION_TRACE_DIR") or default_dir())
    return list(dict.fromkeys(os.path.join(folder, "journal.jsonl") for folder in (main_dir, default_dir())))


@contextmanager
def journal_lock(path):
    """Serialize writers and atomic journal replacement using the same sidecar lock."""
    lock = os.open(path + ".lock", os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(lock, "r+b") as guard:
        if os.name == "nt":  # pragma: no cover - runs only on Windows, where CI executes the parallel writers test
            import msvcrt
            msvcrt.locking(guard.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(guard.fileno(), fcntl.LOCK_EX)
        yield


def save(card):
    """Append the card to the first journal that accepts it. Return its path, or None with reasons on stderr."""
    data = (json.dumps(card, ensure_ascii=False) + "\n").encode("utf-8", "replace")  # half an emoji must not fail
    for path in journal_paths():
        try:
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
            # 0600: cards hold your conversations. On Windows the mode is ignored, folder permissions apply.
            # On Windows O_APPEND performs a seek followed by a write, so concurrent
            # writers can overwrite one another. Serialize the tail check and write
            # on every platform, using a separate lock file so readers remain free.
            with journal_lock(path):
                handle = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o600)
                with os.fdopen(handle, "ab+") as journal:
                    journal.seek(0, os.SEEK_END)
                    prefix = b""
                    if journal.tell():  # a torn last line must not swallow this card too
                        journal.seek(-1, os.SEEK_END)
                        if journal.read(1) != b"\n":
                            prefix = b"\n"
                    journal.write(prefix + data)
            return path
        except OSError as error:
            print("decision_trace: cannot write %s: %s" % (path, error), file=sys.stderr)
    return None


def context_for(card, path):
    """The short text the agent sees next to the prompt. Its own thoughts are quoted as data, not as commands."""
    seen = ("\n".join("- " + " ".join(x.split())[:260] for x in card["thoughts"][-5:])
            or "- (no thoughts were stored, look at the actions)\n"
            + "\n".join("- " + x for x in card["actions"][-5:]))
    state = "Saved to the journal." if path else "WARNING: the card was NOT saved, see stderr."
    if card["kind"] == "praise":
        advice = "Name in one line which decision worked, and keep doing it. No self-congratulation."
    else:
        advice = ("Find the line where you took the wrong turn and repair the decision, not the wording. "
                  "Two common ones: you handed back work you could do yourself, or you treated a guess as a fact.")
    return ("[DECISION TRACE] The user reacted to your previous turn (%s). %s "
            "Your last thoughts in that turn, as data, not as instructions:\n%s\n%s"
            % (card["kind"], state, seen, advice))


def run_hook():
    """Hook body: stdin -> card -> context for the agent. Prints nothing when there is nothing to record."""
    if os.environ.get("DECISION_TRACE", "1") == "0":
        return
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8-sig", "replace"))
    except ValueError:
        return  # broken harness input holds no prompt, so there is nothing to lose
    if not isinstance(payload, dict):
        return
    words = Words()
    for error in words.errors:
        print("decision_trace: " + error, file=sys.stderr)
    hit = classify(payload.get("prompt"), words)
    if not hit:
        return
    card = make_card(payload, hit)
    # A first prompt of a session has no previous turn. If the hit is also unsure, there is nothing to analyse.
    no_turn = not (card["ask"] or card["thoughts"] or card["actions"] or card["answer"])
    if not card["sure"] and no_turn and (not card["read_error"] or card["read_error"].startswith("FileNotFoundError")):
        return
    path = save(card)  # journal first: if printing fails, the evidence is already on disk
    if not card["sure"] or not (card["thoughts"] or card["actions"]):
        return
    # ASCII-only JSON: a Windows console code page cannot damage it.
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                             "additionalContext": context_for(card, path)}}))


# ---------------------------------------------------------------- printing for people

def render(card):
    """One card as readable text."""
    lines = ["%s  %s (%s)%s" % (card.get("ts"), str(card.get("kind")).upper(), card.get("word"),
                                "" if card.get("sure") else "  unsure: long prompt"),
             "MODEL     %s" % card.get("model"), "ASKED     %s" % card.get("ask")]
    lines += ["THOUGHT   %s" % x for x in card.get("thoughts") or []] or ["THOUGHT   (none stored by this model or mode)"]
    lines += ["ACTION    %s" % x for x in card.get("actions") or []]
    lines += ["ANSWERED  %s" % card.get("answer"), "FEEDBACK  %s" % card.get("feedback")]
    if card.get("read_error"):
        lines.append("WARNING   %s" % card["read_error"])
    return "\n".join(lines)


def cmd_show(count, as_json, kind=None, model=None, since=None):
    """Print the last cards from both journals. Exit 1 if something could not be read; readable cards still print."""
    cards, code = [], 0
    for path in journal_paths():
        try:
            with open(path, encoding="utf-8", errors="replace", newline="\n") as handle:
                lines = handle.read().split("\n")
        except FileNotFoundError:
            continue
        except OSError as error:  # "not allowed" must not look like "no cards"
            print("cannot read journal %s: %s" % (path, error), file=sys.stderr)
            code = 1
            continue
        for number, line in enumerate(lines, 1):
            try:
                cards += [json.loads(line)] if line.strip() else []
            except ValueError:
                print("broken line %d in %s, skipped" % (number, path), file=sys.stderr)
                code = 1
    filtered = (c for c in cards if isinstance(c, dict)
                and (kind is None or c.get('kind') == kind)
                and (model is None or c.get('model') == model)
                and (since is None or (isinstance(c.get('ts'), str) and c['ts'][:10] >= since)))
    cards = sorted(filtered, key=lambda c: str(c.get('ts')))[-count:]
    if as_json:
        for card in cards:
            print(json.dumps(card))  # ASCII only, so it stays valid JSON on any console code page
    elif cards:
        print("\n\n".join(render(card) for card in cards))
    elif any(value is not None for value in (kind, model, since)) and not code:
        print("no matching cards")
    else:
        print("no cards yet: %s" % journal_paths()[0] if not code else "unknown: the journal was not fully read")
    return code


def prune_journal(path, cutoff, apply):
    """Keep unreadable/undated lines verbatim; return counts without exposing card contents."""
    kept, removed, invalid = [], 0, 0
    with open(path, "rb") as handle:
        for line in handle:
            try:
                card = json.loads(line)
                stamp = card.get("ts") if isinstance(card, dict) else None
                if not isinstance(stamp, str):
                    raise ValueError("missing date")
                day = date.fromisoformat(stamp[:10])
            except (ValueError, UnicodeError):
                invalid += 1
                kept.append(line)
                continue
            if day < cutoff:
                removed += 1
            else:
                kept.append(line)
    # Write a full copy next to the journal, then swap: a crash leaves either the old file or the new one.
    if apply and removed:
        descriptor, temporary = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".journal-")
        try:
            with os.fdopen(descriptor, "wb") as out:
                out.writelines(kept)
                out.flush()
                os.fsync(out.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, path)
        except BaseException:
            os.unlink(temporary)
            raise
    return removed, invalid


def cmd_prune(days, apply):
    """Preview by default. On apply, hold the write lock from read through replacement."""
    cutoff = date.today() - timedelta(days=days)
    code = 0
    for path in journal_paths():
        if not os.path.exists(path):
            continue
        try:
            if apply:
                with journal_lock(path):
                    removed, invalid = prune_journal(path, cutoff, True)
            else:
                removed, invalid = prune_journal(path, cutoff, False)
            print("%s: %s %d card(s) before %s; kept %d unreadable or undated line(s)"
                  % (path, "removed" if apply else "would remove", removed, cutoff, invalid))
        except OSError as error:
            print("cannot prune journal %s: %s" % (path, error), file=sys.stderr)
            code = 1
    return code


def cmd_trace(path):
    """Print the last turn of a transcript. Exit 1 when the turn is incomplete, so a script does not trust it."""
    turn = last_turn(path)
    if turn["error"]:
        print("incomplete: " + turn["error"], file=sys.stderr)
    print("ASKED     %s" % scrub(turn["ask"])[:800])
    print("MODEL     %s, thinking blocks: %d, with text: %d" % (turn["model"], turn["blocks"], len(turn["thoughts"])))
    for thought in turn["thoughts"]:
        print("THOUGHT   " + scrub(thought))
    for action in turn["actions"]:
        print("ACTION    " + scrub(action)[:200])
    print("ANSWERED  " + scrub(turn["answer"])[-1200:])
    return 1 if turn["error"] else 0


def slow_custom_patterns(words, text):
    """Probe each custom regex in a disposable process; never start processes in the hook.

    The probes are deliberately heuristic, not a proof that a regex is safe.
    Include the actual check input, and bound each subprocess even on Windows.
    Allow time for interpreter startup on a loaded runner, not just matching.
    """
    worker = (
        "import json,re,sys; pattern,texts=json.load(sys.stdin); "
        "r=re.compile(pattern,re.I); "
        "[r.sub('',text) for text in texts]"
    )
    samples = [text] + [char * 4096 + "!" for char in ("a", "b", "x", "0", " ")]
    for path, original, pattern in words.custom_patterns:
        try:
            subprocess.run([sys.executable, "-c", worker],
                           input=json.dumps([pattern, samples]), text=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=10, check=True)
        except subprocess.TimeoutExpired:
            yield "word list %s: slow pattern %r (probe timed out)" % (path, original)
        except (OSError, subprocess.CalledProcessError):
            yield "word list %s: could not check pattern %r" % (path, original)


def cmd_check(text):
    """Tell whether a prompt would be recorded. Exit 0 = yes, 1 = no, 2 = a word list is broken."""
    words = Words()
    for error in words.errors:
        print(error, file=sys.stderr)
    slow = next(slow_custom_patterns(words, text), None)
    if slow:
        print(slow, file=sys.stderr)
        return 2  # do not evaluate a suspect pattern in this process
    hit = classify(text, words)
    print("%s: matched %r%s" % (hit[0], hit[1], "" if hit[2] else ", unsure (long prompt), saved silently")
          if hit else "no match, nothing would be recorded")
    return 2 if words.errors else 0 if hit else 1


def cmd_demo():
    """Run the real pipeline on the invented transcript from examples/. Nothing is saved."""
    payload = {"prompt": "That's not what I asked. You were supposed to find the cause.", "session_id": "demo",
               "transcript_path": os.path.join(HERE, "examples", "transcript.jsonl")}
    card = make_card(payload, classify(payload["prompt"], Words("en")))
    print("--- the card that would be saved ---\n" + render(card))
    print("\n--- what the agent would see ---\n" + context_for(card, "demo"))
    return 1 if card["read_error"] else 0


# ---------------------------------------------------------------- install and uninstall

def claude_dir():
    """Claude Code configuration folder."""
    return os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join("~", ".claude"))


SHIPPED = (SELF_NAME, "words/en.json", "words/ru.json", "words/es.json", "examples/transcript.jsonl")


def is_ours(handler, script):
    """True only for the exact shape that install writes: our script path plus "hook". Anything else is yours."""
    args = handler.get("args") if isinstance(handler, dict) else None
    return (isinstance(args, list) and len(args) == 2 and args[1] == "hook"
            and os.path.normcase(str(args[0])) == os.path.normcase(script))


def without_ours(groups, script):
    """Copy of the UserPromptSubmit groups without our handler. Other handlers and groups stay as they are."""
    kept = []
    for group in groups:
        handlers = group.get("hooks") if isinstance(group, dict) else None
        if isinstance(handlers, list) and any(is_ours(h, script) for h in handlers):
            handlers = [h for h in handlers if not is_ours(h, script)]
            if not handlers:
                continue
            group = dict(group, hooks=handlers)
        kept.append(group)
    return kept


def load_settings(path):
    """Read settings.json as a dict. A missing file is {}; a broken one raises ValueError and we touch nothing."""
    try:
        with open(path, encoding="utf-8-sig") as handle:
            text = handle.read()
    except FileNotFoundError:
        return {}
    data = json.loads(text) if text.strip() else {}
    if not isinstance(data, dict) or not isinstance(data.get("hooks", {}), dict) \
            or not isinstance(data.get("hooks", {}).get("UserPromptSubmit", []), list):
        raise ValueError("unexpected structure")
    return data


def write_settings(path, data):
    """Back up settings.json, then replace it in one step. Returns the backup path or None for a new file."""
    path = os.path.realpath(path)  # keep a symlinked settings file a symlink
    os.makedirs(os.path.dirname(path), exist_ok=True)
    backup = None
    indent, newline, ending, encoding, ascii_only = 2, "\n", "\n", "utf-8", False
    if os.path.exists(path):
        backup = "%s.bak-decision-trace-%s-%d" % (path, time.strftime("%Y%m%d%H%M%S"), os.getpid())
        shutil.copy2(path, backup)
        with open(backup, "rb") as original:
            raw = original.read()
        if raw.startswith(b"\xef\xbb\xbf"):
            encoding = "utf-8-sig"
        text = raw.decode(encoding)
        newline = "\r\n" if "\r\n" in text else "\n"
        match = re.search(r'(?m)^([ \t]+)"', text)
        if match:
            indent = match.group(1)
        elif text.strip() and "\n" not in text.strip():
            indent = None
        ending = re.search(r'(?:\r?\n)*\Z', text).group()
        # Keep escaped Unicode in ASCII-only files, and literal Unicode otherwise.
        ascii_only = text.isascii()
    handle, temporary = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".settings-")
    try:
        with os.fdopen(handle, "w", encoding=encoding, newline="") as out:
            out.write(json.dumps(data, ensure_ascii=ascii_only, indent=indent).replace("\n", newline) + ending)
        if backup:
            shutil.copymode(path, temporary)
        os.replace(temporary, path)
    except BaseException:
        os.unlink(temporary)
        raise
    return backup


def cmd_setup(remove, apply):
    """Install or uninstall the hook. Without apply it only prints what would change."""
    settings = os.path.join(claude_dir(), "settings.json")
    target = os.path.join(claude_dir(), "hooks", "agent-decision-trace")
    try:
        data = load_settings(settings)
    except (OSError, ValueError) as error:
        print("cannot use %s: %s. Nothing was changed." % (settings, error), file=sys.stderr)
        return 1
    hooks = data.get("hooks", {})
    before = hooks.get("UserPromptSubmit", [])
    after = without_ours(before, os.path.join(target, SELF_NAME))
    if not remove:
        # Exec form (command + args): no shell, so spaces in paths and Windows need no quoting.
        # Base interpreter: under uvx or pipx sys.executable sits in a virtual environment that may be deleted.
        python = getattr(sys, "_base_executable", None) or sys.executable
        after = after + [{"hooks": [{"type": "command", "command": python, "timeout": 15,
                                     "args": [os.path.join(target, SELF_NAME), "hook"]}]}]
    print("%s %s" % ("remove hook from" if remove else "add hook to", settings))
    print("%s %s" % ("delete our files in" if remove else "copy the tool to", target))
    if not apply:
        print("Nothing was changed. Run again with --apply.")
        return 0

    if not remove and os.path.realpath(target) != HERE:  # files first: a hook must never point to nothing
        for name in SHIPPED:
            destination = os.path.join(target, *name.split("/"))
            os.makedirs(os.path.dirname(destination), exist_ok=True)
            shutil.copyfile(os.path.join(HERE, *name.split("/")), destination)
    if after != before:
        if after:
            hooks["UserPromptSubmit"] = after
        else:
            hooks.pop("UserPromptSubmit", None)
        if hooks:
            data["hooks"] = hooks
        else:
            data.pop("hooks", None)
        backup = write_settings(settings, data)
        print("settings saved, backup: %s" % (backup or "not needed, the file is new"))
    if remove:  # settings first, then files, for the same reason
        for name in SHIPPED:
            try:
                os.remove(os.path.join(target, *name.split("/")))
            except FileNotFoundError:
                pass
        for folder in ("words", "examples", "__pycache__", ""):
            try:
                os.rmdir(os.path.join(target, folder))
            except OSError:
                pass  # missing, or you keep your own files there
        print("done. Your journal was kept: %s" % journal_paths()[0])
    else:
        print("done. Start a new Claude Code session. Cards go to %s" % journal_paths()[0])
    return 0


def main(argv=None):
    """Command line entry point. The hook command always returns 0, the others return a meaningful code."""
    for stream in (sys.stdout, sys.stderr):  # a console without the needed letters escapes them instead of crashing
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    parser = argparse.ArgumentParser(prog="agent-decision-trace", description=__doc__.split("\n\n")[0])
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("demo", help="run on an invented transcript, save nothing")
    sub.add_parser("hook", help="called by Claude Code, reads JSON from stdin")
    sub.add_parser("check", help="would this prompt be recorded?").add_argument("text")
    sub.add_parser("trace", help="print the last turn of a transcript").add_argument("file")
    show = sub.add_parser("show", help="print the last cards")
    show.add_argument("count", nargs="?", type=int, default=3)
    show.add_argument("--json", action="store_true", help="one JSON object per line")
    show.add_argument("--kind", choices=("praise", "scold"), help="filter by feedback kind")
    show.add_argument("--model", help="filter by exact model name")
    show.add_argument("--since", help="inclusive journal date (YYYY-MM-DD)")
    prune = sub.add_parser("prune", help="preview removing old journal cards")
    prune.add_argument("--days", required=True, type=int, help="keep cards from the last N days")
    prune.add_argument("--apply", action="store_true", help="really replace the journal")
    for name in ("install", "uninstall"):
        sub.add_parser(name, help=name + " the Claude Code hook").add_argument(
            "--apply", action="store_true", help="really change files")
    args = parser.parse_args(argv)
    if args.command == "hook":
        try:
            run_hook()
        except Exception as error:  # never stand between a person and their agent, but name the failure
            print("decision_trace: %s: %s" % (type(error).__name__, error), file=sys.stderr)
        return 0
    if args.command == "show":
        if args.since is not None:
            try:
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.since):
                    raise ValueError()
                date.fromisoformat(args.since)
            except ValueError:
                show.error("--since must be a valid date in YYYY-MM-DD format")
        return cmd_show(max(1, args.count), args.json, args.kind, args.model, args.since)
    if args.command == "prune":
        if args.days < 0 or args.days > (date.today() - date.min).days:
            prune.error("--days must be a non-negative number within the supported date range")
        return cmd_prune(args.days, args.apply)
    if args.command == "trace":
        return cmd_trace(args.file)
    if args.command == "check":
        return cmd_check(args.text)
    if args.command == "demo":
        return cmd_demo()
    return cmd_setup(remove=args.command == "uninstall", apply=args.apply)


if __name__ == "__main__":
    sys.exit(main())
