"""The analyser reads chunk records; a playout record has no peaks."""

import importlib.util
import json
from pathlib import Path


def load_script():
    path = Path(__file__).resolve().parents[1] / "scripts" / "analyse_audio_probe.py"
    spec = importlib.util.spec_from_file_location("analyse_audio_probe", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_playout_records_are_skipped_not_crashed_on(tmp_path):
    script = load_script()
    path = tmp_path / "probe.jsonl"
    chunk = {"t": 0.0, "w": 0.0, "d": "in", "bytes": 960, "peaks": [100], "partial": False, "tt": None}
    playout = {"k": "playout", "w": 1.0, "d": "in", "backlog": 0.5, "written": 50,
               "duck": True, "blocked": 0.0, "duck_tr": 1, "duck_fail": 0}
    path.write_text(json.dumps(chunk) + "\n" + json.dumps(playout) + "\n", encoding="utf-8")

    entries = script.load(path)
    assert entries == [chunk]


def test_the_table_has_a_row_for_the_threshold_the_drain_uses(tmp_path, capsys):
    """The smoke checklist says to watch pauses stay under DRAIN_PEAK.

    The table began at 300, so the one tool the checklist names could not
    say whether they did, and a model whose pauses are a faint floor and not
    exact zeros is told from one that pads with noise only at 1 and at 64.
    """
    from sidetap_live.playout import DRAIN_PEAK

    script = load_script()
    assert script.CANDIDATE_THRESHOLDS[:2] == (1, DRAIN_PEAK)

    # 10 exact zeros, 10 frames of a faint floor, 5 quiet, 5 loud. Idle throughout.
    peaks = [0] * 10 + [10] * 10 + [100] * 5 + [3000] * 5
    chunk = {"t": 0.0, "w": 0.0, "d": "in", "bytes": 960 * len(peaks), "peaks": peaks,
             "partial": False, "tt": None}
    script.report([chunk], "in")

    # A table row is a threshold and five shares; the legend under it also
    # starts with a number.
    rows = {
        cells[0]: cells
        for cells in (line.split() for line in capsys.readouterr().out.splitlines())
        if len(cells) == 6 and cells[0].isdigit() and cells[1].endswith("%")
    }
    # thresh, all<thr, idle<thr, speech<thr, drainable, of which speech
    assert rows["1"][1] == "33.3%", "exact digital silence"
    assert rows["1"][4] == "33.3%"
    assert rows[str(DRAIN_PEAK)][1] == "66.7%", "what the drain calls quiet"
    assert rows[str(DRAIN_PEAK)][4] == "66.7%"
    assert rows["300"][1] == "83.3%"
