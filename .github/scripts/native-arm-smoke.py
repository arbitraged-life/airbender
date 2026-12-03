#!/usr/bin/env python3
"""Build release-equivalent bend and read only a disposable, offline tracker.

Local Apple silicon: python3 .github/scripts/native-arm-smoke.py --target darwin/arm64
Requires Python 3, Git and native Go >= 1.24; downloads no tools or dependencies.
"""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import shlex
import stat
import struct
import subprocess
import tempfile


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def run(arguments, *, cwd, env):
    result = subprocess.run(
        [str(argument) for argument in arguments], cwd=cwd, env=env,
        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180,
        check=False,
    )
    require(result.returncode == 0,
            f"{arguments[0]} failed ({result.returncode}): {result.stdout}{result.stderr}")
    return result.stdout


def snapshot(root):
    """Include Git internals, ignored/untracked files and metadata, not atime.

    Retain inode/ctime/mtime to catch same-content rewrites or replacements.
    Never follow symlinks outside the disposable tree.
    """
    result = {}

    def visit(path):
        info = path.lstat()
        kind = stat.S_IFMT(info.st_mode)
        payload = None
        if stat.S_ISREG(info.st_mode):
            payload = hashlib.sha256(path.read_bytes()).hexdigest()
        elif stat.S_ISLNK(info.st_mode):
            payload = os.readlink(path)
        result[str(path.relative_to(root))] = (
            kind, stat.S_IMODE(info.st_mode), info.st_ino,
            info.st_mtime_ns, info.st_ctime_ns, payload,
        )
        if stat.S_ISDIR(info.st_mode):
            for child in sorted(path.iterdir()):
                visit(child)

    visit(root)
    return result


def changed_paths(before, after):
    return sorted(path for path in before.keys() | after.keys()
                  if before.get(path) != after.get(path))


def check_binary_header(binary, target_os):
    with binary.open("rb") as built:
        header = built.read(32)
    if target_os == "linux":
        valid = (len(header) == 32 and header[:6] == b"\x7fELF\x02\x01"
                 and struct.unpack_from("<H", header, 18)[0] == 183)
    else:
        valid = (len(header) == 32 and header[:4] == b"\xcf\xfa\xed\xfe"
                 and struct.unpack_from("<I", header, 4)[0] == 0x0100000C)
    require(valid, f"Built binary is not a native {target_os} ARM64 executable")


def write_json(path, value):
    path.write_text(json.dumps(value, sort_keys=True) + "\n", encoding="utf-8")


def seed_repository(root, env, stamp):
    """Same synthetic fixture on both branches; only cache freshness uses now.

    A pre-existing lock is valid tracker state, not a warm-up that could hide
    writes. The pending edit must be displayed but must never be delivered.
    """
    root.mkdir()
    run(["git", "init", "--quiet", "--initial-branch=main", "--template="],
        cwd=root, env=env)
    write_json(root / ".bend.json", {"tracker": "github", "repository": "smoke/tracker"})
    (root / ".gitignore").write_text("ignored-tracker/\n", encoding="utf-8")
    ignored = root / "ignored-tracker"
    ignored.mkdir()
    write_json(ignored / "sentinel.json", {"must": "remain unchanged"})
    (root / "untracked.txt").write_text("must remain unchanged\n", encoding="utf-8")
    store = root / ".git" / "bend" / "smoke__tracker"
    store.mkdir(parents=True)
    (store / "files.lock").touch()
    write_json(store / "state.json", {
        "RereadAt": stamp, "Sign": "", "Changes": 1, "Format": 2,
        "FullAt": stamp, "Cursor": "2026-01-01T00:00:00Z",
    })
    write_json(store / "issues.json", [
        {"id": "101", "title": "Native smoke remote issue", "status": "open",
         "description": "Synthetic offline tracker read", "labels": ["native-smoke"],
         "metadata": {"fixture": "native-arm"}},
        {"id": "102", "title": "Native smoke closed issue", "status": "closed"},
    ])
    write_json(store / "changes.json", {
        "Next": 2, "Changes": [{"Seq": 1, "At": "2026-01-01T00:00:00Z",
                                 "Kind": "edit", "ID": "101",
                                 "Title": "Native smoke queued issue"}],
    })
    write_json(store / "refused.json", [])


