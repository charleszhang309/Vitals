import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import pytest

from backend import codex_changes as changes, codex_git as project


GIT = shutil.which("git")
SECRET_NAMES = [
    ".env", ".ENV.prod", ".env.example.bak", "key.pem", "a.KEY", "a.pfx", "test.p12", "abc.jks",
    "a.keystore", "db.kdbx", "id_rsa.pub", "id_ed25519", "id_ecdsa.pub", ".netrc", "_netrc",
    ".npmrc", ".pypirc", ".git-credentials", "credentials", "Credentials.json", "secrets.txt",
    "mySecret.json", "secret.yaml", "secret.yml", "mysecret.toml", "service-account42.json",
    "nested/.ssh/config", ".aws/config", ".gnupg/trustdb",
]


def patch(name, text="+added\n-removed\n"):
    return (f"diff --git a/{name} b/{name}\nindex " + "0" * 40 + ".." + "f" * 40 +
            f"\n--- a/{name}\n+++ b/{name}\n@@ -1 +1 @@\n{text}")


def test_real_turn_formats(tmp_path):
    source = (
        'diff --git "a/\\346\\226\\207 x" "b/\\346\\226\\207 x"\nnew file mode 100644\n'
        '--- /dev/null\n+++ "b/\\346\\226\\207 x"\n@@ -0,0 +1 @@\r\n+hello\r\n\\ No newline at end of file\n'
        'diff --git a/file with spaces b/file with spaces\nold mode 100644\nnew mode 100755\n'
        'diff --git a/old b/new\nsimilarity index 100%\nrename from old\nrename to new\n'
        'diff --git a/image b/image\ndeleted file mode 100644\nBinary files a/image and /dev/null differ\n'
        'diff --git a/x b/y\n--- a/x\n+++ b/y\n@@ -1 +1 @@\n--- x\n+++ y\u202e\n'
        + patch((tmp_path / "inside").as_posix()) + patch("../outside")
    )
    rows, cut = changes.parse(tmp_path, source)
    assert not cut
    added, mode, rename, deleted, update, inside, outside = rows
    assert added["path"] == "文 x" and added["change"] == "add"
    assert added["diff"] == "@@ -0,0 +1 @@\n+hello\n\\ No newline at end of file\n"
    assert mode["path"] == "file with spaces" and not mode["diff"]
    assert rename["change"] == "rename" and rename["old_path"] == "old"
    assert deleted["change"] == "delete" and deleted["binary"]
    assert update["old_path"] == "x" and update["added"] == update["removed"] == 1
    assert update["has_escapes"] and "\\u202e" in update["diff"]
    assert inside["path"] == "inside" and not inside["outside_project"] and outside["outside_project"]
    assert changes.parse(tmp_path, 'diff --git "a/\\400" b/x\n@@ -1 +1 @@\n+oops') == ([], True)


def test_turn_secrets_and_replacement(tmp_path):
    edits = changes.Edits()
    edits.begin()
    edits.replace(changes.parse(tmp_path, patch("scratch")), 4096)
    edits.replace(changes.parse(tmp_path, ""), 4096)
    assert edits.detail()["files"] == 0 and not edits.view()["files"]
    diff = "".join(patch(name, "+canary\n") for name in SECRET_NAMES)
    diff += "diff --git a/.env.old b/public\nrename from .env.old\nrename to public\n@@ -1 +1 @@\n+canary\n"
    edits.replace(changes.parse(tmp_path, diff), 100000)
    assert edits.detail()["added"] == len(SECRET_NAMES) + 1
    assert all(f["secret"] and not f["rounds"] for f in edits.view()["files"])
    assert "canary" not in str(edits.turns)
    assert not any(changes.secret(p) for p in (".env.example", ".env.sample", ".ENV.TEMPLATE", "public.txt"))


