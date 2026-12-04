"""Capture source changes from one intervention without including pre-existing edits."""
import hashlib
import os
import tempfile
import subprocess
from pathlib import Path

SOURCE_DIRS = ("backend", "learning", "agents", "dashboard", "paper_trading", "tests", "scripts")
SUFFIXES = {".py", ".js", ".css", ".html"}


def git(root, *args, env=None):
    return subprocess.check_output(["git", "-C", str(root), *args], env=env)


def snapshot(root):
    revision = git(root, "rev-parse", "refs/qunbit/android-validado").decode().strip()
    paths = git(root, "ls-tree", "-r", "--name-only", "-z", revision, "--", *SOURCE_DIRS)
    paths += git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *SOURCE_DIRS)
    files = {}
    for raw in set(paths.split(b"\0")):
        if not raw:
            continue
        name = raw.decode("utf8")
        path = root / name
        if path.suffix in SUFFIXES and path.is_file() and not path.is_symlink():
            files[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return revision, files


def capture(root, destination, before, *, cycle=None):
    if cycle is not None and (type(cycle) is not int or cycle < 1):
        raise ValueError("Número de ciclo no válido")
    revision, initial = before
    current_revision, current = snapshot(root)
    if current_revision != revision:
        return {"status": "base_changed"}
    changed = sorted(name for name in initial.keys() | current.keys() if current.get(name) != initial.get(name))
    if not changed:
        return {"status": "no_tracked_changes"}
    tracked = set(git(root, "ls-tree", "-r", "--name-only", "-z", revision, "--", *changed).decode("utf8").split("\0"))
    for name in changed:
        if name not in tracked and name not in initial:
            continue
        if name not in initial or name not in tracked:
            return {"status": "preexisting_changes", "files": changed}
        data = git(root, "show", revision + ":" + name)
        variants = (data, data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
        if initial[name] not in {hashlib.sha256(v).hexdigest() for v in variants}:
            return {"status": "preexisting_changes", "files": changed}
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(tmp)/"candidate-index"))
        git(root, "read-tree", revision, env=env)
        git(root, "add", "-A", "--", *changed, env=env)
        patch = git(root, "diff", "--cached", "--no-ext-diff", "--no-textconv", "--binary", revision, "--", *changed, env=env)
        tree = git(root, "write-tree", env=env).decode().strip()
    if not patch:
        return {"status": "no_content_changes"}
    destination.mkdir(parents=True, exist_ok=True)
    artifact = destination / "candidate.patch"
    temporary = artifact.with_suffix(".tmp")
    temporary.write_bytes(patch)
    temporary.replace(artifact)
    result = {"status": "candidate", "base": revision, "files": changed,
              "sha256": hashlib.sha256(patch).hexdigest(), "tree": tree}
    if cycle is not None:
        branch = f"refs/heads/codex/candidato-ciclo-{cycle}-{tree[:12]}"
        commit = git(root, "commit-tree", tree, "-p", revision, "-m",
                     f"Candidato paper del ciclo {cycle}").decode().strip()
        created = subprocess.run(["git", "-C", str(root), "update-ref", branch, commit, "0"*len(commit)],
                                 capture_output=True)
        if created.returncode:
            commit = git(root, "rev-parse", "--verify", branch).decode().strip()
            if git(root, "rev-parse", commit+"^{tree}").decode().strip() != tree or git(root, "rev-parse", commit+"^").decode().strip() != revision:
                raise ValueError("La rama de revisión tiene otro contenido u origen")
        result.update(branch=branch, commit=commit)
    return result
