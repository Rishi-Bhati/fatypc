#!/usr/bin/python3 -I
"""gemini-inbox: the Gemini side of the ask-gemini bridge.

Gemini runs these through fatmpc-mcp's run_command:
  gemini-inbox answer <project> <qid> <<'END_OF_ANSWER'   save an answer (stdin), then wait
  gemini-inbox wait <project>                              wait for the next question
Waiting blocks for up to ~90 seconds and prints the next unanswered question from
<project>/.gemini/questions/, or NO_QUESTION, or SESSION_OVER once the session window closes.
"""
import fcntl
import json
import os
import re
import sys
import time
from contextlib import contextmanager
from pathlib import Path

MAX_WAIT = 90


@contextmanager
def locked(d: Path):
    with open(d / ".bridge.lock", "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def load(d: Path) -> dict:
    try:
        return json.loads((d / "bridge.json").read_text())
    except (OSError, ValueError):
        return {}


def save(d: Path, st: dict) -> None:
    tmp = d / "bridge.json.tmp"
    tmp.write_text(json.dumps(st, indent=1))
    os.replace(tmp, d / "bridge.json")


def qnum(p: Path) -> int:
    m = re.fullmatch(r"q(\d+)\.md", p.name)
    return int(m.group(1)) if m else -1


def mins(s: float) -> str:
    s = max(0, int(s))
    return f"{s // 60}m{s % 60:02d}s"


def wait(project: str) -> int:
    root = Path(project).resolve()
    d = root / ".gemini"
    if not (d / "bridge.json").exists():
        print(f"SESSION_OVER: no bridge session in {root}. Stop and reply with one short line.")
        return 0
    t0 = time.time()
    while True:
        now = time.time()
        with locked(d):
            st = load(d)
            s = st.get("session") or {}
            if now >= s.get("deadline", 0):
                print("SESSION_OVER: the question window has closed. Stop looping and reply in the "
                      "chat with one short line saying you're done.")
                return 0
            s["heartbeat"] = now
            delivered = set(st.setdefault("delivered", []))
            pending = sorted(
                (p for p in (d / "questions").glob("q*.md")
                 if qnum(p) >= 0 and p.stem not in delivered and not (d / "answers" / p.name).exists()),
                key=qnum)
            if pending:
                q = pending[0]
                st["delivered"].append(q.stem)
                save(d, st)
                print(f"QUESTION {q.stem} (session ends in {mins(s['deadline'] - now)})\n"
                      f"Research it, then hand in your complete Markdown answer by piping it into "
                      f"`gemini-inbox answer {root} {q.stem}` with run_command.\n"
                      f"=== Question {q.stem} ===\n{q.read_text()}\n=== End of question ===")
                return 0
            save(d, st)
            left = s["deadline"] - now
        if now - t0 >= min(MAX_WAIT, left):
            print(f"NO_QUESTION yet (session ends in {mins(left)}). Run `gemini-inbox wait {root}` again now.")
            return 0
        time.sleep(2)


def answer(project: str, qid: str) -> int:
    d = Path(project).resolve() / ".gemini"
    if not re.fullmatch(r"q\d+", qid) or not (d / "questions" / f"{qid}.md").exists():
        print(f"ERROR: there is no question {qid} in {d / 'questions'}.")
        return 1
    text = sys.stdin.read().strip()
    if not text:
        print("ERROR: the answer was empty. Pass it on stdin with a quoted heredoc.")
        return 1
    tmp = d / "answers" / f".{qid}.md.tmp"
    tmp.write_text(text + "\n")
    os.replace(tmp, d / "answers" / f"{qid}.md")
    print(f"Saved answer {qid} ({len(text)} chars). Waiting for the next question...")
    return wait(project)


USAGE = "usage: gemini-inbox wait <project-dir> | gemini-inbox answer <project-dir> <qid> < answer.md"

if __name__ == "__main__":
    a = sys.argv[1:]
    if a[:1] == ["wait"] and len(a) == 2:
        sys.exit(wait(a[1]))
    if a[:1] == ["answer"] and len(a) == 3:
        sys.exit(answer(a[1], a[2]))
    print(USAGE, file=sys.stderr)
    sys.exit(2)
