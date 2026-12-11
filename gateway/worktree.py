"""Git worktrees and review snapshots for gateway sessions."""
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import tempfile

from .store import ApiError, encode


NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
NOT_GIT = "Папка не под git: отдельная копия (worktree) недоступна, файлы общие"
MAX_OUTPUT = 2 * 1024 * 1024
MAX_UNTRACKED = 200
MAX_PATCH_LINES = 10000
HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def git(cwd, *args, error="Не удалось выполнить операцию Git.", status=409):
    # A gateway launched from a Git hook must still use the requested repository.
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    options = {"creationflags": NO_WINDOW} if os.name == "nt" else {}
    try:
        with tempfile.TemporaryFile() as output:
            result = subprocess.run(
                ["git", "-c", "core.longpaths=true", "-C", str(cwd), *args],
                env=env, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL,
                timeout=20, check=False, **options,
            )
            if result.returncode:
                raise ApiError(status, error)
            output.seek(0)
            value = output.read(MAX_OUTPUT + 1)
    except (OSError, subprocess.TimeoutExpired):
        raise ApiError(503, "Git недоступен или не ответил вовремя.") from None
    if len(value) > MAX_OUTPUT:
        raise ApiError(413, "Результат Git превышает 2 МБ.")
    return value


def decode(value):
    return value.decode("utf-8", "replace")


def git_path(value):
    return Path(os.fsdecode(value.removesuffix(b"\n"))).resolve()


def repository(cwd):
    root = git_path(git(cwd, "rev-parse", "--show-toplevel", error=NOT_GIT, status=400))
    head = decode(git(root, "rev-parse", "--verify", "HEAD^{commit}", status=400,
                      error="В репозитории ещё нет коммита HEAD.")).strip()
    return root, head


def worktree_root(repo, override=None):
    if override:
        return Path(override).expanduser().resolve()
    if os.name == "nt":
        # The path towards the drive can contain Cyrillic even if the repo name does not.
        base = Path(repo.anchor) / "orch-wt"
        if not base.is_absolute() or not str(base.resolve()).isascii():
            raise ApiError(400, "Укажите доступный ASCII-путь в ORCH_WORKTREE_ROOT.")
        return base.resolve()
    return Path.home() / ".local" / "share" / "orchestra-chat" / "wt"


def inside(root, relative):
    path = root.joinpath(*relative.parts)
    if path.resolve() != path or path.is_symlink():
        raise ValueError("linked path")
    return path


def copies(repo):
    config = repo / ".orchestra-worktree.json"
    if not config.exists() and not config.is_symlink():
        return []
    try:
        config = inside(repo, PurePosixPath(config.name))
        if not config.is_file():
            raise ValueError("copy config file")
        with config.open("rb") as source:
            contents = source.read(65537)
        if len(contents) > 65536:
            raise ValueError("copy config size")
        items = json.loads(contents).get("copy", [])
        if not isinstance(items, list):
            raise ValueError("copy")
        paths = []
        for item in items:
            if not isinstance(item, str) or "\\" in item or ":" in item:
                raise ValueError("copy path")
            relative = PurePosixPath(item)
            if (relative.is_absolute() or not relative.parts or ".." in relative.parts
                    or any(part.rstrip(" .").casefold() == ".git" for part in relative.parts)):
                raise ValueError("copy path")
            paths.append(relative)
        return sorted(set(paths))
    except (AttributeError, OSError, RuntimeError, ValueError):
        raise ApiError(400, "Некорректный список copy в .orchestra-worktree.json.") from None


def copy_entry(repo, target, relative):
    src, dst = inside(repo, relative), inside(target, relative)
    if src.is_dir():
        dst.mkdir(parents=True, exist_ok=True)
        for entry in src.iterdir():
            if entry.name.rstrip(" .").casefold() == ".git":
                raise ValueError("Git metadata")
            copy_entry(repo, target, relative / entry.name)
    elif src.is_file():
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    else:
        raise ValueError("copy source")


