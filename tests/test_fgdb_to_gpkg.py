import json
import os
import sqlite3
import tempfile
import warnings
import zipfile
from contextlib import closing
from importlib import import_module
from typing import Literal

import geodatasets
import geopandas as gpd
import pandas as pd
import pyogrio
import pytest
from shapely.geometry import box
from shapely.geometry.multipolygon import MultiPolygon
from shapely.geometry.polygon import Polygon

from fgdb_to_gpkg import (
    convert_layer,
    fgdb_to_gpkg,
    get_layer_lists,
    inspect_fgdb,
    main,
    remove_gpkg_if_overwrite,
    resolve_clip,
    select_layers,
)


# Function to get and extract the naturalearth land dataset from geodatasets
@pytest.fixture
def naturalearth_land() -> gpd.GeoDataFrame:
    dataset_path = geodatasets.get_path("naturalearth land")
    with tempfile.TemporaryDirectory() as temp_dir:
        with zipfile.ZipFile(dataset_path, "r") as zfile:
            zfile.extractall(temp_dir)
        shapefile_path = os.path.join(temp_dir, "ne_110m_land.shp")
        return gpd.read_file(shapefile_path)


# Setup fixture
@pytest.fixture
def setup_fgdb_gpkg(naturalearth_land) -> tuple[str, str, list[str]]:
    # Setup fixture for creating a temporary File GeoDatabase and GeoPackage
    with tempfile.TemporaryDirectory() as temp_dir:
        fgdb_path = os.path.join(temp_dir, "test.gdb")
        gpkg_path = os.path.join(temp_dir, "test.gpkg")
        layer = "layer1"
        layers = [layer, "layer2", "layer3"]

        # Create a GeoDataFrame
        gdf = naturalearth_land
        gdf["geometry"] = [
            MultiPolygon([feature]) if isinstance(feature, Polygon) else feature
            for feature in gdf["geometry"]
        ]

        # Write the GeoDataFrame to layers within File GeoDatabase
        for layer in layers:
            gdf["layer_name"] = layer
            gdf.to_file(fgdb_path, layer=layer, driver="OpenFileGDB")

        yield fgdb_path, gpkg_path, layers


def test_remove_gpkg_if_overwrite(setup_fgdb_gpkg: tuple[str, str, list[str]]):
    _, gpkg_path, _ = setup_fgdb_gpkg
    # Create a dummy file to simulate an existing GeoPackage
    with open(gpkg_path, "w") as f:
        f.write("dummy content")
    remove_gpkg_if_overwrite(gpkg_path, True)
    assert not os.path.exists(gpkg_path), "GeoPackage was removed as expected."


# Test for get_layer_lists function
def test_get_layer_lists(setup_fgdb_gpkg: tuple[str, str, list[str]]):
    fgdb_path, gpkg_path, layers = setup_fgdb_gpkg
    fc_list, _layer_list = get_layer_lists(fgdb_path, gpkg_path, False)
    # Check the returned lists as per your expectations
    assert set(fc_list) == set(layers)


# Test for convert_layer function
def test_convert_layer(setup_fgdb_gpkg: tuple[str, str, list[str]]):
    fgdb_path, gpkg_path, layers = setup_fgdb_gpkg
    for layer in layers:
        convert_layer(layer, fgdb_path, gpkg_path, False, [])
        # Read and check if the layer was added to the GeoPackage
        gdf = gpd.read_file(gpkg_path, layer=layer)
        assert not gdf.empty, f"Layer {layer} should not be empty after conversion."


def test_fgdb_to_gpkg(setup_fgdb_gpkg: tuple[str, str, Literal["test_fc"]]):
    # Test basic functionality of fgdb_to_gpkg
    fgdb_path, gpkg_path, layers = setup_fgdb_gpkg

    fgdb_to_gpkg(fgdb_path, gpkg_path)

    # Read and compare data from File GeoDatabase and GeoPackage
    for layer in layers:
        gdf_fgdb = gpd.read_file(fgdb_path, layer=layer)
        gdf_gpkg = gpd.read_file(gpkg_path, layer=layer)
        assert gdf_fgdb.equals(gdf_gpkg)


