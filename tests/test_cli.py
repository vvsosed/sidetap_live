import logging

import pytest

from sidetap_live.cli import build_parser, describe_graph, main
from tests.conftest import FakeClock, FakeGraphSource, FakeLauncher, FakeLinker


def test_devices_lists_sinks_sources_and_streams(zoom_graph):
    text = describe_graph(zoom_graph)
    assert "OUTPUT DEVICES" in text
    assert "INPUT DEVICES" in text
    assert "APPLICATIONS CURRENTLY PLAYING AUDIO" in text


def test_devices_suggests_the_app_flag(zoom_graph):
    assert "--app" in describe_graph(zoom_graph)


def test_devices_explains_an_empty_stream_list(idle_graph):
    # The single most common first-run confusion: an application does not
    # appear in the graph until it actually starts a stream.
    text = describe_graph(idle_graph)
    assert "start your" in text.lower()


def test_devices_hides_monitor_sources(zoom_graph):
    text = describe_graph(zoom_graph)
    monitors = [line for line in text.splitlines() if line.strip().endswith(".monitor")]
    assert monitors == []


def test_devices_command_returns_zero(idle_graph, capsys):
    code = main(
        ["devices"],
        graph=FakeGraphSource(idle_graph),
        launcher=FakeLauncher(),
        linker=FakeLinker(),
        clock=FakeClock(),
    )
    assert code == 0
    assert "OUTPUT DEVICES" in capsys.readouterr().out


def test_doctor_command_returns_nonzero_when_a_check_fails(idle_graph, capsys, monkeypatch):
    # Hermetic, deliberately. Without these the test shells out to the real
    # pw-link and reads the developer's own GEMINI_API_KEY, so it would pass
    # or fail based on the machine it runs on rather than the code.
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr("sidetap_live.doctor.shutil.which", lambda name: None)
    monkeypatch.setattr(
        "sidetap_live.doctor.subprocess.run",
        lambda *a, **k: type("R", (), {"returncode": 1, "stderr": "no session"})(),
    )
    code = main(
        ["doctor", "--no-api-check"],
        graph=FakeGraphSource(idle_graph),
        launcher=FakeLauncher(),
        linker=FakeLinker(),
        clock=FakeClock(),
    )
    assert code == 1
    assert "FAIL" in capsys.readouterr().out


def _doctor_with_a_recorded_probe(argv, idle_graph, monkeypatch):
    """Run `doctor` with the live probe replaced by a recorder.

    Hermetic for the same reasons as the test above, plus a fake key so the
    probe is reached, and fakes for the two things that would use it.
    """
    from sidetap_live.doctor import Check

    seen = {}

    def build_factory(client, *, model=None, instruction=None):
        seen["built_with_model"] = model
        seen["instruction"] = instruction
        return "the factory"

    def check_live_session(factory, **kwargs):
        seen["factory"] = factory
        seen.update(kwargs)
        seen["session_errors_logged"] = logging.getLogger(
            "sidetap_live.live"
        ).isEnabledFor(logging.ERROR)
        return Check("live session", True, "answered")

    monkeypatch.setenv("GEMINI_API_KEY", "not-a-real-key")
    monkeypatch.setattr("sidetap_live.doctor.shutil.which", lambda name: None)
    monkeypatch.setattr(
        "sidetap_live.doctor.subprocess.run",
        lambda *a, **k: type("R", (), {"returncode": 1, "stderr": "no session"})(),
    )
    monkeypatch.setattr("google.genai.Client", lambda **kwargs: "the client")
    monkeypatch.setattr("sidetap_live.live.build_factory", build_factory)
    monkeypatch.setattr("sidetap_live.doctor.check_live_session", check_live_session)
    main(
        argv,
        graph=FakeGraphSource(idle_graph),
        launcher=FakeLauncher(),
        linker=FakeLinker(),
        clock=FakeClock(),
    )
    return seen


def test_doctor_probes_with_the_context_file_it_is_given(idle_graph, tmp_path, monkeypatch):
    """A file the server refuses must be found out before the call, not in it.

    On `run` a refused setup message arrives after the call has been rerouted,
    and on OUT that is silence for the remote party.
    """
    path = tmp_path / "standup.txt"
    path.write_text("People: Ingrid.\n", encoding="utf-8")
    seen = _doctor_with_a_recorded_probe(
        ["doctor", "--context", str(path)], idle_graph, monkeypatch
    )
    assert seen["instruction"] == "People: Ingrid."
    assert seen["factory"] == "the factory"
    assert seen["with_context"] is True