def test_turn_limits(tmp_path):
    edits = changes.Edits()
    edits.begin()
    edits.replace(changes.parse(tmp_path, "".join(patch(str(i), "+" + "文" * 50000 + "\n")
                                                 for i in range(3))), 2**21)
    view = edits.view()
    assert view["truncated"] and view["files"][0]["truncated"]
    assert sum(len(r["diff"].encode()) for f in view["files"] for r in f["rounds"]) <= 256 * 1024
    edits.fit(1024)
    assert edits.detail()["added"] == 3 and edits.view()["truncated"]
    edits.replace(changes.parse(tmp_path, "".join(patch(str(i)) for i in range(301))), 2**21)
    assert len(edits.view()["files"]) == 300 and edits.detail()["files"] == 301
    edits.fit(1)
    assert edits.detail()["files"] == 301 and edits.view()["truncated"]


def git(path, *args):
    subprocess.run([GIT, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args],
                   cwd=path, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


@pytest.fixture
def repo(tmp_path, tmp_path_factory, monkeypatch):
    home = tmp_path_factory.mktemp("git-home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    if not GIT:
        pytest.skip("git required")
    git(tmp_path, "init", "-q")
    return tmp_path.resolve()


def preview_base():
    return Path(os.environ["HOME"]) / "git-preview"


def snapshot(repo, **kwargs):
    return project.snapshot(repo, b"salt", base=preview_base(), **kwargs)


def test_git_mixed_and_detached(repo):
    (repo / "a file").write_bytes(b"a\n")
    (repo / "old").write_bytes(b"old\n")
    git(repo, "add", ".")
    unborn = snapshot(repo)
    assert all(f["added"] == 1 for f in unborn["files"]) and unborn["branch"]
    git(repo, "commit", "-qm", "first")
    git(repo, "checkout", "--detach")
    (repo / "a file").write_bytes(b"b\n")
    git(repo, "add", "a file")
    before = snapshot(repo, baseline=True)
    assert before == {"a file"}
    (repo / "a file").write_bytes(b"c\r\nd\r\n")
    git(repo, "mv", "old", "新 文件")
    (repo / "untracked").write_bytes("line\r\n\u202e".encode())
    (repo / "bin").write_bytes(b"abc\0")
    result = snapshot(repo, before=before)
    assert result["detached"] and result["branch"] is None
    files = {f["path"]: f for f in result["files"]}
    assert files["新 文件"]["old_path"] == "old" and files["新 文件"]["change"] == "rename"
    assert not files["新 文件"]["before_task"] and files["a file"]["before_task"]
    assert files["a file"]["added"] == 2 and files["a file"]["removed"] == 1
    assert not any("diff" in f for f in result["files"])
    assert files["bin"]["binary"]
    assert "+c\n+d\n" in snapshot(repo, file_id=files["a file"]["id"])["diff"]
    view = snapshot(repo, file_id=files["untracked"]["id"])
    assert view["has_escapes"] and "\\u202e" in view["diff"]


def test_git_secrets(repo):
    (repo / ".env.old").write_text("canary\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "first")
    git(repo, "mv", ".env.old", "public")
    for name in SECRET_NAMES:
        path = repo / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text("canary")
    result = snapshot(repo)
    assert len(result["files"]) == len(SECRET_NAMES) + 1
    assert all(f["secret"] and f["added"] is None and f["removed"] is None for f in result["files"])
    public = next(f for f in result["files"] if f["path"] == "public")
    with pytest.raises(project.Unavailable, match="secret"):
        snapshot(repo, file_id=public["id"])


def test_git_hostile_drivers_and_environment(repo, monkeypatch):
    for name in ("clean", "process", "textconv"):
        (repo / name).write_bytes(b"one\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "first")
    for name in ("clean", "process", "textconv"):
        (repo / name).write_bytes(b"changed!\n")
    (repo / ".gitattributes").write_text("clean filter=Bad.one\nprocess filter=Bad.two\ntextconv diff=Bad\n")
    sentinel = repo / "SENTINEL"
    hostile = "echo ran >> SENTINEL"
    hooks = repo / ".git/hooks"
    for hook in ("post-index-change", "fsmonitor-watchman", "post-checkout"):
        path = hooks / hook
        path.write_bytes(b"#!/bin/sh\necho ran >> SENTINEL\n")
        path.chmod(0o755)
    (repo / ".gitmodules").write_text('[submodule "bad"]\n path = sub\n url = bogus\n')
    with (repo / ".git/config").open("a") as config:
        config.write(f"""
[core]
    fsmonitor = {hostile}
    pager = {hostile}
[diff]
    external = {hostile}
[diff "Bad"]
    textconv = {hostile}
    command = {hostile}
[filter "Bad.one"]
    clean = {hostile}
    smudge = {hostile}
    required = true
[filter "Bad.two"]
    process = {hostile}
    required = true
[submodule "bad"]
    update = !{hostile}
""")
    monkeypatch.setenv("GIT_EXTERNAL_DIFF", hostile)
    monkeypatch.setenv("GIT_DIR", "//host/bogus")
    assert snapshot(repo, baseline=True) >= {"clean", "process", "textconv"}
    result = snapshot(repo)
    for row in result["files"]:
        if not row["untracked"]:
            assert "+changed!" in snapshot(repo, file_id=row["id"])["diff"]
    assert not sentinel.exists()


@pytest.mark.parametrize("path,content", [
    ("config", "[extensions]\n refStorage = reftable\n"),
    ("config", "[core]\n autocrlf = invalid\n"),
    ("HEAD", "ref: refs/heads/../../bad\n"),
    ("objects/info/alternates", "//server/share/objects\n"),
    ("commondir", "//server/share\n"),
])
def test_unsafe_metadata(repo, path, content):
    with (repo / ".git" / path).open("a") as f:
        f.write(content)
    with pytest.raises(project.Unavailable, match="unsafe_repo"):
        snapshot(repo)


def test_nonrepo_and_gitfile(tmp_path):
    with pytest.raises(project.Unavailable, match="not_a_repo"):
        project.snapshot(tmp_path, b"salt", base=tmp_path.parent / "unused")
    (tmp_path / ".git").write_text("gitdir: ../elsewhere\n")
    with pytest.raises(project.Unavailable, match="unsafe_repo"):
        project.snapshot(tmp_path, b"salt", base=tmp_path.parent / "unused")


def test_subfolder_and_junction(repo, tmp_path_factory):
    folder = repo / "project"
    folder.mkdir()
    (repo / "outside").write_text("private")
    (folder / "inside").write_text("ok")
    outside = tmp_path_factory.mktemp("target")
    (outside / "file").write_text("private")
    link = folder / "link"
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(outside), str(link))
    else:
        link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(project.Unavailable):
        project.untracked(link / "file")
    assert [f["path"] for f in snapshot(folder)["files"]] == ["inside"]


def test_run_budget_and_large_output(repo, request):
    git_run = project.Git(repo, time.monotonic() + 5, preview_base())
    request.addfinalizer(git_run.close)
    git_run.args = [sys.executable, "-c"]
    data, cut = git_run.run("import sys;sys.stdout.buffer.write(b'x'*5000000)")
    assert len(data) == project.MAX_OUTPUT and cut
    git_run.deadline = time.monotonic() + .2
    with pytest.raises(project.Unavailable, match="timeout"):
        git_run.run("import time;time.sleep(20)")
    assert not project.Job.live


def test_large_rpc_preserves_framing_and_summary(tmp_path):
    from io import BytesIO
    import json
    from types import SimpleNamespace
    from backend.codex_client import Server

    diff = patch("abc", "+first\n+" + "long\\\"" * 800000 + "\n")
    event = dict(method="turn/diff/updated", params=dict(diff=diff, threadId="thread", turnId="id"))
    server = SimpleNamespace(process=SimpleNamespace(stdout=BytesIO(json.dumps(event).encode() + b'\n{"id":2}\n')))
    message = Server.read_message(server)
    assert message["params"]["_truncated"] and message["params"]["turnId"] == "id"
    assert changes.parse(tmp_path, message["params"]["diff"])[0][0]["added"] == 1
    assert Server.read_message(server) == {"id": 2}


def test_included_filter_and_config_race(repo, request):
    (repo / "file").write_text("start")
    git(repo, "add", "file")
    (repo / "file").write_text("edited")
    (repo / ".gitattributes").write_text("file filter=custom\n")
    with (repo / ".git/config").open("a") as config:
        config.write("[include]\n path = drivers\n")
    driver = repo / ".git/drivers"
    driver.write_text('[filter "custom"]\n clean = echo ran >> SENTINEL\n required = true\n')
    runner = project.Git(repo, time.monotonic() + 5, preview_base())
    request.addfinalizer(runner.close)
    assert runner.status()[1]
    assert runner.counts()[0]["file"][0] == 1
    driver.write_text("[include]\n path = //unsafe/config\n")
    # A changed include no longer affects the isolated runner.
    assert runner.status()[1]
    assert runner.counts()[0]["file"][0] == 1
    assert not (repo / "SENTINEL").exists()


def test_large_project_and_opaque_id_expiry(repo):
    (repo / "huge").write_bytes(b"x" * 200000)
    git(repo, "add", "huge")
    file, = snapshot(repo)["files"]
    preview = snapshot(repo, file_id=file["id"])
    assert preview["truncated"] and len(preview["diff"].encode()) == changes.MAX_FILE
    git(repo, "commit", "-qm", "baseline")
    with pytest.raises(project.Unavailable, match="unknown"):
        snapshot(repo, file_id=file["id"])
    for i in range(301):
        (repo / str(i)).write_text("hi")
    data = snapshot(repo)
    assert data["truncated"] and len(data["files"]) == changes.MAX_FILES


def test_partial_storage_and_quoted_rename(tmp_path):
    edits = changes.Edits()
    edits.begin()
    diff = 'diff --git "a/space b/\\303\\251" "b/\\303\\251"\n@@ -1 +1 @@\n+hi\n'
    edits.replace(changes.parse(tmp_path, diff), 5000)
    edits.begin()
    edits.replace(changes.parse(tmp_path, patch("é", "+" + "a" * 6000)), 2000)
    row, = edits.view()["files"]
    assert row["old_path"] == "space b/é" and row["path"] == "é" and row["truncated"]
    assert len(row["rounds"]) == 2 and row["rounds"][0]["diff"].endswith("+hi\n")
    assert edits.detail()["added"] == 2 and changes.cost(edits.turns) <= 2000


@pytest.mark.parametrize("name", [
    ".env:stream", "ordinary:$DATA", ".env. ", ".ssh. /config", "ENV~1", "dir/SECR~12.JSO",
    r"\\?\C:\public", r"\??\C:\public", r"\\.\C:\public", "C:/work/.env:stream",
])
def test_windows_secret_aliases(tmp_path, name):
    assert changes.secret(name)
    rows, _ = changes.parse(tmp_path, patch(name, "+sensitive\n"))
    assert rows and rows[0]["secret"] and not rows[0]["diff"]


def test_aggregate_after_eviction_and_replacement(tmp_path):
    edits = changes.Edits()
    edits.begin()
    rows, cut = changes.parse(tmp_path, "".join(patch(str(n)) for n in range(2000)))
    assert cut and len(rows) == 300
    edits.replace((rows, cut), 1)
    assert edits.view()["truncated"] and not edits.view()["files"]
    edits.begin()
    edits.replace(changes.parse(tmp_path, patch("new")), 4096)
    edits.replace(changes.parse(tmp_path, patch("300")), 4096)
    assert edits.detail()["files"] == 2000 and edits.detail()["added"] == 2001
    assert edits.view()["files"][0]["truncated"]


def test_operation_history(tmp_path):
    edits = changes.Edits()
    for diff in ("diff --git a/f b/f\nnew file mode 100644\n@@ -0,0 +1 @@\n+x\n" + patch("g"),
                 "diff --git a/f b/f\ndeleted file mode 100644\n@@ -1 +0,0 @@\n-x\n"
                 "diff --git a/../outside b/g\nrename from ../outside\nrename to g\n"):
        edits.begin()
        edits.replace(changes.parse(tmp_path, diff), 10000)
    f, g = edits.view()["files"]
    assert f["change"] == "delete" and len(f["rounds"]) == 2 and f["added"] == f["removed"] == 1
    assert g["outside_project"] and g["change"] == "rename"
    edits.begin()
    edits.replace(changes.parse(tmp_path, "diff --git a/f b/f\nnew file mode 100644\n"), 10000)
    assert edits.view()["files"][0]["change"] == "update"


def test_display_expansion(tmp_path):
    rows, _ = changes.parse(tmp_path, patch("a", "+" + "\u202e" * 100000))
    assert rows[0]["has_escapes"] and rows[0]["truncated"]
    assert len(rows[0]["diff"].encode()) <= changes.MAX_FILE


def commit(repo, name="file", value=b"original\n"):
    (repo / name).write_bytes(value)
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "initial")


def tree_bytes(path):
    return {p.relative_to(path): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
            for p in (path, *path.rglob("*"))}


def test_isolated_config_and_global_ignore(repo):
    commit(repo)
    (repo / "file").write_bytes(b"edited\n")
    (repo / ".gitattributes").write_text("file filter=bad=key diff=bad=key\n")
    home = Path(os.environ["HOME"])
    ignore = home / "ignore file"
    ignore.write_text(".claude/settings.local.json\n")
    (repo / ".claude").mkdir()
    (repo / ".claude/settings.local.json").write_text("private")
    sentinel = repo / "SENTINEL"
    hostile = f"echo ran >> '{sentinel.as_posix()}'"
    driver = (f'[filter "bad=key"]\n clean = {hostile}\n required = true\n'
              f'[diff "bad=key"]\n textconv = {hostile}\n[core]\n fsmonitor = {hostile}\n')
    (home / ".gitconfig").write_text(f'[core]\n excludesFile = "{ignore.as_posix()}"\n' + driver)
    (repo / ".git/drivers").write_text(driver)
    (repo / ".git/config.worktree").write_text(driver)
    with (repo / ".git/config").open("a") as config:
        config.write('[extensions]\n worktreeConfig = true\n[includeIf "onbranch:**"]\n path = drivers\n'
                     '[include]\n path = //server/share/config\n[core]\n worktree = ../..\n' + driver)
    result = snapshot(repo)
    assert {f["path"] for f in result["files"]} == {"file", ".gitattributes"}
    row = next(f for f in result["files"] if f["path"] == "file")
    assert "+edited" in snapshot(repo, file_id=row["id"])["diff"]
    assert not sentinel.exists()


def test_xdg_and_autocrlf(repo):
    commit(repo, value=b"a\nb\nc\n")
    (repo / "file").write_bytes(b"a\r\nnew\r\nc\r\n")
    ignore = Path(os.environ["XDG_CONFIG_HOME"]) / "git/ignore"
    ignore.parent.mkdir(parents=True)
    ignore.write_text("ignored\n")
    (repo / "ignored").write_text("private")
    if os.name != "nt" or subprocess.run([GIT, "config", "--system", "--get", "core.autocrlf"],
                                         stdout=subprocess.PIPE).stdout.strip() != b"true":
        (Path(os.environ["HOME"]) / ".gitconfig").write_text("[core]\n autocrlf = true\n")
    row, = snapshot(repo)["files"]
    assert row["added"] == row["removed"] == 1
    git(repo, "config", "core.autocrlf", "false")
    assert snapshot(repo)["files"][0]["added"] == 3


@pytest.mark.parametrize("reverse", [False, True])
def test_directory_transition_secret(repo, reverse):
    parent = repo / "item"
    if reverse:
        parent.mkdir()
        commit(repo, "item/.env", b"hidden-canary\n")
        git(repo, "rm", "-q", "item/.env")
        parent.write_bytes(b"public\n")
    else:
        commit(repo, "item", b"public\n")
        git(repo, "rm", "-q", "item")
        parent.mkdir()
        (parent / ".env").write_bytes(b"hidden-canary\n")
    git(repo, "add", "-A")
    files = {f["path"]: f for f in snapshot(repo)["files"]}
    assert files["item/.env"]["secret"]
    data = snapshot(repo, file_id=files["item"]["id"])
    assert data["truncated"] and "public" in data["diff"] and "hidden-canary" not in str(data)


def test_rename_patch_and_foreign_block(repo, monkeypatch):
    commit(repo, "old file", b"one\ntwo\nthree\nfour\n")
    git(repo, "mv", "old file", "new file")
    (repo / "new file").write_bytes(b"one\ntwo\nthree\nchanged\n")
    row, = snapshot(repo)["files"]
    assert row["old_path"] == "old file"
    original = project.Git.diff

    def extra(self, paths=None):
        data, cut = original(self, paths)
        if paths:
            data += patch(".env", "+canary\n").encode()
            data += b"diff --git a/old file b/new file\n--- a/.env\n+++ b/new file\n@@ -1 +1 @@\n+canary\n"
        return data, cut

    monkeypatch.setattr(project.Git, "diff", extra)
    data = snapshot(repo, file_id=row["id"])
    assert data["truncated"] and "+changed" in data["diff"] and "canary" not in str(data)


def test_tracked_hardlink(repo):
    commit(repo)
    (repo / "file").write_bytes(b"private\n")
    os.link(repo / "file", repo / ".env")
    row = next(r for r in snapshot(repo)["files"] if r["path"] == "file")
    with pytest.raises(project.Unavailable, match="unsafe_repo"):
        snapshot(repo, file_id=row["id"])


@pytest.mark.parametrize("tracked", [True, False])
def test_same_path_stale_id(repo, tracked):
    if tracked:
        commit(repo)
    path = repo / "file"
    path.write_bytes(b"first\n")
    stamp = path.stat().st_mtime_ns
    row, = snapshot(repo)["files"]
    path.write_bytes(b"other\n")
    os.utime(path, ns=(stamp, stamp))
    with pytest.raises(project.Unavailable, match="unknown"):
        snapshot(repo, file_id=row["id"])


@pytest.mark.parametrize("split", [False, True])
def test_read_only_endpoints_and_timings(repo, split):
    commit(repo)
    if split:
        git(repo, "update-index", "--split-index")
        assert list((repo / ".git").glob("sharedindex.*"))
    stamp = (repo / "file").stat().st_mtime_ns + 10**10
    os.utime(repo / "file", ns=(stamp, stamp))
    (repo / "tracked").write_bytes(b"new line\n")
    git(repo, "add", "tracked")
    (repo / "untracked").write_bytes(b"untracked\n")
    before = tree_bytes(repo)
    assert snapshot(repo, baseline=True) >= {"tracked", "untracked"}
    assert tree_bytes(repo) == before
    start = time.perf_counter()
    result = snapshot(repo)
    listing = time.perf_counter() - start
    assert tree_bytes(repo) == before
    for row in result["files"]:
        start = time.perf_counter()
        data = snapshot(repo, file_id=row["id"])
        preview = time.perf_counter() - start
        assert data["diff"] and tree_bytes(repo) == before
        print(f"split={split} {row['path']} list={listing:.3f}s preview={preview:.3f}s")


def test_linked_worktree_and_packed_upstream(repo, tmp_path_factory):
    commit(repo)
    linked = tmp_path_factory.mktemp("linked")
    git(repo, "worktree", "add", "-qb", "linked", str(linked))
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "config", "branch.linked.remote", "origin")
    git(repo, "config", "branch.linked.merge", "refs/heads/main")
    git(repo, "pack-refs", "--all")
    (linked / "file").write_bytes(b"linked\n")
    before = tree_bytes(repo / ".git")
    result = snapshot(linked)
    assert result["branch"] == "linked" and result["ahead"] == result["behind"] == 0
    assert "+linked" in snapshot(linked, file_id=result["files"][0]["id"])["diff"]
    assert tree_bytes(repo / ".git") == before
    gitdir = Path((linked / ".git").read_text().strip().removeprefix("gitdir: "))
    (gitdir / "gitdir").write_text(str(repo / ".git"))
    with pytest.raises(project.Unavailable, match="unsafe_repo"):
        snapshot(linked)


def test_partial_clone_no_fetch(repo):
    commit(repo)
    with (repo / ".git/config").open("a") as config:
        config.write("[extensions]\n partialClone = origin\n")
    (repo / "file").write_bytes(b"changed\n")
    assert snapshot(repo)["available"]
    oid = subprocess.check_output([GIT, "rev-parse", "HEAD:file"], cwd=repo).decode().strip()
    obj = repo / ".git/objects" / oid[:2] / oid[2:]
    obj.rename(repo / ".git/withheld")
    with pytest.raises(project.Unavailable, match="failed"):
        snapshot(repo)
    assert not obj.exists()


@pytest.mark.parametrize("outcome", ["success", "error", "timeout", "killed"])
def test_private_cleanup(repo, monkeypatch, tmp_path_factory, outcome):
    import tempfile
    temp = tmp_path_factory.mktemp("system-temp")
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    for name in ("TEMP", "TMP", "TMPDIR"):
        monkeypatch.setenv(name, str(temp))

    def fail(runner, *args):
        if outcome == "error":
            raise PermissionError
        runner.args = [sys.executable, "-c"]
        if outcome == "timeout":
            runner.deadline = time.monotonic() + .2
            runner.run("import time; time.sleep(20)")
        else:
            runner.run("import os; os._exit(1)")

    if outcome == "success":
        assert snapshot(repo)["available"]
    else:
        monkeypatch.setattr(project, "collect", fail)
        with pytest.raises(project.Unavailable, match="timeout" if outcome == "timeout" else "failed"):
            snapshot(repo)
    assert not list(preview_base().iterdir())
    assert not list(temp.glob("vitals-*"))


@pytest.mark.parametrize("kind", ["file", "junction", "denied", "wrong_owner"])
def test_bad_preview_directory(repo, monkeypatch, tmp_path_factory, kind):
    base = preview_base()
    target = tmp_path_factory.mktemp("target")
    if kind == "file":
        base.touch()
    elif kind == "junction":
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(target), str(base))
        else:
            base.symlink_to(target, target_is_directory=True)
    elif kind == "denied":
        monkeypatch.setattr(project, "mkdir_private", lambda path: denied())
    else:
        base.mkdir(mode=0o755)
        if os.name != "nt":
            base.chmod(0o755)

    def denied():
        raise PermissionError

    with pytest.raises(project.Unavailable, match="failed"):
        snapshot(repo)
    assert not list(target.iterdir())


