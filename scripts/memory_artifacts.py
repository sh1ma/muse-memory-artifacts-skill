#!/usr/bin/env python3
"""Manage Muse memory sets on Cloudflare Artifacts through the Cloudflare connector.

Safety defaults:
- repo tokens are never printed and never put in argv or .git/config
- the token that repo create/fork returns is dropped inside the connector call
- a failed or interrupted write is never retried automatically
- snapshot-real is a dry run unless --confirm-plaintext-real-memory is given
- materialize refuses to write into the real home directory
"""
import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

HOME = Path.home()
CONNECTOR = os.environ.get("CLOUDFLARE_CONNECTOR_BIN", "/opt/hatch/bin/cloudflare")
# Only needed when the connected login can reach more than one account.
ACCOUNT_ID = os.environ.get("CLOUDFLARE_ACCOUNT_ID")
NS = os.environ.get("ARTIFACTS_NAMESPACE", "muse-memory")
SET_FILES = ["SOUL.md", "IDENTITY.md", "MEMORY.md"]
SET_DIRS = ["memory"]


def redact(obj):
    if isinstance(obj, dict):
        return {k: ("<redacted>" if k in ("token", "plaintext", "email") else redact(v))
                for k, v in obj.items() if k not in ("scopes",)}
    if isinstance(obj, list):
        return [redact(v) for v in obj]
    if isinstance(obj, str):
        obj = re.sub(r"art_v\d+_[A-Za-z0-9_\-?=&.]+", "<redacted-token>", obj)
        obj = re.sub(r"https://[0-9a-f]{32}\.artifacts\.cloudflare\.net",
                     "https://<account>.artifacts.cloudflare.net", obj)
        obj = re.sub(r"/accounts/[0-9a-f]{32}", "/accounts/<account>", obj)
        return obj
    return obj


def run(cmd, cwd=None, env=None):
    e = dict(os.environ)
    if env:
        e.update(env)
    p = subprocess.run(cmd, cwd=cwd, env=e, text=True, capture_output=True)
    if p.returncode != 0:
        raise SystemExit(redact(p.stdout + p.stderr)[-3000:])
    return p


# Runs inside the connector's `execute` tool. `accountId` and `cloudflare` are
# provided there. The marker lets call() find the value in the tool result.
EXECUTE_JS = """async () => {
  const { request, raw, missingOk } = %s;
  let res;
  try {
    res = await cloudflare.request({
      ...request, path: `/accounts/${accountId}/artifacts${request.path}` });
  } catch (e) {
    if (missingOk && /returned HTTP 404\\b/.test(String(e && e.message)))
      return { muse_artifacts: 1, result: null };
    throw e;
  }
  if (raw) return { muse_artifacts: 1, result: res };
  const result = res.result;
  if (result && typeof result === "object") delete result.token;
  return { muse_artifacts: 1, result, cursor: res.result_info?.cursor };
}"""


def parse_json(text):
    try:
        return json.loads(text)
    except ValueError:
        return None


def find_payload(obj):
    """Find the marked value in a tool result, whether nested or JSON in text."""
    if isinstance(obj, str):
        obj = parse_json(obj) if "muse_artifacts" in obj else None
    if isinstance(obj, dict):
        if obj.get("muse_artifacts") == 1:
            return obj
        obj = list(obj.values())
    if isinstance(obj, list):
        return next((hit for hit in map(find_payload, obj) if hit), None)
    return None