def test_doctor_without_a_context_probes_without_one(idle_graph, monkeypatch):
    seen = _doctor_with_a_recorded_probe(["doctor"], idle_graph, monkeypatch)
    assert seen["instruction"] is None
    assert seen["with_context"] is False


def test_doctor_keeps_a_refusals_traceback_off_the_report(idle_graph, monkeypatch):
    """The report line already carries the server's words.

    A refused session logs its failure with a traceback, as it should on a
    call. Under doctor that was forty lines of websockets internals printed
    above the one line that says what is wrong.
    """
    seen = _doctor_with_a_recorded_probe(["doctor"], idle_graph, monkeypatch)
    assert seen["session_errors_logged"] is False
    assert logging.getLogger("sidetap_live.live").isEnabledFor(logging.ERROR), (
        "the session logger was left silenced after the probe"
    )


def test_doctor_verbose_shows_the_traceback(idle_graph, monkeypatch):
    seen = _doctor_with_a_recorded_probe(["doctor", "-v"], idle_graph, monkeypatch)
    assert seen["session_errors_logged"] is True


def test_doctor_refuses_a_context_file_it_cannot_read(tmp_path, capsys):
    with pytest.raises(SystemExit):
        build_parser().parse_args(["doctor", "--context", str(tmp_path / "missing.txt")])
    assert "cannot read" in capsys.readouterr().err


def test_run_requires_both_languages():
    with pytest.raises(SystemExit):
        build_parser().parse_args(["run", "--app", "zoom", "--their-lang", "ru-RU"])


def test_a_bad_pw_dump_reports_one_clean_line(capsys):
    import json

    class BrokenGraph:
        def snapshot(self):
            raise json.JSONDecodeError("bad", "", 0)

    code = main(["devices"], graph=BrokenGraph(), launcher=FakeLauncher(),
                linker=FakeLinker(), clock=FakeClock())
    assert code == 1
    assert "pw-dump" in capsys.readouterr().err


def test_an_unexpected_error_is_one_line_without_verbose(capsys):
    class ExplodingGraph:
        def snapshot(self):
            raise ValueError("kaboom")

    code = main(["devices"], graph=ExplodingGraph(), launcher=FakeLauncher(),
                linker=FakeLinker(), clock=FakeClock())
    assert code == 1
    err = capsys.readouterr().err
    assert "ValueError: kaboom" in err
    assert "Traceback" not in err


def test_verbose_reraises_for_a_real_traceback():
    class ExplodingGraph:
        def snapshot(self):
            raise ValueError("kaboom")

    with pytest.raises(ValueError):
        main(["devices", "-v"], graph=ExplodingGraph(), launcher=FakeLauncher(),
             linker=FakeLinker(), clock=FakeClock())


def test_tui_mode_does_not_log_to_a_terminal_textual_owns(tmp_path, monkeypatch):
    """Every line would otherwise be painted over as it is written.

    Including "this direction is now dead" - the one line explaining why
    nothing is being translated. A real run failed exactly that way.
    """
    import logging

    from sidetap_live import cli

    monkeypatch.setattr(cli, "LOG_PATH", tmp_path / "sidetap_live.log")
    args = build_parser().parse_args(
        ["run", "--app", "zoom", "--their-lang", "ru-RU", "--my-lang", "en-US",
         "--out", str(tmp_path)]
    )
    try:
        path, _ = cli._configure_logging(args, logging.INFO)
        assert path is not None, "TUI mode must not log to stderr"
        handlers = logging.getLogger().handlers
        assert any(isinstance(h, logging.FileHandler) for h in handlers)
        assert not any(type(h) is logging.StreamHandler for h in handlers)
    finally:
        for h in list(logging.getLogger().handlers):
            logging.getLogger().removeHandler(h)