def test_fgdb_to_gpkg_overwrite(setup_fgdb_gpkg: tuple[str, str, list[str]]):
    # Test the overwrite functionality of fgdb_to_gpkg for all layers
    fgdb_path, gpkg_path, layers = setup_fgdb_gpkg

    # Convert the File GeoDatabase to a GeoPackage (initial conversion)
    fgdb_to_gpkg(fgdb_path, gpkg_path, overwrite=True)

    for layer in layers:
        # Modify the original GeoDataFrame for this layer
        gdf_modified = gpd.read_file(fgdb_path, layer=layer)
        gdf_modified["new_column"] = "test"

        # Write the modified GeoDataFrame to File GeoDatabase
        gdf_modified.to_file(fgdb_path, layer=layer, driver="OpenFileGDB")

    # Convert the modified File GeoDatabase to GeoPackage with overwrite=False
    fgdb_to_gpkg(fgdb_path, gpkg_path, overwrite=False)
    for layer in layers:
        gdf_gpkg_no_overwrite = gpd.read_file(gpkg_path, layer=layer)
        assert "new_column" not in gdf_gpkg_no_overwrite.columns

    # Convert the modified File GeoDatabase to GeoPackage with overwrite=True
    fgdb_to_gpkg(fgdb_path, gpkg_path, overwrite=True)
    for layer in layers:
        gdf_gpkg_overwrite = gpd.read_file(gpkg_path, layer=layer)
        assert "new_column" in gdf_gpkg_overwrite.columns


def test_nonexistent_fgdb(setup_fgdb_gpkg: tuple[str, str, Literal["test_fc"]]):
    # Test that a file not found error is raised when a nonexistent fgdb is used
    _, gpkg_path, _ = setup_fgdb_gpkg
    nonexistent_fgdb_path = "nonexistent.fgdb"
    with pytest.raises(FileNotFoundError):
        fgdb_to_gpkg(nonexistent_fgdb_path, gpkg_path, overwrite=False)


def test_failed_overwrite_preserves_existing_geopackage(tmp_path):
    fgdb_path = tmp_path / "source.gdb"
    gpkg_path = tmp_path / "target.gpkg"
    parcels = gpd.GeoDataFrame(
        {"ACRES": [6.0]}, geometry=[box(0, 0, 1, 1)], crs="EPSG:4326"
    )
    roads = parcels.rename(columns={"ACRES": "LANES"})
    parcels.to_file(fgdb_path, layer="Parcels", driver="OpenFileGDB")
    roads.to_file(fgdb_path, layer="Roads", driver="OpenFileGDB")
    parcels.to_file(gpkg_path, layer="reviewed_assets", driver="GPKG")
    original = gpkg_path.read_bytes()

    with pytest.raises(ValueError, match="Invalid SQL query"):
        fgdb_to_gpkg(str(fgdb_path), str(gpkg_path), overwrite=True, where="ACRES > 5")

    assert gpkg_path.read_bytes() == original
    assert set(gpd.list_layers(gpkg_path)["name"]) == {"reviewed_assets"}
    assert not list(tmp_path.glob(".fgdb-to-gpkg-*"))


def test_overwrite_does_not_replace_geopackage_with_wal(tmp_path, mocker):
    fgdb_path = tmp_path / "source.gdb"
    gpkg_path = tmp_path / "target.gpkg"
    features = gpd.GeoDataFrame(geometry=[box(0, 0, 1, 1)], crs="EPSG:4326")
    features.to_file(fgdb_path, layer="incoming", driver="OpenFileGDB")
    features.to_file(gpkg_path, layer="current", driver="GPKG")

    with closing(sqlite3.connect(gpkg_path)) as conn:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        conn.execute("CREATE TABLE notes (text TEXT)")
        conn.execute("INSERT INTO notes VALUES ('reviewed')")
        conn.commit()
        assert gpkg_path.with_suffix(".gpkg-wal").exists()

        convert = mocker.spy(import_module("fgdb_to_gpkg.fgdb_to_gpkg"), "convert_layer")
        with pytest.raises(OSError) as exc:
            fgdb_to_gpkg(str(fgdb_path), str(gpkg_path), overwrite=True)

        convert.assert_not_called()
        assert "target.gpkg-wal" in str(exc.value)
        assert conn.execute("SELECT text FROM notes").fetchall() == [("reviewed",)]

    assert set(gpd.list_layers(gpkg_path)["name"]) == {"current", "notes"}


