"""What "Ask the agent" may read: KBs, PRism's clones, chat.read_dirs, other GitHub repos, never secrets."""

from __future__ import annotations

import fnmatch
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parent.parent
PR = {"repo": "org/svc-a", "number": 7, "title": "Add retries", "url": "https://github.com/org/svc-a/pull/7",
      "author": "dev", "head_ref": "feat", "base_ref": "main", "files": ["app.py"]}


def _rule_matches(rule: str, command: str) -> bool:
    """Approximates Claude Code's Bash rules: `prefix:*` is a prefix match, otherwise `*` matches anything."""
    body = rule[len("Bash("):-1]
    if body.endswith(":*"):
        return command == body[:-2] or command.startswith(body[:-2] + " ")
    return fnmatch.fnmatchcase(command, body)


def _verdict(srv, command: str) -> str:
    if any(_rule_matches(r, command) for r in srv.CHAT_EXTRA_DENY + srv.READ_ONLY_DENY if r.startswith("Bash(")):
        return "deny"
    return "allow" if any(_rule_matches(r, command) for r in srv.chat_allowed_tools()) else "ask"


def _kb(path, **extra):
    return {"id": "kb1", "name": "Platform", "path": str(path), **extra}


@pytest.fixture
def fake_run(srv, monkeypatch):
    """Records `run_until` calls; `fail` maps a git subcommand to the error it raises."""
    calls, fail = [], {}

    def run_until(cmd, cwd, deadline):
        calls.append({"cmd": cmd, "cwd": cwd, "deadline": deadline})
        error = fail.get(cmd[1])
        if error:
            raise error
        if cmd[1] == "clone":
            Path(cmd[-1]).mkdir(parents=True)
        return "abc123\n" if cmd[1] == "rev-parse" else ""

    monkeypatch.setattr(srv, "run_until", run_until)
    run_until.calls, run_until.fail = calls, fail
    return run_until


class TestChatReadDirs:
    def test_keeps_existing_folders_and_skips_the_rest(self, srv, tmp_path, home):
        other = tmp_path / "other-checkout"
        other.mkdir()
        srv.CONFIG["chat"]["read_dirs"] = [str(other), str(tmp_path / "missing"), "~", "/", str(home.parent), ""]
        valid, skipped = srv.chat_read_dirs()
        assert valid == [other.resolve()]
        assert {s["path"]: s["reason"] for s in skipped} == {
            str(tmp_path / "missing"): "doesn't exist or isn't a folder",
            "~": "too broad: it contains the home folder",
            "/": "too broad: it contains the home folder",
            str(home.parent): "too broad: it contains the home folder",
        }

    def test_tilde_paths_inside_home_are_allowed(self, srv, home):
        (home / "src" / "lib").mkdir(parents=True)
        srv.CONFIG["chat"]["read_dirs"] = ["~/src/lib"]
        assert srv.chat_read_dirs()[0] == [(home / "src" / "lib").resolve()]

    def test_missing_folder_in_docker_says_not_mounted(self, srv, monkeypatch):
        monkeypatch.setattr(srv, "IN_DOCKER", True)
        srv.CONFIG["chat"]["read_dirs"] = ["/Users/me/code/other"]
        assert srv.chat_read_dirs()[1] == [{"path": "/Users/me/code/other", "reason": "not mounted in the container"}]

    def test_each_bad_entry_is_logged_once(self, srv, tmp_path, caplog):
        srv.CONFIG["chat"]["read_dirs"] = [str(tmp_path / "missing")]
        srv.chat_read_dirs()
        srv.chat_read_dirs()
        assert sum("chat.read_dirs" in r.message for r in caplog.records) == 1

    def test_default_is_empty(self, srv):
        assert srv.chat_read_dirs() == ([], [])

    def test_prism_folder_and_data_are_refused(self, srv):
        srv.DATA.mkdir(parents=True)
        srv.CONFIG["chat"]["read_dirs"] = [str(srv.ROOT), str(srv.DATA)]
        valid, skipped = srv.chat_read_dirs()
        assert valid == [] and len(skipped) == 2
        assert all("PRism's own folder" in s["reason"] for s in skipped)

    def test_folders_inside_prism_workspace_are_fine(self, srv):
        (srv.WORKSPACE / "prs").mkdir(parents=True)
        srv.CONFIG["chat"]["read_dirs"] = [str(srv.WORKSPACE / "prs")]
        assert srv.chat_read_dirs()[0] == [(srv.WORKSPACE / "prs").resolve()]

    def test_hidden_folders_of_home_are_refused(self, srv, home):
        (home / ".config" / "app").mkdir(parents=True)
        srv.CONFIG["chat"]["read_dirs"] = ["~/.config/app"]
        valid, skipped = srv.chat_read_dirs()
        assert valid == [] and "hidden folder" in skipped[0]["reason"]

    def test_a_string_is_taken_as_one_folder_with_a_warning(self, srv, tmp_path, caplog):
        other = tmp_path / "other"
        other.mkdir()
        srv.CONFIG["chat"]["read_dirs"] = str(other)
        assert srv.chat_read_dirs()[0] == [other.resolve()]
        assert any("not a string" in r.message for r in caplog.records)

    def test_non_string_entries_are_skipped_with_a_warning(self, srv, tmp_path, caplog):
        other = tmp_path / "other"
        other.mkdir()
        srv.CONFIG["chat"]["read_dirs"] = [42, {"path": "x"}, str(other)]
        assert srv.chat_read_dirs() == ([other.resolve()], [])
        assert sum("not a folder path" in r.message for r in caplog.records) == 2