def test_no_tui_still_logs_to_stderr(tmp_path, monkeypatch):
    import logging

    from sidetap_live import cli

    monkeypatch.setattr(cli, "LOG_PATH", tmp_path / "sidetap_live.log")
    args = build_parser().parse_args(
        ["run", "--app", "z", "--their-lang", "ru-RU", "--my-lang", "en-US",
         "--no-tui", "--out", str(tmp_path)]
    )
    try:
        path, session = cli._configure_logging(args, logging.INFO)
        handlers = logging.getLogger().handlers
        # stderr for the live view, AND a file for the durable copy.
        assert any(type(h) is logging.StreamHandler for h in handlers)
        assert any(isinstance(h, logging.FileHandler) for h in handlers)
        assert path is not None and path.parent == tmp_path
        assert session and path.name == f"{session}.log"
    finally:
        for h in list(logging.getLogger().handlers):
            logging.getLogger().removeHandler(h)


def test_verbose_raises_sidetap_live_not_every_library(tmp_path, monkeypatch):
    """Root at DEBUG turns on urllib3, asyncio and grpc debug output too.

    This is the log a user reads because the TUI has hidden everything else;
    burying this program's own lines in third-party chatter defeats the point.
    """
    import logging

    from sidetap_live import cli

    monkeypatch.setattr(cli, "LOG_PATH", tmp_path / "sidetap_live.log")
    args = build_parser().parse_args(
        ["run", "--app", "z", "--their-lang", "ru-RU", "--my-lang", "en-US",
         "--no-tui", "-v", "--out", str(tmp_path)]
    )
    try:
        cli._configure_logging(args, logging.DEBUG)
        assert logging.getLogger("sidetap_live").level == logging.DEBUG
        assert logging.getLogger().level == logging.WARNING
        # a third-party DEBUG record must not pass, a WARNING must
        assert not logging.getLogger("urllib3.connectionpool").isEnabledFor(
            logging.DEBUG
        )
        assert logging.getLogger("urllib3.connectionpool").isEnabledFor(
            logging.WARNING
        )
    finally:
        logging.getLogger("sidetap_live").setLevel(logging.NOTSET)
        for h in list(logging.getLogger().handlers):
            logging.getLogger().removeHandler(h)


def test_the_lag_cap_help_does_not_hardcode_the_default():
    """Written out by hand it goes on claiming 30 after the constant changes.

    Documentation that lies, with nothing to catch it.
    """
    from sidetap_live.types import LAG_CAP_S

    action = next(
        a for a in build_parser()._subparsers._group_actions[0].choices["run"]._actions
        if a.dest == "lag_cap"
    )
    assert f"{LAG_CAP_S:g}" in action.help
    assert action.default is None, "None distinguishes unset from an explicit value"


def parse(*argv):
    return build_parser().parse_args(["run", "--app", "zoom",
                                      "--their-lang", "ru-RU",
                                      "--my-lang", "en-US", *argv])


def test_the_cascade_flags_are_gone():
    for flag in ("--project", "--region", "--mt-region", "--tts-region",
                 "--mt-model", "--voice-in", "--voice-out", "--phrase",
                 "--speaking-rate-in"):
        with pytest.raises(SystemExit):
            parse(flag, "x")


def test_duck_level_defaults_to_full_replacement():
    assert parse().duck_level == 0.0
    assert parse("--duck-level", "0.2").duck_level == 0.2


def test_duck_level_is_bounded():
    with pytest.raises(SystemExit):
        parse("--duck-level", "1.5")


def test_echo_out_defaults_on_because_silence_reaches_nobody():
    assert parse().echo_out is True
    assert parse("--no-echo-out").echo_out is False


def test_idle_suspend_defaults_on():
    assert parse().idle_suspend is True
    assert parse("--no-idle-suspend").idle_suspend is False


def test_lag_cap_defaults_to_none_so_run_can_tell_unset_from_equal():
    """None rather than LAG_CAP_S, and deliberately so.

    run.py resolves None to the constant. Defaulting to the constant here
    would make "user did not pass --lag-cap" indistinguishable from "user
    passed exactly 30", and it would force the help text to restate a number
    that already lives in types.py.
    """
    from sidetap_live.types import LAG_CAP_S

    assert parse().lag_cap is None
    assert parse("--lag-cap", "12").lag_cap == 12.0
    assert LAG_CAP_S == 30.0


def test_lag_cap_must_be_positive():
    """A non-positive cap destroys the translation instead of bounding it.

    _trim_locked's condition is `backlog_s > lag_cap_s`, so at 0 or below it
    is true as soon as a single byte is pending: playout drops to the first
    pause continuously and the user hears almost nothing, with no error and
    nothing to explain why. --duck-level has been bounded from the start for
    the same class of reason; this one was not.
    """
    for bad in ("0", "-5"):
        with pytest.raises(SystemExit):
            parse("--lag-cap", bad)
    assert parse("--lag-cap", "12.5").lag_cap == 12.5


