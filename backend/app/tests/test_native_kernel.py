"""The compiled pitch-mismatch kernel gives the Python's numbers, bit for bit.

`backend/native` fills `pitch_evidence.mismatch`'s matrix in Rust; the Python
loop `_mismatch_cells` is the reference and still runs wherever the extension
is not installed. Every threshold in `config.toml` was tuned against these
numbers, and a cost that moves in its last bit can tip a tie in the note chain
— so equal means `==` on the bits, not `allclose`.

**Skipped where the extension is not built, and never in CI.** A local
checkout without a Rust toolchain still runs the suite; CI installs the
`native` extra, and a build that quietly stopped producing the module would
otherwise turn every test here into a skip and leave nothing checking it.
"""

from __future__ import annotations

import os

import numpy as np
import pytest

from app.services import pitch_evidence
from app.services.analysis import analyze
from app.services.pitch_evidence import (
    _IN_TUNE_ST,
    _NOTHING_TO_COMPARE,
    _OCTAVE_AWAY,
    _OTHER_NOTE_ST,
    _mismatch_cells,
    midi,
)
from app.services.score_schema import ScoreJson

if os.environ.get("CI"):
    import intempo_native  # noqa: F401 — CI must have built it; see the docstring
native = pytest.importorskip("intempo_native").pitch_mismatch

THRESHOLDS = (_IN_TUNE_ST, _OTHER_NOTE_ST, _OCTAVE_AWAY, _NOTHING_TO_COMPARE)

#: Thresholds a float can land on exactly. With the real ones it cannot:
#: `60.6 - 60.0` is not `0.6`, so no height is ever *on* an edge and a `<=`
#: changed to `<` passes every test. It did, when this file was written.
EXACT = (0.5, 1.5, 0.25, 0.5)


def _bits(a: np.ndarray) -> np.ndarray:
    return np.ascontiguousarray(a, dtype=np.float64).view(np.uint64)


def _same(a: np.ndarray, b: np.ndarray) -> None:
    assert a.shape == b.shape
    np.testing.assert_array_equal(_bits(a), _bits(b))


def _cells(
    rng: np.random.Generator, n: int, m: int, thresholds: tuple = THRESHOLDS
) -> tuple:
    """Inputs shaped like `mismatch` builds them, with every case in them."""
    relative = rng.random((n, 12))
    relative[np.arange(n), rng.integers(0, 12, n)] = 1.0  # the strongest class
    has_window = rng.random(n) > 0.1
    pitched = rng.random(n) > 0.3
    heights = rng.uniform(28.0, 96.0, n)
    heights[rng.random(n) < 0.05] = np.nan
    sounding = rng.integers(28, 96, m).astype(float)
    classes = (sounding.astype(np.int64)) % 12
    gone = rng.random(m) < 0.1  # a written note with no pitch
    sounding[gone] = np.nan
    classes[gone] = -1
    # Land heights exactly on every boundary `_height_mismatch` has: in tune,
    # an octave off within tolerance, the ramp, and either edge of each.
    in_tune, other_note = thresholds[:2]
    if m:
        targets = sounding[rng.integers(0, m, n)]
        offsets = rng.choice(
            [0.0, in_tune, -in_tune, 1.0, other_note, -other_note,
             12.0, -12.0, 12.0 + in_tune, 12.0 - in_tune, 3.0],
            n,
        )
        on_edge = rng.random(n) < 0.5
        heights = np.where(on_edge & np.isfinite(targets), targets + offsets, heights)
    pitched &= np.isfinite(heights)
    return relative, has_window, pitched, heights, classes, sounding


@pytest.mark.parametrize("thresholds", [THRESHOLDS, EXACT], ids=["real", "exact"])
@pytest.mark.parametrize("seed", range(20))
def test_the_kernel_fills_the_matrix_the_python_fills(seed: int, thresholds) -> None:
    rng = np.random.default_rng(seed)
    n, m = rng.integers(0, 60, 2)
    cells = _cells(rng, int(n), int(m), thresholds)
    _same(native(*cells, *thresholds), _mismatch_cells(*cells, *thresholds))


@pytest.mark.parametrize("thresholds", [THRESHOLDS, EXACT], ids=["real", "exact"])
def test_every_boundary_of_the_height_rule_agrees(thresholds) -> None:
    """The edges themselves, where `<=` against `<` decides the cell."""
    in_tune, other_note = thresholds[:2]
    written = np.array([60.0])
    eps = np.finfo(float).eps * 64
    distances = [
        0.0, in_tune - eps, in_tune, in_tune + eps,
        1.0, other_note - eps, other_note, other_note + eps,
        12.0 - in_tune - eps, 12.0 - in_tune, 12.0, 12.0 + in_tune,
        12.0 + in_tune + eps, 24.0,
    ]
    heights = np.array([60.0 + s * d for d in distances for s in (1.0, -1.0)])
    n = heights.size
    cells = (
        np.full((n, 12), 0.25),
        np.ones(n, dtype=bool),
        np.ones(n, dtype=bool),
        heights,
        np.array([0], dtype=np.int64),
        written,
    )
    _same(native(*cells, *thresholds), _mismatch_cells(*cells, *thresholds))


