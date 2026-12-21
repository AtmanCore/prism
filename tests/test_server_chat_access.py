"""What "Ask the agent" may read: KBs, PRism's clones, chat.read_dirs, other GitHub repos, never secrets."""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import signal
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
            "/": "a system folder",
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
        assert any("the chat won't read it (reviews still do)" in r.message for r in caplog.records)
        assert "so the chat can't read it" in srv.chat_access_section(PR)

    def test_kb_inside_prism_folder_or_hidden_home_folder_is_skipped(self, srv, home):
        srv.DATA.mkdir(parents=True)
        hidden = home / ".notes" / "kb"
        hidden.mkdir(parents=True)
        srv.CONFIG["knowledge_bases"] = [_kb(srv.DATA), {"id": "k2", "name": "Hidden", "path": str(hidden)}]
        assert srv.chat_add_dirs() == [str(srv.WORKSPACE)]
        text = srv.chat_access_section(PR)
        assert "PRism's own folder (config, .env, chats), so the chat can't read it" in text
        assert "inside a hidden folder of the home folder" in text

    def test_kb_symlink_is_checked_where_it_points(self, srv, home, tmp_path):
        link = tmp_path / "kb-link"
        link.symlink_to(home)
        srv.CONFIG["knowledge_bases"] = [_kb(link)]
        assert srv.chat_add_dirs() == [str(srv.WORKSPACE)]
        assert "contains the home folder, so the chat can't read it" in srv.chat_access_section(PR)

    def test_reviews_still_get_every_kb(self, srv, home, monkeypatch, tmp_path):
        srv.DATA.mkdir(parents=True)
        srv.CONFIG["knowledge_bases"] = [_kb(srv.DATA)]
        seen = {}

        class Stop(Exception):
            pass

        def fake_popen(cmd, **kwargs):
            seen["cmd"] = cmd
            raise Stop

        monkeypatch.setattr(subprocess, "Popen", fake_popen)
        run_dir = tmp_path / "run"
        run_dir.mkdir()
        with pytest.raises(Stop):
            srv.run_claude({"key": "k"}, tmp_path, "p", run_dir, lambda step: None)
        assert str(srv.DATA) in seen["cmd"][seen["cmd"].index("--add-dir"):]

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
                     "Read(//**/.env*)", "Read(//**/*.pem)", "Read(//**/id_rsa*)", "Read(//**/*credentials*.json)"):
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
        for rule in ("Bash(gh pr diff:*)", "Bash(gh search:*)", "Bash(gh issue view:*)",
                     f"Bash({srv.list_dir_command()}:*)", f"Bash({srv.fetch_repo_command()}:*)",
                     f"Bash({srv.search_files_command()}:*)",
                     f"Bash({srv.git_read_command()}:*)"):
            assert rule in allowed
        assert len(allowed) == len(srv.GH_READ_COMMANDS) + 4
        assert not {"Bash(ls:*)", "Bash(cd:*)"} & set(allowed)
        assert not any(rule.startswith("Bash(git") for rule in allowed)

    def test_raw_git_is_denied_for_the_chat_only(self, srv):
        assert "Bash(git:*)" in srv.CHAT_EXTRA_DENY and "Bash(git:*)" not in srv.denied_tools()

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
        "git log --oneline -5", "git show HEAD:README.md", "git log -p -1 -- '.en?'",
        "git --git-dir=/x --work-tree=/etc diff --stat", "git status",
        "ls -R /kb", "ls /kb/.ssh", "cd /kb", "cd /kb && ls", "tree /kb", "stat /kb/.env", "du -a /kb",
    ])
    def test_unsafe_commands_are_not_allowed(self, srv, command):
        assert _verdict(srv, command) != "allow"

    @pytest.mark.parametrize("command", [
        "gh pr diff 3 -R o/r", "gh issue view 4 -R o/r",
    ])
    def test_read_commands_are_allowed(self, srv, command):
        assert _verdict(srv, command) == "allow"

    def test_helpers_are_allowed_exactly(self, srv):
        assert _verdict(srv, f"{srv.search_files_command()} -i token /kb") == "allow"
        assert _verdict(srv, f"{srv.fetch_repo_command()} o/r main") == "allow"
        assert _verdict(srv, f"{srv.list_dir_command()} -R -a /kb") == "allow"

    @pytest.mark.parametrize("pattern", [".env*", ".docker/config.json", ".kube/**", ".gnupg/**",
                                         ".config/gcloud/**", ".pgpass", "*.tfstate", "*.tfstate.backup", "*.tfvars",
                                         "*.jks", "*.keystore", ".htpasswd", "*.kdbx", ".git/config",
                                         "*.git/config", "*.p8", "*.p12", "*.pfx", "*.gpg", "*.asc", "*.ovpn",
                                         "secrets.json", "secrets.yml", "secrets.yaml", ".vault-token",
                                         ".yarnrc.yml", ".dockercfg", ".boto", ".s3cfg", "*_history",
                                         ".m2/settings.xml", ".gem/credentials", ".azure/**", ".config/doctl/**",
                                         "*.env", "*.env.*", "*.secret", "*.secrets", "kubeconfig*",
                                         "*.kubeconfig", "*.pkcs12"])
    def test_secret_patterns(self, srv, pattern):
        assert f"Read(//**/{pattern})" in srv.CHAT_EXTRA_DENY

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
        assert "Docker container" in text and "./setup.sh kb" in text and "./setup.sh repos" in text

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
                        ["git", "rev-parse", f"{ref}^{{commit}}"]]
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

    def test_counts_only_clones_that_are_really_gone(self, srv, monkeypatch):
        old = self._repo(srv, "a__old.git", 15)
        monkeypatch.setattr(srv.shutil, "rmtree", lambda *a, **k: None)
        assert srv.prune_chat_repos() == [] and old.exists()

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
        (("docs", "env.md"), False), (("AuthKey.p8",), True), (("backup.gpg",), True), (("key.asc",), True),
        (("vpn", "work.ovpn"), True), (("config", "secrets.yaml"), True), ((".vault-token",), True),
        ((".yarnrc.yml",), True), ((".bash_history",), True), (("x", ".zsh_history"), True), ((".boto",), True),
        ((".m2", "settings.xml"), True), (("settings.xml",), False), ((".gem", "credentials"), True),
        ((".azure", "accessTokens.json"), True), ((".config", "doctl", "config.yaml"), True), ((".s3cfg",), True),
        ((".dockercfg",), True), (("history.md",), False),
        (("prod.env",), True), (("deploy", "app.env.local"), True), (("api.secret",), True), (("db.secrets",), True),
        (("kubeconfig",), True), (("kubeconfig-prod.yaml",), True), (("prod.kubeconfig",), True),
        (("cert.pkcs12",), True), (("src", "foo.environment.ts"), False), (("environment.ts",), False),
        (("src", "env.ts"), False), (("envoy.yaml",), False), (("secret_rotation.py",), False),
        (("docs", "kube-config.md"), False),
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


def _git_output(args: list[str]) -> str:
    """git's stdout via Popen: conftest blocks subprocess.run, which check_output uses."""
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, text=True)
    return proc.communicate()[0]