def call(method, path, query=None, body=None, raw=False, missing_ok=False):
    """Send one Artifacts API request through the connector's execute tool."""
    request = {"method": method, "path": path}
    if query:
        request["query"] = query
    if body is not None:
        request["body"] = body
    code = EXECUTE_JS % json.dumps({"request": request, "raw": raw, "missingOk": missing_ok})
    # Without truncate=false the server shortens results over ~6,000 tokens.
    arguments = {"code": code, "truncate": False}
    if ACCOUNT_ID:
        arguments["account_id"] = ACCOUNT_ID
    text = run([CONNECTOR, "execute", "--arguments-json", json.dumps(arguments)]).stdout
    out = parse_json(text)
    tool = out.get("result", out) if isinstance(out, dict) else out
    failed = isinstance(tool, dict) and tool.get("isError")
    payload = None if failed else find_payload(text if out is None else out)
    if payload is None:
        reason = "failed" if failed else "returned an unexpected result"
        raise SystemExit(f"connector call {reason}: {method} {path}\n{redact(text)[-3000:]}")
    return payload


def api(method, path, **kw):
    return call(method, path, **kw).get("result")


def api_list(path, limit):
    items, cursor = [], None
    while True:
        query = {"limit": limit, **({"cursor": cursor} if cursor else {})}
        page = call("GET", path, query=query)
        items += page.get("result") or []
        previous, cursor = cursor, page.get("cursor")
        if not page.get("result") or not cursor or cursor == previous:
            return items


def repo_path(name, suffix=""):
    return f"/namespaces/{quote(NS, safe='')}/repos/{quote(name, safe='')}{suffix}"


def repos():
    return api_list(f"/namespaces/{quote(NS, safe='')}/repos", 200)


def repo(name):
    return api("GET", repo_path(name), missing_ok=True)


def create_repo(name, description):
    return api("POST", f"/namespaces/{quote(NS, safe='')}/repos",
               body={"name": name, "default_branch": "main", "description": description})


def create_token(name, scope="read", ttl=3600):
    out = api("POST", f"/namespaces/{quote(NS, safe='')}/tokens",
              body={"repo": name, "scope": scope, "ttl": ttl})
    if not out.get("plaintext"):
        raise SystemExit(f"token create returned no plaintext field; keys={list(out)}")
    return out["plaintext"]


def git_env(token):
    askpass = Path("/tmp") / f"muse-memory-artifacts-askpass-{os.getpid()}.sh"
    askpass.write_text('#!/bin/sh\nprintf "%s" "$ARTIFACTS_GIT_TOKEN"\n')
    askpass.chmod(0o700)
    return {"ARTIFACTS_GIT_TOKEN": token.split("?expires=")[0],
            "GIT_ASKPASS": str(askpass), "GIT_TERMINAL_PROMPT": "0"}


def clone_set(name, dest: Path):
    r = repo(name)
    if not r:
        raise SystemExit(f"repo not found: {NS}/{name}")
    if dest.exists() and any(dest.iterdir()):
        raise SystemExit(f"destination is not empty: {dest}")
    token = create_token(name, scope="read", ttl=3600)
    remote = r["remote"].replace("https://", "https://x@", 1)
    run(["git", "clone", remote, str(dest)], env=git_env(token))
    return {"cloned": name, "to": str(dest),
            "head": run(["git", "rev-parse", "HEAD"], cwd=dest).stdout.strip()}


def cmd_status(_args):
    p = subprocess.run([CONNECTOR, "status"], text=True, capture_output=True)
    text = (p.stdout + p.stderr).strip()
    if "not_connected" in text:
        raise SystemExit(f"Cloudflare is not connected; run `{CONNECTOR} authorize-url` "
                         "and share only the returned connect_url")
    if p.returncode != 0:
        raise SystemExit(redact(text)[-3000:])
    namespaces = api_list("/namespaces", 100)
    out = {"connector": CONNECTOR, "connection": parse_json(p.stdout) or text,
           "namespaces": namespaces}
    if any(n.get("namespace") == NS for n in namespaces):
        out["namespace"] = NS
        out["repos"] = [{k: r.get(k) for k in ("name", "default_branch", "status", "read_only")}
                        for r in repos()]
    print(json.dumps(redact(out), ensure_ascii=False, indent=2))


def cmd_list(_args):
    print(json.dumps(redact(repos()), ensure_ascii=False, indent=2))


