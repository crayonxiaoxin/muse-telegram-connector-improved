#!/usr/bin/env python3
"""Atomic claim/done/release for Telegram queue messages.

Prevents the 5s hook worker and the 1m cron backstop from replying to the
same message twice. The old flow was check handled.txt -> reply -> append
handled.txt, so both workers could see a message as unhandled and both
reply. Now a worker must claim keys first; claiming is serialized with an
exclusive flock, so exactly one worker wins each key.

Usage:
  claim.py claim <chat_id:message_id> [...]
      Prints one line per key: "CLAIMED <key> <token>",
      "CLAIMED-BY-OTHER <key>", or "HANDLED <key>".
      Only process keys you CLAIMED.
  claim.py done --token <token> <key> [...]
      After replying (or deciding not to reply): appends keys to
      handled.txt (once) and drops the claim.
  claim.py release --token <token> <key> [...]
      Drops your claim without marking handled (message becomes
      claimable again immediately).

Claims are leases: a claim older than LEASE_SECS is treated as abandoned
(worker presumably died) and can be re-claimed, so a crashed worker does
not lose the message forever. claimed.txt lines: key<TAB>epoch<TAB>token.
"""
import fcntl
import os
import sys
import time
import uuid

BASE = os.path.dirname(os.path.abspath(__file__))
HANDLED = os.path.join(BASE, "handled.txt")
CLAIMED = os.path.join(BASE, "claimed.txt")
LOCK = os.path.join(BASE, "claim.lock")
LEASE_SECS = 1800  # 30 min: longer than any normal reply, bounds loss


def read_handled():
    try:
        with open(HANDLED) as f:
            return {line.strip() for line in f if line.strip()}
    except FileNotFoundError:
        return set()


def read_claims():
    """key -> (epoch, token), latest line wins."""
    claims = {}
    try:
        with open(CLAIMED) as f:
            for line in f:
                parts = line.rstrip("\n").split("\t")
                if len(parts) == 3:
                    try:
                        claims[parts[0]] = (int(parts[1]), parts[2])
                    except ValueError:
                        continue
    except FileNotFoundError:
        pass
    return claims


def write_claims(claims):
    tmp = CLAIMED + ".tmp"
    with open(tmp, "w") as f:
        for key, (epoch, token) in sorted(claims.items()):
            f.write(f"{key}\t{epoch}\t{token}\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, CLAIMED)


def locked(fn):
    with open(LOCK, "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            return fn()
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def unique_keys(keys):
    seen, out = set(), []
    for k in keys:
        if k not in seen:
            seen.add(k); out.append(k)
    return out


def cmd_claim(keys):
    keys = unique_keys(keys)
    token = uuid.uuid4().hex[:12]
    now = int(time.time())

    def work():
        handled = read_handled()
        claims = read_claims()
        # Prune expired / already-handled claims so the file stays small.
        claims = {
            k: v for k, v in claims.items()
            if now - v[0] < LEASE_SECS and k not in handled
        }
        out = []
        for key in keys:
            if key in handled:
                out.append(f"HANDLED {key}")
            elif key in claims:
                out.append(f"CLAIMED-BY-OTHER {key}")
            else:
                claims[key] = (now, token)
                out.append(f"CLAIMED {key} {token}")
        write_claims(claims)
        return out

    for line in locked(work):
        print(line)


def cmd_done(token, keys):
    keys = unique_keys(keys)
    def work():
        handled = read_handled()
        claims = read_claims()
        with open(HANDLED, "a") as f:
            for key in keys:
                if key not in handled:
                    f.write(key + "\n")
                    handled.add(key)
            f.flush()
            os.fsync(f.fileno())
        for key in keys:
            claims.pop(key, None)
        write_claims(claims)
        return [f"DONE {key}" for key in keys]

    for line in locked(work):
        print(line)


def cmd_release(token, keys):
    keys = unique_keys(keys)
    def work():
        claims = read_claims()
        out = []
        for key in keys:
            cur = claims.get(key)
            if cur and token and cur[1] != token:
                out.append(f"NOT-YOURS {key}")
            else:
                claims.pop(key, None)
                out.append(f"RELEASED {key}")
        write_claims(claims)
        return out

    for line in locked(work):
        print(line)


def main(argv):
    if len(argv) < 3:
        print(__doc__)
        return 2
    cmd, rest = argv[1], argv[2:]
    token = None
    if rest[:1] == ["--token"]:
        if len(rest) < 3:
            print("missing token or keys", file=sys.stderr)
            return 2
        token, rest = rest[1], rest[2:]
    if cmd == "claim":
        cmd_claim(rest)
    elif cmd == "done":
        cmd_done(token, rest)
    elif cmd == "release":
        cmd_release(token, rest)
    else:
        print(f"unknown command {cmd}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