def create(repo, base, session_id, override, branch, redactor):
    branch = branch or "orch/" + session_id
    if branch.startswith("-") or branch == "HEAD" or git(
        repo, "check-ref-format", "--branch", branch, error="Некорректное имя ветки.", status=400,
    ).rstrip(b"\r\n") != branch.encode("utf-8"):
        raise ApiError(400, "Некорректное имя ветки.")
    repo_id = hashlib.sha256(os.fsencode(os.path.normcase(str(repo)))).hexdigest()[:12]
    path = worktree_root(repo, override) / repo_id / session_id[2:]
    fields = dict(cwd=str(path), worktree_path=str(path), worktree_branch=branch,
                  worktree_base_sha=base, worktree_repo_root=str(repo))
    if redactor.value(fields) != fields or path.resolve() != path or repo in path.parents or path.exists():
        raise ApiError(400, "Недопустимый путь или имя ветки отдельной копии.")
    entries = copies(repo)
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError:
        raise ApiError(409, "Не удалось создать каталог. Проверьте ORCH_WORKTREE_ROOT.") from None
    # Register first so a failed checkout or copy can clean up its own worktree and ref.
    git(repo, "worktree", "add", "--no-checkout", "-b", branch, str(path), base,
        error="Не удалось создать отдельную копию. Проверьте каталог и имя ветки.")
    try:
        git(path, "reset", "--hard", base, error="Не удалось развернуть отдельную копию.")
        for relative in entries:
            copy_entry(repo, path, relative)
    except (OSError, RuntimeError, ValueError, ApiError) as exc:
        remove(fields, force=True)
        if isinstance(exc, ApiError):
            raise
        raise ApiError(400, "Не удалось скопировать пути из .orchestra-worktree.json.") from None
    return fields


def status_entries(path, *, ignored=False):
    args = ["status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames", "--ignore-submodules=none"]
    if ignored:
        args.append("--ignored=matching")
    return git(path, *args)


def registered(session):
    repo = Path(session["worktree_repo_root"])
    path = Path(session["worktree_path"])
    listing = git(repo, "worktree", "list", "--porcelain", "-z")
    known = [Path(os.fsdecode(entry[9:])) for entry in listing.split(b"\0") if entry.startswith(b"worktree ")]
    if path in known:
        if path.exists() or path.is_symlink():
            if path.resolve() != path or git_path(git(path, "rev-parse", "--show-toplevel")) != path:
                raise ApiError(409, "Каталог отдельной копии не соответствует записи Git.")
            common = ("rev-parse", "--path-format=absolute", "--git-common-dir")
            if git_path(git(path, *common)) != git_path(git(repo, *common)):
                raise ApiError(409, "По пути отдельной копии находится другой репозиторий.")
        return True
    if path.exists() or path.is_symlink():
        raise ApiError(409, "По пути отдельной копии находится незарегистрированная папка.")
    return False  # Git already removed the copy. A retry may still need to drop its branch.


def blockers(session, active):
    dirty, untracked = [], []
    repo = session["worktree_repo_root"]
    path = Path(session["worktree_path"])
    branch = "refs/heads/" + session["worktree_branch"]
    refs = [branch] if branch.encode() in git(repo, "for-each-ref", "--format=%(refname)", branch).splitlines() else []
    digest = hashlib.sha256(encode([str(path), branch, session["worktree_base_sha"]]).encode())
    if registered(session) and path.is_dir():
        status = status_entries(path, ignored=True)
        digest.update(status)
        digest.update(git(path, "diff", "--cached", "--raw", "--no-abbrev", "--no-renames", "-z", "HEAD", "--"))
        for entry in status.split(b"\0"):
            if entry:
                file_state(path, entry[3:], digest)
                (untracked if entry[:2] in (b"??", b"!!") else dirty).append(decode(entry[3:]))
        head = decode(git(path, "rev-parse", "HEAD")).strip()
        digest.update(head.encode())
        refs.append(head)
    commits = git(repo, "rev-list", *refs, "^" + session["worktree_base_sha"], "--") if refs else b""
    blocked = dict(active=bool(active), dirty_files=dirty, untracked_files=untracked,
                   unmerged_commits=decode(commits).splitlines())
    digest.update(encode(blocked).encode())
    return blocked, digest.hexdigest()