class TestGitRead:
    """`server.py git-read`, run against real git repos with committed secrets."""

    @pytest.fixture
    def repo(self, srv, tmp_path):
        kb = (tmp_path / "kb").resolve()
        work = kb / "repo"
        files = {".env": "SECRET=one\n", "cfg/.env.local": "SECRET=two\n", "certs/server.pem": "SECRET pem\n",
                 ".ssh/id": "SECRET ssh\n", "app.py": "print('hello')\n"}
        for name, text in files.items():
            (work / name).parent.mkdir(parents=True, exist_ok=True)
            (work / name).write_text(text)
        git = ["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        subprocess.check_call(["git", "init", "-q", "-b", "main", str(work)])
        subprocess.check_call(git + ["add", "-A"])
        subprocess.check_call(git + ["commit", "-qm", "one"])
        (work / ".env").write_text("SECRET=one\nSECRET=three\n")
        (work / "app.py").write_text("print('hello')\nprint('again')\n")
        subprocess.check_call(git + ["commit", "-qam", "two"])
        (work / ".env").write_text("SECRET=uncommitted\n")
        bare = srv.CHAT_REPOS_DIR / "o__r.git"
        subprocess.check_call(["git", "clone", "-q", "--bare", str(work), str(bare)])
        blob = _git_output(git + ["rev-parse", "HEAD:.env"]).strip()
        return {"kb": kb, "work": work, "bare": bare.resolve(), "blob": blob, "git": git,
                "roots": [kb, srv.WORKSPACE.resolve()]}

    @pytest.fixture
    def pr_checkout(self, srv, repo):
        bare = srv.REPOS_DIR / "org__svc-a.git"
        subprocess.check_call(["git", "clone", "-q", "--bare", str(repo["work"]), str(bare)])
        top = srv.PRS_DIR / "org__svc-a__7"
        srv.PRS_DIR.mkdir(parents=True)
        subprocess.check_call(["git", "-C", str(bare), "worktree", "add", "-q", "--detach", str(top), "main"])
        return top.resolve()

    def _read(self, srv, repo, *args, cwd=None):
        out, truncated, code, err = srv.git_read(list(args), cwd or repo["work"], repo["roots"])
        return out.decode(), code, err

    @pytest.mark.parametrize("args", [
        ("log", "-p"), ("log", "-p", "--all"), ("log", "--stat"), ("log", "--name-only"), ("show", "HEAD"),
        ("show", "HEAD~1"), ("show", "HEAD", "--stat"), ("diff", "HEAD~1", "HEAD"), ("diff", "HEAD~1"), ("diff",),
        ("diff", "HEAD~1:", "HEAD:"), ("status", "--short"), ("shortlog", "-s", "HEAD"), ("log", "-p", "--", "cfg"),
        ("log", "-p", "--", "'.env'"), ("show", "HEAD", "--", "certs"),
    ])
    def test_committed_and_local_secrets_are_left_out(self, srv, repo, args):
        out, code, err = self._read(srv, repo, *args)
        assert code == 0, err
        assert "SECRET" not in out

    def test_normal_content_still_shows(self, srv, repo):
        assert self._read(srv, repo, "show", "HEAD:app.py")[0] == "print('hello')\nprint('again')\n"
        assert "+print('again')" in self._read(srv, repo, "log", "-p", "-n", "1", "--", "app.py")[0]
        assert "+print('again')" in self._read(srv, repo, "diff", "HEAD~1:app.py", "HEAD:app.py")[0]
        assert "hello" in self._read(srv, repo, "blame", "-L", "1,1", "HEAD", "--", "app.py")[0]
        assert "app.py" in self._read(srv, repo, "ls-tree", "-r", "--name-only", "HEAD")[0]
        assert self._read(srv, repo, "rev-parse", "--abbrev-ref", "HEAD")[0] == "main\n"

    def test_bare_clones_work_and_leave_secrets_out(self, srv, repo):
        out, code, _ = self._read(srv, repo, "--repo", str(repo["bare"]), "log", "-p")
        assert "protocol.https.allow=always" in srv.GIT_READ_FETCH_CONFIG
        assert code == 0 and "print('again')" in out and "SECRET" not in out
        out, code, _ = self._read(srv, repo, f"--repo={repo['bare']}", "show", "HEAD:app.py")
        assert code == 0 and "again" in out

    def test_finds_the_repo_from_a_subfolder(self, srv, repo):
        assert self._read(srv, repo, "show", "HEAD:app.py", cwd=repo["work"] / "cfg")[1] == 0

    @pytest.mark.parametrize("args,reason", [
        (("log", "-p", "--", ".en?"), "no globs"), (("log", "-p", "--", ".e*"), "no globs"),
        (("log", "-p", "--", ":(glob).env"), "no globs"), (("log", "--", "/etc/passwd"), "not absolute"),
        (("log", "--", "../x"), "leave the repo"), (("log", "--", ".git/config"), "off limits"),
        (("show", "HEAD:.env"), "off limits"), (("show", "HEAD:cfg/.env.local"), "off limits"),
        (("show", "HEAD:.ENV"), "off limits"), (("show", "HEAD:certs/server.pem"), "off limits"),
        (("blame", "--", ".env"), "off limits"), (("blame", ".env"), "off limits"),
        (("--work-tree=/etc", "diff", "--stat"), "no git options"), (("-C", "/", "log"), "no git options"),
        (("-c", "core.pager=sh", "log"), "no git options"), (("--git-dir=/x", "log"), "no git options"),
        (("log", "--output=x"), "not allowed"), (("log", "--outp=x"), "not allowed"),
        (("diff", "--no-index", "a", "b"), "not allowed"), (("diff", "--ext-diff"), "not allowed"),
        (("blame", "--contents", ".env", "app.py"), "not allowed"), (("blame", "-S", "revs", "app.py"), "not allowed"),
        (("blame", "--ignore-revs-file=.env", "app.py"), "not allowed"),
        (("log", "--pathspec-from-file=.env"), "not allowed"), (("log", "--exclude=x"), "not allowed"),
        (("log", "-L", "1,2:.env"), "not allowed"), (("show", "-Ocat", "HEAD"), "not allowed"),
        (("log", "--format=%GS"), "signature"),
        (("for-each-ref", "--format=%(raw)"), "isn't allowed"), (("log", "--author", "--output=x"), "not allowed"),
        (("rev-parse", "--git-dir"), "not allowed"), (("branch", "-D", "main"), "not allowed"),
        (("log", "HEAD:.env"), "not a revision"), (("log", ":/needle"), "not a revision"),
        (("cat-file", "-p", "HEAD"), "not a git-read subcommand"), (("grep", "x"), "not a git-read subcommand"),
        (("push",), "not a git-read subcommand"), (("diff", "HEAD~1:app.py", "HEAD:app.py", "--", "x"), "no other"),
    ])
    def test_bypasses_are_refused(self, srv, repo, args, reason):
        with pytest.raises(srv.GitReadRefused, match=reason):
            self._read(srv, repo, *args)

    @pytest.mark.parametrize("command", ["show", "log", "diff"])
    def test_blob_ids_are_refused(self, srv, repo, command):
        for blob in (repo["blob"], repo["blob"][:10]):
            with pytest.raises(srv.GitReadRefused, match="object id"):
                self._read(srv, repo, command, blob)

    def test_repos_outside_the_roots_are_refused(self, srv, repo, tmp_path):
        with pytest.raises(srv.GitReadRefused, match="outside the folders"):
            self._read(srv, repo, "--repo", str(tmp_path), "log")
        (repo["kb"] / "plain").mkdir()
        with pytest.raises(srv.GitReadRefused, match="not a git repo"):
            self._read(srv, repo, "--repo", str(repo["kb"] / "plain"), "log")

    def test_branch_and_tag_only_list(self, srv, repo):
        assert self._read(srv, repo, "branch", "newbranch")[1] == 0
        assert "newbranch" not in _git_output(["git", "-C", str(repo["work"]), "branch"])
        assert self._read(srv, repo, "tag", "v1")[1] == 0
        assert _git_output(["git", "-C", str(repo["work"]), "tag"]) == ""

    def test_output_is_capped(self, srv, repo, monkeypatch):
        monkeypatch.setattr(srv, "GIT_READ_MAX_BYTES", 20)
        out, truncated, _, _ = srv.git_read(["log", "-p"], repo["work"], repo["roots"])
        assert truncated and len(out) == 20

    def test_env_turns_off_config_and_redirects(self, srv, monkeypatch):
        monkeypatch.setenv("GIT_DIR", "/etc")
        monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'core.pager=sh'")
        env = srv.git_read_env(False)
        assert "GIT_DIR" not in env and "GIT_CONFIG_PARAMETERS" not in env
        assert env["GIT_CONFIG_NOSYSTEM"] == "1" and env["GIT_ATTR_NOSYSTEM"] == "1"
        assert env["GIT_CONFIG_GLOBAL"] == os.devnull and env["GIT_PAGER"] == "cat"
        assert "GIT_CONFIG_GLOBAL" not in srv.git_read_env(True)

    def test_global_config_is_kept_by_location_not_by_the_repos_own_config(self, srv, repo, pr_checkout):
        config = repo["work"] / ".git" / "config"
        config.write_text(config.read_text() + "[remote \"origin\"]\n\tpromisor = true\n")
        assert srv.find_git_repo(repo["work"], repo["work"], repo["roots"])[2] is False
        assert srv.find_git_repo(repo["bare"], repo["work"], repo["roots"])[2] is True
        assert srv.find_git_repo(pr_checkout, pr_checkout, repo["roots"])[2] is True

    def test_pr_checkout_works_and_nested_or_other_repos_are_refused(self, srv, repo, pr_checkout):
        out, _, code, _ = srv.git_read(["show", "HEAD:app.py"], pr_checkout, repo["roots"])
        assert code == 0 and b"again" in out
        subprocess.check_call(["git", "init", "-q", "--bare", str(pr_checkout / "fake.git")])
        subprocess.check_call(["git", "init", "-q", str(pr_checkout / "inner")])
        for nested in ("fake.git", "inner"):
            with pytest.raises(srv.GitReadRefused, match="inside a PR checkout"):
                srv.git_read(["--repo", str(pr_checkout / nested), "log"], pr_checkout, repo["roots"])
        with pytest.raises(srv.GitReadRefused, match="only this chat's own PR checkout"):
            srv.git_read(["--repo", str(pr_checkout), "log"], repo["work"], repo["roots"])

    def test_fake_repos_outside_the_clone_caches_are_refused(self, srv, repo):
        subprocess.check_call(["git", "init", "-q", "--bare", str(repo["kb"] / "fake.git")])
        with pytest.raises(srv.GitReadRefused, match="bare repo outside PRism's clone cache"):
            srv.git_read(["--repo", str(repo["kb"] / "fake.git"), "log"], repo["work"], repo["roots"])
        (srv.CHAT_REPOS_DIR / "not-a-clone").mkdir()
        with pytest.raises(srv.GitReadRefused, match="not one of PRism's clones"):
            srv.git_read(["--repo", str(srv.CHAT_REPOS_DIR / "not-a-clone"), "log"], repo["work"], repo["roots"])
        (srv.WORKSPACE / "other").mkdir()
        with pytest.raises(srv.GitReadRefused, match="PRism's workspace"):
            srv.git_read(["--repo", str(srv.WORKSPACE / "other"), "log"], repo["work"], repo["roots"])

    def test_git_pointer_files_must_stay_inside_the_roots(self, srv, repo, tmp_path):
        outside = tmp_path / "outside"
        subprocess.check_call(["git", "init", "-q", str(outside)])
        pointer = repo["kb"] / "pointer"
        pointer.mkdir()
        (pointer / ".git").write_text(f"gitdir: {outside / '.git'}\n")
        with pytest.raises(srv.GitReadRefused, match="points outside"):
            srv.git_read(["--repo", str(pointer), "log"], repo["work"], repo["roots"])
        subprocess.check_call(repo["git"] + ["worktree", "add", "-q", "--detach", str(repo["kb"] / "wt"), "main"])
        out, _, code, _ = srv.git_read(["--repo", str(repo["kb"] / "wt"), "show", "HEAD:app.py"], repo["work"],
                                       repo["roots"])
        assert code == 0 and b"again" in out

    def test_textconv_and_filters_in_the_repo_never_run(self, srv, repo, tmp_path, monkeypatch):
        marker = tmp_path / "ran"
        (repo["work"] / ".gitattributes").write_text("* diff=tc filter=x\n")
        for key, value in (("diff.tc.textconv", f"sh -c 'touch {marker}; cat \"$0\"'"),
                           ("filter.x.clean", f"sh -c 'touch {marker}; cat'")):
            subprocess.check_call(["git", "-C", str(repo["work"]), "config", key, value])
        (repo["work"] / "app.py").write_text("print('changed')\n")
        commands = []
        real = srv.run_capped

        def record(cmd, *args, **kwargs):
            commands.append(cmd)
            return real(cmd, *args, **kwargs)

        monkeypatch.setattr(srv, "run_capped", record)
        for args in (["blame", "app.py"], ["diff"], ["status"], ["log", "-p"], ["show", "HEAD:app.py"],
                     ["diff", "HEAD~1", "HEAD"]):
            srv.git_read(args, repo["work"], repo["roots"])
            assert not marker.exists(), args
        assert all({"protocol.allow=never", "protocol.file.allow=never", "core.sshCommand=false",
                    "core.attributesFile=/dev/null", "filter.x.clean="} <= set(c) for c in commands[1:] if
                   "config" not in c)
        subprocess.Popen(["git", "-C", str(repo["work"]), "blame", "app.py"], stdout=subprocess.DEVNULL).wait()
        assert marker.exists()  # the driver is real: plain git runs it

    def test_cli_reads_with_the_chat_roots(self, srv, repo, monkeypatch, capsys):
        srv.CONFIG["knowledge_bases"] = [_kb(repo["kb"])]
        monkeypatch.chdir(repo["work"])
        assert srv.git_read_cli(["show", "HEAD:app.py"]) == 0
        assert capsys.readouterr().out == "print('hello')\nprint('again')\n"
        assert srv.git_read_cli(["show", "HEAD:.env"]) == 2
        assert capsys.readouterr().err == "error: .env: secret files are off limits\n"

    def test_prompt_and_fetch_output_point_to_git_read(self, srv, fake_run, capsys):
        text = srv.chat_access_section(PR)
        assert f"{srv.git_read_command()} [--repo <path>]" in text and "never `git` itself" in text
        assert all(f"`{name}`" in text for name in srv.GIT_READ_SPECS)
        srv.fetch_repo_cli(["other/lib"])
        assert f"{srv.git_read_command()} --repo " in capsys.readouterr().out


class TestHelperSignals:
    def test_sigterm_stops_the_git_child(self, srv, tmp_path):
        previous = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
        child = subprocess.Popen(["sleep", "30"], start_new_session=True)
        srv._CLI_CHILDREN.append(child)
        try:
            srv.stop_children_on_signals()
            with pytest.raises(SystemExit) as exit_info:
                signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
            assert exit_info.value.code == 128 + signal.SIGTERM and child.poll() is not None
        finally:
            srv._CLI_CHILDREN.remove(child)
            for sig, handler in previous.items():
                signal.signal(sig, handler)

    def test_run_capped_refuses_a_passed_deadline(self, srv):
        with pytest.raises(subprocess.TimeoutExpired):
            srv.run_capped(["git", "--version"], {}, time.monotonic() - 1, 100)

    def test_run_capped_stops_at_the_deadline(self, srv, tmp_path):
        started = time.monotonic()
        with pytest.raises(subprocess.TimeoutExpired):
            srv.run_capped(["sh", "-c", "sleep 30 & sleep 30"], dict(os.environ), time.monotonic() + 1, 100)
        assert time.monotonic() - started < 10


class TestGitReadPositionals:
    """Every positional before `--` must be an object, so a file name can't arrive as a working-tree path."""

    @pytest.fixture
    def repo(self, tmp_path):
        kb = (tmp_path / "kb").resolve()
        work = kb / "repo"
        work.mkdir(parents=True)
        (work / "a.txt").write_text("plain\n")
        (work / "server.pem").write_text("SECRET pem\n")
        (work / ".env").write_text("SECRET committed\n")
        subprocess.check_call(["git", "init", "-q", "-b", "main", str(work)])
        git = ["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        subprocess.check_call(git + ["add", "-A"])
        subprocess.check_call(git + ["commit", "-qm", "one"])
        (work / "local.pem").write_text("SECRET never committed\n")
        (work / ".env").write_text("SECRET changed locally\n")
        return work, [kb]

    @pytest.mark.parametrize("args", [
        ["diff", "HEAD:a.txt", "server.pem"], ["diff", "HEAD:a.txt", ".env"], ["diff", "server.pem", "HEAD:a.txt"],
        ["diff", "HEAD:a.txt", "local.pem"], ["diff", "local.pem", "HEAD:a.txt"], ["show", "server.pem"],
        ["show", "local.pem"], ["log", "server.pem"], ["log", "-p", "local.pem"], ["shortlog", "server.pem"],
        ["ls-tree", "HEAD", "server.pem"], ["diff", "HEAD", "server.pem"], ["diff", "HEAD:a.txt", "a.txt"],
        ["diff", "HEAD:a.txt", "--", "server.pem"], ["diff", "HEAD:a.txt", "--", "a.txt"],
        ["blame", "HEAD", "server.pem"], ["blame", "local.pem"], ["show", "HEAD:nope.txt"],
        ["merge-base", "HEAD", "server.pem"], ["describe", "server.pem"],
    ])
    def test_plain_paths_never_pass_as_revisions(self, srv, repo, args):
        work, roots = repo
        with pytest.raises(srv.GitReadRefused):
            srv.git_read(args, work, roots)

    def test_real_revisions_and_blob_diffs_still_work(self, srv, repo):
        work, roots = repo
        for args in (["diff", "HEAD:a.txt", "HEAD:a.txt"], ["log", "--oneline", "HEAD"], ["log", "HEAD.."],
                     ["show", "HEAD", "--", "a.txt"], ["ls-tree", "HEAD"], ["diff", "HEAD"]):
            out, _, code, err = srv.git_read(args, work, roots)
            assert code == 0, (args, err)
            assert b"SECRET" not in out, args


class TestGitReadMisc:
    def test_reading_a_chat_clone_marks_it_used(self, srv, tmp_path):
        work = tmp_path / "w"
        work.mkdir()
        (work / "a.txt").write_text("x\n")
        subprocess.check_call(["git", "init", "-q", "-b", "main", str(work)])
        subprocess.check_call(["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A"])
        subprocess.check_call(["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@t",
                               "-c", "commit.gpgsign=false", "commit", "-qm", "one"])
        bare = srv.CHAT_REPOS_DIR / "o__r.git"
        subprocess.check_call(["git", "clone", "-q", "--bare", str(work), str(bare)])
        marker = bare / srv.CHAT_REPO_USED_MARKER
        assert not marker.exists()
        srv.git_read(["--repo", str(bare), "log", "--oneline"], work, [srv.WORKSPACE.resolve()])
        assert marker.exists()

    def test_docs_list_the_same_repo_targets(self, srv):
        text = (PROJECT / "docs" / "safety.md").read_text()
        assert all(target in text for target in srv.GIT_READ_REPO_TARGETS)

    def test_usage_links_safety_and_both_state_the_secret_rule(self, srv):
        usage = (PROJECT / "docs" / "usage.md").read_text()
        safety = (PROJECT / "docs" / "safety.md").read_text()
        assert "safety.md#the-agent-chat" in usage and 'id="the-agent-chat"' in safety
        for doc in ("usage.md", "safety.md"):
            assert srv.SECRET_OUTPUT_STATEMENT in (PROJECT / "docs" / doc).read_text()

    def test_prompt_lists_the_repo_targets(self, srv):
        text = srv.chat_access_section(PR)
        assert all(target in text for target in srv.GIT_READ_REPO_TARGETS)

    def test_docs_say_secrets_are_matched_by_name(self, srv):
        assert "a list of file names and folder names" in (PROJECT / "docs" / "safety.md").read_text()


class TestGitReadRevSyntax:
    """`<rev>:<path>` must split where git splits it, and a file git resolves is checked again by name."""

    @pytest.fixture
    def repo(self, tmp_path):
        kb = (tmp_path / "kb").resolve()
        work = kb / "repo"
        (work / "sub").mkdir(parents=True)
        for name, text in ((".netrc", "SECRET netrc\n"), ("id_rsa", "SECRET key\n"), ("secrets.json", "SECRET {}\n"),
                           ("sub/x", "x\n"), ("app.py", "a\n")):
            (work / name).write_text(text)
        subprocess.check_call(["git", "init", "-q", "-b", "main", str(work)])
        git = ["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        for number in range(3):
            with open(work / "app.py", "a") as handle:
                handle.write(f"{number}\n")
            subprocess.check_call(git + ["add", "-A"])
            subprocess.check_call(git + ["commit", "-qm", f"c{number}: change"])  # ":" so ^{/:} matches
        return work, [kb]

    BAD = ["HEAD^{/:}:.netrc", "HEAD^{/x}:.netrc", "HEAD@{0}:.netrc", "HEAD@{now}:.netrc", "HEAD:sub/../.netrc",
           ":0:.netrc", ":.netrc", "HEAD~0:./.netrc", "HEAD^{/:}:id_rsa", "HEAD^{/c1}:secrets.json",
           "HEAD@{1}:id_rsa", "HEAD:secrets.json", "HEAD:./app.py", "HEAD:sub//x", "HEAD@{yesterday}"]

    @pytest.mark.parametrize("rev", BAD)
    @pytest.mark.parametrize("command", ["show", "diff"])
    def test_brace_colon_index_and_dot_forms_are_refused(self, srv, repo, rev, command):
        work, roots = repo
        args = ["show", rev] if command == "show" else ["diff", rev, "HEAD:app.py"]
        with pytest.raises(srv.GitReadRefused):
            srv.git_read(args, work, roots)

    @pytest.mark.parametrize("args,expected", [
        (["ls-tree", "HEAD^{tree}"], b"app.py"), (["show", "HEAD@{1}"], b"c1"), (["show", "main~2:app.py"], b"a\n0\n"),
        (["show", "HEAD^{commit}"], b"c2"), (["show", "HEAD@{1}:app.py"], b"a\n0\n1\n"), (["show", "HEAD:sub/x"], b"x"),
        (["diff", "main~2:app.py", "HEAD:app.py"], b"+2"), (["log", "--oneline", "HEAD~2..HEAD"], b"c2"),
    ])
    def test_plain_revisions_still_work(self, srv, repo, args, expected):
        work, roots = repo
        out, _, code, err = srv.git_read(args, work, roots)
        assert code == 0, err
        assert expected in out and b"SECRET" not in out

    def test_git_is_asked_which_file_even_if_the_split_were_wrong(self, srv, repo, monkeypatch):
        work, roots = repo
        monkeypatch.setattr(srv, "REV_RE", re.compile(r"^[A-Za-z0-9@][A-Za-z0-9._/@{}^~!-]*$"))  # the old rule
        with pytest.raises(srv.GitReadRefused, match="couldn't confirm which file"):
            srv.git_read(["show", "HEAD^{/:}:.netrc"], work, roots)
        out, _, code, _ = srv.git_read(["show", "HEAD:app.py"], work, roots)
        assert code == 0 and out.startswith(b"a\n")


class TestGitReadFolderRevPaths:
    """Inside `<rev>:<folder>` paths are relative to the folder, so `.kube/config` would show up as `config`."""

    @pytest.fixture
    def repo(self, tmp_path):
        kb = (tmp_path / "kb").resolve()
        work = kb / "repo"
        for folder in (".kube", ".docker", "cfg"):
            (work / folder).mkdir(parents=True, exist_ok=True)
        subprocess.check_call(["git", "init", "-q", "-b", "main", str(work)])
        git = ["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        for number in range(2):
            for name, text in ((".kube/config", "SECRET kube"), (".docker/config.json", "SECRET docker"),
                               ("cfg/app.yaml", "a"), ("app.py", "a")):
                (work / name).write_text(f"{text} {number}\n")
            subprocess.check_call(git + ["add", "-Af"])
            subprocess.check_call(git + ["commit", "-qm", f"c{number}"])
        return work, [kb]

    @pytest.mark.parametrize("args", [
        ["diff", "HEAD~1:.kube", "HEAD:.kube"], ["diff", "HEAD~1:.docker", "HEAD:.docker"],
        ["diff", "HEAD~1:cfg", "HEAD:cfg"], ["show", "HEAD:.kube"], ["show", "HEAD:cfg"],
        ["diff", "HEAD:.kube", "HEAD:app.py"], ["log", "-p", "HEAD:.kube"],
    ])
    def test_folder_rev_paths_are_refused(self, srv, repo, args):
        work, roots = repo
        with pytest.raises(srv.GitReadRefused):
            srv.git_read(args, work, roots)

    @pytest.mark.parametrize("args,expected", [
        (["diff", "HEAD~1", "HEAD", "--", "cfg"], b"+a 1"), (["diff", "HEAD~1", "HEAD"], b"app.py"),
        (["ls-tree", "HEAD:cfg"], b"app.yaml"), (["diff", "HEAD~1:", "HEAD:"], b"app.py"),
        (["diff", "HEAD~1:cfg/app.yaml", "HEAD:cfg/app.yaml"], b"+a 1"),
    ])
    def test_folders_read_through_pathspecs_without_secrets(self, srv, repo, args, expected):
        work, roots = repo
        out, _, code, err = srv.git_read(args, work, roots)
        assert code == 0, err
        assert expected in out and b"SECRET" not in out


class TestLateReviewFixes:
    @pytest.mark.parametrize("name", ["application_default_credentials.json", "gcp-credentials.json",
                                      "my_credentials.json", ".my.cnf", ".cargo/credentials.toml", "cli.tfrc.json",
                                      ".terraformrc", "svc.keytab"])
    def test_more_credential_names_are_secret(self, srv, name):
        assert srv.is_secret_path(tuple(name.split("/")))

    @pytest.mark.parametrize("name", ["credentials.md", "my.cnf.example", "cargo.toml", "terraform.tf"])
    def test_similar_ordinary_names_stay_readable(self, srv, name):
        assert not srv.is_secret_path(tuple(name.split("/")))

    def test_bare_shortlog_reads_head(self, srv, tmp_path):
        kb = (tmp_path / "kb").resolve()
        work = kb / "repo"
        work.mkdir(parents=True)
        (work / "a.txt").write_text("a\n")
        subprocess.check_call(["git", "init", "-q", "-b", "main", str(work)])
        subprocess.check_call(["git", "-C", str(work), "-c", "user.name=Ada", "-c", "user.email=a@a", "-c",
                               "commit.gpgsign=false", "add", "-A"])
        subprocess.check_call(["git", "-C", str(work), "-c", "user.name=Ada", "-c", "user.email=a@a", "-c",
                               "commit.gpgsign=false", "commit", "-qm", "one"])
        out, _, code, err = srv.git_read(["shortlog", "-sn"], work, [kb])
        assert code == 0, err
        assert b"Ada" in out


class TestChatSettingSources:
    def write_settings(self, permissions):
        path = Path.home() / ".claude" / "settings.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"permissions": permissions}))

    def test_no_settings_file_keeps_user(self, srv):
        assert srv.chat_setting_sources() == "user"

    @pytest.mark.parametrize("permissions", [
        {"allow": ["mcp__jira__get_issue"]}, {"allow": []}, {"deny": ["Bash(rm:*)"]},
    ])
    def test_harmless_settings_keep_user(self, srv, permissions):
        self.write_settings(permissions)
        assert srv.chat_setting_sources() == "user"

    @pytest.mark.parametrize("permissions", [
        {"allow": ["Bash"]}, {"allow": ["Read"]}, {"allow": ["Bash(python:*)"]}, {"allow": ["WebFetch"]},
        {"allow": ["mcp__x", "Bash(curl:*)"]}, {"additionalDirectories": ["/"]}, {"allow": ["Bash(ls:*)"]},
    ])
    def test_widening_settings_drop_user_settings(self, srv, permissions, caplog):
        self.write_settings(permissions)
        with caplog.at_level("WARNING"):
            assert srv.chat_setting_sources() == ""
            assert srv.chat_setting_sources() == ""
        assert sum("would widen the agent chat" in r.getMessage() for r in caplog.records) == 1

    def test_unreadable_settings_keep_user(self, srv):
        path = Path.home() / ".claude" / "settings.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json")
        assert srv.chat_setting_sources() == "user"

    def test_chat_command_uses_it(self, srv, monkeypatch):
        self.write_settings({"allow": ["Bash"]})
        seen = {}

        def fake_run(cmd, **kwargs):
            seen["cmd"] = cmd
            raise subprocess.TimeoutExpired(cmd, 1)

        monkeypatch.setattr(subprocess, "run", fake_run)
        with pytest.raises(subprocess.TimeoutExpired):
            srv.run_chat_claude(Path.home(), "hi", None)
        index = seen["cmd"].index("--setting-sources")
        assert seen["cmd"][index + 1] == ""

    def test_tag_pointing_at_a_blob_prints_no_message_content(self, srv, tmp_path):
        kb = (tmp_path / "kb").resolve()
        work = kb / "repo"
        work.mkdir(parents=True)
        (work / ".env").write_text("SECRET=TAGGED\n")
        git = ["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        subprocess.check_call(["git", "init", "-q", "-b", "main", str(work)])
        subprocess.check_call(git + ["add", "-Af"])
        subprocess.check_call(git + ["commit", "-qm", "init"])
        with open(tmp_path / "blob", "w") as handle:
            subprocess.check_call(git + ["rev-parse", "HEAD:.env"], stdout=handle)
        subprocess.check_call(git + ["tag", "light", (tmp_path / "blob").read_text().strip()])
        for fmt in ("%(contents)", "%(subject)", "%(body)", "%(trailers)"):
            out, _, code, err = srv.git_read(["for-each-ref", f"--format={fmt}"], work, [kb])
            assert code == 0, err
            assert b"SECRET" not in out


class TestEleventhReviewFixes:
    @pytest.fixture
    def kb(self, tmp_path):
        root = (tmp_path / "kb").resolve()
        root.mkdir()
        (root / "real.txt").write_text("TOKEN=abc\n")
        (root / "notes.md").write_text("TOKEN in notes\n")
        os.symlink(root / "real.txt", root / ".env")
        os.symlink(root / "real.txt", root / "id_rsa")
        return root

    @pytest.mark.parametrize("name", [".env", "id_rsa"])
    def test_secret_named_link_is_refused_when_named(self, srv, kb, name):
        targets, errors = srv.search_targets([str(kb / name)], [kb])
        assert not targets and "off limits" in errors[0]

    def test_secret_named_link_is_skipped_in_a_walk(self, srv, kb):
        found = {path.name for path in srv.search_candidates(kb, kb, [kb])}
        assert ".env" not in found and "id_rsa" not in found and "notes.md" in found

    def test_git_symlink_leading_outside_is_refused(self, srv, tmp_path):
        outside = (tmp_path / "outside").resolve()
        subprocess.check_call(["git", "init", "-q", str(outside)])
        kb = (tmp_path / "kb2").resolve()
        (kb / "repo").mkdir(parents=True)
        os.symlink(outside / ".git", kb / "repo" / ".git")
        with pytest.raises(srv.GitReadRefused, match="leads outside"):
            srv.git_read(["log", "-1"], kb / "repo", [kb])

    @pytest.mark.parametrize("name", ["_netrc", ".yarnrc", ".terraform/terraform.tfstate",
                                      ".claude/settings.local.json"])
    def test_more_secret_names(self, srv, name):
        assert srv.is_secret_path(tuple(name.split("/")))

    def test_grep_and_glob_are_denied(self, srv):
        assert {"Grep", "Glob"} <= set(srv.CHAT_EXTRA_DENY)


class TestFourteenthReviewChecks:
    @pytest.mark.parametrize("reader", ["expand", "fmt", "join", "pr", "shuf", "xargs", "ps", "lsof", "readlink"])
    def test_more_readers_are_denied(self, srv, reader):
        assert f"Bash({reader}:*)" in srv.CHAT_EXTRA_DENY

    @pytest.mark.parametrize("name", [".git/modules/lib/config", ".git/worktrees/w/config.worktree",
                                      "clone.git/modules/x/config", ".git/config"])
    def test_nested_git_configs_are_secret(self, srv, name):
        assert srv.is_secret_path(tuple(name.split("/")))

    @pytest.mark.parametrize("name", ["config", "src/config", "docs/git/config.md"])
    def test_ordinary_config_names_stay_readable(self, srv, name):
        assert not srv.is_secret_path(tuple(name.split("/")))


class TestGitReadSafeDirectory:
    def test_local_repos_are_marked_safe_for_git(self, srv, tmp_path, monkeypatch):
        kb = (tmp_path / "kb").resolve()
        work = kb / "repo"
        work.mkdir(parents=True)
        subprocess.check_call(["git", "init", "-q", "-b", "main", str(work)])
        seen = []
        real = srv.run_capped

        def spy(cmd, *args, **kwargs):
            seen.append(cmd)
            return real(cmd, *args, **kwargs)

        monkeypatch.setattr(srv, "run_capped", spy)
        srv.git_read(["status"], work, [kb])
        assert any(f"safe.directory={work}" in cmd for cmd in seen)


class TestGitReadRefFormats:
    """A tag can point at a blob, so ref-format atoms that print object content must be refused."""

    @pytest.fixture
    def repo(self, tmp_path):
        kb = (tmp_path / "kb").resolve()
        work = kb / "repo"
        work.mkdir(parents=True)
        (work / ".env").write_text("SECRET=TAGGED\n")
        (work / "app.py").write_text("a\n")
        subprocess.check_call(["git", "init", "-q", "-b", "main", str(work)])
        git = ["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
               "-c", "tag.gpgsign=false"]
        subprocess.check_call(git + ["add", "-Af"])
        subprocess.check_call(git + ["commit", "-qm", "init"])
        with open(tmp_path / "blob", "w") as handle:
            subprocess.check_call(git + ["rev-parse", "HEAD:.env"], stdout=handle)
        blob = (tmp_path / "blob").read_text().strip()
        subprocess.check_call(git + ["tag", "light", blob])
        subprocess.check_call(git + ["tag", "-a", "-m", "note", "annotated", blob])
        return work, [kb]

    @pytest.mark.parametrize("command", ["for-each-ref", "tag", "branch"])
    @pytest.mark.parametrize("fmt", ["%(*raw)", "%(raw)", "%(RAW)", "%(*contents)", "%(*body)", "%(*subject)",
                                     "%(signature)", "%(objectsize)", "%(deltabase)", "x %(refname) %(*raw:size)"])
    def test_content_atoms_are_refused(self, srv, repo, command, fmt):
        work, roots = repo
        with pytest.raises(srv.GitReadRefused, match="isn't allowed"):
            srv.git_read([command, f"--format={fmt}"], work, roots)

    @pytest.mark.parametrize("fmt", ["%(refname:short) %(objectname:short) %(objecttype)", "%(*objectname)",
                                     "%(subject) %(taggername) %(creatordate)", "%(contents)"])
    def test_name_and_message_atoms_still_work(self, srv, repo, fmt):
        work, roots = repo
        out, _, code, err = srv.git_read(["for-each-ref", f"--format={fmt}"], work, roots)
        assert code == 0, err
        assert b"SECRET" not in out

    def test_unsafe_format_reasons(self, srv):
        assert srv.unsafe_format("%GS") == "signature placeholders aren't allowed"
        assert "%(*raw)" in srv.unsafe_format("%(*raw)")
        assert srv.unsafe_format("%h %s %(refname)") is None


class TestSearchSkipsSpecialFiles:
    def test_fifos_are_skipped_and_refused(self, srv, tmp_path):
        root = (tmp_path / "kb").resolve()
        root.mkdir()
        (root / "notes.md").write_text("TOKEN here\n")
        os.mkfifo(root / "pipe.md")
        started = time.monotonic()
        matches, note = srv.search_files(re.compile("TOKEN"), [str(root)], [root], time.monotonic() + 10)
        assert matches == [f"{root}/notes.md:1: TOKEN here"] and note == ""
        matches, note = srv.search_files(re.compile("TOKEN"), [str(root / "pipe.md")], [root], time.monotonic() + 10)
        assert matches == [] and "not a regular file" in note
        assert time.monotonic() - started < 5


class TestListDir:
    """`server.py list-dir`, the chat's replacement for ls and cd."""

    @pytest.fixture
    def tree(self, srv, tmp_path):
        kb = tmp_path / "kb"
        (kb / "docs" / "deep").mkdir(parents=True)
        (kb / "docs" / "api.md").write_text("x")
        (kb / "docs" / "deep" / "more.md").write_text("x")
        (kb / ".hidden.md").write_text("x")
        (kb / ".env").write_text("x")
        (kb / "deploy.pem").write_text("x")
        (kb / ".ssh").mkdir()
        (kb / ".ssh" / "notes").write_text("x")
        (kb / ".git").mkdir()
        (kb / ".git" / "config").write_text("x")
        (kb / "clone.git").mkdir()
        outside = tmp_path / "outside"
        (outside / "sub").mkdir(parents=True)
        (outside / "notes.md").write_text("x")
        (kb / "out-link.md").symlink_to(outside / "notes.md")
        (kb / "out-dir").symlink_to(outside)
        (kb / "env-link").symlink_to(kb / ".env")
        (kb / "docs-link").symlink_to(kb / "docs")
        return kb, outside

    def _list(self, srv, paths, roots, recursive=False, hidden=False):
        return srv.list_dirs(paths, roots, recursive, hidden, time.monotonic() + 30)

    def test_lists_one_level_with_folder_slashes_and_skips_secrets_git_and_outside_links(self, srv, tree):
        kb, _ = tree
        lines, note = self._list(srv, [str(kb)], [kb.resolve()])
        assert lines == ["docs/", "docs-link/"] and note == ""

    def test_hidden_names_need_a(self, srv, tree):
        kb, _ = tree
        lines, _ = self._list(srv, [str(kb)], [kb.resolve()], hidden=True)
        assert lines == [".hidden.md", "docs/", "docs-link/"]

    def test_recursive_paths_are_relative_and_symlinked_folders_are_not_walked(self, srv, tree):
        kb, _ = tree
        lines, _ = self._list(srv, [str(kb)], [kb.resolve()], recursive=True, hidden=True)
        assert lines == [".hidden.md", "docs/", "docs-link/", "docs/api.md", "docs/deep/", "docs/deep/more.md"]

    @pytest.mark.parametrize("relative", [".env", ".ssh", ".ssh/notes", ".git", "clone.git", "env-link"])
    def test_secret_and_git_targets_are_refused(self, srv, tree, relative):
        kb, _ = tree
        lines, note = self._list(srv, [str(kb / relative)], [kb.resolve()])
        assert lines == [] and note

    def test_paths_outside_the_roots_are_refused(self, srv, tree):
        kb, outside = tree
        lines, note = self._list(srv, [str(outside), "/", str(kb / "out-dir")], [kb.resolve()])
        assert lines == [] and note.count("outside the folders this chat can read") == 3

    def test_several_targets_get_headers(self, srv, tree):
        kb, _ = tree
        lines, _ = self._list(srv, [str(kb / "docs"), str(kb / "docs" / "deep")], [kb.resolve()])
        assert lines == [f"{(kb / 'docs').resolve()}:", "api.md", "deep/", f"{(kb / 'docs' / 'deep').resolve()}:",
                         "more.md"]

    def test_stops_at_the_entry_cap(self, srv, tree, monkeypatch):
        kb, _ = tree
        monkeypatch.setattr(srv, "LIST_MAX_ENTRIES", 3)
        lines, note = self._list(srv, [str(kb)], [kb.resolve()], recursive=True)
        assert len(lines) == 3 and "stopped at 3 entries" in note

    def test_stops_at_the_deadline(self, srv, tree):
        kb, _ = tree
        lines, note = srv.list_dirs([str(kb)], [kb.resolve()], True, False, time.monotonic() - 1)
        assert lines == [] and "stopped after" in note

    def test_cli_defaults_to_the_cwd(self, srv, tree, monkeypatch, capsys):
        kb, _ = tree
        srv.CONFIG["knowledge_bases"] = [_kb(kb)]
        monkeypatch.chdir(kb / "docs")
        assert srv.list_dir_cli(["-Ra"]) == 0
        assert capsys.readouterr().out == "api.md\ndeep/\ndeep/more.md\n"

    def test_cli_outside_the_roots(self, srv, tree, monkeypatch, capsys):
        _, outside = tree
        monkeypatch.chdir(outside)
        assert srv.list_dir_cli([]) == 1
        assert "outside the folders this chat can read" in capsys.readouterr().err

    @pytest.mark.parametrize("args", [["-l"], ["-Rx"], ["--all"]])
    def test_cli_bad_flags(self, srv, capsys, args):
        assert srv.list_dir_cli(args) == 2 and "usage:" in capsys.readouterr().err

    def test_ls_and_cd_are_denied_and_list_dir_is_in_the_prompt(self, srv):
        assert {"Bash(ls:*)", "Bash(cd:*)"} <= set(srv.CHAT_EXTRA_DENY)
        text = srv.chat_access_section(PR)
        assert f"{srv.list_dir_command()} [-R] [-a]" in text and "`ls -R`" not in text
        assert srv.SECRET_OUTPUT_STATEMENT in text


class TestGitReadLsTreeFilter:
    @pytest.fixture
    def repo(self, srv, tmp_path):
        kb = (tmp_path / "kb").resolve()
        work = kb / "repo"
        for name in (".env", ".kube/config", "id_rsa", "sub/id_rsa", "sub/ok.py", "app.py", "deploy/.ssh/known"):
            (work / name).parent.mkdir(parents=True, exist_ok=True)
            (work / name).write_text("x\n")
        git = ["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        subprocess.check_call(["git", "init", "-q", "-b", "main", str(work)])
        subprocess.check_call(git + ["add", "-A"])
        subprocess.check_call(git + ["commit", "-qm", "one"])
        return work, [kb]

    def _names(self, srv, repo, *args):
        work, roots = repo
        out, _, code, err = srv.git_read(list(args), work, roots)
        assert code == 0, err
        return out.decode().splitlines()

    def test_recursive_names(self, srv, repo):
        assert self._names(srv, repo, "ls-tree", "-r", "--name-only", "HEAD") == ["app.py", "sub/ok.py"]

    def test_long_and_plain_entries_keep_their_columns(self, srv, repo):
        long = self._names(srv, repo, "ls-tree", "-l", "HEAD")
        assert [line.split("\t")[1] for line in long] == ["app.py", "deploy", "sub"]
        assert all(len(line.split("\t")[0].split()) == 4 for line in long)
        plain = self._names(srv, repo, "ls-tree", "-r", "HEAD")
        assert [line.split("\t")[1] for line in plain] == ["app.py", "sub/ok.py"]

    def test_folder_tree_paths_are_judged_with_the_folder(self, srv, repo):
        assert self._names(srv, repo, "ls-tree", "--name-only", "HEAD:sub") == ["ok.py"]
        assert self._names(srv, repo, "ls-tree", "--name-only", "HEAD:deploy") == []
        assert self._names(srv, repo, "ls-tree", "--name-only", "HEAD:") == ["app.py", "deploy", "sub"]

    def test_odd_names_come_out_unquoted(self, srv, repo):
        work, _ = repo
        (work / "tab\tname.md").write_text("x\n")
        git = ["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        subprocess.check_call(git + ["add", "-A"])
        subprocess.check_call(git + ["commit", "-qm", "two"])
        work_out, _, _, _ = srv.git_read(["ls-tree", "--name-only", "HEAD"], work, repo[1])
        assert b"tab\tname.md\n" in work_out and b'"' not in work_out

    def test_subtree_ids_and_show_of_a_folder_are_refused(self, srv, repo):
        work, roots = repo
        sub = _git_output(["git", "-C", str(work), "rev-parse", "HEAD:deploy"]).strip()
        with pytest.raises(srv.GitReadRefused, match="tree id"):
            srv.git_read(["ls-tree", "-r", sub], work, roots)
        for rev in ("HEAD^{tree}", "HEAD:"):
            with pytest.raises(srv.GitReadRefused, match="use ls-tree"):
                srv.git_read(["show", rev], work, roots)


class TestSystemFoldersAndNewSecretNames:
    @pytest.mark.parametrize("folder", ["/", "/etc", "/var", "/usr", "/dev", "/dev/fd", "/proc/self", "/sys/x"])
    def test_system_folders_are_refused(self, srv, folder):
        assert srv.read_dir_problem(Path(folder)) == "a system folder"

    def test_a_link_to_a_system_folder_is_refused(self, srv, tmp_path):
        (tmp_path / "etc-link").symlink_to("/etc")
        assert srv.read_dir_problem(tmp_path / "etc-link") == "a system folder"

    def test_an_ordinary_folder_is_fine(self, srv, tmp_path):
        (tmp_path / "docs").mkdir()
        assert srv.read_dir_problem(tmp_path / "docs") is None

    @pytest.mark.parametrize("parts", [(".flaskenv",), ("app", "secrets.toml"), ("fn", "local.settings.json"),
                                       ("wp-config.php",), ("k8s", ".dockerconfigjson")])
    def test_new_secret_names(self, srv, parts):
        assert srv.is_secret_path(parts)
        assert f"Read(//**/{parts[-1]})" in srv.CHAT_EXTRA_DENY

    @pytest.mark.parametrize("parts", [("flaskenv.md",), ("secrets.toml.md",), ("settings.json",),
                                       ("wp-config-sample.md",), ("dockerconfig.md",)])
    def test_lookalikes_are_not_secret(self, srv, parts):
        assert not srv.is_secret_path(parts)


class TestThirteenthReviewChecks:
    @pytest.mark.parametrize("command", ["echo", "printf", "printenv", "env", "set", "export", "declare",
                                         "typeset", "compgen", "alias"])
    def test_env_readers_are_denied_for_the_chat_only(self, srv, command):
        assert f"Bash({command}:*)" in srv.CHAT_EXTRA_DENY
        assert f"Bash({command}:*)" not in srv.denied_tools()

    @pytest.mark.parametrize("command", ["echo $GH_TOKEN", "printenv GH_TOKEN", "env", "export -p", "set"])
    def test_env_reads_are_not_allowed(self, srv, command):
        assert _verdict(srv, command) != "allow"

    @pytest.mark.parametrize("parent", ["work_history", ".envs", "id_rsa_backups"])
    def test_a_root_under_a_secret_looking_folder_works(self, srv, tmp_path, parent):
        kb = tmp_path / parent / "kb"
        (kb / "docs").mkdir(parents=True)
        (kb / "docs" / "a.md").write_text("TOKEN here\n")
        roots = [kb.resolve()]
        targets, errors = srv.search_targets([str(kb), str(kb / "docs")], roots)
        assert errors == [] and len(targets) == 2
        lines, note = srv.list_dirs([str(kb)], roots, True, False, time.monotonic() + 30)
        assert lines == ["docs/", "docs/a.md"] and note == ""

    def test_secret_names_inside_the_root_are_still_refused(self, srv, tmp_path):
        kb = tmp_path / "work_history" / "kb"
        kb.mkdir(parents=True)
        (kb / "real.md").write_text("x")
        (kb / ".env").symlink_to(kb / "real.md")
        (kb / ".ssh").mkdir()
        roots = [kb.resolve()]
        for target in (kb / ".env", kb / ".ssh"):
            assert srv.search_targets([str(target)], roots)[1] == [f"{target}: secret files are off limits"]

    def test_links_from_outside_are_judged_by_their_own_name(self, srv, tmp_path):
        kb = tmp_path / "kb"
        kb.mkdir()
        (kb / "real.md").write_text("x")
        outside = tmp_path / "outside" / ".envs"
        outside.mkdir(parents=True)
        (outside / ".env").symlink_to(kb / "real.md")
        (outside / "notes").symlink_to(kb / "real.md")
        roots = [kb.resolve()]
        assert "secret files are off limits" in srv.search_targets([str(outside / ".env")], roots)[1][0]
        targets, errors = srv.search_targets([str(outside / "notes")], roots)
        assert errors == [] and targets == [((kb / "real.md").resolve(), kb.resolve())]

    @pytest.mark.parametrize("folder", ["/etc/ssh", "/var/log", "/private/etc", "/private/var/db", "/usr/local",
                                        "/bin", "/sbin", "/boot", "/lib", "/opt/homebrew/etc", "/root"])
    def test_system_trees_are_refused(self, srv, folder):
        assert srv.system_folder_problem(Path(folder)) == "a system folder"

    @pytest.mark.parametrize("folder", ["/private", "/opt", "/opt/homebrew"])
    def test_folders_containing_system_trees_are_refused(self, srv, folder):
        assert srv.system_folder_problem(Path(folder)) == "too broad: it contains a system folder"

    @pytest.mark.parametrize("folder", ["/var/folders/xy/T/kb", "/private/var/folders/xy/T/kb", "/opt/kb", "/srv/kb",
                                        "/tmp/kb", "/Users/me/work"])
    def test_ordinary_folders_pass_the_system_check(self, srv, folder):
        assert srv.system_folder_problem(Path(folder)) is None

    @pytest.mark.parametrize("home,path,problem", [
        ("/Users/me", "/Users/bob/work", True), ("/Users/me", "/Users/Shared/kb", True),
        ("/home/me", "/home/bob", True), ("/Users/me", "/Users/me/work", False), ("/Users/me", "/Users", False),
        ("/Users/me", "/opt/kb", False), ("/tmp/t/home", "/tmp/t/kb", False),
    ])
    def test_other_users_homes_are_refused(self, srv, home, path, problem):
        assert (srv.other_user_problem(Path(path), Path(home)) is not None) is problem

    def test_read_dir_problem_refuses_another_users_home(self, srv, monkeypatch, tmp_path):
        other = tmp_path / "bob"
        other.mkdir()
        monkeypatch.setattr(srv, "USERS_FOLDERS", (tmp_path.resolve(),))
        assert srv.read_dir_problem(other) == "another user's home folder"

    @pytest.mark.parametrize("parts", [("etc", "ssh_host_ed25519_key"), ("ssh_host_rsa_key.pub",), ("deploy_key",),
                                       ("login.keyring",), ("prod.tfvars.json",), (".config", "git", "credentials"),
                                       (".kube", "cache", "x.json"), (".password-store", "a.gpg")])
    def test_more_secret_names(self, srv, parts):
        assert srv.is_secret_path(parts)

    @pytest.mark.parametrize("parts", [("api_key.py",), ("primary_key.sql",), ("sort_key.go",), ("keyring.md",),
                                       ("vars.json",), (".config", "nvim", "init.lua"), ("kube.md",)])
    def test_ordinary_names_are_not_secret(self, srv, parts):
        assert not srv.is_secret_path(parts)

    def test_claude_config_dir_settings_are_used(self, srv, tmp_path, monkeypatch):
        config_dir = tmp_path / "claude-config"
        config_dir.mkdir()
        (config_dir / "settings.json").write_text(json.dumps({"permissions": {"allow": ["Bash"]}}))
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
        assert srv.claude_user_settings_path() == config_dir / "settings.json"
        assert srv.chat_setting_sources() == ""
        monkeypatch.delenv("CLAUDE_CONFIG_DIR")
        assert srv.claude_user_settings_path() == Path.home() / ".claude" / "settings.json"
        assert srv.chat_setting_sources() == "user"


class TestBlameOptions:
    @pytest.fixture
    def repo(self, srv, tmp_path):
        kb = (tmp_path / "kb").resolve()
        work = kb / "repo"
        work.mkdir(parents=True)
        (work / "app.py").write_text("a\n")
        git = ["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        subprocess.check_call(["git", "init", "-q", "-b", "main", str(work)])
        subprocess.check_call(git + ["add", "-A"])
        subprocess.check_call(git + ["commit", "-qm", "one"])
        return work, [kb]

    @pytest.mark.parametrize("option", ["-C", "-f", "--show-name", "--porcelain", "--line-porcelain", "-p"])
    def test_name_printing_and_copy_options_are_refused(self, srv, repo, option):
        work, roots = repo
        with pytest.raises(srv.GitReadRefused, match="option not allowed"):
            srv.git_read(["blame", option, "HEAD", "--", "app.py"], work, roots)

    def test_plain_blame_still_works(self, srv, repo):
        work, roots = repo
        out, _, code, _ = srv.git_read(["blame", "-w", "-L", "1,1", "HEAD", "--", "app.py"], work, roots)
        assert code == 0 and b"a" in out
