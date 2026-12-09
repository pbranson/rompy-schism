"""Nodal corrections in ``bctides.in`` (issue #34).

SCHISM forces a tidal boundary node with

    ff * amp * cos(omega * t + face - phase)

where ``ff``, ``face`` are the constituent's nodal factor and argument in the
``nbfr`` block and ``amp``, ``phase`` the node's harmonic constants. The tests
rebuild that series from the file and compare it with pyTMD's own prediction
(``pyTMD.predict.time_series``) for the same harmonic constants, so the nodal
factor f, the nodal phase u, the angle and the frequency are all checked at
once, against pyTMD's conventions for each kind of tide model.
"""

from datetime import datetime, timedelta, timezone
from itertools import pairwise
from pathlib import Path

import numpy as np
import pytest
import pyTMD.constituents
import pyTMD.io  # registers the ``tmd`` xarray accessor
import timescale
import xarray as xr
from pyTMD.predict.ocean_load import time_series

from rompy_schism.bctides import Bctides
from rompy_schism.boundary_core import TidalDataset

TIDES_DIR = Path(__file__).resolve().parents[1] / "test_data" / "tides"
CONSTITUENTS = ["m2", "s2", "n2", "k2", "k1", "o1", "p1", "q1", "mf", "mm", "m4"]
OTIS_TYPE = ("OTIS", "ATLAS", "TMD3", "netcdf")


class _Grid:
    """Open boundaries of 4 and 3 nodes, unless other sizes are given."""

    def __init__(self, sizes=(4, 3)):
        self.np = self.ne = 7
        self.nob = len(sizes)
        self.nobn = np.array(sizes, dtype=np.int32)
        ends = np.cumsum((0, *sizes))
        self.iobn = [np.arange(a, b) for a, b in pairwise(ends)]
        self.x = np.linspace(145.0, 146.0, 7)
        self.y = np.linspace(-16.0, -15.0, 7)


def _harmonics(npts, ncons, ncols, seed):
    """Amplitude and phase columns that differ by node and constituent."""
    rng = np.random.default_rng(seed)
    arr = np.empty((npts, ncons, ncols))
    for col in range(0, ncols, 2):
        arr[..., col] = rng.uniform(0.05, 1.0, (npts, ncons))
        arr[..., col + 1] = rng.uniform(0.0, 360.0, (npts, ncons))
    return arr


def _bctides(
    start,
    *,
    model="FES2014",
    nodal=True,
    potential=False,
    mdt=None,
    constituents=CONSTITUENTS,
    flags=None,
    tidal_database=None,
    sizes=(4, 3),
):
    grid = _Grid(sizes)
    bc = Bctides(
        hgrid=grid,
        flags=flags or [[3, 3, 0, 0], [3, 0, 0, 0]],
        constituents=list(constituents),
        tidal_database=tidal_database,
        tidal_model=model,
        nodal_corrections=nodal,
        tidal_potential=potential,
        mdt=mdt,
    )
    bc._start_time = start
    bc._rnday = 2.0
    harmonics = {}

    def interpolate(lons, lats, tnames, data_type):
        ncols = 2 if data_type == "h" else 4
        seed = 1 if data_type == "h" else 2
        harmonics[data_type] = _harmonics(len(lons), len(tnames), ncols, seed)
        return harmonics[data_type].copy()

    bc._interpolate_tidal_data = interpolate
    bc.harmonics = harmonics
    return bc