def cmd_fork(args):
    if repo(args.dst):
        raise SystemExit(f"target already exists: {args.dst}")
    out = api("POST", repo_path(args.src, "/fork"), body={"name": args.dst})
    print(json.dumps(redact(out), ensure_ascii=False, indent=2))


def cmd_shallow_fork(args):
    logs = api("GET", repo_path(args.src, "/log"), query={"ref": "main", "limit": 1})
    if not logs:
        raise SystemExit(f"source has no commits: {args.src}")
    head = logs[0]["hash"]
    if not repo(args.dst):
        created = create_repo(args.dst, f"Shallow fork of {args.src}")
        print(json.dumps({"created_target": redact(created)}, ensure_ascii=False))
    out = api("POST", repo_path(args.dst, "/shallow-fork"),
              body={"source": {"namespace": NS, "name": args.src}, "commit": head,
                    "message": f"shallow fork of {args.src}"})
    print(json.dumps(redact(out), ensure_ascii=False, indent=2))


def cmd_clone(args):
    print(json.dumps(clone_set(args.name, Path(args.dest).expanduser()), indent=2))


def cmd_show_file(args):
    data = api("GET", repo_path(args.name, "/file"), raw=True,
               query={"ref": args.ref, "path": args.path})
    # The connector returns UTF-8 content as a string and other bytes as base64.
    data = base64.b64decode(data["base64"]) if isinstance(data, dict) else data.encode()
    sys.stdout.buffer.write(data)


def cmd_materialize(args):
    src = Path(args.clone_dir).expanduser().resolve()
    dest = Path(args.dest).expanduser().resolve()
    if dest in (HOME, HOME / "memory"):
        raise SystemExit("refusing to materialize into the real home directory; use a sandbox")
    copied = []
    for rel in SET_FILES + ["manifest.json", "avatar.webp"]:
        if (src / rel).exists():
            (dest / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src / rel, dest / rel)
            copied.append(rel)
    if (src / "memory").exists():
        shutil.copytree(src / "memory", dest / "memory", dirs_exist_ok=True)
        copied.append("memory/")
    print(json.dumps({"materialized_from": str(src), "to": str(dest), "copied": copied}, indent=2))


def real_memory_inventory():
    items = []
    for rel in SET_FILES:
        p = HOME / rel
        if p.exists():
            items.append({"path": rel, "bytes": p.stat().st_size,
                          "sha256": hashlib.sha256(p.read_bytes()).hexdigest()})
    total = 0
    count = 0
    for p in sorted((HOME / "memory").rglob("*")):
        if p.is_file():
            total += p.stat().st_size
            count += 1
    items.append({"path": "memory/", "files": count, "bytes": total})
    return items