def test_private_cleanup_preserves_active_snapshot(repo):
    active = project.Git(repo, time.monotonic() + 5, preview_base())
    try:
        stale = active.private.parent / ("snapshot-" + "a" * 32)
        project.mkdir_private(stale)
        (stale / "lease").touch()
        (stale / "index").write_bytes(b"abandoned")
        fresh = stale.with_name("snapshot-" + "b" * 32)
        project.mkdir_private(fresh)
        (fresh / "lease").touch()
        unrelated = stale.with_name("snapshot-unrelated")
        project.mkdir_private(unrelated)
        past = time.time() - 601
        for path in (active.private, stale, unrelated):
            os.utime(path, (past, past))
        assert snapshot(repo)["available"]
        assert fresh.exists() and unrelated.exists()
        assert not stale.exists() and active.private.is_dir()
        assert active.status()[1] == []
    finally:
        active.close()
    assert not active.private.exists()


@pytest.mark.parametrize("name", ["objects", "objects/pack", "objects/ab", "refs/heads"])
def test_metadata_junctions(repo, tmp_path_factory, name):
    target = tmp_path_factory.mktemp("elsewhere")
    link = repo / ".git" / name
    if link.exists():
        link.rename(repo / ".git/original")
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)
    with pytest.raises(project.Unavailable, match="unsafe_repo"):
        snapshot(repo)