def _parse(path, ncons, nodes=(4, 3), potential=False):
    """Read the parts of ``bctides.in`` these tests write."""
    lines = [line.split("!")[0].strip() for line in Path(path).read_text().splitlines()]
    out = {"header": Path(path).read_text().splitlines()[0]}
    i = 1
    ntip = int(lines[i].split()[0])
    i += 1
    out["potential"] = {}
    for _ in range(ntip):
        name = lines[i]
        species, amp, freq, ff, tear = lines[i + 1].split()
        out["potential"][name] = (
            int(species),
            float(amp),
            float(freq),
            float(ff),
            float(tear),
        )
        i += 2
    nbfr = int(lines[i])
    i += 1
    out["nbfr"] = {}
    for _ in range(nbfr):
        name = lines[i]
        out["nbfr"][name] = tuple(float(v) for v in lines[i + 1].split())
        i += 2
    nope = int(lines[i])
    i += 1
    out["elev"], out["vel"] = [], []
    for nnodes in nodes[:nope]:
        flags = [int(v) for v in lines[i].split()[1:5]]
        i += 1
        elev, vel = {}, {}
        if flags[0] == 3:
            for _ in range(nbfr):
                name = lines[i]
                rows = [
                    [float(v) for v in lines[i + 1 + k].split()] for k in range(nnodes)
                ]
                elev[name] = np.array(rows)
                i += 1 + nnodes
        if flags[1] == 3:
            for _ in range(nbfr):
                name = lines[i]
                rows = [
                    [float(v) for v in lines[i + 1 + k].split()] for k in range(nnodes)
                ]
                vel[name] = np.array(rows)
                i += 1 + nnodes
        out["elev"].append(elev)
        out["vel"].append(vel)
    return out


def _times(start, hours=48):
    start = np.datetime64(start.replace(tzinfo=None), "ns")
    return start + np.arange(0, hours + 1, 3) * np.timedelta64(1, "h")


def _schism_series(parsed, boundary, seconds):
    """Elevation as SCHISM computes it from the file, for each node."""
    total = 0.0
    for name, rows in parsed["elev"][boundary].items():
        freq, ff, face = parsed["nbfr"][name]
        arg = freq * seconds[None, :] + np.radians(face) - np.radians(rows[:, 1:2])
        total = total + ff * rows[:, 0:1] * np.cos(arg)
    return total


def _pytmd_series(amp, pha, times, corrections):
    """pyTMD's prediction for these harmonic constants, as pyTMD.compute does.

    f, u and the angle are evaluated at each time, with pyTMD's convention
    for the scheme (the TMD table and 1992 phases for OTIS-type models).
    """
    ds = xr.Dataset(
        {
            c: (("node",), amp[:, i] * np.exp(-1j * np.radians(pha[:, i])))
            for i, c in enumerate(CONSTITUENTS)
        }
    )
    ts = timescale.time.Timescale().from_datetime(times)
    deltat = np.zeros_like(ts.tt_ut1) if corrections in OTIS_TYPE else ts.tt_ut1
    predicted = time_series(ts.tide, ds, deltat=deltat, corrections=corrections)
    return predicted.transpose("node", "time").values


SCHEMES = [
    ("FES2014", "FES"),
    ("EOT20", "FES"),
    ("GOT4.10", "perth3"),
    ("GOT4.10_nc", "GOT"),
    ("TPXO10-atlas-v2-nc", "ATLAS"),
    ("CATS2008", "OTIS"),
]
STARTS = [datetime(2018, 1, 1), datetime(2027, 6, 1, 6, 30)]


@pytest.mark.parametrize("model,corrections", SCHEMES)
@pytest.mark.parametrize("start", STARTS, ids=lambda d: d.strftime("%Y%m%d%H%M"))
def test_boundary_elevation_matches_pytmd(tmp_path, model, corrections, start):
    """The elevation SCHISM builds from bctides.in is pyTMD's prediction."""
    bc = _bctides(start, model=model)
    assert bc._nodal_corrections_type() == corrections
    bc.write_bctides(tmp_path / "bctides.in")
    parsed = _parse(tmp_path / "bctides.in", len(CONSTITUENTS))

    times = _times(start)
    seconds = (times - times[0]) / np.timedelta64(1, "s")
    schism = _schism_series(parsed, 0, seconds.astype(float))
    h = bc.harmonics["h"][:4]
    reference = _pytmd_series(h[..., 0], h[..., 1], times, corrections)
    # SCHISM holds f and u at their start values for the whole run; within
    # two days their drift is the only difference
    assert np.max(np.abs(schism - reference)) < 3e-4 * h[..., 0].sum(axis=1).max()