class TestChatAddDirs:
    def test_workspace_existing_kbs_and_read_dirs(self, srv, tmp_path):
        kb, extra = tmp_path / "kb", tmp_path / "extra"
        kb.mkdir()
        extra.mkdir()
        srv.CONFIG["knowledge_bases"] = [_kb(kb), {"id": "gone", "path": str(tmp_path / "gone")}]
        srv.CONFIG["chat"]["read_dirs"] = [str(extra), str(kb)]
        assert srv.chat_add_dirs() == [str(srv.WORKSPACE), str(kb), str(extra.resolve())]

    def test_skips_a_kb_that_contains_prism_and_says_why(self, srv, caplog):
        srv.CONFIG["knowledge_bases"] = [_kb(srv.ROOT.parent)]
        assert srv.chat_add_dirs() == [str(srv.WORKSPACE)]
        assert any("contains PRism's own folder" in r.message for r in caplog.records)
        assert "it contains PRism's own folder, so the chat can't read it" in srv.chat_access_section(PR)

    def test_never_adds_the_home_folder(self, srv, home):
        srv.CONFIG["chat"]["read_dirs"] = [str(home), "~"]
        assert srv.chat_add_dirs() == [str(srv.WORKSPACE)]


class TestRunChatClaudeArgs:
    @pytest.fixture
    def captured(self, srv, monkeypatch, tmp_path):
        seen = {}

        def fake_run(cmd, **kwargs):
            seen["cmd"] = cmd
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": "ok", "session_id": "s"}), "")

        monkeypatch.setattr(subprocess, "run", fake_run)
        kb = tmp_path / "kb"
        kb.mkdir()
        srv.CONFIG["knowledge_bases"] = [_kb(kb)]
        srv.run_chat_claude(tmp_path, "hi", None)
        return seen["cmd"], kb

    def test_chat_gets_the_read_dirs(self, srv, captured):
        cmd, kb = captured
        add = cmd[cmd.index("--add-dir") + 1:]
        assert add[:2] == [str(srv.WORKSPACE), str(kb)]

    def test_writes_stay_denied_and_secrets_are_denied(self, srv, captured):
        cmd, _ = captured
        denied = cmd[cmd.index("--disallowedTools") + 1:cmd.index("--add-dir")]
        for rule in ("Write", "Edit", "Bash(gh api:*)", "Bash(gh repo:*)", "Bash(git push:*)",
                     "Bash(gh pr comment:*)", "Bash(git -C:*)", "Bash(curl:*)", "Bash(gh pr checkout:*)",
                     "Read(//**/.env*)", "Read(//**/*.pem)", "Read(//**/id_rsa*)", "Read(//**/credentials*.json)"):
            assert rule in denied

    def test_reviews_keep_their_own_deny_list(self, srv):
        assert not set(srv.CHAT_EXTRA_DENY) & set(srv.denied_tools())

    def test_bash_is_never_allowed_bare(self, srv, captured):
        cmd, _ = captured
        allowed = cmd[cmd.index("--allowedTools") + 1:cmd.index("--disallowedTools")]
        assert allowed == srv.chat_allowed_tools()
        assert all(rule.startswith("Bash(") and rule.endswith(")") for rule in allowed)
        assert not {"Bash", "Read", "Grep", "Glob", "Agent", "Task"} & set(allowed)

    def test_allows_only_named_read_commands(self, srv):
        allowed = srv.chat_allowed_tools()
        for rule in ("Bash(git log:*)", "Bash(git --git-dir=* show *)", "Bash(gh pr diff:*)", "Bash(gh search:*)",
                     "Bash(gh issue view:*)", "Bash(ls:*)", "Bash(cd:*)",
                     f"Bash({srv.fetch_repo_command()}:*)", f"Bash({srv.search_files_command()}:*)"):
            assert rule in allowed
        for command in ("python", "env", "find", "rg", "sed", "cat", "head", "tail", "grep", "wc", "git grep",
                        "git cat-file", "git ls-files", "git --git-dir=* cat-file",
                        "git --git-dir=* push", "gh api", "curl"):
            assert not any(rule.startswith(f"Bash({command} ") or rule.startswith(f"Bash({command}:")
                           for rule in allowed)

    @pytest.mark.parametrize("reader", ["cat", "head", "tail", "grep", "rg", "cut", "nl", "strings", "awk", "sed"])
    def test_shell_file_readers_are_denied(self, srv, reader):
        assert f"Bash({reader}:*)" in srv.CHAT_EXTRA_DENY
        assert f"Bash({reader}:*)" not in srv.denied_tools()

    @pytest.mark.parametrize("command", [
        "git blame --contents /kb/.env README.md", "git blame --cont=/kb/.env README.md",
        "git diff --no-index /kb/.env /dev/null", "git diff --no-i /kb/.env /dev/null",
        "git diff --outp=x HEAD", "git log --output=/tmp/x", "git log --ext-diff -p", "git diff --ext HEAD",
        "git log --open-files-in-pager=sh", "git show -Ocat HEAD", "git --git-dir=/x log --exec-path=/y",
        "git --git-dir=/x log --config-env=a=b", "git -c core.pager=sh log", "git --git-dir=/x -c core.pager=sh log",
        "wc --files0-from=/kb/.env", "wc -l app.py", "git cat-file -p abc123", "git ls-files",
        "git blame -S /kb/.env app.py", "git blame -L 1,2 -Srevs app.py", "git --git-dir=/x blame HEAD -S revs a.py",
        "git blame --ignore-revs-file=/kb/.env a.py",
        "git log --pathspec-from-file=/kb/.env", "git log --pathspec-f=/kb/.env", "git log --exclude=x --all",
        "git show HEAD:.env", "git show HEAD:config/.env.example", "git log -p -- deploy/id_rsa",
        "git --git-dir=/x show abc:certs/server.pem", "git show HEAD:infra/prod.tfvars",
        "git diff HEAD -- secrets/app.keystore", "git show HEAD:.htpasswd", "git show HEAD:vault.kdbx",
        "git show HEAD:conf/credentials.json", "git log -- infra/terraform.tfstate",
        "git --git-dir=/w/chat-repos/o__r.git show HEAD:.netrc", "git --git-dir=/x push origin main",
        "git --git-dir=/x config core.sshCommand sh", "git --git-dir=/x grep -n foo HEAD", "git -C /x log",
        "cat /kb/.e*", "grep -r TOKEN /kb", "head /kb/.env", "python3 -c 1", "env",
    ])
    def test_unsafe_commands_are_not_allowed(self, srv, command):
        assert _verdict(srv, command) != "allow"

    @pytest.mark.parametrize("command", [
        "git log --oneline -5", "git diff --stat origin/main...HEAD", "git show HEAD:README.md",
        "git --git-dir=/w/chat-repos/o__r.git show abc:src/app.py",
        "git --git-dir=/w/x.git ls-tree -r --name-only HEAD",
        "git blame -L 1,20 app.py", "gh pr diff 3 -R o/r", "ls -R /kb", "git log -c", "git log -S needle",
        "git log -c --oneline -3", "git log -p -S token_ttl -- src/auth.py", "git show HEAD:src/keys.py",
    ])
    def test_read_commands_are_allowed(self, srv, command):
        assert _verdict(srv, command) == "allow"

    def test_helpers_are_allowed_exactly(self, srv):
        assert _verdict(srv, f"{srv.search_files_command()} -i token /kb") == "allow"
        assert _verdict(srv, f"{srv.fetch_repo_command()} o/r main") == "allow"

    @pytest.mark.parametrize("pattern", [".env*", ".docker/config.json", ".kube/config", ".gnupg/**",
                                         ".config/gcloud/**", ".pgpass", "*.tfstate", "*.tfstate.backup", "*.tfvars",
                                         "*.jks", "*.keystore", ".htpasswd", "*.kdbx", ".git/config",
                                         "*.git/config"])
    def test_secret_patterns(self, srv, pattern):
        assert f"Read(//**/{pattern})" in srv.CHAT_EXTRA_DENY

    def test_git_secret_rules_come_from_the_secret_patterns(self, srv):
        fragments = srv.secret_fragments()
        assert {".env", ".pem", "id_rsa", ".tfvars", ".ssh/", ".git/config"} <= set(fragments)
        assert len(fragments) == len(set(fragments))
        assert all(f"Bash(git * *{f}*)" in srv.CHAT_EXTRA_DENY for f in fragments)


