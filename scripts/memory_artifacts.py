#!/usr/bin/env python3
"""Manage Muse memory sets on Cloudflare Artifacts through the cf CLI.

Safety defaults:
- repo tokens are never printed and never put in argv or .git/config
- snapshot-real is a dry run unless --confirm-plaintext-real-memory is given
- materialize refuses to write into the real home directory
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

HOME = Path.home()
DEFAULT_CF = HOME / "workspace" / "muse-memory-artifacts" / "node_modules" / ".bin" / "cf"
CF = Path(os.environ.get("CF_BIN", DEFAULT_CF))
NS = os.environ.get("ARTIFACTS_NAMESPACE", "muse-memory")
SET_FILES = ["SOUL.md", "IDENTITY.md", "MEMORY.md"]
SET_DIRS = ["memory"]


CF_VERSION = os.environ.get("CF_VERSION", "1.4.0")
CF_INSTALL_DIR = Path(os.environ.get(
    "CF_INSTALL_DIR", HOME / "workspace" / "muse-memory-artifacts"))


def cmd_install_cf(args):
    """Install the pinned cf CLI locally if it is missing."""
    if CF.exists() and not args.force:
        version = run([str(CF), "--version"]).stdout.strip()
        print(json.dumps({"cf": str(CF), "already_installed": True,
                          "version": version}, indent=2))
        return
    if shutil.which("npm") is None:
        raise SystemExit("npm not found; install Node.js 18+ first, then re-run install-cf")
    CF_INSTALL_DIR.mkdir(parents=True, exist_ok=True)
    run(["npm", "install", "--save-exact", f"cf@{CF_VERSION}"], cwd=CF_INSTALL_DIR)
    installed = CF_INSTALL_DIR / "node_modules" / ".bin" / "cf"
    if not installed.exists():
        raise SystemExit(f"npm install finished but cf not found at {installed}")
    version = run([str(installed), "--version"]).stdout.strip()
    print(json.dumps({"cf": str(installed), "already_installed": False,
                      "version": version,
                      "note": "dependency tree is large (miniflare/workerd); "
                              "next: cf auth login"}, indent=2))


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


def cf_json(*args):
    text = run([str(CF), *args]).stdout.strip()
    starts = [i for i in (text.find("{"), text.find("[")) if i >= 0]
    if not starts:
        return {"raw": text}
    obj = json.loads(text[min(starts):])
    return obj.get("result", obj) if isinstance(obj, dict) else obj


def repos():
    return cf_json("artifacts", "namespaces", "repos", "list", "--namespace", NS)


def repo(name):
    return next((r for r in repos() if r.get("name") == name), None)


def create_token(name, scope="read", ttl=3600):
    out = cf_json("artifacts", "namespaces", "tokens", "create", NS,
                  "--repo", name, "--scope", scope, "--ttl", str(ttl))
    token = out.get("plaintext") or out.get("token")
    if not token:
        raise SystemExit(f"token create returned no plaintext field; keys={list(out)}")
    return token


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
    who = cf_json("auth", "whoami")
    version = run([str(CF), "--version"]).stdout.strip()
    namespaces = cf_json("artifacts", "namespaces", "list")
    out = {"cf_version": version, "cf_bin": str(CF),
           "authenticated": who.get("authenticated"), "token_valid": who.get("tokenValid"),
           "expires_at": who.get("expiresAt"),
           "accounts": [a.get("name") for a in who.get("accounts", [])],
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
    out = cf_json("artifacts", "namespaces", "repos", "fork", args.src,
                  "--namespace", NS, "--target-name", args.dst)
    print(json.dumps(redact(out), ensure_ascii=False, indent=2))


def cmd_shallow_fork(args):
    logs = cf_json("artifacts", "namespaces", "repos", "logs", "get", args.src,
                   "--namespace", NS, "--ref", "main", "--limit", "1")
    if not logs:
        raise SystemExit(f"source has no commits: {args.src}")
    head = logs[0]["hash"]
    if not repo(args.dst):
        created = cf_json("artifacts", "namespaces", "repos", "create", NS,
                          "--name", args.dst, "--default-branch", "main",
                          "--description", f"Shallow fork of {args.src}")
        print(json.dumps({"created_target": redact(created)}, ensure_ascii=False))
    out = cf_json("artifacts", "namespaces", "repos", "shallow-fork", args.dst,
                  "--namespace", NS, "--source-name", args.src, "--source-namespace", NS,
                  "--commit", head, "--message", f"shallow fork of {args.src}")
    print(json.dumps(redact(out), ensure_ascii=False, indent=2))


def cmd_clone(args):
    print(json.dumps(clone_set(args.name, Path(args.dest).expanduser()), indent=2))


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
        created = cf_json("artifacts", "namespaces", "repos", "create", NS,
                          "--name", args.name, "--default-branch", "main",
                          "--description", "Muse memory set")
        remote = created["remote"]
        token = created.get("token") or create_token(args.name, scope="write")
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
    p = sub.add_parser("install-cf"); p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_install_cf)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    sub.add_parser("list").set_defaults(fn=cmd_list)
    p = sub.add_parser("fork-set"); p.add_argument("src"); p.add_argument("dst"); p.set_defaults(fn=cmd_fork)
    p = sub.add_parser("shallow-fork-set"); p.add_argument("src"); p.add_argument("dst"); p.set_defaults(fn=cmd_shallow_fork)
    p = sub.add_parser("clone-set"); p.add_argument("name"); p.add_argument("dest"); p.set_defaults(fn=cmd_clone)
    p = sub.add_parser("materialize"); p.add_argument("clone_dir"); p.add_argument("dest"); p.set_defaults(fn=cmd_materialize)
    p = sub.add_parser("snapshot-real"); p.add_argument("name")
    p.add_argument("--confirm-plaintext-real-memory", action="store_true")
    p.add_argument("--display-name", default=None)
    p.add_argument("--avatar-file", default=None)
    p.set_defaults(fn=cmd_snapshot_real)
    args = ap.parse_args()
    if args.cmd != "install-cf" and not CF.exists():
        raise SystemExit(f"cf binary not found: {CF} (run this helper's install-cf command first)")
    args.fn(args)


if __name__ == "__main__":
    main()
