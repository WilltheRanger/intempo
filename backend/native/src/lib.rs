//! The arithmetic `app.services.pitch_evidence.mismatch` fills its matrix with,
//! compiled.
//!
//! **Why this one loop.** Profiled on a five-minute synthetic take (600 notes),
//! `analyze()` spent 9.0 s, and the only part of it that was Python doing
//! arithmetic one number at a time was this: an attacks × notes matrix filled
//! cell by cell, 360,000 cells a call and five calls an analysis — 1.8 million
//! calls of `_height_mismatch`, about 1.9 s. It grows with the square of the
//! take, so a fourteen-minute take spends several seconds here. Everything else
//! the profile showed was already compiled: YIN and the onset spectrograms are
//! FFTs in C, the DTW is librosa's numba, and the note chain's DP is row-wise
//! numpy (11 ms).
//!
//! **Bit-identical to the Python, and that is the contract.** Every threshold
//! in `config.toml` was tuned against the numbers this produces, so "close" is
//! not good enough: a cost that moves in its last bit can tip a tie in the
//! note chain and pair a different attack. Each cell is one comparison chain
//! and at most one subtraction and one division in `f64`, which IEEE 754 makes
//! exact and order-free, so this can be identical rather than merely near —
//! `test_native_kernel.py` holds it to `==` on every cell.
//!
//! What was deliberately *not* ported: `heard_after` and `heights_at`, which
//! build this function's inputs. They cost 15 ms and 9 ms at the same size,
//! and reproducing them exactly would mean reproducing numpy's pairwise
//! float32 summation and its `argsort` tie order — implementation details that
//! differ between numpy builds and CPUs. Not worth a threshold moving for.
//!
//! **Optional.** The Python loop in `pitch_evidence._mismatch_cells` is the
//! reference and still runs wherever this is not installed — the Modal image,
//! and any machine that has not built it. The constants come in as arguments
//! from that module rather than being written here twice.

use numpy::ndarray::{Array2, ArrayView1, ArrayView2};
use numpy::{IntoPyArray, PyArray2, PyReadonlyArray1, PyReadonlyArray2};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

/// The thresholds `pitch_evidence` defines; see `_height_mismatch` there.
#[derive(Clone, Copy, Debug)]
pub struct Thresholds {
    /// Within this many semitones of the written pitch, an attack is that note.
    pub in_tune: f64,
    /// By this many it is certainly another note.
    pub other_note: f64,
    /// What an attack an exact octave away costs.
    pub octave_away: f64,
    /// Where there is nothing to compare.
    pub nothing: f64,
}

/// `pitch_evidence._height_mismatch`, operation for operation.
#[inline]
fn height_mismatch(heard: f64, sounding: f64, t: Thresholds) -> f64 {
    let d = (heard - sounding).abs();
    if d <= t.in_tune {
        return 0.0;
    }
    if (d - 12.0).abs() <= t.in_tune {
        return t.octave_away;
    }
    if d < t.other_note {
        return (d - t.in_tune) / (t.other_note - t.in_tune);
    }
    1.0
}

/// The inputs, already validated: one row per attack, one column per note.
pub struct Cells<'a> {
    /// Each class's energy after attack `i`, as a fraction of the strongest.
    pub relative: ArrayView2<'a, f64>,
    /// Whether attack `i` had a window to listen in at all.
    pub has_window: ArrayView1<'a, bool>,
    /// Whether attack `i` is compared by its height (octave and all).
    pub pitched: ArrayView1<'a, bool>,
    /// The height heard after attack `i`, fractional MIDI.
    pub heights: ArrayView1<'a, f64>,
    /// Note `j`'s sounding pitch class, or -1 for none.
    pub classes: ArrayView1<'a, i64>,
    /// Note `j`'s sounding MIDI number, or NaN for none.
    pub sounding: ArrayView1<'a, f64>,
}

/// The matrix `_mismatch_cells` fills, in the same order with the same cases.
pub fn fill(cells: &Cells, t: Thresholds) -> Array2<f64> {
    let n = cells.has_window.len();
    let m = cells.classes.len();
    let mut out = Array2::from_elem((n, m), t.nothing);
    for i in 0..n {
        if !cells.has_window[i] {
            continue;
        }
        let pitched = cells.pitched[i];
        let height = cells.heights[i];
        let mut row = out.row_mut(i);
        for j in 0..m {
            let sounding = cells.sounding[j];
            let class = cells.classes[j];
            if pitched && !sounding.is_nan() {
                row[j] = height_mismatch(height, sounding, t);
            } else if class >= 0 {
                row[j] = 1.0 - cells.relative[[i, class as usize]];
            }
        }
    }
    out
}

/// `pitch_mismatch(relative, has_window, pitched, heights, classes, sounding,
/// in_tune, other_note, octave_away, nothing) -> ndarray (attacks, notes)`.
///
/// Called by `pitch_evidence.mismatch` only; see `_mismatch_cells` there for
/// what each argument means.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn pitch_mismatch<'py>(
    py: Python<'py>,
    relative: PyReadonlyArray2<'py, f64>,
    has_window: PyReadonlyArray1<'py, bool>,
    pitched: PyReadonlyArray1<'py, bool>,
    heights: PyReadonlyArray1<'py, f64>,
    classes: PyReadonlyArray1<'py, i64>,
    sounding: PyReadonlyArray1<'py, f64>,
    in_tune: f64,
    other_note: f64,
    octave_away: f64,
    nothing: f64,
) -> PyResult<Bound<'py, PyArray2<f64>>> {
    let cells = Cells {
        relative: relative.as_array(),
        has_window: has_window.as_array(),
        pitched: pitched.as_array(),
        heights: heights.as_array(),
        classes: classes.as_array(),
        sounding: sounding.as_array(),
    };
    let n = cells.has_window.len();
    if cells.pitched.len() != n || cells.heights.len() != n || cells.relative.nrows() != n {
        return Err(PyValueError::new_err(
            "relative, has_window, pitched and heights need one entry per attack",
        ));
    }
    if cells.sounding.len() != cells.classes.len() {
        return Err(PyValueError::new_err(
            "classes and sounding need one entry per note",
        ));
    }
    let width = cells.relative.ncols() as i64;
    if let Some(bad) = cells.classes.iter().find(|&&c| c < -1 || c >= width) {
        return Err(PyValueError::new_err(format!(
            "pitch class {bad} is outside the {width} columns of relative"
        )));
    }
    let t = Thresholds {
        in_tune,
        other_note,
        octave_away,
        nothing,
    };
    Ok(fill(&cells, t).into_pyarray(py))
}

#[pymodule]
fn intempo_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(pitch_mismatch, m)?)?;
    Ok(())
}
