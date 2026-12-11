"""sflux atmospheric forcing."""

import re

import numpy as np
import pandas as pd
import pytest
import xarray as xr
from pydantic import ValidationError
from rompy.core.source import SourceFile
from rompy.core.time import TimeRange
from rompy.core.types import DatasetCoords

from rompy_schism.data import SCHISMDataSflux, SfluxAir, SfluxPrc, SfluxRad

COORDS = DatasetCoords(t="time", x="longitude", y="latitude")
FILTER = {"sort": {"coords": ["latitude"]}}


def era5_air(test_files_dir, **kwargs) -> SfluxAir:
    return SfluxAir(
        source=SourceFile(uri=str(test_files_dir / "era5.nc")),
        coords=COORDS,
        filter=FILTER,
        uwind_name="u10",
        vwind_name="v10",
        **kwargs,
    )


def test_missing_air_variables_are_a_standard_atmosphere(test_files_dir):
    ds = era5_air(test_files_dir).ds
    assert np.all(ds.prmsl == 101325.0)
    assert np.all(ds.stmp == 288.15)
    assert np.all(ds.spfh == 0.01)
    assert ds.prmsl.shape == ds.u10.shape


def test_forcing_period_is_padded_once_for_all_variables(
    test_files_dir, grid2d, tmp_path, monkeypatch
):
    periods = []
    monkeypatch.setattr(
        SfluxAir, "get", lambda self, destdir, grid, time: periods.append(time)
    )
    sflux = SCHISMDataSflux(
        air_1=era5_air(test_files_dir, relative_weight=0.5),
        air_2=era5_air(test_files_dir, relative_weight=0.5),
    )
    period = TimeRange(start="2023-01-02T00", end="2023-01-03T00", interval="1h")
    sflux.get(tmp_path, grid2d, period)
    padded = TimeRange(start="2023-01-01T00", end="2023-01-04T00", interval="1h")
    assert periods == [padded, padded]


def test_relative_weights_are_checked_for_every_kind():
    # Optional sources still contribute their configured weight.
    rad = SfluxRad(
        source=SourceFile(uri="rad.nc"),
        dlwrf_name="strd",
        relative_weight=0.5,
        fail_if_missing=False,
    )
    with pytest.raises(ValidationError, match="Relative weights for rad"):
        SCHISMDataSflux(rad_1=rad)


def test_required_sources_contribute_to_relative_weights():
    required = SfluxRad(
        source=SourceFile(uri="rad-required.nc"),
        dlwrf_name="strd",
        relative_weight=0.5,
        fail_if_missing=True,
    )
    with pytest.raises(ValidationError, match="Relative weights for rad"):
        SCHISMDataSflux(rad_1=required)

    optional = SfluxRad(
        source=SourceFile(uri="rad-optional.nc"),
        dlwrf_name="strd",
        relative_weight=0.5,
        fail_if_missing=False,
    )
    SCHISMDataSflux(rad_1=required, rad_2=optional)


def test_precipitation_data_type():
    assert SfluxPrc(source=SourceFile(uri="prc.nc"), prate_name="tp").data_type == (
        "sflux_prc"
    )


def hourly_source(path, x, y, coords_attr=None, **encoding) -> str:
    """Write a 3 x 4 source with 5 hourly records starting at 18:00."""
    times = pd.date_range("2017-09-30T18:00", periods=5, freq="h")
    wind = np.arange(5 * 3 * 4, dtype="float64").reshape(5, 3, 4)
    attrs = {"coordinates": coords_attr} if coords_attr else {}
    ds = xr.Dataset(
        {
            "u10": (("time", "latitude", "longitude"), wind, attrs),
            "v10": (("time", "latitude", "longitude"), -wind, attrs),
        },
        coords={"time": times},
    )
    for name, value in (("x", x), ("y", y)):
        if value is not None:
            ds[name] = value
    ds.time.encoding.update(encoding)
    ds.to_netcdf(path)
    return str(path)


def write_air(tmp_path, source, coords) -> xr.Dataset:
    air = SfluxAir(
        source=SourceFile(uri=source), coords=coords, uwind_name="u10", vwind_name="v10"
    )
    air.id = "air_1"
    return xr.open_dataset(air.get(tmp_path), decode_times=False)


@pytest.mark.parametrize(
    "encoding",
    [{}, {"units": "hours since 1990-01-01", "dtype": "int64"}],
    ids=["float-time", "int-time"],
)
def test_time_is_float_days_since_midnight_of_the_first_day(tmp_path, encoding):
    # SCHISM reads time as days from the base_date day and ignores its hour
    # (sflux_9c.F90, get_file_times).
    x = ("longitude", np.array([150.0, 150.1, 150.2, 150.3]))
    y = ("latitude", np.array([-20.0, -19.9, -19.8]))
    source = hourly_source(tmp_path / "src.nc", None, None, **encoding)
    source = xr.open_dataset(source).assign_coords(longitude=x, latitude=y)
    source.to_netcdf(tmp_path / "src1d.nc")
    raw = write_air(tmp_path, str(tmp_path / "src1d.nc"), COORDS)
    assert raw.time.dtype == np.float64
    assert re.fullmatch(r"days since 2017-09-30( 00:00:00)?", raw.time.attrs["units"])
    assert list(raw.time.attrs["base_date"]) == [2017, 9, 30, 0]
    assert "_FillValue" not in raw.time.attrs
    np.testing.assert_allclose(
        raw.time.values, 0.75 + np.arange(5) / 24, rtol=0, atol=1e-12
    )


def test_two_dimensional_coordinate_variables_are_the_lon_lat(tmp_path):
    # A curvilinear grid: x and y vary along both dims. The comma-separated
    # coordinates attribute (as in BARRA-R2 files) leaves x as a data variable.
    j, i = np.meshgrid(np.arange(3.0), np.arange(4.0), indexing="ij")
    lon = 150.0 + 0.1 * i + 0.02 * j
    lat = -20.0 + 0.1 * j - 0.01 * i
    source = hourly_source(
        tmp_path / "src.nc",
        (("latitude", "longitude"), lon),
        (("latitude", "longitude"), lat),
        coords_attr="time, x, y",
    )
    raw = write_air(tmp_path, source, DatasetCoords(t="time", x="x", y="y"))
    assert raw.lon.dims == ("ny_grid", "nx_grid")
    np.testing.assert_array_equal(raw.lon.values, lon)
    np.testing.assert_array_equal(raw.lat.values, lat)
    assert raw.u10.dims == ("time", "ny_grid", "nx_grid")
    assert "x" not in raw.variables and "y" not in raw.variables


def test_coordinate_variables_of_mixed_rank_are_an_error(tmp_path):
    source = hourly_source(
        tmp_path / "src.nc",
        ("longitude", np.arange(4.0)),
        (("latitude", "longitude"), np.zeros((3, 4))),
    )
    with pytest.raises(ValueError, match="both 1D or both 2D"):
        write_air(tmp_path, source, DatasetCoords(t="time", x="x", y="y"))