def test_target_latency_defaults_to_unset_so_types_owns_the_default():
    from sidetap_live.types import TARGET_LATENCY_S

    assert parse().target_latency is None, (
        "None distinguishes unset from an explicit value"
    )
    assert parse("--target-latency", "0.5").target_latency == 0.5
    action = next(
        a for a in build_parser()._subparsers._group_actions[0].choices["run"]._actions
        if a.dest == "target_latency"
    )
    assert f"{TARGET_LATENCY_S:g}" in action.help


def test_a_lag_cap_at_or_below_the_target_is_refused():
    """Below the target the drain never fires and the cap takes its place.

    _trim_locked then holds the queue under TARGET_LATENCY_S, so _drain_locked
    never sees an excess and every byte of discarded keep-alive padding lands
    in dropped_s - measured at 20.8 s of pure padding reported as lost over
    20 s. The TUI and README both present dropped_s as translated audio the
    user permanently lost, so this configuration makes a healthy call look
    like it is shedding sentences.
    """
    from sidetap_live.cli import main

    for argv in (
        ["--lag-cap", "0.5"],                     # under the 1.0 default
        ["--lag-cap", "1.0"],                     # equal is no better
        ["--target-latency", "40"],               # over the 30 default cap
        ["--lag-cap", "2", "--target-latency", "2"],
    ):
        with pytest.raises(SystemExit) as exit_info:
            main(["run", "--app", "zoom", "--their-lang", "ru-RU",
                  "--my-lang", "en-US", *argv])
        assert exit_info.value.code == 2, argv


def test_a_lag_cap_above_the_target_is_accepted():
    assert parse("--lag-cap", "5", "--target-latency", "2").lag_cap == 5.0


@pytest.mark.parametrize("extra", [[], ["--no-tui"]])
def test_a_startup_failure_reaches_the_log_not_only_a_lost_terminal(
    tmp_path, monkeypatch, capsys, extra
):
    """Four of the thirteen runs on 2026-10-12 left a zero-byte log file.

    _configure_logging creates the file, and anything that raises before the
    first line is logged prints to stderr and returns 1 - so the one artefact
    that outlives the run says nothing at all, and under the TUI the terminal
    that had the message is cleared on the next start. The file is all there
    is afterwards.

    Both modes, because --no-tui is the one that already has a stderr handler:
    the record must reach the file WITHOUT the user reading the same failure
    twice.
    """
    import logging

    from sidetap_live import cli

    monkeypatch.setattr(cli, "LOG_PATH", tmp_path / "sidetap_live.log")

    class BrokenGraph:
        def snapshot(self):
            raise RuntimeError("pw-loopback not found")

    try:
        code = main(
            ["run", "--app", "zoom", "--their-lang", "ru-RU", "--my-lang",
             "en-US", "--out", str(tmp_path), *extra],
            graph=BrokenGraph(), launcher=FakeLauncher(), linker=FakeLinker(),
            clock=FakeClock(),
        )
    finally:
        for handler in list(logging.getLogger().handlers):
            handler.close()
            logging.getLogger().removeHandler(handler)

    assert code == 1
    logs = list(tmp_path.glob("*.log"))
    assert logs, "no log file was written at all"
    text = logs[0].read_text()
    assert text.strip(), f"{logs[0].name} is empty, which is a dead end"
    assert "pw-loopback not found" in text, f"the reason is not in the log: {text!r}"
    assert "Traceback" in text, "no traceback, so an unexpected type says nothing"
    err = capsys.readouterr().err
    assert err.count("pw-loopback not found") == 1, f"said twice: {err!r}"


