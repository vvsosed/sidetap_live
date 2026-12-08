"""The model comparison's guards: what it refuses before a session is billed.

Nothing here opens a session or reads a real clip. The clips are gitignored,
so a test that needed them would pass on one machine and fail in CI.
"""

import importlib.util
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
NEW = "gemini-4-live-translate"


@pytest.fixture
def script(monkeypatch, tmp_path):
    # exp08 imports its sibling exp07 by bare name, as it does when run.
    monkeypatch.syspath_prepend(str(SCRIPTS))
    spec = importlib.util.spec_from_file_location(
        "exp08_model_compare", SCRIPTS / "exp08_model_compare.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for name in ("CLIP", "CLIP_RU"):
        clip = tmp_path / f"{name.lower()}.raw"
        clip.write_bytes(bytes(module.e7.IN_RATE * 2))  # one second
        monkeypatch.setattr(module.e7, name, clip)
    return module


def planned(script, out: Path, *argv):
    out.mkdir(exist_ok=True)
    return script.plan(script.build_parser().parse_args(["run", "--out", str(out), *argv]))


def test_a_run_will_not_overwrite_an_earlier_sittings_recordings(script, tmp_path):
    """Lost recordings already cost this experiment one re-run of a whole model."""
    out = tmp_path / "out"
    out.mkdir()
    (out / f"{NEW}__in-1.json").write_text("{}")
    (out / f"{NEW}__in-2.json").write_text("{}")

    with pytest.raises(SystemExit) as refused:
        planned(script, out, "--models", NEW, "--arms", "in,in-sys")

    said = str(refused.value)
    assert f"{NEW}__in-1" in said
    assert "--first-repeat 3" in said, "it names the first number nothing is filed under"


def test_a_run_numbered_past_the_earlier_ones_goes_ahead(script, tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    (out / f"{NEW}__in-1.json").write_text("{}")

    plan = planned(script, out, "--models", NEW, "--arms", "in", "--first-repeat", "2")

    assert list(plan.repeats) == [2]


def test_overwriting_has_to_be_asked_for(script, tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    (out / f"{NEW}__in-1.json").write_text("{}")

    plan = planned(script, out, "--models", NEW, "--arms", "in", "--force")

    assert list(plan.repeats) == [1]


def test_a_missing_clip_is_found_before_any_session_is_opened(script, tmp_path, monkeypatch):
    """`out` is the third arm: two arms on two models were billed before it raised."""
    monkeypatch.setattr(script.e7, "CLIP_RU", tmp_path / "absent.raw")

    with pytest.raises(SystemExit) as refused:
        planned(script, tmp_path / "out", "--arms", "in,out")

    assert "absent.raw" in str(refused.value)


def test_a_mistyped_arm_is_refused_and_not_skipped(script, tmp_path):
    with pytest.raises(SystemExit) as refused:
        planned(script, tmp_path / "out", "--arms", "in,idel")

    assert "idel" in str(refused.value)


def test_spaces_around_a_model_name_are_not_sent_to_the_server(script, tmp_path):
    plan = planned(script, tmp_path / "out", "--models", f"old-model, {NEW}", "--arms", "idle")

    assert plan.models == ["old-model", NEW]


def test_every_arm_runs_when_none_is_named(script, tmp_path):
    plan = planned(script, tmp_path / "out")

    assert [arm.name for arm in plan.arms] == [arm.name for arm in script.ARMS]
    assert set(plan.clips) == {arm.name for arm in script.ARMS}


def test_resumption_handles_are_masked_in_what_limits_prints(script):
    """A handle reopens a live session, and the limits run prints one a second."""
    update = "[t=   2.8s] session_resumption_update #1: new_handle='Cig4secret' resumable=True"

    assert "Cig4secret" not in script.mask(update)
    assert "resumable=True" in script.mask(update)
    assert "Cig4secret" not in script.mask("last_handle: 'Cig4secret'")
    assert script.mask("last_handle: None") == "last_handle: None"


def test_limits_runs_the_model_and_the_length_it_is_given(script, capsys):
    """Twelve minutes was not long enough to see the new model end a connection."""
    exp03 = script.prepared_exp03(NEW, minutes=30)

    assert exp03.MODEL == NEW
    assert exp03.RUN_S == 30 * 60
    exp03.print("last_handle: 'Cig4secret'", flush=True)
    assert "Cig4secret" not in capsys.readouterr().out


def test_speech_is_counted_the_way_the_duck_counts_it(script):
    from sidetap_live.playout import SPEECH_PEAK

    assert script.speech_frames([SPEECH_PEAK - 1, SPEECH_PEAK, SPEECH_PEAK + 1]) == 2


def test_a_pause_is_drainable_at_productions_level_and_length(script):
    from sidetap_live.playout import DRAIN_PEAK, MIN_DRAIN_RUN_FRAMES

    quiet, loud = DRAIN_PEAK - 1, DRAIN_PEAK
    long_enough = [quiet] * MIN_DRAIN_RUN_FRAMES + [loud] * MIN_DRAIN_RUN_FRAMES
    too_short = [quiet] * (MIN_DRAIN_RUN_FRAMES - 1) + [loud]

    assert script.drainable(long_enough) == 0.5
    assert script.drainable(too_short) == 0.0
