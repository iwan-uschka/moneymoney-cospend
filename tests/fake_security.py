"""A stand-in for macOS `security`, used by tests through a wrapper put first on PATH.

Items live in the JSON file named by FAKE_SECURITY_DB, keyed "service|account".
Every call appends {"argv": [...], "stdin": "..."} to FAKE_SECURITY_LOG.
FAKE_SECURITY_MODE: "" normal, "locked" (every command fails like a locked
keychain), "denied" (reads fail like a refused access prompt), "readonly"
(interactive adds are ignored, like a write that silently failed).
"""

import json
import os
import shlex
import sys

NOT_FOUND = "security: SecKeychainSearchCopyNext: The specified item could not be found in the keychain."


def load():
    try:
        with open(os.environ["FAKE_SECURITY_DB"]) as fh:
            return json.load(fh)
    except FileNotFoundError:
        return {}


def save(db):
    with open(os.environ["FAKE_SECURITY_DB"], "w") as fh:
        json.dump(db, fh)


def options(args):
    opts, i = {}, 0
    while i < len(args):
        if args[i] in ("-s", "-a", "-l", "-w", "-X") and i + 1 < len(args):  # find's trailing -w is a flag
            opts[args[i]] = args[i + 1]
            i += 2
        else:
            opts[args[i]] = True
            i += 1
    return opts


def main():
    argv = sys.argv[1:]
    stdin = sys.stdin.read() if argv[:1] == ["-i"] else ""
    with open(os.environ["FAKE_SECURITY_LOG"], "a") as fh:
        fh.write(json.dumps({"argv": argv, "stdin": stdin}) + "\n")
    mode = os.environ.get("FAKE_SECURITY_MODE", "")
    if mode == "locked":
        print("security: SecKeychainItemCopyContent: User interaction is not allowed.", file=sys.stderr)
        return 36
    db = load()
    cmd, opts = argv[0], options(argv[1:])
    key = f"{opts.get('-s')}|{opts.get('-a')}"
    if cmd == "find-generic-password":
        if mode == "denied":
            print("security: SecKeychainItemCopyContent: The user name or passphrase you entered is not correct.", file=sys.stderr)
            return 51
        if key not in db:
            print(NOT_FOUND, file=sys.stderr)
            return 44
        print(db[key])
        return 0
    if cmd == "delete-generic-password":
        if key not in db:
            print(NOT_FOUND, file=sys.stderr)
            return 44
        del db[key]
        save(db)
        return 0
    if cmd == "-i":
        for line in stdin.splitlines():
            words = shlex.split(line)
            if not words or words[0] != "add-generic-password":
                print(f"security: unknown command {words[:1]}", file=sys.stderr)
                continue
            o = options(words[1:])
            k = f"{o.get('-s')}|{o.get('-a')}"
            if mode == "readonly":
                print("security: SecKeychainItemCreateFromContent: Write permissions error.", file=sys.stderr)
                continue
            if k in db and "-U" not in o:
                print("security: SecKeychainItemCreateFromContent: The specified item already exists in the keychain.", file=sys.stderr)
                continue
            pw = o.get("-w")
            if not isinstance(pw, str):
                print("security: add-generic-password: missing password", file=sys.stderr)
                continue
            db[k] = pw
            save(db)
        return 0  # interactive mode exits 0 whatever happened, like the real one may
    print(f"fake security: unsupported {argv}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