def test_the_thresholds_are_read_from_the_arguments_not_written_twice() -> None:
    """Change one in Python and the kernel follows — it holds no copy."""
    cells = _cells(np.random.default_rng(7), 40, 30)
    moved = (0.4, 1.9, 0.25, 0.75)
    _same(native(*cells, *moved), _mismatch_cells(*cells, *moved))
    assert not np.array_equal(native(*cells, *moved), native(*cells, *THRESHOLDS))


@pytest.mark.parametrize(
    "broken",
    [
        {"heights": np.zeros(3)},
        {"pitched": np.zeros(3, dtype=bool)},
        {"relative": np.zeros((3, 12))},
        {"sounding": np.zeros(3)},
        {"classes": np.array([12, 0], dtype=np.int64)},
        {"classes": np.array([-2, 0], dtype=np.int64)},
    ],
)
def test_inputs_that_disagree_are_refused_rather_than_read_past(broken) -> None:
    args = {
        "relative": np.zeros((4, 12)),
        "has_window": np.ones(4, dtype=bool),
        "pitched": np.ones(4, dtype=bool),
        "heights": np.zeros(4),
        "classes": np.array([0, 1], dtype=np.int64),
        "sounding": np.array([60.0, 61.0]),
    }
    args.update(broken)
    with pytest.raises(ValueError):
        native(**args, in_tune=0.6, other_note=1.4, octave_away=0.5, nothing=0.5)


# ---- through the module, on sound ------------------------------------------

SR = 22050


def _tone(midi_number: float, seconds: float) -> np.ndarray:
    t = np.arange(int(SR * seconds)) / SR
    f = 440.0 * 2 ** ((midi_number - 69) / 12)
    env = np.exp(-3.0 * t) * np.minimum(1.0, t / 0.005)
    return (0.4 * env * (np.sin(2 * np.pi * f * t) + 0.3 * np.sin(4 * np.pi * f * t)))


def _take(pitches: list[str], beat_s: float) -> tuple[np.ndarray, np.ndarray]:
    rng = np.random.default_rng(3)
    lead = 0.8
    y = rng.normal(0.0, 1e-3, int(SR * (lead + beat_s * (len(pitches) + 2))))
    attacks = []
    for k, p in enumerate(pitches):
        at = lead + k * beat_s
        tone = _tone(float(midi(p)), beat_s * 0.9)
        s = int(at * SR)
        y[s : s + tone.size] += tone
        attacks.append(at)
    return y.astype(np.float32), np.array(attacks)


PAGE = ["G3", "A3", "B3", "C4", "D4", "E4", "F#4", "G4"] * 4


@pytest.fixture
def python_only(monkeypatch):
    def use_python() -> None:
        monkeypatch.setattr(pitch_evidence, "_native_pitch_mismatch", None)

    return use_python


@pytest.mark.parametrize("with_track", [True, False])
def test_mismatch_is_unchanged_by_which_fills_it(python_only, with_track: bool) -> None:
    y, attacks = _take(PAGE, 0.5)
    frames = pitch_evidence.chroma(y, SR, low_register=False)
    track = pitch_evidence.pitch_track(y, SR, fmin=60.0, fmax=1100.0) if with_track else None
    # A page with a rest and an unreadable note in it, and a take that hits
    # some notes an octave off and plays others wrong.
    written = [*PAGE[:5], None, "Bb3", *PAGE[7:], "C5"]
    kwargs = {"steady": 0.5, "track": track, "transpose": -12}
    compiled = pitch_evidence.mismatch(frames, SR, attacks, written, **kwargs)
    python_only()
    reference = pitch_evidence.mismatch(frames, SR, attacks, written, **kwargs)
    _same(compiled, reference)


def test_an_analysis_reads_the_same_whichever_fills_it(python_only) -> None:
    """The whole verdict, not just the matrix: the chain's ties included."""
    beat = 0.5
    y, _ = _take(PAGE, beat)
    measures = [
        {
            "measure_number": b + 1,
            "notes": [{"pitch": p, "duration": "quarter"} for p in PAGE[b * 4 : b * 4 + 4]],
            "slurs": [],
        }
        for b in range(len(PAGE) // 4)
    ]
    score = ScoreJson.model_validate(
        {
            "time_signature": "4/4",
            "key_signature": None,
            "tempo_marking": None,
            "bpm_hint": 120,
            "clef": "treble",
            "ocr_confidence": 1.0,
            "measures": measures,
        }
    )
    compiled = analyze((y, SR), score, 60.0 / beat, instrument="cello")
    python_only()
    reference = analyze((y, SR), score, 60.0 / beat, instrument="cello")
    assert compiled.status == "ok"
    assert compiled.model_dump() == reference.model_dump()