def test_the_log_fallback_is_the_path_the_tests_patch(tmp_path, monkeypatch):
    """Five tests in this file patch `cli.LOG_PATH`, which nothing read.

    `_configure_logging` used `FALLBACK_LOG_PATH` directly, so every one of
    those patches was a no-op: had the `--out` candidate ever failed, a suite
    CLAUDE.md says touches no real audio, network or credentials would have
    written the developer's own ~/.local/state/sidetap_live/sidetap_live.log.
    """
    import logging

    from sidetap_live import cli

    fallback = tmp_path / "fallback" / "sidetap_live.log"
    monkeypatch.setattr(cli, "LOG_PATH", fallback)
    # A file where the --out candidate wants a directory, so its mkdir fails
    # and the fallback is the one that gets used.
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory")
    args = build_parser().parse_args(
        ["run", "--app", "z", "--their-lang", "ru-RU", "--my-lang", "en-US",
         "--out", str(blocked / "sub")]
    )
    try:
        path, _ = cli._configure_logging(args, logging.INFO)
    finally:
        for handler in list(logging.getLogger().handlers):
            handler.close()
            logging.getLogger().removeHandler(handler)

    assert path == fallback, f"the patched fallback was not used: {path}"
    assert fallback.exists(), "nothing was written to the fallback at all"


def test_context_is_off_unless_asked_for():
    assert parse().context is None


def test_context_reads_the_file_it_names(tmp_path):
    """The flag takes a file, and what the rest of the program sees is its text."""
    path = tmp_path / "standup.txt"
    path.write_text("People: Ingrid, Mateo.\nKeep in English: MR, KPI.\n", encoding="utf-8")

    assert parse("--context", str(path)).context == (
        "People: Ingrid, Mateo.\nKeep in English: MR, KPI."
    )


def test_a_context_file_that_cannot_be_read_is_refused_at_the_command_line(tmp_path, capsys):
    """Before logging, before the graph, before a session is billed.

    Starting the call without the glossary the user asked for would look
    exactly like the glossary not working.
    """
    with pytest.raises(SystemExit):
        parse("--context", str(tmp_path / "missing.txt"))
    assert "cannot read" in capsys.readouterr().err


@pytest.mark.parametrize("content", ["", " \n\t\n"])
def test_an_empty_context_file_is_refused(tmp_path, capsys, content):
    path = tmp_path / "empty.txt"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(SystemExit):
        parse("--context", str(path))
    assert "is empty" in capsys.readouterr().err


def test_a_context_file_that_is_not_text_is_refused(tmp_path, capsys):
    path = tmp_path / "glossary.docx"
    path.write_bytes(b"PK\x03\x04\xff\xfe\x00\x9c")

    with pytest.raises(SystemExit):
        parse("--context", str(path))
    assert "not UTF-8 text" in capsys.readouterr().err


def test_a_byte_order_mark_is_not_sent_to_the_model(tmp_path):
    """Editors on Windows save "UTF-8 with BOM", and strip() keeps the mark.

    It would otherwise be the first character of every setup message and of
    the transcript header.
    """
    path = tmp_path / "standup.txt"
    path.write_bytes(b"\xef\xbb\xbfPeople: Ingrid.\n")

    assert parse("--context", str(path)).context == "People: Ingrid."


def test_a_context_file_holding_only_a_byte_order_mark_is_empty(tmp_path, capsys):
    path = tmp_path / "standup.txt"
    path.write_bytes(b"\xef\xbb\xbf")

    with pytest.raises(SystemExit):
        parse("--context", str(path))
    assert "is empty" in capsys.readouterr().err


def test_a_context_file_saved_as_utf_16_is_refused(tmp_path, capsys):
    """Plain ASCII in UTF-16 decodes as UTF-8 without error, as NUL-laced text."""
    path = tmp_path / "standup.txt"
    path.write_bytes("People: Ingrid.".encode("utf-16-le"))

    with pytest.raises(SystemExit):
        parse("--context", str(path))
    assert "not UTF-8 text" in capsys.readouterr().err


def test_the_model_is_the_measured_one_unless_another_is_named():
    """Every figure this program rests on was measured on one model.

    A successor is tried by naming it, never by becoming the default first:
    docs/experiments holds three fixes that passed every offline test and
    failed only on a live call.
    """
    from sidetap_live.live import MODEL

    assert parse().model == MODEL
    assert parse("--model", "gemini-4-live-translate").model == "gemini-4-live-translate"


def test_an_empty_model_name_is_refused_before_the_call(capsys):
    """The server would refuse it too, but only after the call is rerouted."""
    with pytest.raises(SystemExit):
        parse("--model", " ")
    assert "must not be empty" in capsys.readouterr().err


def test_doctor_probes_the_model_it_is_given(idle_graph, monkeypatch):
    """Whether this key can use a model is found out before the call, not in it."""
    seen = _doctor_with_a_recorded_probe(
        ["doctor", "--model", "gemini-4-live-translate"], idle_graph, monkeypatch
    )
    assert seen["built_with_model"] == "gemini-4-live-translate"
    assert seen["model"] == "gemini-4-live-translate", "the report must name it"