def test_overwrite_rechecks_journal_after_conversion(tmp_path, mocker):
    fgdb_path = tmp_path / "source.gdb"
    gpkg_path = tmp_path / "target.gpkg"
    features = gpd.GeoDataFrame(geometry=[box(0, 0, 1, 1)], crs="EPSG:4326")
    features.to_file(fgdb_path, layer="incoming", driver="OpenFileGDB")
    features.to_file(gpkg_path, layer="current", driver="GPKG")
    original = gpkg_path.read_bytes()

    def convert_and_create_journal(*args, **kwargs):
        convert_layer(*args, **kwargs)
        gpkg_path.with_suffix(".gpkg-journal").touch()

    module = import_module("fgdb_to_gpkg.fgdb_to_gpkg")
    mocker.patch.object(module, "convert_layer", convert_and_create_journal)
    with pytest.raises(OSError, match=r"target\.gpkg-journal"):
        fgdb_to_gpkg(str(fgdb_path), str(gpkg_path), overwrite=True)

    assert gpkg_path.read_bytes() == original
    assert not list(tmp_path.glob(".fgdb-to-gpkg-*"))


def test_layer_already_exists(setup_fgdb_gpkg: tuple[str, str, Literal["test_fc"]]):
    # Test the behavior when a layer already exists and overwrite is False
    fgdb_path, gpkg_path, _ = setup_fgdb_gpkg

    warnings.simplefilter("always")

    # First conversion to create the layer
    fgdb_to_gpkg(fgdb_path, gpkg_path, overwrite=True)

    # Try converting again with overwrite=False
    # This should raise a warning because the layers already exists
    with pytest.warns(UserWarning):
        fgdb_to_gpkg(fgdb_path, gpkg_path, overwrite=False)


def test_fgdb_to_gpkg_missing_inputs():
    # Test that a type error is raised when no positional arguments are passed
    with pytest.raises(TypeError):
        fgdb_to_gpkg()


def test_select_layers():
    layers = ["Roads", "roads_old", "Parcels", "rivers"]
    assert select_layers(layers) == (layers, [])
    assert select_layers(layers, include=["road*"]) == (
        ["Roads", "roads_old"],
        ["Parcels", "rivers"],
    )
    assert select_layers(layers, exclude=["*_old"]) == (
        ["Roads", "Parcels", "rivers"],
        ["roads_old"],
    )
    assert select_layers(layers, include=["r*"], exclude=["ROADS_?LD"]) == (
        ["Roads", "rivers"],
        ["roads_old", "Parcels"],
    )


def test_resolve_clip(tmp_path):
    assert resolve_clip("-10,35,30,60") == (-10.0, 35.0, 30.0, 60.0)
    assert resolve_clip([0, 0, 1, 1]) == (0.0, 0.0, 1.0, 1.0)
    with pytest.raises(ValueError):
        resolve_clip("30,35,-10,60")
    with pytest.raises(FileNotFoundError):
        resolve_clip(str(tmp_path / "missing.gpkg"))
    mask = resolve_clip(box(0, 0, 1, 1))
    assert isinstance(mask, gpd.GeoSeries) and len(mask) == 1


def test_inspect_fgdb(setup_fgdb_gpkg: tuple[str, str, list[str]]):
    fgdb_path, _, layers = setup_fgdb_gpkg
    info = inspect_fgdb(fgdb_path)
    expected = gpd.read_file(fgdb_path, layer=layers[0])
    assert [layer["name"] for layer in info] == layers
    for layer in info:
        assert layer["geometry_type"] == "MultiPolygon"
        assert layer["feature_count"] == len(expected)
        assert layer["crs"] == "EPSG:4326"
        assert "layer_name" in layer["fields"]
        assert layer["field_count"] == len(layer["fields"])
        assert layer["extent"] == pytest.approx(tuple(expected.total_bounds))


def test_inspect_fgdb_nonexistent():
    with pytest.raises(FileNotFoundError):
        inspect_fgdb("nonexistent.gdb")


def test_fgdb_to_gpkg_include_exclude(setup_fgdb_gpkg: tuple[str, str, list[str]]):
    fgdb_path, gpkg_path, _ = setup_fgdb_gpkg
    exported = fgdb_to_gpkg(
        fgdb_path, gpkg_path, include=["LAYER*"], exclude=["layer2"]
    )
    assert exported == ["layer1", "layer3"]
    assert set(pyogrio.list_layers(gpkg_path)[:, 0]) == {"layer1", "layer3"}


def test_fgdb_to_gpkg_dry_run(setup_fgdb_gpkg: tuple[str, str, list[str]], capsys):
    fgdb_path, gpkg_path, _ = setup_fgdb_gpkg
    exported = fgdb_to_gpkg(fgdb_path, gpkg_path, exclude=["layer3"], dry_run=True)
    assert exported == ["layer1", "layer2"]
    assert not os.path.exists(gpkg_path)
    out = capsys.readouterr().out
    assert "Exporting 2 of 3 layers" in out
    assert "Skipping 1 layer:" in out and "- layer3" in out