def cmd_snapshot_real(args):
    inventory = real_memory_inventory()
    if not args.confirm_plaintext_real_memory:
        print(json.dumps({"dry_run": True, "would_upload_to": f"{NS}/{args.name}",
                          "inventory": inventory,
                          "note": "real memory is plaintext on Cloudflare; "
                                  "re-run with --confirm-plaintext-real-memory only after explicit user confirmation"},
                         ensure_ascii=False, indent=2))
        return
    # Confirmed path: stage a copy, commit, push. The real files are only read.
    # An existing repo is cloned first so re-snapshots fast-forward instead of
    # pushing an unrelated root commit.
    stage = HOME / "workspace" / "muse-memory-artifacts" / "sets" / args.name
    r = repo(args.name)
    if stage.exists():
        shutil.rmtree(stage)
    if r is not None:
        clone_set(args.name, stage)
        if (stage / "memory").exists():
            shutil.rmtree(stage / "memory")
    else:
        stage.mkdir(parents=True)
    for rel in SET_FILES:
        shutil.copy2(HOME / rel, stage / rel)
    shutil.copytree(HOME / "memory", stage / "memory")
    empty_dirs = [str(p.relative_to(HOME)) for p in sorted((HOME / "memory").rglob("*"))
                  if p.is_dir() and not any(p.iterdir())]
    # Preserve display_name/avatar from the previous manifest unless overridden.
    prev = {}
    if (stage / "manifest.json").exists():
        try:
            prev = json.loads((stage / "manifest.json").read_text())
        except Exception:
            prev = {}
    manifest = {
        "set_id": args.name, "kind": "muse-memory-set", "version": 1,
        "layers": SET_FILES + ["memory/"],
        "shared_outside_set": ["USER.md", "AGENTS.md"],
        "empty_dirs": empty_dirs,
    }
    if prev.get("forked_from"):
        manifest["forked_from"] = prev["forked_from"]
    display_name = getattr(args, "display_name", None) or prev.get("display_name")
    if display_name:
        manifest["display_name"] = display_name
    avatar_src = getattr(args, "avatar_file", None)
    if avatar_src:
        shutil.copy2(Path(avatar_src).expanduser(), stage / "avatar.webp")
    if (stage / "avatar.webp").exists():
        data = (stage / "avatar.webp").read_bytes()
        manifest["avatar"] = {"file": "avatar.webp", "bytes": len(data),
                              "sha256": hashlib.sha256(data).hexdigest()}
        manifest["layers"] = manifest["layers"] + ["avatar.webp"]
    (stage / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
    if r is None:
        remote = create_repo(args.name, "Muse memory set")["remote"]
        run(["git", "init", "-b", "main"], cwd=stage)
    else:
        remote = r["remote"]
    token = create_token(args.name, scope="write")
    run(["git", "config", "user.name", "muse-memory-artifacts"], cwd=stage)
    run(["git", "config", "user.email", "noreply@example.invalid"], cwd=stage)
    run(["git", "add", "-A"], cwd=stage)
    changed = run(["git", "status", "--porcelain"], cwd=stage).stdout.strip()
    if changed:
        run(["git", "commit", "-m", f"snapshot memory set {args.name}"], cwd=stage)
        run(["git", "push", remote.replace("https://", "https://x@", 1), "HEAD:main"],
            cwd=stage, env=git_env(token))
    head = run(["git", "rev-parse", "HEAD"], cwd=stage).stdout.strip()
    print(json.dumps({"pushed": f"{NS}/{args.name}", "changed": bool(changed),
                      "head": head, "inventory": inventory}, indent=2))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    sub.add_parser("list").set_defaults(fn=cmd_list)
    p = sub.add_parser("fork-set"); p.add_argument("src"); p.add_argument("dst"); p.set_defaults(fn=cmd_fork)
    p = sub.add_parser("shallow-fork-set"); p.add_argument("src"); p.add_argument("dst"); p.set_defaults(fn=cmd_shallow_fork)
    p = sub.add_parser("clone-set"); p.add_argument("name"); p.add_argument("dest"); p.set_defaults(fn=cmd_clone)
    p = sub.add_parser("show-file"); p.add_argument("name"); p.add_argument("path")
    p.add_argument("--ref", default="main"); p.set_defaults(fn=cmd_show_file)
    p = sub.add_parser("materialize"); p.add_argument("clone_dir"); p.add_argument("dest"); p.set_defaults(fn=cmd_materialize)
    p = sub.add_parser("snapshot-real"); p.add_argument("name")
    p.add_argument("--confirm-plaintext-real-memory", action="store_true")
    p.add_argument("--display-name", default=None)
    p.add_argument("--avatar-file", default=None)
    p.set_defaults(fn=cmd_snapshot_real)
    args = ap.parse_args()
    if args.cmd != "materialize" and shutil.which(CONNECTOR) is None:
        raise SystemExit(f"Cloudflare connector not found: {CONNECTOR} (this skill runs in the Muse VM)")
    args.fn(args)


if __name__ == "__main__":
    main()