def test_doctor_without_a_model_probes_the_default(idle_graph, monkeypatch):
    from sidetap_live.live import MODEL

    seen = _doctor_with_a_recorded_probe(["doctor"], idle_graph, monkeypatch)
    assert seen["built_with_model"] == MODEL


def test_a_model_id_pasted_with_its_prefix_is_the_same_model():
    """The API's own listings print `models/<id>`, and the SDK takes either.

    Kept as typed, the default model with its prefix read as another model:
    doctor blamed the key for it and a dead direction named --model.
    """
    from sidetap_live.live import MODEL

    assert parse("--model", f"models/{MODEL}").model == MODEL


def test_a_bare_prefix_is_an_empty_model_name(capsys):
    with pytest.raises(SystemExit):
        parse("--model", "models/")
    assert "must not be empty" in capsys.readouterr().err


def _doctor_skipping_the_session(flags, idle_graph, monkeypatch):
    # Hermetic for the reasons given at the first doctor test above.
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr("sidetap_live.doctor.shutil.which", lambda name: None)
    monkeypatch.setattr(
        "sidetap_live.doctor.subprocess.run",
        lambda *a, **k: type("R", (), {"returncode": 1, "stderr": "no session"})(),
    )
    return main(
        ["doctor", "--no-api-check", *flags],
        graph=FakeGraphSource(idle_graph),
        launcher=FakeLauncher(),
        linker=FakeLinker(),
        clock=FakeClock(),
    )


def test_doctor_will_not_skip_the_session_a_model_is_tested_with(
    idle_graph, monkeypatch, capsys
):
    """`--no-api-check` skips the live session, the only thing --model reaches.

    It printed "All checks passed." without ever opening the model.
    """
    with pytest.raises(SystemExit):
        _doctor_skipping_the_session(
            ["--model", "gemini-4-live-translate"], idle_graph, monkeypatch
        )
    assert "--no-api-check" in capsys.readouterr().err


