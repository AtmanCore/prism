"""Dictation into the agent chat box: static/app.js, run by node against a fake browser."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from subprocess import run as run_process

import pytest

NODE = shutil.which("node")
HARNESS = Path(__file__).resolve().parent / "static_app_harness.js"
PR_1, PR_2 = "#/pr/org__repo__1", "#/pr/org__repo__2"
CHAT_TAB, FINDINGS_TAB = ("click", '[data-tab="discuss"]'), ("click", '[data-tab="findings"]')
OPEN_CHAT = [("go", PR_1), CHAT_TAB]
MIC, SEND = ("click", "#chatMic"), ("click", "[data-chat-send]")
ESC = ("fire", "keydown", "#chatInput", {"key": "Escape"})
POLL = ("advance", 5000)
IDLE_HINT = "Enter to send"
TYPING_NOTE = "Dictation stopped because you started typing. Click the mic to carry on."
ENDED_NOTE = "The browser ended dictation. Click the mic to carry on."
HIDDEN_NOTE = "Dictation stopped because you left this page. Your words are kept."
UNKNOWN_NOTE = "Dictation stopped unexpectedly. Any words heard so far are kept."

pytestmark = pytest.mark.skipif(NODE is None, reason="node isn't installed")


@pytest.fixture
def browser():
    """Runs steps in a fresh page and returns what the user sees after each one."""

    def play(*steps, **options):
        defaults = {
            "speechApi": "SpeechRecognition",
            "language": "en-GB",
            "confirm": True,
            "storage": {"prr.voice-notice": "1"},
        }
        script = json.dumps({"options": {**defaults, **options}, "steps": steps})
        done = run_process([NODE, str(HARNESS)], input=script, capture_output=True, text=True, timeout=30)
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout)

    return play


@pytest.fixture
def chat(browser):
    """Like `browser`, starting on the chat tab of a reviewed PR and returning only the last snapshot."""
    return lambda *steps, **options: browser(*OPEN_CHAT, *steps, **options)[-1]


def _recording(page):
    states = (page["mic"]["recording"], page["mic"]["pressed"] == "true", page["mic"]["title"] == "Stop dictation")
    assert len(set(states)) == 1
    return states[0]


class TestSpeechText:
    """Where dictated words go, and how they are joined to what is already in the box."""

    @pytest.mark.parametrize(
        "before, heard, expected",
        [
            ("", ["hello there"], "hello there"),
            ("Why is F1 high?", ["it is validated"], "Why is F1 high? it is validated"),
            ("F1: ", ["it is validated"], "F1: it is validated"),
            ("First line\n", ["second line"], "First line\nsecond line"),
            ("", [" hello", " there ", "  again"], "hello there again"),
            ("Hello", ["", "   "], "Hello"),
            ("Hello", [], "Hello"),
            ("Hello", [", world", "! Really", "? Yes", ". Fine", "; ok", ": done"],
             "Hello, world! Really? Yes. Fine; ok: done"),
            ("你好", ["世界", "再见"], "你好世界再见"),
            ("これは", ["テスト", "です"], "これはテストです"),
            ("สวัสดี", ["ครับ"], "สวัสดีครับ"),
            ("Check", ["你好", "now"], "Check 你好 now"),
            ("안녕", ["하세요"], "안녕 하세요"),
        ],
    )
    def test_words_go_after_the_text(self, chat, before, heard, expected):
        page = chat(("type", before), MIC, ("started",), ("hear", *heard))
        assert page["box"]["text"] == expected
        assert _recording(page)

    @pytest.mark.parametrize(
        "before, heard, expected",
        [
            ("コーヒー", "ください", "コーヒーください"),
            ("你好", "。", "你好。"),
            ("你好。", "今天", "你好。今天"),
            ("𠮷", "野", "𠮷野"),
        ],
    )
    def test_no_space_around_cjk_punctuation_and_long_vowels(self, chat, before, heard, expected):
        assert chat(("type", before), MIC, ("hear", heard))["box"]["text"] == expected

    @pytest.mark.parametrize(
        "events, expected",
        [
            ([["recognise speech today"], ["wreck a beach"]], "Note: wreck a beach"),
            ([["one"], ["one", "two"], ["one", "to three"], ["one", "two"]], "Note: one two"),
            ([["one", "two"], ["won"]], "Note: won"),
            ([["hello"], []], "Note:"),
        ],
    )
    def test_later_results_replace_interim_ones(self, chat, events, expected):
        page = chat(("type", "Note:"), MIC, ("started",), *[("hear", *texts) for texts in events])
        assert page["box"]["text"] == expected

    @pytest.mark.parametrize(
        "caret, expected, scrolled",
        [((2, 2), [2, 2], False), ((1, 4), [1, 4], False), ((6, 6), [15, 15], True)],
    )
    def test_caret_stays_unless_it_is_at_the_end(self, chat, caret, expected, scrolled):
        page = chat(("type", "Before"), MIC, ("started",), ("caret", *caret), ("hear", "new text"))
        assert page["box"] == {"text": "Before new text", "caret": expected, "disabled": False, "scrolled": scrolled}


class TestStart:
    """Starting a recording: browser support, the first-use notice and start failures."""

    def test_starts_and_reports_each_phase(self, browser):
        *_, starting, listening, stopping = browser(*OPEN_CHAT, MIC, ("started",), MIC)
        assert [p["hint"].split("…")[0] for p in (starting, listening, stopping)] == [
            "Waiting for the microphone", "Listening", "Finishing"]
        assert (starting["live"], listening["live"]) == ("", "Listening")
        assert all(_recording(p) for p in (starting, listening, stopping))
        assert starting["focus"] == "chatInput"
        assert starting["settings"] == [{"continuous": True, "interimResults": True, "lang": "en-GB"}]

    def test_moves_the_caret_to_the_end(self, chat):
        page = chat(("type", "Before"), ("caret", 2, 2), MIC, ("started",), ("hear", "words"))
        assert page["box"]["caret"] == [12, 12]

    @pytest.mark.parametrize("language, lang", [("ja-JP", "ja-JP"), ("", "en-US")])
    def test_uses_the_browser_language(self, chat, language, lang):
        assert chat(MIC, language=language)["settings"][0]["lang"] == lang

    @pytest.mark.parametrize(
        "api, has_mic", [("SpeechRecognition", True), ("webkitSpeechRecognition", True), (None, False)]
    )
    def test_mic_only_shows_when_supported(self, chat, api, has_mic):
        page = chat(("type", "still typing"), speechApi=api)
        assert (page["mic"] is not None, page["box"]["text"]) == (has_mic, "still typing")

    def test_declined_notice_asks_again_until_accepted(self, browser):
        declined, again = browser(*OPEN_CHAT, MIC, MIC, storage={}, confirm=False)[-2:]
        assert not _recording(declined)
        assert (declined["calls"], declined["stored"], again["confirms"]) == ([], {}, 2)

    @pytest.mark.parametrize(
        "options, confirms, stored",
        [
            ({"storage": {}}, 1, {"prr.voice-notice": "1"}),
            ({"storage": {"prr.voice-notice": "1"}}, 0, {"prr.voice-notice": "1"}),
            ({"storage": {}, "storageThrows": True}, 1, {}),
        ],
    )
    def test_accepted_notice_is_shown_once(self, chat, options, confirms, stored):
        page = chat(MIC, ("ended",), MIC, **options)
        assert _recording(page)
        assert (page["confirms"], page["stored"], len(page["calls"])) == (confirms, stored, 2)

    @pytest.mark.parametrize("press", [MIC, ("fire", "click", "#chatMic")], ids=["click", "forced-click"])
    def test_does_not_start_while_the_agent_answers(self, chat, press):
        page = chat(("type", "Why?"), SEND, press)
        assert (page["box"]["disabled"], page["calls"]) == (True, [])

    def test_start_failure_can_be_retried(self, browser):
        failed, retried = browser(*OPEN_CHAT, ("type", "Hi"), MIC, MIC, recogniserThrows=["start", "abort"])[-2:]
        assert not _recording(failed)
        assert failed["note"] == failed["live"] == "Dictation couldn't start. Click the mic to try again."
        assert (failed["box"]["text"], len(retried["calls"])) == ("Hi", 2)


class TestFinish:
    """Clicking the mic again waits briefly for the last words."""

    def test_last_words_are_accepted(self, chat):
        page = chat(MIC, ("started",), ("hear", "one"), MIC, ("started",), ("hear", "one two"), ("ended",))
        assert not _recording(page)
        assert (page["box"]["text"], page["note"], page["live"]) == ("one two", "", "Dictation stopped")
        assert page["hint"].startswith(IDLE_HINT)

    def test_gives_up_after_two_seconds(self, browser):
        *_, waiting, over, late = browser(
            *OPEN_CHAT, MIC, ("started",), ("hear", "one"), MIC, ("advance", 1999), ("advance", 1), ("hear", "one two"))
        assert (_recording(waiting), _recording(over)) == (True, False)
        assert over["calls"] == [["start", "stop", "abort"]]
        assert (late["box"]["text"], late["note"]) == ("one", "")

    def test_old_timeout_does_not_end_a_new_recording(self, chat):
        page = chat(MIC, MIC, ("ended",), MIC, ("started",), ("advance", 2000))
        assert _recording(page)
        assert page["calls"][1] == ["start"]

    @pytest.mark.parametrize("clicks", [1, 2])
    def test_enter_sends_after_stopping(self, chat, clicks):
        page = chat(MIC, ("started",), ("hear", "why"), *[MIC] * clicks, ("ended",))
        assert page["focus"] == "chatInput"

    def test_second_click_is_ignored(self, chat):
        page = chat(MIC, ("started",), MIC, MIC)
        assert _recording(page)
        assert page["calls"] == [["start", "stop"]]

    def test_stop_failure_ends_it_at_once(self, chat):
        page = chat(MIC, ("started",), ("hear", "one"), MIC, recogniserThrows=["stop"])
        assert not _recording(page)
        assert (page["box"]["text"], page["note"]) == ("one", "")


class TestEscape:
    """Esc throws away the dictated words, unless it was meant for something else."""

    @pytest.mark.parametrize("before", ["", "Why is F1 high? ", "Two\nlines"])
    def test_restores_the_text_from_before(self, chat, before):
        page = chat(("type", before), MIC, ("started",), ("hear", "never mind"), ESC, ("hear", "never mind this"))
        assert not _recording(page)
        assert (page["box"]["text"], page["live"], page["note"]) == (before, "Dictation discarded", "")
        assert (page["focus"], page["calls"]) == ("chatInput", [["start", "abort"]])

    @pytest.mark.parametrize("fields", [{"key": "a"}, {"key": "Escape", "isComposing": True}])
    def test_other_keys_do_nothing(self, chat, fields):
        page = chat(MIC, ("started",), ("hear", "keep me"), ("fire", "keydown", "#chatInput", fields))
        assert _recording(page)
        assert page["box"]["text"] == "keep me"

    def test_ignored_when_nothing_is_recording(self, chat):
        page = chat(("type", "Typed"), MIC, ("hear", "words"), ("ended",), ESC)
        assert (page["box"]["text"], page["note"]) == ("Typed words", ENDED_NOTE)

    @pytest.mark.parametrize(
        "opening",
        [
            [*OPEN_CHAT, MIC, ("started",), ("hear", "keep me"), ("click", "#clearBtn")],
            [("go", PR_1), ("click", "[data-post-summary]"), CHAT_TAB, MIC, ("started",), ("hear", "keep me")],
        ],
        ids=["typed-confirm", "post-dialog"],
    )
    def test_closes_an_open_dialog_first(self, browser, opening):
        before, closed, discarded = browser(*opening, ESC, ESC)[-3:]
        assert [p["dialog"] for p in (before, closed, discarded)] == [True, False, False]
        assert _recording(closed) and closed["box"]["text"] == "keep me"
        assert not _recording(discarded) and discarded["box"]["text"] == ""


class TestTyping:
    """Editing the chat box takes over from the recogniser."""

    @pytest.mark.parametrize(
        "edit, text",
        [(("type", "!"), "spoken words!"), (("fire", "compositionstart", "#chatInput", {}), "spoken words")],
    )
    @pytest.mark.parametrize("stopping", [[], [MIC]], ids=["listening", "stopping"])
    def test_ends_the_recording_and_keeps_the_words(self, chat, stopping, edit, text):
        page = chat(MIC, ("started",), ("hear", "spoken words"), *stopping, edit, ("hear", "revised"), ("ended",))
        assert not _recording(page)
        assert page["box"]["text"] == text
        assert page["note"] == page["live"] == TYPING_NOTE

    @pytest.mark.parametrize("event", ["input", "compositionstart"])
    def test_other_fields_do_not_end_it(self, chat, event):
        page = chat(MIC, ("started",), ("fire", event, "#syncStatus", {}), ("hear", "still on"))
        assert _recording(page)
        assert page["box"]["text"] == "still on"

    def test_typing_without_a_recording_adds_no_note(self, chat):
        assert chat(("type", "Hello"))["note"] == ""


class TestRecogniserStops:
    """Errors, and the browser ending dictation by itself."""

    @pytest.mark.parametrize(
        "code, message",
        [
            ("not-allowed", "The microphone is blocked."),
            ("service-not-allowed", "The browser's speech service is blocked."),
            ("audio-capture", "No microphone was found."),
            ("no-speech", "Nothing was heard"),
            ("network", "The browser couldn't reach its speech service"),
            ("language-not-supported", "The browser's speech service doesn't support your browser's language."),
            ("aborted", UNKNOWN_NOTE),
            ("something-new", UNKNOWN_NOTE),
        ],
    )
    def test_error_note_survives_the_end_event(self, chat, code, message):
        page = chat(MIC, ("started",), ("hear", "kept"), ("error", code), ("ended",))
        assert not _recording(page)
        assert page["note"].startswith(message) and page["live"] == page["note"]
        assert page["box"]["text"] == "kept"

    @pytest.mark.parametrize(
        "code, message",
        [("no-speech", ""), ("aborted", ""), ("network", "The browser couldn't reach its speech service")],
    )
    def test_errors_while_stopping(self, chat, code, message):
        page = chat(MIC, ("started",), MIC, ("error", code), ("ended",))
        assert not _recording(page)
        assert page["note"].startswith(message) and bool(page["note"]) == bool(message)

    def test_ending_by_itself_can_be_carried_on(self, browser):
        *_, ended, _, carried_on = browser(
            *OPEN_CHAT, MIC, ("started",), ("hear", "one"), ("ended",), MIC, ("hear", "two"))
        assert not _recording(ended)
        assert ended["note"] == ended["live"] == ENDED_NOTE
        assert (carried_on["box"]["text"], carried_on["note"]) == ("one two", "")


class TestSend:
    """Sending while recording."""

    @pytest.mark.parametrize(
        "send", [SEND, ("fire", "keydown", "#chatInput", {"key": "Enter"})], ids=["button", "enter"]
    )
    def test_sends_once_and_ignores_late_words(self, browser, send):
        sent, *_, answered = browser(
            *OPEN_CHAT, MIC, ("started",), ("hear", "why is it high"), send, send, ("hear", "why is it high now"),
            ("ended",), ("answer", {"messages": [], "decisions": []}))[5:]
        assert sent["calls"] == [["start", "abort"]]
        assert (sent["box"]["text"], sent["box"]["disabled"]) == ("", True)
        assert answered["sent"] == ["why is it high"]
        assert (answered["box"]["text"], answered["box"]["disabled"], answered["note"]) == ("", False, "")

    def test_clears_the_previous_note(self, chat):
        assert chat(MIC, ("hear", "why"), ("ended",), SEND)["note"] == ""

    def test_nothing_said_yet_keeps_recording(self, chat):
        page = chat(MIC, ("started",), SEND)
        assert _recording(page)
        assert page["sent"] == []

    def test_failed_send_gives_the_text_back(self, chat):
        page = chat(MIC, ("hear", "why"), SEND, ("answer", {"error": "claude is down"}))
        assert page["box"]["text"] == "why"
        assert page["toast"] == "The agent couldn't answer: claude is down"


class TestLeaving:
    """Leaving the page, the tab or the PR ends the recording."""

    def test_hidden_page_keeps_the_words(self, chat):
        page = chat(MIC, ("started",), ("hear", "kept"), ("visible", False), ("hear", "kept not"))
        assert not _recording(page)
        assert (page["box"]["text"], page["note"], page["calls"]) == ("kept", HIDDEN_NOTE, [["start", "abort"]])

    def test_visible_again_does_not_end_it(self, chat):
        assert _recording(chat(MIC, ("started",), ("visible", True)))

    @pytest.mark.parametrize("to", ["#/view/all", PR_2])
    def test_route_change_aborts(self, chat, to):
        page = chat(MIC, ("started",), ("hear", "words"), ("go", to))
        assert page["calls"] == [["start", "abort"]]
        assert (page["box"], page["mic"]) == (None, None)

    def test_another_tab_keeps_the_words(self, browser):
        away, back = browser(*OPEN_CHAT, MIC, ("started",), ("hear", "kept"), FINDINGS_TAB, CHAT_TAB)[-2:]
        assert (away["box"], away["calls"]) == (None, [["start", "abort"]])
        assert back["box"]["text"] == "kept" and not _recording(back)

    def test_another_pr_starts_with_an_empty_box(self, chat):
        page = chat(("type", "Draft"), MIC, ("hear", "for PR 1"), ("go", PR_2), CHAT_TAB, ("hear", "late"))
        assert (page["box"]["text"], page["note"]) == ("", "")

    def test_route_change_clears_the_note(self, chat):
        page = chat(MIC, ("hear", "kept"), ("ended",), ("go", PR_1))
        assert (page["box"]["text"], page["note"]) == ("kept", "")


class TestBackgroundRefresh:
    """The five-second refresh must not disturb a recording or lose an unsent draft."""

    def test_rerender_keeps_recording(self, browser):
        *_, redrawn, later = browser(
            *OPEN_CHAT, ("type", "Draft"), MIC, ("started",), ("hear", "one"), ("change_pr", {"progress": "x"}), POLL,
            ("hear", "one two"))
        assert _recording(redrawn)
        assert (redrawn["box"]["text"], redrawn["focus"]) == ("Draft one", "chatInput")
        assert redrawn["hint"].startswith("Listening")
        assert later["box"]["text"] == "Draft one two"

    def test_rerender_keeps_the_focus_on_the_mic(self, chat):
        page = chat(("focus", "#chatMic"), ("change_pr", {"progress": "x"}), POLL)
        assert page["focus"] == "chatMic"

    def test_losing_the_box_ends_the_recording(self, chat):
        page = chat(MIC, ("started",), ("lose_findings",), ("change_pr", {"last_run": "r2"}), POLL)
        assert (page["box"], page["calls"]) == (None, [["start", "abort"]])

    @pytest.mark.parametrize(
        "steps, reloads",
        [
            ([("go", "#/view/all")], 1),
            (OPEN_CHAT, 1),
            ([*OPEN_CHAT, MIC], 0),
            ([*OPEN_CHAT, ("type", "Draft")], 0),
            ([*OPEN_CHAT, ("type", "Draft"), FINDINGS_TAB], 0),
            ([*OPEN_CHAT, ("type", "Draft"), FINDINGS_TAB, ("go", "#/view/all")], 1),
            ([*OPEN_CHAT, ("click", "#clearBtn")], 0),
            ([*OPEN_CHAT, ("type", "Why?"), SEND], 0),
        ],
        ids=["list", "empty-box", "recording", "draft", "draft-on-other-tab", "left-the-pr", "dialog", "sending"],
    )
    def test_reloads_for_a_new_version_only_when_idle(self, browser, steps, reloads):
        assert browser(*steps, ("deploy",), POLL)[-1]["reloads"] == reloads

    @pytest.mark.parametrize("answer", [{"messages": [], "decisions": []}, {"error": "claude is down"}])
    def test_reloads_once_an_answered_send_leaves_no_draft(self, chat, answer):
        page = chat(("type", "Why?"), SEND, ("deploy",), ("answer", answer), POLL)
        assert page["reloads"] == (0 if "error" in answer else 1)

    def test_reloads_once_the_recording_is_discarded(self, browser):
        recording, _, idle = browser(*OPEN_CHAT, MIC, ("hear", "words"), ("deploy",), POLL, ESC, POLL)[-3:]
        assert (recording["reloads"], idle["reloads"]) == (0, 1)