def test_packed_tracking_delta_and_split_preview(repo):
    commit(repo)
    branch = subprocess.check_output([GIT, "branch", "--show-current"], cwd=repo).decode().strip()
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "config", f"branch.{branch}.remote", "origin")
    git(repo, "config", f"branch.{branch}.merge", "refs/heads/main")
    git(repo, "commit", "--allow-empty", "-qm", "ahead")
    git(repo, "pack-refs", "--all")
    git(repo, "update-index", "--split-index")
    (repo / "file").write_bytes(b"pending\n")
    before = tree_bytes(repo)
    result = snapshot(repo)
    assert (result["ahead"], result["behind"]) == (1, 0)
    assert "+pending" in snapshot(repo, file_id=result["files"][0]["id"])["diff"]
    assert tree_bytes(repo) == before


def test_conditional_include_and_changed_branch(repo, monkeypatch):
    commit(repo)
    git(repo, "branch", "other")
    (repo / "file").write_bytes(b"edit\n")
    (repo / ".gitattributes").write_text("file filter=odd@name\n")
    sentinel = repo / "SENTINEL"
    (repo / ".git/conditional").write_text(
        f'[filter "odd@name"]\n clean = echo ran >> \'{sentinel.as_posix()}\'\n required = true\n')
    with (repo / ".git/config").open("a") as config:
        config.write('[includeIf "onbranch:other"]\n path = conditional\n')
    monkeypatch.setenv("GIT_TRACE", str(repo / "trace"))
    runner = project.Git(repo, time.monotonic() + 5, preview_base())
    try:
        (repo / ".git/HEAD").write_text("ref: refs/heads/other\n")
        assert runner.status()[0]["branch"] != "other"
        assert runner.counts()[0]["file"][0] == 1
    finally:
        runner.close()
    assert snapshot(repo)["branch"] == "other"
    assert not sentinel.exists() and not (repo / "trace").exists()


def test_replaced_turn_clears_only_its_own_truncation(tmp_path):
    edits = changes.Edits()
    edits.begin()
    edits.replace(changes.parse(tmp_path, patch("f")), 1)
    assert edits.view()["truncated"]
    edits.replace(changes.parse(tmp_path, patch("g")), 4096)
    assert not edits.view()["truncated"]
    edits.begin()
    edits.replace(changes.parse(tmp_path, patch("h")), 1)
    edits.replace(changes.parse(tmp_path, patch("h")), 4096)
    assert edits.view()["truncated"] and edits.detail()["files"] == 2


def test_same_size_edit_right_after_commit_is_listed(repo):
    # Git only rereads such a file while the index looks as old as the edit.
    commit(repo, "same", b"int a;\n")
    stamp = (repo / ".git/index").stat().st_mtime_ns
    (repo / "same").write_bytes(b"int b;\n")
    os.utime(repo / "same", ns=(stamp, stamp))
    row, = [f for f in snapshot(repo)["files"] if f["path"] == "same"]
    assert (row["change"], row["added"], row["removed"]) == ("update", 1, 1)