def remove(session, *, force=False):
    repo, path = session["worktree_repo_root"], session["worktree_path"]
    branch = session["worktree_branch"]
    if registered(session):
        git(repo, "worktree", "remove", *("--force",) * force, "--", path,
            error="Не удалось удалить отдельную копию. Проверьте состояние Git и открытые файлы.")
    ref = ("refs/heads/" + branch).encode()
    if ref in git(repo, "for-each-ref", "--format=%(refname)", decode(ref)).splitlines():
        git(repo, "branch", "-D", "--", branch, error="Копия удалена, но ветку Git удалить не удалось.")


def diff_files(raw, redactor):
    if raw.count(b"\n") > MAX_PATCH_LINES:
        raise ApiError(413, "Слишком много строк для просмотра diff.")
    header, _, patch = raw.partition(b"\0\0")
    entries = header.split(b"\0") if header else []
    patches = re.split(br"(?m)^diff --git ", patch)[1:]
    if len(entries) != 2 * len(patches):
        raise ApiError(409, "Git вернул неполный diff. Обновите изменения.")
    files = []
    for meta, name, body in zip(entries[::2], entries[1::2], patches):
        path = decode(name)
        item = {"path": redactor.redact_text(path), "status": chr(meta[-1]),
                "additions": 0, "deletions": 0, "hunks": []}
        # The filename in a patch header is quoted by Git. Only return the NUL-delimited filename.
        for line in decode(body).split("\n"):
            match = HUNK.match(line)
            if match:
                old, old_count, new, new_count = match.groups()
                old_line, new_line = int(old), int(new)
                hunk = dict(old_start=old_line, old_count=int(old_count or 1),
                            new_start=new_line, new_count=int(new_count or 1), lines=[])
                item["hunks"].append(hunk)
            elif item["hunks"] and line[:1] in ("+", "-", " "):
                kind = line[0]
                old_number = old_line if kind != "+" else None
                new_number = new_line if kind != "-" else None
                side = "old" if new_number is None else "new"
                anchor = hashlib.sha256(encode([path, old_number, new_number, line]).encode("utf-8")).hexdigest()
                hunk["lines"].append(dict(kind=kind, old_line=old_number, new_line=new_number,
                                          side=side, line=old_number if side == "old" else new_number,
                                          text=redactor.redact_text(line[1:]), context_hash=anchor))
                old_line += old_number is not None
                new_line += new_number is not None
                item["additions"] += kind == "+"
                item["deletions"] += kind == "-"
        files.append(item)
    return files


def file_state(root, raw_path, digest):
    path = root / os.fsdecode(raw_path)
    try:
        if not path.parent.resolve().is_relative_to(root):
            return
        info = path.lstat()
        digest.update(encode([info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns]).encode())
        # The patch covers tracked text. Hash small files also, including untracked and binary files.
        if info.st_size <= MAX_OUTPUT and stat.S_ISREG(info.st_mode):
            with path.open("rb") as source:
                digest.update(hashlib.sha256(source.read(MAX_OUTPUT + 1)).digest())
    except (FileNotFoundError, NotADirectoryError):
        digest.update(b"missing")
    except OSError:
        raise ApiError(409, "Файл для diff недоступен. Обновите изменения.") from None


def diff(session, redactor):
    if session["worktree_path"] and not registered(session):
        raise ApiError(409, "Каталог отдельной копии недоступен.")
    root, head = repository(session["cwd"])
    base = session["worktree_base_sha"] or head
    status = status_entries(root)
    raw = git(root, "-c", "diff.suppressBlankEmpty=false", "diff", "--patch-with-raw", "-z", "--no-color",
              "--no-renames", "--no-ext-diff", "--submodule=short",
              "--no-textconv", "--no-relative", "--no-indent-heuristic", "--unified=3", "--output-indicator-old=-",
              "--output-indicator-new=+", "--output-indicator-context= ", "--ignore-submodules=none", base, "--")
    files = diff_files(raw, redactor)
    digest = hashlib.sha256(base.encode() + b"\0" + head.encode() + b"\0" + status + raw)
    untracked = []
    for entry in status.split(b"\0"):
        if entry:
            file_state(root, entry[3:], digest)
        if entry.startswith(b"?? "):
            untracked.append(entry[3:])
    return {"base_sha": base, "diff_rev": digest.hexdigest(), "files": files,
            "untracked_files": [redactor.redact_text(decode(path)) for path in untracked[:MAX_UNTRACKED]],
            "untracked_truncated": len(untracked) > MAX_UNTRACKED}