class TestChatAccessSection:
    @pytest.fixture
    def kb_root(self, tmp_path):
        root = tmp_path / "kb"
        (root / "services" / "svc-a").mkdir(parents=True)
        return root

    def test_attached_kb_names_its_service(self, srv, kb_root):
        srv.CONFIG["knowledge_bases"] = [_kb(kb_root, service_dir="services/{service}",
                                             attach=[{"repo": "org/svc-a", "service": "svc-a"}])]
        text = srv.chat_access_section(PR)
        assert f"**Platform** at `{kb_root}`: attached to this PR, services: svc-a" in text
        assert f"`{kb_root}/services/svc-a/`" in text

    def test_configured_but_not_attached_kb_is_still_readable(self, srv, kb_root):
        srv.CONFIG["knowledge_bases"] = [_kb(kb_root, attach=[{"repo": "other/*"}])]
        assert "not attached to org/svc-a, still readable" in srv.chat_access_section(PR)

    def test_no_kb(self, srv):
        assert "Knowledge bases: none configured." in srv.chat_access_section(PR)

    @pytest.mark.parametrize("in_docker,expected", [(False, "folder missing"), (True, "not mounted in this container")])
    def test_missing_kb_path(self, srv, monkeypatch, tmp_path, in_docker, expected):
        monkeypatch.setattr(srv, "IN_DOCKER", in_docker)
        srv.CONFIG["knowledge_bases"] = [_kb(tmp_path / "gone")]
        assert f"configured at `{tmp_path / 'gone'}`, but {expected}" in srv.chat_access_section(PR)

    def test_lists_read_dirs_and_skipped_ones(self, srv, tmp_path):
        extra = tmp_path / "extra"
        extra.mkdir()
        srv.CONFIG["chat"]["read_dirs"] = [str(extra), "~"]
        text = srv.chat_access_section(PR)
        assert f"(`chat.read_dirs`): `{extra.resolve()}`" in text
        assert "skipped `~`: too broad" in text

    def test_explains_github_fetch_secrets_and_refusals(self, srv):
        text = srv.chat_access_section(PR)
        assert "gh pr view|diff|checks" in text and "gh search" in text
        assert f"{srv.ROOT / 'server.py'}" in text and "fetch-repo <owner>/<name>" in text
        assert "Never read secrets" in text and "`.env*` files (even `.env.example`)" in text
        assert "add the folder to `chat.read_dirs`" in text and "Attach a knowledge base" in text
        assert "one-line reason" in text and "SSO" in text and "rate limited" in text
        assert "everything else is denied" in text and "full 40-character sha" in text
        assert "run the fetch command again" in text and "`wc`" not in text

    def test_docker_note_only_in_docker(self, srv, monkeypatch):
        assert "Docker container" not in srv.chat_access_section(PR)
        monkeypatch.setattr(srv, "IN_DOCKER", True)
        text = srv.chat_access_section(PR)
        assert "Docker container" in text and "./setup.sh kb" in text and "docker-compose.override.yml" in text

    def test_chat_prompt_includes_the_section(self, srv):
        (srv.ROOT / "prompts").mkdir()
        shutil.copy(PROJECT / "prompts" / "discuss.md", srv.ROOT / "prompts" / "discuss.md")
        prompt = srv.build_chat_prompt(PR, "org__svc-a__7", "20260101-120000", {"findings": []})
        assert "# What you can read" in prompt and "fetch-repo" in prompt and "{access}" not in prompt