def test_doctor_will_not_skip_the_session_a_context_is_tested_with(
    idle_graph, tmp_path, monkeypatch, capsys
):
    path = tmp_path / "standup.txt"
    path.write_text("People: Ingrid.\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        _doctor_skipping_the_session(["--context", str(path)], idle_graph, monkeypatch)
    assert "--no-api-check" in capsys.readouterr().err


def test_the_model_is_not_listed_among_the_languages():
    run_parser = build_parser()._subparsers._group_actions[0].choices["run"]
    languages = run_parser.format_help().split("languages:")[1].split("\n\n")[0]
    assert "--their-lang" in languages
    assert "--model" not in languages


@pytest.mark.parametrize("flag", ["--their-lang", "--my-lang"])
def test_doctor_will_not_skip_the_session_a_language_is_tested_with(
    flag, idle_graph, monkeypatch, capsys
):
    """The languages reach nothing but the live session either.

    `doctor --no-api-check --my-lang zz` printed "All checks passed." and the
    bad code was found on `run`, after the call had been rerouted.
    """
    with pytest.raises(SystemExit):
        _doctor_skipping_the_session([flag, "ru-RU"], idle_graph, monkeypatch)
    assert flag in capsys.readouterr().err


def test_the_refusal_says_which_flags_to_drop(idle_graph, tmp_path, monkeypatch, capsys):
    """"Drop one or the other" read as: drop --model or drop --context.

    Doing that earned the same refusal about the one that was left.
    """
    path = tmp_path / "standup.txt"
    path.write_text("People: Ingrid.\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        _doctor_skipping_the_session(
            ["--model", "gemini-4-live-translate", "--context", str(path)],
            idle_graph,
            monkeypatch,
        )
    err = capsys.readouterr().err
    assert "drop --no-api-check, or drop --model and --context" in err


def test_bypass_keeps_translating_unless_told_otherwise():
    """On by default: the 30 s stop was reported as a fault more than once."""
    assert parse().translate_in_bypass is True
    assert parse("--no-translate-in-bypass").translate_in_bypass is False


def test_the_microphone_gate_is_off_unless_asked_for():
    """With headphones it only takes away the right to interrupt."""
    assert parse().mic_gate is False
    assert parse("--mic-gate").mic_gate is True


def test_the_help_says_what_the_microphone_gate_costs():
    run_parser = build_parser()._subparsers._group_actions[0].choices["run"]
    action = next(a for a in run_parser._actions if a.dest == "mic_gate")
    assert "cannot be heard" in action.help
    assert "headphones" in action.help


def test_the_call_is_not_recorded_unless_asked_for():
    """It keeps other people's voices on disk. That is never a default."""
    assert parse().record_in is False
    assert parse("--record-in").record_in is True


def test_the_help_says_what_recording_keeps_and_where():
    run_parser = build_parser()._subparsers._group_actions[0].choices["run"]
    action = next(a for a in run_parser._actions if a.dest == "record_in")
    assert "<session>.in.wav" in action.help
    assert "voices" in action.help
    assert "MB" in action.help


def test_the_help_says_what_translating_through_bypass_costs():
    run_parser = build_parser()._subparsers._group_actions[0].choices["run"]
    action = next(a for a in run_parser._actions if a.dest == "translate_in_bypass")
    assert "text" in action.help and "$" in action.help


# ---------- --label-speakers and the label command ----------


def test_nothing_is_uploaded_after_a_call_unless_asked_for():
    assert parse().label_speakers is False
    assert parse("--record-in").label_speakers is False
    assert parse("--label-speakers").label_speakers is True


def test_the_help_says_labelling_sends_their_voices_to_google():
    run_parser = build_parser()._subparsers._group_actions[0].choices["run"]
    action = next(a for a in run_parser._actions if a.dest == "label_speakers")
    for needed in ("Google", "voices", "deleted", "cents an hour"):
        assert needed in action.help, needed


class _Labeller:
    def __init__(self, error=None):
        self.error, self.seen = error, []

    def transcribe(self, wav):
        from sidetap_live.ports import SpeakerTurn, TranscribedAudio

        self.seen.append(wav)
        if self.error:
            raise self.error
        return TranscribedAudio(turns=[SpeakerTurn("spk:0", "Hello.")], usd=0.11)


def _finished_session(tmp_path):
    import wave

    (tmp_path / "s.jsonl").write_text(
        '{"meta": {"model": "m"}}\n'
        '{"t": 1.0, "direction": "in", "kind": "source", "text": " Hello."}\n'
    )
    with wave.open(str(tmp_path / "s.in.wav"), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16_000)
        wav.writeframes(b"\x00\x10" * 32_000)
    (tmp_path / "s.original.md").write_text("live text")
    return tmp_path / "s.in.wav"


def test_label_rewrites_the_original_of_a_finished_session(tmp_path, capsys):
    recording = _finished_session(tmp_path)
    assert main(["label", str(recording)], transcriber=_Labeller()) == 0
    assert "**Speaker 1** _00:00:01_" in (tmp_path / "s.original.md").read_text()
    printed = capsys.readouterr().out
    assert "s.original.md" in printed and "$0.11" in printed


def test_label_fails_in_one_line_and_keeps_the_file(tmp_path, capsys):
    from sidetap_live.ports import TranscriptionError

    recording = _finished_session(tmp_path)
    code = main(["label", str(recording)], transcriber=_Labeller(TranscriptionError("no quota")))
    assert code == 1
    assert "no quota" in capsys.readouterr().err
    assert (tmp_path / "s.original.md").read_text() == "live text"


def test_label_does_not_look_at_the_audio_graph(tmp_path):
    """It is for after the call, on a machine where PipeWire may be gone."""
    class Broken:
        def snapshot(self):
            raise AssertionError("label read the graph")

    assert main(["label", str(_finished_session(tmp_path))], graph=Broken(),
                transcriber=_Labeller()) == 0


def test_closing_the_terminal_reaches_the_label_command(tmp_path):
    """Killed outright, it would leave the recording on Google's server."""
    import signal

    kinds = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    before = [signal.getsignal(s) for s in kinds]
    seen = []

    class Watching(_Labeller):
        def transcribe(self, wav):
            seen.extend(signal.getsignal(s) for s in kinds)
            return super().transcribe(wav)

    try:
        assert main(["label", str(_finished_session(tmp_path))], transcriber=Watching()) == 0
    finally:
        for kind, handler in zip(kinds, before, strict=True):
            signal.signal(kind, handler)
    assert seen == [signal.default_int_handler] * 3
