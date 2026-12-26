#!/usr/bin/env bash
# Browser first. Only on the owner's explicit request after both hosted preflights.
# Keep the mutating route inside the existing guarded entry point.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
exec python3 -IB - "$@" 3<&0 <<'PY'
import argparse
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import signal
import subprocess
import sys

card = runpy.run_path("scripts/submission_card.py")
monitor = runpy.run_path("scripts/palomar-monitor.py")
require = card["require"]
Hold = card["Hold"]
root = Path.cwd()
token_file = root / ".palomar" / "token"
attempt_file = token_file.with_name("intake-pending")
interrupted = False


def stop_after_call(signum, frame):
    # Finish recording an in-flight response and try each cleanup independently.
    global interrupted
    interrupted = True


def checkpoint(marker, **fields):
    marker.write(json.dumps(fields) + "\n")
    marker.flush()
    os.fsync(marker.fileno())
    require(not interrupted, "Interrupted")


def refusal(code, body, delay):
    # Only emit fixed labels, counts and canonical identifiers. Never echo
    # a free-form message, individual file diagnostic, header or token.
    fields = [f"HTTP {code}", {400: "check submission inputs", 409: "check existing submission",
             429: "rate limited", 503: "service unavailable"}.get(code, "intake stopped")]
    try:
        data = json.loads(body, object_pairs_hook=card["unique_keys"])
    except (ValueError, Hold, RecursionError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    if code in (429, 503) and re.fullmatch(rb"[0-9]{1,8}", delay):
        fields.append(f"retry_after_seconds={int(delay)}")
    if code == 400 and isinstance(data.get("problems"), list):
        fields.append(f"problem_count={len(data['problems'])}")
    if code == 409:
        sid = data.get("existing_submission_id")
        if (isinstance(sid, str) and re.fullmatch(r"[a-f0-9]{12,32}", sid)
                and sid not in (data.get("access_token"), data.get("pending_secret"))):
            fields.append(f"existing_submission_id={sid}")
    consumed = data.get("proof_consumed")
    if type(consumed) is bool or consumed == "unknown":
        fields.append("proof_consumed=" + str(consumed).lower())
    print(" | ".join(fields), file=sys.stderr)


def request(endpoint, payload):
    # Nothing sensitive in argv, stderr, shell traces or redirected requests.
    result = subprocess.run(
        ["curl", "-q", "--silent", "--fail-with-body", "--max-time", "90",
         "--max-filesize", "1048576", "--write-out", "\n%{http_code}\n%header{retry-after}",
         "-H", "Content-Type: application/json", "--data-binary", "@-",
         "https://submit.palomar-registry.org/api/" + endpoint],
        input=json.dumps(payload).encode(), capture_output=True,
    )
    require(result.returncode in (0, 22), "Incomplete transport")
    body, code, delay = result.stdout.rsplit(b"\n", 2)
    require(re.fullmatch(rb"[1-5][0-9]{2}", code), "Unexpected intake status")
    if not code.startswith(b"2"):
        refusal(int(code), body, delay)
        raise Hold("Intake refused")
    require(result.returncode == 0, "Incomplete intake")
    return json.loads(body, object_pairs_hook=card["unique_keys"])


def github(method, path, payload=None):
    cmd = ["gh", "api", "--hostname", "github.com", "-X", method, path]
    if payload is not None:
        cmd += ["--input", "-"]
    return subprocess.run(cmd, input=json.dumps(payload).encode() if payload else b"",
                          timeout=90, capture_output=True, check=True).stdout


def submit(payload, marker):
    repo = payload["repository"]
    cleanup = []
    try:
        intake = request("submit", payload)
        challenge = intake["challenge"]
        pending = intake["pending_secret"]
        require(isinstance(pending, str) and pending and re.fullmatch(r"[A-Za-z0-9_-]{1,256}", challenge),
                "Invalid intake reply")
        tag = "tags/palomar-verify-" + challenge
        checkpoint(marker, possible_tag=tag)
        created = json.loads(github("POST", f"repos/{repo}/git/refs",
                                    {"ref": "refs/" + tag, "sha": payload["commit"]}),
                             object_pairs_hook=card["unique_keys"])
        require(created["ref"] == "refs/" + tag and created["object"]["sha"] == payload["commit"],
                "Tag creation not confirmed")
        cleanup.append(("tag", f"repos/{repo}/git/refs/{tag}"))
        checkpoint(marker, tag_created=True, possible_gist="palomar.txt")
        gist = json.loads(github("POST", "gists", {
            "public": False, "files": {"palomar.txt": {"content": challenge}},
        }), object_pairs_hook=card["unique_keys"])
        gid = gist["id"]
        require(re.fullmatch("[a-f0-9]{1,64}", gid), "Invalid gist reply")
        cleanup.append(("gist", "gists/" + gid))
        checkpoint(marker, gist_id=gid)
        require(gist.get("public") is False, "Expected a secret gist")
        result = request("verify", {"pending_secret": pending, "gist_id": gid})
        sid, token = result["submission_id"], result["access_token"]
        require(isinstance(sid, str) and sid and re.fullmatch(r"[A-Za-z0-9._~+/=-]{16,}", token),
                "Invalid verification reply")
        require(not token_file.exists(), "Existing private receipt. Stop and reconcile.")
        monitor["write_link"](token_file, json.dumps({"access_token": token, "submission_id": sid}) + "\n")
        print("Submission received. Keep the private receipt local. Use the read-only monitor.")
    finally:
        incomplete = False
        for label, path in cleanup:
            try:
                if label == "tag":
                    current = json.loads(github("GET", f"repos/{repo}/git/ref/{tag}"),
                                         object_pairs_hook=card["unique_keys"])
                    require(current["ref"] == "refs/" + tag and current["object"]["sha"] == payload["commit"],
                            "Ref changed during verification")
                github("DELETE", path)
            except (Exception, KeyboardInterrupt):
                # A missing, changed or ambiguously created ref is never ours to delete by guess.
                incomplete = True
                print(f"Check {label} cleanup using the private .palomar/intake-pending file.", file=sys.stderr)
        require(not incomplete and not interrupted, "Reconcile before proceeding")


def main():
    parser = argparse.ArgumentParser(description="Owner-authorized fallback only. Prefer browser sign-in.")
    parser.add_argument("repository")
    parser.add_argument("commit")
    parser.add_argument("relationship", choices=tuple(card["RELATIONSHIPS"]))
    parser.add_argument("target", help="new or the confirmed PALOMAR-YYYY-MM-DD-NNNNNN")
    args = parser.parse_args()
    require(args.target == "new" or monitor["PALOMAR_ID_RE"].fullmatch(args.target), "Check target")
    require(os.isatty(3), "Interactive owner confirmation required")
    require(shutil.which("gh") and shutil.which("curl"), "Missing gh or curl")
    record = card["prepare"](args.repository, args.commit)
    require(not token_file.parent.is_symlink() and not token_file.is_symlink()
            and not token_file.exists() and not attempt_file.is_symlink() and not attempt_file.exists()
            and all(monitor["git_ignores"](root, ".palomar/" + p.name) is True
                    for p in (token_file, attempt_file)),
            "Resolve private receipt storage or a previous submission first")
    payload = {k: record["reference"][k] for k in ("repository", "commit", "comparator_config_path")}
    payload["authorization_relationship"] = args.relationship
    if args.target != "new":
        payload["existing_id"] = args.target
    print("Owner fallback. Browser sign-in is preferred. A temporary public tag and secret gist are required.")
    print(json.dumps(payload, indent=2))
    print("Target:", args.target)
    print("Identity lookup:", record["Palomar"]["identity_lookup"])
    print("Permanent relationship:", card["RELATIONSHIPS"][args.relationship])
    print("Confirm the identity lookup, owner authorization, green CI, mechanical pass with this relationship")
    print("and render success on this commit. Type the relationship code to submit, or Enter to cancel:", flush=True)
    with os.fdopen(3) as terminal:
        if terminal.readline().rstrip("\r\n") != args.relationship:
            print("Cancelled before intake.")
            return
    # Serialize attempts in this checkout. A lost reply leaves an explicit hold.
    token_file.parent.mkdir(mode=0o700, exist_ok=True)
    require(not token_file.parent.is_symlink(), "Check the private storage directory")
    for sig in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, stop_after_call)
    try:
        with attempt_file.open("x") as marker:
            checkpoint(marker, repository=args.repository, commit=args.commit)
            require(not token_file.is_symlink() and not token_file.exists(), "Previous receipt")
            submit(payload, marker)
        require(not interrupted, "Interrupted")
        attempt_file.unlink()
    except (Exception, KeyboardInterrupt):
        sys.exit("Check .palomar/intake-pending privately. Reconcile the receipt and any tag or gist. Do not resubmit.")


try:
    main()
except Hold as exc:
    sys.exit(f"Hold: {exc}")
except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError, AttributeError):
    sys.exit("Hold: check the local submission card and private receipt storage.")
PY