def test_node_phases_are_the_tide_models(tmp_path):
    """The nodal phase is in the argument only, never added to node phases."""
    bc = _bctides(datetime(2018, 1, 1))
    bc.write_bctides(tmp_path / "bctides.in")
    parsed = _parse(tmp_path / "bctides.in", len(CONSTITUENTS))
    h, uv = bc.harmonics["h"], bc.harmonics["uv"]
    for i, name in enumerate(CONSTITUENTS):
        rows = np.vstack([parsed["elev"][0][name], parsed["elev"][1][name]])
        np.testing.assert_allclose(rows[:, 0], h[:, i, 0], atol=1e-6)
        np.testing.assert_allclose(rows[:, 1], h[:, i, 1] % 360.0, atol=1e-6)
        vel = parsed["vel"][0][name]
        np.testing.assert_allclose(vel[:, [0, 2]], uv[:, i, [0, 2]], atol=1e-6)
        np.testing.assert_allclose(vel[:, [1, 3]], uv[:, i, [1, 3]] % 360.0, atol=1e-6)


def test_nodal_correction_is_in_the_argument(tmp_path):
    """With corrections the nbfr line has f and V0 + u; without, 1 and V0."""
    start = datetime(2018, 1, 1)
    ts = timescale.time.Timescale().from_datetime(
        np.atleast_1d(np.datetime64(start, "ns"))
    )
    pu, pf, G = pyTMD.constituents.arguments(
        ts.MJD, CONSTITUENTS, deltat=ts.tt_ut1, corrections="FES"
    )
    u = np.degrees(np.ravel(pu))
    for nodal in (True, False):
        bc = _bctides(start, nodal=nodal)
        bc.write_bctides(tmp_path / "bctides.in")
        parsed = _parse(tmp_path / "bctides.in", len(CONSTITUENTS))
        for i, name in enumerate(CONSTITUENTS):
            _, ff, face = parsed["nbfr"][name]
            want_f = np.ravel(pf)[i] if nodal else 1.0
            want = np.ravel(G)[i] + (u[i] if nodal else 0.0)
            assert ff == pytest.approx(want_f, abs=1e-5)
            assert ((face - want + 180.0) % 360.0) - 180.0 == pytest.approx(
                0.0, abs=1e-4
            )


@pytest.mark.parametrize("nodal", [True, False])
def test_otis_models_use_the_tmd_convention(tmp_path, nodal):
    """OTIS-type models: the TMD frequency table and 1992 phases, as OTPS."""
    start = datetime(2027, 6, 1, 6, 30)
    bc = _bctides(start, model="TPXO10-atlas-v2-nc", nodal=nodal)
    bc.write_bctides(tmp_path / "bctides.in")
    parsed = _parse(tmp_path / "bctides.in", len(CONSTITUENTS))
    ts = timescale.time.Timescale().from_datetime(
        np.atleast_1d(np.datetime64(start, "ns"))
    )
    pu, pf, _ = pyTMD.constituents.arguments(
        ts.MJD, CONSTITUENTS, deltat=0.0, corrections="ATLAS"
    )
    _, phase0, omega, _, _ = pyTMD.constituents._constituent_parameters(CONSTITUENTS)
    angle = np.degrees(86400.0 * omega * ts.tide[0] + phase0)
    if nodal:
        angle = angle + np.degrees(np.ravel(pu))
    for i, name in enumerate(CONSTITUENTS):
        freq, ff, face = parsed["nbfr"][name]
        assert freq == pytest.approx(omega[i], rel=1e-9)
        assert ff == pytest.approx(np.ravel(pf)[i] if nodal else 1.0, abs=1e-5)
        diff = ((face - angle[i] + 180.0) % 360.0) - 180.0
        assert diff == pytest.approx(0.0, abs=1e-4)


