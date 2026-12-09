"""One-shot FES interp: all tidal opens in one pyTMD crop, not per-boundary."""

from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np
import pytest

from rompy_schism.bctides import Bctides
from rompy_schism.boundary_core import TidalDataset


class _MockGrid:
    def __init__(self):
        self.ne = 20
        self.np = 20
        self.nob = 3
        self.nobn = np.array([4, 5, 3], dtype=np.int32)
        self.iobn = [
            np.arange(0, 4, dtype=np.int32),
            np.arange(4, 9, dtype=np.int32),
            np.arange(9, 12, dtype=np.int32),
        ]
        self.x = np.linspace(145.0, 146.0, 20)
        self.y = np.linspace(-16.0, -15.0, 20)


def test_write_bctides_interpolates_once_per_group():
    grid = _MockGrid()
    bctides = Bctides(
        hgrid=grid,
        flags=[[3, 3, 0, 0], [3, 3, 0, 0], [3, 3, 0, 0]],
        constituents=["M2", "S2"],
        tidal_database="/unused",
        tidal_model="FES2022",
        nodal_corrections=False,
        tidal_potential=False,
    )
    bctides._start_time = datetime(2023, 1, 1)
    bctides._rnday = 2.0
    bctides.ethconst = {}
    bctides.vthconst = {}

    calls = []

    def mock_interpolate(lons, lats, tnames, data_type):
        calls.append((data_type, int(np.size(lons))))
        n = len(np.atleast_1d(lons))
        ncons = len(tnames)
        if data_type == "h":
            arr = np.zeros((n, ncons, 2))
            arr[..., 0] = 0.5
            arr[..., 1] = 45.0
            return arr
        arr = np.zeros((n, ncons, 4))
        arr[..., 0] = 0.1
        arr[..., 1] = 30.0
        arr[..., 2] = 0.1
        arr[..., 3] = 60.0
        return arr

    bctides._interpolate_tidal_data = mock_interpolate

    with NamedTemporaryFile(delete=False) as tmp:
        path = Path(tmp.name)
    try:
        bctides.write_bctides(path)
    finally:
        path.unlink(missing_ok=True)

    kinds = [c[0] for c in calls]
    assert kinds.count("h") == 1, calls
    assert kinds.count("uv") == 1, calls
    assert calls[0][1] == 12
    assert calls[1][1] == 12


@pytest.mark.parametrize("nodal_corrections", [True, False])
def test_nodal_corrections_in_equilibrium_argument_only(tmp_path, nodal_corrections):
    grid = _MockGrid()
    grid.nob = 1
    grid.nobn = np.array([2])
    grid.iobn = [np.arange(2)]
    bctides = Bctides(
        hgrid=grid,
        flags=[[3, 3, 0, 0]],
        constituents=["M2"],
        tidal_database="/unused",
        tidal_model="FES2022",
        nodal_corrections=nodal_corrections,
        tidal_potential=True,
    )
    bctides._start_time = datetime(2023, 1, 1)
    bctides._rnday = 2.0
    bctides.ethconst = {}
    bctides.vthconst = {}

    # Synthetic astronomical factors exercise nonzero u and phase wrapping.
    # write_bctides recomputes the factors on every write, so supply them
    # in place of the pyTMD calculation.
    def synthetic_factors():
        bctides.amp = [0.24]
        bctides.freq = [0.00014]
        bctides.species = [2]
        bctides.nodal_factor = [0.95]
        bctides.earth_equil_arg = np.array([355.0])
        bctides.nodal_phase_correction = [12.0]

    bctides._get_tidal_factors = synthetic_factors
    elevation = np.array([[[0.5, -15.0]], [[0.6, 45.0]]])
    velocity = np.array([[[0.1, 370.0, 0.2, -30.0]], [[0.3, 60.0, 0.4, 90.0]]])
    bctides._interpolate_tidal_data = lambda lons, lats, tnames, data_type: (
        elevation if data_type == "h" else velocity
    )

    path = tmp_path / "bctides.in"
    bctides.write_bctides(path)
    text = path.read_text()
    lines = [line.split("!")[0].strip() for line in text.splitlines()]
    expected = [0.95, 7.0] if nodal_corrections else [1.0, 355.0]
    # Both the potential and frequency blocks use the same astronomical factors.
    np.testing.assert_allclose([float(v) for v in lines[3].split()][-2:], expected)
    np.testing.assert_allclose([float(v) for v in lines[6].split()][-2:], expected)
    np.testing.assert_allclose(
        [[float(v) for v in line.split()] for line in lines[10:12]],
        [[0.5, 345.0], [0.6, 45.0]],
    )
    np.testing.assert_allclose(
        [[float(v) for v in line.split()] for line in lines[13:15]],
        [[0.1, 10.0, 0.2, 330.0], [0.3, 60.0, 0.4, 90.0]],
    )
    # A second write must not accumulate corrections or modify atlas data.
    bctides.write_bctides(path)
    assert path.read_text() == text
    assert elevation[0, 0, 1] == -15.0
    assert velocity[0, 0, 1] == 370.0
    assert velocity[0, 0, 3] == -30.0


def test_tidal_dataset_nodal_corrections_default():
    assert TidalDataset().nodal_corrections is True
    assert TidalDataset(nodal_corrections=False).nodal_corrections is False