def test_fgdb_to_gpkg_no_matches_keeps_existing_gpkg(
    setup_fgdb_gpkg: tuple[str, str, list[str]],
):
    fgdb_path, gpkg_path, _ = setup_fgdb_gpkg
    fgdb_to_gpkg(fgdb_path, gpkg_path)
    with pytest.warns(UserWarning, match="No layers matched"):
        assert fgdb_to_gpkg(fgdb_path, gpkg_path, include=["nope*"]) == []
    # The existing GeoPackage must not be deleted when nothing is selected
    assert len(pyogrio.list_layers(gpkg_path)) == 3


def test_fgdb_to_gpkg_where(setup_fgdb_gpkg: tuple[str, str, list[str]]):
    fgdb_path, gpkg_path, _ = setup_fgdb_gpkg
    fgdb_to_gpkg(fgdb_path, gpkg_path, include=["layer1"], where="scalerank = 0")
    full = gpd.read_file(fgdb_path, layer="layer1")
    filtered = gpd.read_file(gpkg_path, layer="layer1")
    assert 0 < len(filtered) < len(full)
    assert (filtered["scalerank"] == 0).all()


def test_fgdb_to_gpkg_clip_bbox(setup_fgdb_gpkg: tuple[str, str, list[str]]):
    fgdb_path, gpkg_path, _ = setup_fgdb_gpkg
    bbox = (-10.0, 35.0, 30.0, 60.0)
    fgdb_to_gpkg(fgdb_path, gpkg_path, include=["layer1"], clip="-10,35,30,60")
    full = gpd.read_file(fgdb_path, layer="layer1")
    clipped = gpd.read_file(gpkg_path, layer="layer1")
    assert 0 < len(clipped) < len(full)
    minx, miny, maxx, maxy = clipped.total_bounds
    assert minx >= bbox[0] and miny >= bbox[1] and maxx <= bbox[2] and maxy <= bbox[3]


def test_fgdb_to_gpkg_clip_file_reprojects(
    setup_fgdb_gpkg: tuple[str, str, list[str]],
):
    fgdb_path, gpkg_path, _ = setup_fgdb_gpkg
    clip_path = os.path.join(os.path.dirname(gpkg_path), "clip.gpkg")
    clip_4326 = gpd.GeoDataFrame(geometry=[box(-10, 35, 30, 60)], crs=4326)
    clip_4326.to_crs(3857).to_file(clip_path, driver="GPKG")

    fgdb_to_gpkg(fgdb_path, gpkg_path, include=["layer1"], clip=clip_path)
    clipped = gpd.read_file(gpkg_path, layer="layer1")
    assert len(clipped) > 0
    minx, miny, maxx, maxy = clipped.total_bounds
    tol = 1e-6
    assert minx >= -10 - tol and miny >= 35 - tol
    assert maxx <= 30 + tol and maxy <= 60 + tol


def test_fgdb_to_gpkg_clip_copies_attribute_tables(
    setup_fgdb_gpkg: tuple[str, str, list[str]],
):
    fgdb_path, gpkg_path, _ = setup_fgdb_gpkg
    table = pd.DataFrame({"name": ["a", "b", "c"]})
    pyogrio.write_dataframe(
        table, fgdb_path, layer="lookup", driver="OpenFileGDB", append=True
    )
    fgdb_to_gpkg(fgdb_path, gpkg_path, include=["lookup"], clip=(0, 0, 1, 1))
    result = gpd.read_file(gpkg_path, layer="lookup")
    assert list(result["name"]) == ["a", "b", "c"]


def test_cli_list(setup_fgdb_gpkg: tuple[str, str, list[str]], capsys):
    fgdb_path, _, layers = setup_fgdb_gpkg
    main(["list", fgdb_path])
    out = capsys.readouterr().out
    assert out.splitlines()[0].split()[:3] == ["Layer", "Geometry", "Features"]
    for layer in layers:
        assert layer in out

    main(["list", fgdb_path, "--json", "--exclude", "layer2"])
    data = json.loads(capsys.readouterr().out)
    assert [layer["name"] for layer in data] == ["layer1", "layer3"]
    assert data[0]["crs"] == "EPSG:4326"


def test_cli_convert_with_filters(setup_fgdb_gpkg: tuple[str, str, list[str]]):
    fgdb_path, gpkg_path, _ = setup_fgdb_gpkg
    main([fgdb_path, gpkg_path, "--include", "layer2", "--clip=-10,35,30,60"])
    assert list(pyogrio.list_layers(gpkg_path)[:, 0]) == ["layer2"]