def test_tidal_potential_has_the_same_factors(tmp_path):
    """The tidal potential lines carry the constituent's f and argument."""
    bc = _bctides(datetime(2018, 1, 1), potential=True)
    bc.write_bctides(tmp_path / "bctides.in")
    parsed = _parse(tmp_path / "bctides.in", len(CONSTITUENTS))
    # M4 is species 4, which SCHISM's potential does not take
    assert set(parsed["potential"]) == set(CONSTITUENTS) - {"m4"}
    for name, (species, amp, freq, ff, tear) in parsed["potential"].items():
        _, nbfr_f, face = parsed["nbfr"][name]
        assert species in (0, 1, 2)
        assert ff == pytest.approx(nbfr_f, abs=1e-5)
        assert tear == pytest.approx(face, abs=1e-4)


def test_writing_twice_gives_the_same_file(tmp_path):
    for nodal in (True, False):
        bc = _bctides(datetime(2018, 1, 1), nodal=nodal, potential=True)
        bc.write_bctides(tmp_path / "a.in")
        bc.write_bctides(tmp_path / "b.in")
        assert (tmp_path / "a.in").read_text() == (tmp_path / "b.in").read_text()


def test_changed_start_is_not_served_stale_factors(tmp_path):
    bc = _bctides(datetime(2018, 1, 1))
    bc.write_bctides(tmp_path / "a.in")
    bc._start_time = datetime(2027, 6, 1)
    bc.write_bctides(tmp_path / "b.in")
    fresh = _bctides(datetime(2027, 6, 1))
    fresh.write_bctides(tmp_path / "c.in")
    a = _parse(tmp_path / "a.in", len(CONSTITUENTS))["nbfr"]
    b = _parse(tmp_path / "b.in", len(CONSTITUENTS))["nbfr"]
    c = _parse(tmp_path / "c.in", len(CONSTITUENTS))["nbfr"]
    assert b == c
    assert a != b


@pytest.mark.parametrize(
    "start",
    [
        [2027, 6, 1, 6],
        datetime(2027, 6, 1, 6),
        datetime(2027, 6, 1, 16, tzinfo=timezone(timedelta(hours=10))),
    ],
    ids=["list", "naive", "aware"],
)
def test_start_time_forms(tmp_path, start):
    """A list, a naive UTC datetime and an aware datetime are the same start."""
    bc = _bctides(start)
    bc.write_bctides(tmp_path / "bctides.in")
    parsed = _parse(tmp_path / "bctides.in", len(CONSTITUENTS))
    assert parsed["header"] == "!06/01/2027 06:00:00 UTC"
    ref = _bctides(datetime(2027, 6, 1, 6))
    ref.write_bctides(tmp_path / "ref.in")
    assert parsed["nbfr"] == _parse(tmp_path / "ref.in", len(CONSTITUENTS))["nbfr"]


def test_header_has_minutes(tmp_path):
    bc = _bctides(datetime(2027, 6, 1, 6, 30))
    bc.write_bctides(tmp_path / "bctides.in")
    header = (tmp_path / "bctides.in").read_text().splitlines()[0]
    assert header == "!06/01/2027 06:30:00 UTC"


@pytest.mark.parametrize("mdt", [0, 0.25, np.float32(0.5)])
def test_mdt_number(tmp_path, mdt):
    """Any real number is a constant z0 at every node."""
    bc = _bctides(datetime(2018, 1, 1), mdt=mdt, constituents=["m2"])
    bc.write_bctides(tmp_path / "bctides.in")
    lines = (tmp_path / "bctides.in").read_text().splitlines()
    start = lines.index("z0", lines.index("2 !nope"))
    assert lines[start + 1 : start + 5] == [f"{float(mdt):.6f} 0.0"] * 4
    assert lines[start + 5] == "m2"


def test_mdt_of_another_type_is_an_error(tmp_path):
    """An unusable mdt raises instead of writing a z0 block with no values."""
    bc = _bctides(datetime(2018, 1, 1), mdt="0.25", constituents=["m2"])
    out = tmp_path / "bctides.in"
    with pytest.raises(TypeError, match="mdt must be"):
        bc.write_bctides(out)
    assert not out.exists()
    assert list(tmp_path.iterdir()) == []