def smoke(source, target):
    target_os, target_arch = target.split("/")
    require(platform.system().lower() == target_os,
            f"Host OS is {platform.system()}, expected {target_os}")
    require(platform.machine().lower() in ("arm64", "aarch64"),
            f"Host process is {platform.machine()}, not native ARM64 (no emulation allowed)")
    with tempfile.TemporaryDirectory(prefix="bend-native-arm-") as temporary:
        # Resolve /var -> /private/var on macOS for canonical tracker discovery.
        temporary = Path(temporary).resolve()
        build = temporary / "build"
        build.mkdir()
        build_env = os.environ.copy()
        build_env.update({
            "GOOS": target_os, "GOARCH": target_arch, "CGO_ENABLED": "0",
            "GOFLAGS": "", "GOENV": "off", "GOWORK": "off", "GOTOOLCHAIN": "local",
            "GOPROXY": "off", "GOSUMDB": "off", "GOCACHE": str(build / "cache"),
            "GOMODCACHE": str(build / "modules"),
        })
        host = json.loads(run(["go", "env", "-json", "GOHOSTOS", "GOHOSTARCH"],
                              cwd=source, env=build_env))
        require((host["GOHOSTOS"], host["GOHOSTARCH"]) == (target_os, target_arch),
                f"Go toolchain host {host} is not the native target {target}")
        binary = build / "bend"
        # Exact release build settings from .github/workflows/release.yml.
        run(["go", "build", "-C", source / "bend", "-trimpath", "-ldflags=-s -w",
             "-o", binary, "./cmd/bend"], cwd=source, env=build_env)
        check_binary_header(binary, target_os)
        metadata = run(["go", "version", "-m", binary], cwd=source, env=build_env)
        settings = {}
        for line in metadata.splitlines():
            fields = shlex.split(line)
            if len(fields) == 2 and fields[0] == "build" and "=" in fields[1]:
                key, value = fields[1].split("=", 1)
                settings[key] = value
        # Go deliberately omits -ldflags from embedded metadata when -trimpath is set.
        for key, expected in {"GOOS": target_os, "GOARCH": target_arch,
                              "CGO_ENABLED": "0", "-trimpath": "true"}.items():
            require(settings.get(key) == expected,
                    f"Binary build setting {key}: expected {expected}, got {settings.get(key)}")

        state = temporary / "state"
        state.mkdir()
        for name in ("home", "config", "data", "cache", "tmp", "gh"):
            (state / name).mkdir()
        # Construct, rather than inherit, the runtime environment: no tokens,
        # live HOME/tracker stores, ambient BEND flags or global Git settings.
        runtime_env = {
            "PATH": os.environ["PATH"], "HOME": str(state / "home"),
            "XDG_CONFIG_HOME": str(state / "config"), "XDG_DATA_HOME": str(state / "data"),
            "XDG_CACHE_HOME": str(state / "cache"), "TMPDIR": str(state / "tmp"),
            "GH_CONFIG_DIR": str(state / "gh"), "LANG": "C", "LC_ALL": "C",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0",
            "BEND_NO_BACKGROUND": "1", "BEND_NO_SEND": "1", "BEND_PASSIVE": "1",
            "HTTP_PROXY": "http://127.0.0.1:1", "HTTPS_PROXY": "http://127.0.0.1:1",
            "ALL_PROXY": "http://127.0.0.1:1", "NO_PROXY": "",
        }
        repo = state / "repo"
        stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        seed_repository(repo, runtime_env, stamp)
        before = snapshot(state)

        def read(*arguments):
            return json.loads(run([binary, "--json", *arguments], cwd=repo, env=runtime_env))

        version = read("version")
        require(type(version.get("version")) is int and version["version"] > 0,
                f"Invalid real bend --json version response: {version}")
        listed = read("list")
        require(isinstance(listed, list) and [item["id"] for item in listed] == ["101"],
                f"Default list did not select the open synthetic issue: {listed}")
        require(listed[0]["title"] == "Native smoke queued issue" and listed[0]["unsent"] == 1,
                "List did not preserve and display the pending tracker edit")
        shown = read("show", "101")
        require(shown["id"] == "101" and shown["title"] == "Native smoke queued issue"
                and shown["description"] == "Synthetic offline tracker read"
                and shown["metadata"] == {"fixture": "native-arm"}
                and shown["labels"] == ["native-smoke"] and shown["unsent"] == 1,
                f"Show did not read the synthetic tracker fields: {shown}")
        closed = read("list", "--status", "closed")
        require(isinstance(closed, list) and [item["id"] for item in closed] == ["102"],
                f"Closed-status read did not filter synthetic tracker data: {closed}")
        changed = changed_paths(before, snapshot(state))
        require(not changed, "Read commands wrote disposable state (including ignored/untracked/Git files): "
                + ", ".join(changed))
        return version["version"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--target", choices=("linux/arm64", "darwin/arm64"), required=True)
    parser.add_argument("--runner", default="local native host")
    arguments = parser.parse_args()
    version = smoke(arguments.source.resolve(), arguments.target)
    summary = (
        f"Native ARM smoke: {arguments.runner} — {arguments.target}\n\n"
        f"- Native host process, native Go toolchain and ARM64 binary header verified.\n"
        f"- Release-equivalent CGO_ENABLED=0, -trimpath, -ldflags='-s -w' binary executed.\n"
        f"- Actual JSON protocol version: {version}.\n"
        f"- Offline synthetic tracker: open/closed list, show, pending edit retained.\n"
        f"- Entire disposable state unchanged, including Git internals and ignored/untracked files.\n"
    )
    print(summary)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as report:
            report.write(summary + "\n")


if __name__ == "__main__":
    main()