class TestExplainGitFailure:
    @pytest.mark.parametrize("detail,expected", [
        ("fatal: couldn't find remote ref nope", "o/r: nope not found (check the branch or tag; a commit needs"),
        ("remote: The 'org' organization has enabled or enforced SAML SSO.",
         "isn't authorized for this organization's SSO"),
        ("remote: API rate limit exceeded", "rate limit"),
        ("remote: Repository not found.\nfatal: repository 'x' not found", "o/r: not found, or the token can't see it"),
        ("git@github.com: Permission denied (publickey).", "o/r: no access."),
        ("ssh: Could not resolve host: github.com", "can't reach GitHub"),
        ("fatal: something odd\n", "o/r: fatal: something odd"),
    ])
    def test_one_line_reason(self, srv, detail, expected):
        message = srv.explain_git_failure(detail, "o/r", "nope")
        assert expected in message and "\n" not in message


class TestFetchRepoForChat:
    @pytest.mark.parametrize("repo,ref", [("bad", None), ("o/r;rm -rf", None), ("../x/y", None), ("o/..", None),
                                          ("a__b/c", None), ("_a/b", None), ("-a/b", None), ("a-/b", None),
                                          ("a--b/c", None), ("a" * 40 + "/b", None),
                                          ("o/r", "-upload-pack=x"), ("o/r", "a..b"), ("o/r", "a b")])
    def test_rejects_unsafe_names(self, srv, fake_run, repo, ref):
        with pytest.raises(ValueError):
            srv.fetch_repo_for_chat(repo, ref)
        assert fake_run.calls == []

    def test_first_fetch_is_a_blobless_bare_clone_in_the_cache(self, srv, fake_run):
        srv.CONFIG["github"]["clone_url"] = "https://github.com/{repo}.git"
        dest, sha = srv.fetch_repo_for_chat("other/lib")
        assert dest == srv.CHAT_REPOS_DIR / "other__lib.git" and dest.is_dir() and sha is None
        clone = fake_run.calls[0]["cmd"]
        assert clone[:5] == ["git", "clone", "--quiet", "--bare", "--filter=blob:none"]
        assert clone[5] == "https://github.com/other/lib.git"
        assert not list(srv.CHAT_REPOS_DIR.glob(".*.tmp"))
        assert (dest / srv.CHAT_REPO_USED_MARKER).exists()

    def test_clone_folder_names_cannot_collide(self, srv, fake_run):
        assert srv.fetch_repo_for_chat("a-b/c__d")[0].name == "a-b__c__d.git"
        with pytest.raises(ValueError):
            srv.fetch_repo_for_chat("a-b__c/d")

    def test_update_without_a_ref_fetches_all_branches(self, srv, fake_run):
        dest = srv.CHAT_REPOS_DIR / "other__lib.git"
        dest.mkdir(parents=True)
        srv.fetch_repo_for_chat("other/lib")
        assert [c["cmd"][1] for c in fake_run.calls] == ["fetch"]
        assert "+refs/heads/*:refs/heads/*" in fake_run.calls[0]["cmd"]

    def test_update_with_a_ref_fetches_only_that_ref(self, srv, fake_run):
        dest = srv.CHAT_REPOS_DIR / "other__lib.git"
        dest.mkdir(parents=True)
        assert srv.fetch_repo_for_chat("other/lib", "pull/3/head") == (dest, "abc123")
        cmds = [c["cmd"] for c in fake_run.calls]
        ref = srv.fetched_ref("pull/3/head")
        assert cmds == [["git", "fetch", "--quiet", "--no-tags", "origin", f"+pull/3/head:{ref}"],
                        ["git", "rev-parse", ref]]
        assert all(c["cwd"] == dest for c in fake_run.calls)

    def test_nested_ref_names_cannot_collide(self, srv):
        names = {srv.fetched_ref(r) for r in ("x", "x/y", "x/y/z")}
        assert len(names) == 3 and all(n.count("/") == 2 for n in names)

    def test_every_step_shares_one_deadline(self, srv, fake_run):
        srv.CONFIG["chat_timeout_sec"] = 600
        before = time.monotonic()
        srv.fetch_repo_for_chat("other/lib", "main")
        deadlines = {c["deadline"] for c in fake_run.calls}
        assert len(deadlines) == 1 and before + 90 <= deadlines.pop() <= time.monotonic() + 90

    @pytest.mark.parametrize("chat_timeout,expected", [(2, 1), (15, 5), (60, 20), (600, 90), (3600, 90)])
    def test_fetch_budget_stays_under_the_bash_limit(self, srv, chat_timeout, expected):
        srv.CONFIG["chat_timeout_sec"] = chat_timeout
        assert srv.chat_fetch_timeout() == expected < 120
        assert expected <= max(1, chat_timeout // 3)

    def test_timed_out_clone_leaves_nothing_behind(self, srv, fake_run):
        fake_run.fail["clone"] = subprocess.TimeoutExpired("git", 90)
        with pytest.raises(subprocess.TimeoutExpired):
            srv.fetch_repo_for_chat("other/lib")
        assert [p.name for p in srv.CHAT_REPOS_DIR.iterdir()] == [".other__lib.git.lock"]

    def test_removes_old_temp_clones_only(self, srv, fake_run):
        srv.CHAT_REPOS_DIR.mkdir(parents=True)
        old, recent = srv.CHAT_REPOS_DIR / ".a.git.1.tmp", srv.CHAT_REPOS_DIR / ".b.git.2.tmp"
        old.mkdir()
        recent.mkdir()
        os.utime(old, (time.time() - 3600, time.time() - 3600))
        srv.fetch_repo_for_chat("other/lib")
        assert not old.exists() and recent.exists()

    def test_waits_for_another_fetch_then_gives_up(self, srv, fake_run, monkeypatch):
        monkeypatch.setattr(srv, "chat_fetch_timeout", lambda: 0)
        with srv.chat_repo_lock("other__lib.git", time.monotonic()):
            pid = os.fork()
            if pid == 0:
                try:
                    srv.fetch_repo_for_chat("other/lib")
                    os._exit(1)
                except subprocess.TimeoutExpired:
                    os._exit(0)
                except BaseException:
                    os._exit(2)
            _, status = os.waitpid(pid, 0)
        assert os.waitstatus_to_exitcode(status) == 0 and fake_run.calls == []


class TestRunUntil:
    def test_kills_the_process_group_at_the_deadline(self, srv, monkeypatch, tmp_path):
        monkeypatch.setattr(subprocess, "Popen", TestRunUntil.real_popen)
        started = time.monotonic()
        with pytest.raises(subprocess.TimeoutExpired):
            srv.run_until(["sh", "-c", "sleep 30 & sleep 30"], tmp_path, time.monotonic() + 1)
        assert time.monotonic() - started < 20

    def test_past_deadline_raises_without_running(self, srv, tmp_path):
        with pytest.raises(subprocess.TimeoutExpired):
            srv.run_until(["git", "status"], tmp_path, time.monotonic() - 0.1)

    def test_failure_raises_with_stderr(self, srv, monkeypatch, tmp_path):
        monkeypatch.setattr(subprocess, "Popen", TestRunUntil.real_popen)
        with pytest.raises(RuntimeError, match="nope"):
            srv.run_until(["sh", "-c", "echo nope >&2; exit 3"], tmp_path, time.monotonic() + 10)

    real_popen = subprocess.Popen


class TestPruneChatRepos:
    def _repo(self, srv, name, age_days):
        dest = srv.CHAT_REPOS_DIR / name
        dest.mkdir(parents=True)
        marker = dest / srv.CHAT_REPO_USED_MARKER
        marker.touch()
        stamp = time.time() - age_days * 86400
        os.utime(marker, (stamp, stamp))
        return dest

    def test_drops_repos_unused_for_14_days(self, srv):
        old, fresh = self._repo(srv, "a__old.git", 15), self._repo(srv, "a__fresh.git", 3)
        assert srv.prune_chat_repos() == ["a__old.git"]
        assert not old.exists() and fresh.exists()

    def test_keeps_the_lock_file_so_waiting_fetches_share_it(self, srv):
        self._repo(srv, "a__old.git", 15)
        with srv.chat_repo_lock("a__old.git", time.monotonic()):
            pass
        srv.prune_chat_repos()
        assert (srv.CHAT_REPOS_DIR / ".a__old.git.lock").exists()

    def test_keeps_a_repo_used_while_waiting_for_its_lock(self, srv, monkeypatch):
        old = self._repo(srv, "a__old.git", 15)
        real_lock = srv.chat_repo_lock

        def lock_then_use(name, deadline):
            (old / srv.CHAT_REPO_USED_MARKER).touch()
            return real_lock(name, deadline)

        monkeypatch.setattr(srv, "chat_repo_lock", lock_then_use)
        assert srv.prune_chat_repos() == [] and old.exists()

    def test_skips_a_repo_being_fetched(self, srv):
        old = self._repo(srv, "a__old.git", 30)
        with srv.chat_repo_lock("a__old.git", time.monotonic()):
            pid = os.fork()
            if pid == 0:
                os._exit(0 if srv.prune_chat_repos() == [] else 1)
            _, status = os.waitpid(pid, 0)
        assert os.waitstatus_to_exitcode(status) == 0 and old.exists()

    def test_no_cache_yet(self, srv):
        assert srv.prune_chat_repos() == []


class TestFetchRepoCli:
    def test_success_prints_path_and_how_to_read(self, srv, fake_run, capsys):
        assert srv.fetch_repo_cli(["other/lib", "main"]) == 0
        out = capsys.readouterr().out
        assert f"fetched other/lib into {srv.CHAT_REPOS_DIR / 'other__lib.git'}; main is commit abc123" in out
        assert "show abc123:<file>" in out

    @pytest.mark.parametrize("args", [[], ["a/b", "c", "d"]])
    def test_usage(self, srv, fake_run, capsys, args):
        assert srv.fetch_repo_cli(args) == 2
        assert "usage:" in capsys.readouterr().err

    def test_bad_name(self, srv, fake_run, capsys):
        assert srv.fetch_repo_cli(["not-a-repo"]) == 2
        assert "not a GitHub repo name" in capsys.readouterr().err

    def test_not_found(self, srv, fake_run, capsys):
        fake_run.fail["clone"] = RuntimeError("git clone failed (128): remote: Repository not found.")
        assert srv.fetch_repo_cli(["other/private"]) == 1
        assert "other/private: not found, or the token can't see it" in capsys.readouterr().err

    def test_timeout_gives_up_with_a_hint(self, srv, fake_run, capsys):
        fake_run.fail["clone"] = subprocess.TimeoutExpired("git", 90)
        assert srv.fetch_repo_cli(["huge/monorepo"]) == 1
        err = capsys.readouterr().err
        assert "gave up after" in err and "gh pr diff" in err

    def test_cache_write_error_is_one_line(self, srv, fake_run, capsys, monkeypatch):
        def broken(*args):
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(srv, "fetch_repo_for_chat", broken)
        assert srv.fetch_repo_cli(["other/lib"]) == 1
        assert capsys.readouterr().err == "error: other/lib: couldn't write PRism's clone cache (Permission denied).\n"


class TestResumedChatSeesAccessChanges:
    KEY, RUN = "org__svc-a__7", "20260101-120000"

    @pytest.fixture
    def prompts(self, srv, monkeypatch):
        srv.STORE.prs[self.KEY] = {"key": self.KEY, **PR, "head_sha": "a" * 40, "active": True}
        run_dir = srv.REPORTS / self.KEY / self.RUN
        run_dir.mkdir(parents=True)
        (run_dir / "findings.json").write_text(json.dumps({"findings": []}))
        (srv.PRS_DIR / self.KEY).mkdir(parents=True)
        sent = []

        def fake(wt, prompt, session, fork=False):
            sent.append(prompt)
            return {"result": "ok", "session_id": "chat-1"}

        monkeypatch.setattr(srv, "run_chat_claude", fake)
        monkeypatch.setattr(srv, "build_chat_prompt", lambda *a: "discuss")
        return sent

    def test_unchanged_access_sends_only_the_message(self, srv, prompts):
        srv.chat_turn(self.KEY, self.RUN, "why F1?")
        srv.chat_turn(self.KEY, self.RUN, "and F2?")
        assert prompts[1] == "and F2?"

    def test_changed_read_dirs_are_sent_on_resume(self, srv, prompts, tmp_path):
        srv.chat_turn(self.KEY, self.RUN, "why F1?")
        other = tmp_path / "other"
        other.mkdir()
        srv.CONFIG["chat"]["read_dirs"] = [str(other)]
        srv.chat_turn(self.KEY, self.RUN, "read the lib")
        assert prompts[1].startswith("[Your read access changed:\n")
        assert f"`{other.resolve()}`" in prompts[1] and prompts[1].endswith("]\n\nread the lib")
        srv.chat_turn(self.KEY, self.RUN, "thanks")
        assert prompts[2] == "thanks"

    def test_sessions_from_before_the_digest_get_the_section_once(self, srv, prompts):
        srv.save_chat(self.KEY, {"sessions": {self.RUN: "old"}, "messages": []})
        srv.chat_turn(self.KEY, self.RUN, "hi")
        assert prompts[0].startswith("[Your read access changed:")


class TestSearchFiles:
    @pytest.fixture
    def tree(self, srv, tmp_path):
        kb = tmp_path / "kb"
        (kb / "docs").mkdir(parents=True)
        (kb / "docs" / "api.md").write_text("intro\nTOKEN_URL is documented here\n")
        (kb / ".env").write_text("TOKEN=secret\n")
        (kb / ".env.example").write_text("TOKEN=changeme\n")
        (kb / "deploy.pem").write_text("TOKEN pem\n")
        (kb / ".ssh").mkdir()
        (kb / ".ssh" / "notes").write_text("TOKEN ssh\n")
        (kb / ".config" / "gh").mkdir(parents=True)
        (kb / ".config" / "gh" / "hosts.yml").write_text("TOKEN gh\n")
        (kb / ".git").mkdir()
        (kb / ".git" / "config").write_text("TOKEN git\n")
        (kb / "blob.bin").write_bytes(b"TOKEN\0binary")
        (kb / "big.md").write_text("TOKEN\n" + "x" * srv.SEARCH_MAX_FILE_BYTES)
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "notes.md").write_text("TOKEN outside\n")
        (kb / "link.md").symlink_to(outside / "notes.md")
        (kb / "env-link").symlink_to(kb / ".env")
        return kb, outside

    def _search(self, srv, regex, paths, roots, flags=0):
        return srv.search_files(__import__("re").compile(regex, flags), paths, roots, time.monotonic() + 30)

    def test_finds_matches_and_skips_secrets_git_binary_big_and_outside_links(self, srv, tree):
        kb, _ = tree
        matches, note = self._search(srv, "TOKEN", [str(kb)], [kb.resolve()])
        assert matches == [f"{kb.resolve()}/docs/api.md:2: TOKEN_URL is documented here"]
        assert note == ""

    def test_paths_outside_the_roots_are_refused(self, srv, tree):
        kb, outside = tree
        matches, note = self._search(srv, "TOKEN", [str(outside), "/"], [kb.resolve()])
        assert matches == [] and note.count("outside the folders this chat can read") == 2

    def test_a_secret_file_named_directly_is_refused(self, srv, tree):
        kb, _ = tree
        matches, note = self._search(srv, "TOKEN", [str(kb / ".env"), str(kb / ".ssh")], [kb.resolve()])
        assert matches == [] and note.count("secret files are off limits") == 2

    @pytest.mark.parametrize("relative", [".git", ".git/config", "clone.git/HEAD", ".ssh/notes",
                                          ".config/gh/hosts.yml", ".env"])
    def test_git_and_secret_targets_are_refused(self, srv, tree, relative):
        kb, _ = tree
        (kb / "clone.git").mkdir()
        (kb / "clone.git" / "HEAD").write_text("TOKEN\n")
        matches, note = self._search(srv, "TOKEN", [str(kb / relative)], [kb.resolve()])
        assert matches == [] and ("git folder" in note or "secret files are off limits" in note)

    def test_caps_matches_and_line_length(self, srv, tree, monkeypatch):
        kb, _ = tree
        (kb / "many.md").write_text(("TOKEN " + "y" * 400 + "\n") * 300)
        matches, note = self._search(srv, "TOKEN", [str(kb / "many.md")], [kb.resolve()])
        assert len(matches) == srv.SEARCH_MAX_MATCHES and "stopped at" in note
        assert all(len(m.split(": ", 1)[1]) == srv.SEARCH_LINE_CHARS for m in matches)

    def test_stops_at_the_deadline(self, srv, tree):
        kb, _ = tree
        matches, note = srv.search_files(__import__("re").compile("TOKEN"), [str(kb)], [kb.resolve()],
                                         time.monotonic() - 1)
        assert matches == [] and "stopped after" in note

    @pytest.mark.parametrize("parts,secret", [
        ((".env",), True), (("a", ".env.local"), True), ((".env.example",), True), (("prod.tfvars",), True),
        ((".git", "config"), True), (("o__r.git", "config"), True), (("app.keystore",), True), (("x", "k.pem"), True),
        ((".ssh", "notes"), True), (("a", ".config", "gh", "hosts.yml"), True), ((".config", "app.yml"), False),
        (("svc", ".docker", "config.json"), True), (("config.json",), False), (("infra", "prod.tfstate"), True),
        (("docs", "env.md"), False),
    ])
    def test_secret_path_matching(self, srv, parts, secret):
        assert srv.is_secret_path(parts) is secret

    def test_cli_uses_the_chat_roots_and_cwd(self, srv, tree, monkeypatch, capsys):
        kb, _ = tree
        srv.CONFIG["knowledge_bases"] = [_kb(kb)]
        monkeypatch.chdir(kb)
        assert srv.search_files_cli(["-i", "token_url"]) == 0
        assert capsys.readouterr().out == f"{kb.resolve()}/docs/api.md:2: TOKEN_URL is documented here\n"

    def test_cli_cwd_outside_the_roots_is_refused(self, srv, tree, monkeypatch, capsys):
        _, outside = tree
        monkeypatch.chdir(outside)
        assert srv.search_files_cli(["TOKEN"]) == 1
        out = capsys.readouterr()
        assert out.out == "no matches\n" and "outside the folders this chat can read" in out.err

    @pytest.mark.parametrize("args,message", [([], "usage:"), (["-i"], "usage:"), (["("], "not a valid regex")])
    def test_cli_bad_arguments(self, srv, capsys, args, message):
        assert srv.search_files_cli(args) == 2
        assert message in capsys.readouterr().err

    def test_prompt_points_to_read_search_and_git(self, srv):
        text = srv.chat_access_section(PR)
        assert "the Read tool" in text and f"{srv.search_files_command()} [-i] <regex>" in text
        assert "show <commit>:<file>" in text and "Not cat, grep, head or tail" in text