def test_nodal_scheme_from_database_beside_tide_files():
    """A model listed only in tidal_database/database.json is found."""
    bc = _bctides(datetime(2018, 1, 1), model="OCEANUM-atlas", tidal_database=TIDES_DIR)
    assert bc._nodal_corrections_type() == "ATLAS"


def test_unknown_tide_model_is_an_error():
    bc = _bctides(datetime(2018, 1, 1), model="NO-SUCH-MODEL")
    with pytest.raises(ValueError, match="NO-SUCH-MODEL"):
        bc._get_tidal_factors()


def test_tidal_dataset_applies_nodal_corrections_by_default():
    assert TidalDataset().nodal_corrections is True
    assert TidalDataset().get(grid=None)["nodal_corrections"] is True


def test_otis_constituents_missing_from_the_tmd_table(tmp_path):
    """S1 (TPXO has it) gets its real frequency and equilibrium argument.

    The TMD table has no frequency for S1, so pyTMD's OTIS-type prediction
    holds it still; bctides.in must not force it as a constant.
    """
    start = datetime(2018, 1, 1)
    bc = _bctides(start, model="TPXO10-atlas-v2-nc", constituents=["m2", "s1"])
    bc.write_bctides(tmp_path / "bctides.in")
    parsed = _parse(tmp_path / "bctides.in", 2)
    ts = timescale.time.Timescale().from_datetime(
        np.atleast_1d(np.datetime64(start, "ns"))
    )
    pu, pf, G = pyTMD.constituents.arguments(
        ts.MJD, ["m2", "s1"], deltat=0.0, corrections="ATLAS"
    )
    freq, ff, face = parsed["nbfr"]["s1"]
    want_freq = np.ravel(pyTMD.constituents.frequency(["s1"], corrections="ATLAS"))[0]
    assert freq == pytest.approx(want_freq, rel=1e-6)
    assert freq == pytest.approx(2 * np.pi / 86400.0, rel=1e-6)
    want = np.ravel(G)[1] + np.degrees(np.ravel(pu)[1])
    assert ((face - want + 180.0) % 360.0) - 180.0 == pytest.approx(0.0, abs=1e-4)
    assert ff == pytest.approx(np.ravel(pf)[1], abs=1e-5)
    # M2 keeps the TMD table frequency
    omega = pyTMD.constituents._constituent_parameters(["m2"])[2]
    assert parsed["nbfr"]["m2"][0] == pytest.approx(np.ravel(omega)[0], rel=1e-9)


def test_unlisted_model_without_tidal_boundaries(tmp_path):
    """Only the tidal potential: an unlisted model warns and still writes."""
    bc = _bctides(
        datetime(2018, 1, 1),
        model="MY-REGIONAL",
        potential=True,
        flags=[[4, 0, 0, 0], [4, 0, 0, 0]],
        constituents=["m2", "k1"],
    )
    bc.write_bctides(tmp_path / "bctides.in")
    parsed = _parse(tmp_path / "bctides.in", 2)
    assert set(parsed["nbfr"]) == {"m2", "k1"}
    assert set(parsed["potential"]) == {"m2", "k1"}
    assert bc._nodal_corrections_type() == "OTIS"


def test_start_time_list_of_numpy_integers(tmp_path):
    bc = _bctides(list(np.array([2027, 6, 1, 6])))
    bc.write_bctides(tmp_path / "bctides.in")
    header = (tmp_path / "bctides.in").read_text().splitlines()[0]
    assert header == "!06/01/2027 06:00:00 UTC"


