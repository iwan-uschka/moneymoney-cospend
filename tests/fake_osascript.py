"""A stand-in for `osascript` so no test ever opens a real dialog.

Answers come from the JSON list in FAKE_OSA_ANSWERS, one entry per call:
{"out": "...", "rc": 0, "err": ""}. With no answer left it fails like a
dialog that cannot be shown. Every call appends {"argv", "stdin"} to FAKE_OSA_LOG.

Started with the setup window script (wizard.js) it plays the window instead,
see wizard() below. Without FAKE_WIZARD_ACTIONS it fails to start, so tests
that script only dialogs exercise the fallback from the window to the dialogs.
"""

import json
import os
import sys
import time


def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def wizard():
    """Window stand-in. Logs argv and every command to FAKE_WIZARD_LOG.

    FAKE_WIZARD_ACTIONS is a JSON list consumed once per screen with buttons:
      {"click": id, "value": "..."}  answer "shown", then that button event
      {"raw": "text"}                write a raw line first, then take the next action
      {"error": "message"}           answer the screen with an error event
      {"die": code}                  exit at once (the window crashed mid-step)
      {"close": true}                the user clicks the close button: "shown", "closed", "bye", exit 0
      {"linger": true}               "shown", "bye", then stays alive for 30 seconds without exiting
      {"mute": true}                 sends nothing for this screen (no "shown"), keeps reading commands
    A first action {"start": "die"} exits before "ready", {"start": "hang"} never sends it,
    any other "start" value exits at once with an "unknown start action" error.
    Busy screens (no buttons) only get "shown", unless the next action is {"close": "busy"}:
    then the user closes the window while that busy screen shows. A "status" command
    (new busy text) only gets "shown" and uses no action.
    """
    log = open(os.environ["FAKE_WIZARD_LOG"], "a")
    log.write(json.dumps({"argv": sys.argv[1:]}) + "\n")
    log.flush()
    path = os.environ.get("FAKE_WIZARD_ACTIONS")
    if not path or not os.path.exists(path):
        print("fake osascript: no scripted window", file=sys.stderr)
        return 1
    with open(path) as fh:
        actions = json.load(fh)
    if actions and "start" in actions[0]:
        mode = actions[0]["start"]
        if mode == "die":
            print("execution error: Error: window failed (-2700)", file=sys.stderr)
            return 1
        if mode == "hang":
            time.sleep(30)
            return 1
        print("fake osascript: unknown start action %r" % mode, file=sys.stderr)
        return 1
    emit({"event": "ready"})
    for line in sys.stdin:
        log.write(line)
        log.flush()
        command = json.loads(line)
        if command["cmd"] == "quit":
            emit({"event": "bye"})
            return 0
        if command["cmd"] == "status":
            emit({"event": "shown"})
            continue
        if not command["buttons"] and not command["cancel"]:
            emit({"event": "shown"})
            if actions and actions[0].get("close") == "busy":
                emit({"event": "closed"})
                emit({"event": "bye"})
                return 0
            continue
        while True:
            if not actions:
                print("fake osascript: no scripted window action left", file=sys.stderr)
                return 1
            action = actions.pop(0)
            if "raw" in action:
                sys.stdout.write(action["raw"] + "\n")
                sys.stdout.flush()
                continue
            if "error" in action:
                emit({"event": "error", "message": action["error"]})
            elif "close" in action:
                emit({"event": "shown"})
                emit({"event": "closed"})
                emit({"event": "bye"})
                return 0
            elif "die" in action:
                print("fake window crashed", file=sys.stderr)
                return action["die"]
            elif "mute" in action:
                pass  # never answers this screen, keeps reading commands
            elif "linger" in action:
                emit({"event": "shown"})
                emit({"event": "bye"})
                time.sleep(30)
                return 0
            else:
                emit({"event": "shown"})
                emit({"event": "button", "id": action["click"], "value": action.get("value", "")})
            break
    return 0


def main():
    if len(sys.argv) > 3 and sys.argv[1:3] == ["-l", "JavaScript"] and sys.argv[3].endswith("wizard.js"):
        return wizard()
    script_args = sys.argv[3:] if sys.argv[1:2] == ["-l"] else sys.argv[1:]  # skip "-l JavaScript"
    stdin = sys.stdin.read() if script_args[:1] == ["-"] else ""
    with open(os.environ["FAKE_OSA_LOG"], "a") as fh:
        fh.write(json.dumps({"argv": sys.argv[1:], "stdin": stdin}) + "\n")
    path = os.environ["FAKE_OSA_ANSWERS"]
    try:
        with open(path) as fh:
            answers = json.load(fh)
    except FileNotFoundError:
        answers = []
    if not answers:
        print("fake osascript: no scripted answer (tests never show real dialogs)", file=sys.stderr)
        return 1
    answer = answers.pop(0)
    with open(path, "w") as fh:
        json.dump(answers, fh)
    sys.stdout.write(answer.get("out", ""))
    sys.stderr.write(answer.get("err", ""))
    return answer.get("rc", 0)


if __name__ == "__main__":
    sys.exit(main())