def test_boundary_of_one_node(tmp_path):
    """A one-node tidal boundary is written (squeeze made it 1-D)."""
    bc = _bctides(datetime(2018, 1, 1), sizes=(1, 3), constituents=["m2", "s2"])
    bc.write_bctides(tmp_path / "bctides.in")
    parsed = _parse(tmp_path / "bctides.in", 2, nodes=(1, 3))
    assert parsed["elev"][0]["m2"].shape == (1, 2)
    assert parsed["vel"][0]["m2"].shape == (1, 4)
    assert parsed["elev"][1]["s2"].shape == (3, 2)


def _mdt_dataset(variables=("mdt",)):
    """A DataBoundary selection: points along ``site`` with x and y."""
    grid = _Grid()
    values = np.arange(7, dtype=float) / 10.0
    return xr.Dataset(
        {name: ("site", values + i) for i, name in enumerate(variables)},
        coords={"x": ("site", grid.x), "y": ("site", grid.y)},
    )


def _tidal_dataset_mdt(monkeypatch, selection, variables=()):
    """The MDT TidalDataset.get hands to Bctides for a DataBoundary."""
    from rompy.core.boundary import DataBoundary
    from rompy.core.source import SourceFile

    monkeypatch.setattr(DataBoundary, "_sel_boundary", lambda self, grid: selection)
    boundary = DataBoundary(
        id="mdt", source=SourceFile(uri="mdt.nc"), variables=list(variables)
    )
    tides = TidalDataset(mean_dynamic_topography=boundary)
    return tides.get(grid=None)["mean_dynamic_topography"]


@pytest.mark.parametrize("variables", [(), ("mdt",)])
def test_mdt_from_a_data_boundary(tmp_path, monkeypatch, variables):
    """TidalDataset passes the topography as a DataArray; it is written."""
    mdt = _tidal_dataset_mdt(monkeypatch, _mdt_dataset(), variables)
    assert isinstance(mdt, xr.DataArray)
    bc = _bctides(datetime(2018, 1, 1), mdt=mdt, constituents=["m2"])
    bc.write_bctides(tmp_path / "bctides.in")
    lines = (tmp_path / "bctides.in").read_text().splitlines()
    start = lines.index("z0", lines.index("2 !nope"))
    assert lines[start + 1 : start + 5] == [f"{v / 10:.6f} 0.0" for v in range(4)]


def test_mdt_from_a_geotiff_band(tmp_path, monkeypatch):
    """A GeoTIFF opens as band_data with a length-1 band dimension."""
    selection = _mdt_dataset().rename({"mdt": "band_data"})
    selection = selection.expand_dims(band=[1])
    mdt = _tidal_dataset_mdt(monkeypatch, selection)
    assert mdt.dims == ("site",)
    bc = _bctides(datetime(2018, 1, 1), mdt=mdt, constituents=["m2"])
    bc.write_bctides(tmp_path / "bctides.in")
    lines = (tmp_path / "bctides.in").read_text().splitlines()
    start = lines.index("z0", lines.index("2 !nope"))
    assert lines[start + 1 : start + 5] == [f"{v / 10:.6f} 0.0" for v in range(4)]


def test_mdt_data_boundary_needs_one_variable(monkeypatch):
    with pytest.raises(ValueError, match="none is named") as err:
        _tidal_dataset_mdt(monkeypatch, _mdt_dataset(("mdt", "other")))
    assert "variables: [mdt]" in str(err.value)
    assert "variables=['mdt']" in str(err.value)
    with pytest.raises(ValueError, match="its variables lists 2"):
        _tidal_dataset_mdt(
            monkeypatch, _mdt_dataset(("mdt", "other")), variables=["mdt", "other"]
        )
    picked = _tidal_dataset_mdt(
        monkeypatch, _mdt_dataset(("mdt", "other")), variables=["other"]
    )
    assert picked.name == "other"


def test_mdt_dataset_passed_to_bctides_is_an_error(tmp_path):
    bc = _bctides(datetime(2018, 1, 1), mdt=_mdt_dataset(), constituents=["m2"])
    with pytest.raises(TypeError, match="number or an xarray DataArray"):
        bc.write_bctides(tmp_path / "bctides.in")
