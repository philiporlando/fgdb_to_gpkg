import argparse
import fnmatch
import json
import os
import sys
import tempfile
import warnings
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from typing import Any

import fiona
import geopandas as gpd
import pandas
import pyogrio
from shapely.geometry.base import BaseGeometry
from tqdm import tqdm

BBox = tuple[float, float, float, float]
ClipLike = str | Sequence[float] | BaseGeometry | gpd.GeoDataFrame | gpd.GeoSeries


def remove_gpkg_if_overwrite(gpkg_path: str, overwrite: bool) -> None:
    """
    Removes an existing GeoPackage file if overwrite is True.

    :param gpkg_path: file path of the GeoPackage (.gpkg)
    :type gpkg_path: str

    :param overwrite: flag indicating whether to overwrite existing files
    :type overwrite: bool
    """
    if os.path.exists(gpkg_path) and overwrite:
        os.remove(gpkg_path)


def _check_sqlite_journals(gpkg_path: str) -> None:
    for suffix in ("-journal", "-wal", "-shm"):
        journal = f"{gpkg_path}{suffix}"
        if os.path.exists(journal):
            raise OSError(
                f"{journal} exists. Close any application using the GeoPackage, "
                "or open it in SQLite or QGIS to recover it, then retry."
            )


@contextmanager
def _export_destination(gpkg_path: str, overwrite: bool) -> Iterator[str]:
    if not overwrite or not os.path.exists(gpkg_path):
        yield gpkg_path
        return

    _check_sqlite_journals(gpkg_path)
    parent = os.path.dirname(os.path.abspath(gpkg_path))
    with tempfile.TemporaryDirectory(prefix=".fgdb-to-gpkg-", dir=parent) as staging:
        staged_gpkg = os.path.join(staging, os.path.basename(gpkg_path))
        yield staged_gpkg
        _check_sqlite_journals(gpkg_path)
        os.replace(staged_gpkg, gpkg_path)


def get_layer_lists(
    fgdb_path: str, gpkg_path: str, overwrite: bool
) -> tuple[list[str], list[str]]:
    """
    Retrieves the list of layers from the File GeoDatabase and, if applicable, from the GeoPackage.

    :param fgdb_path: file path of an Esri File GeoDataBase (.gdb)
    :type fgdb_path: str

    :param gpkg_path: file path of the GeoPackage (.gpkg)
    :type gpkg_path: str

    :param overwrite: flag indicating whether to overwrite existing files
    :type overwrite: bool

    :return: Tuple of two lists containing feature classes and GeoPackage layers
    :rtype: Tuple[List[str], List[str]]
    """
    fc_list = fiona.listlayers(fgdb_path)
    layer_list = (
        fiona.listlayers(gpkg_path)
        if os.path.exists(gpkg_path) and not overwrite
        else []
    )
    return fc_list, layer_list


def inspect_fgdb(fgdb_path: str) -> list[dict[str, Any]]:
    """
    Describes every layer in a File GeoDatabase without exporting anything.

    :param fgdb_path: file path of an Esri File GeoDataBase (.gdb)
    :type fgdb_path: str

    :return: one dict per layer with the keys ``name``, ``geometry_type`` (None for
        attribute tables), ``feature_count``, ``field_count``, ``fields``, ``crs`` and
        ``extent`` (``(minx, miny, maxx, maxy)`` or None)
    :rtype: List[Dict[str, Any]]
    """
    if not os.path.exists(fgdb_path):
        raise FileNotFoundError(f"{fgdb_path} does not exist!")

    layers = []
    for fc in fiona.listlayers(fgdb_path):
        info = pyogrio.read_info(
            fgdb_path, layer=fc, force_feature_count=True, force_total_bounds=True
        )
        fields = [str(f) for f in info["fields"]]
        bounds = info.get("total_bounds")
        layers.append(
            {
                "name": fc,
                "geometry_type": info["geometry_type"],
                "feature_count": info["features"],
                "field_count": len(fields),
                "fields": fields,
                "crs": info["crs"],
                "extent": tuple(float(v) for v in bounds) if bounds else None,
            }
        )
    return layers


def select_layers(
    fc_list: Iterable[str],
    include: Iterable[str] | None = None,
    exclude: Iterable[str] | None = None,
) -> tuple[list[str], list[str]]:
    """
    Splits layer names into those to export and those to skip using shell-style
    wildcard patterns (``*``, ``?``, ``[seq]``). Matching is case-insensitive, like
    File GeoDatabase layer names.

    A layer is selected if it matches any ``include`` pattern (or ``include`` is
    empty) and matches no ``exclude`` pattern.

    :param fc_list: layer names to filter
    :param include: patterns of layers to keep; all layers are kept if None or empty
    :param exclude: patterns of layers to drop
    :return: Tuple of (selected, skipped) layer names, each in their original order
    :rtype: Tuple[List[str], List[str]]
    """
    include = [p.lower() for p in (include or [])]
    exclude = [p.lower() for p in (exclude or [])]

    def matches(name: str, patterns: list[str]) -> bool:
        return any(fnmatch.fnmatchcase(name.lower(), p) for p in patterns)

    selected, skipped = [], []
    for fc in fc_list:
        keep = (not include or matches(fc, include)) and not matches(fc, exclude)
        (selected if keep else skipped).append(fc)
    return selected, skipped


def parse_bbox(value: str) -> BBox | None:
    """
    Parses ``"minx,miny,maxx,maxy"`` into a bounding box tuple.

    :return: the bounding box, or None if ``value`` is not four comma-separated numbers
    :raises ValueError: if the four numbers do not describe a valid box
    """
    parts = value.split(",")
    if len(parts) != 4:
        return None
    try:
        minx, miny, maxx, maxy = (float(p) for p in parts)
    except ValueError:
        return None
    if minx >= maxx or miny >= maxy:
        raise ValueError(
            f"Invalid bounding box {value!r}: expected minx,miny,maxx,maxy "
            "with minx < maxx and miny < maxy"
        )
    return minx, miny, maxx, maxy


def resolve_clip(clip: ClipLike) -> BBox | gpd.GeoSeries:
    """
    Normalizes a clip argument into either a bounding box tuple or a GeoSeries mask.

    :param clip: a ``"minx,miny,maxx,maxy"`` string, a 4-number sequence, a path to any
        vector file readable by GeoPandas, a shapely geometry, or a GeoDataFrame/GeoSeries
    :return: a bounding box tuple or a single-geometry GeoSeries (CRS kept if known)
    """
    if isinstance(clip, gpd.GeoDataFrame):
        clip = clip.geometry
    if isinstance(clip, gpd.GeoSeries):
        return gpd.GeoSeries([clip.union_all()], crs=clip.crs)
    if isinstance(clip, BaseGeometry):
        return gpd.GeoSeries([clip])
    if isinstance(clip, (str, os.PathLike)):
        bbox = parse_bbox(str(clip))
        if bbox is not None:
            return bbox
        if not os.path.exists(clip):
            raise FileNotFoundError(
                f"Clip {clip!r} is neither a minx,miny,maxx,maxy bounding box "
                "nor an existing file"
            )
        return resolve_clip(gpd.read_file(clip))
    if isinstance(clip, (list, tuple)) and len(clip) == 4:
        return parse_bbox(",".join(str(v) for v in clip))
    raise TypeError(f"Unsupported clip value: {clip!r}")


def convert_layer(
    fc: str,
    fgdb_path: str,
    gpkg_path: str,
    overwrite: bool,
    layer_list: list[str],
    where: str | None = None,
    clip: ClipLike | None = None,
    **kwargs,
) -> None:
    """
    Converts a single feature class from the File GeoDatabase to a layer in the GeoPackage.

    :param fc: feature class name
    :type fc: str

    :param fgdb_path: file path of an Esri File GeoDataBase (.gdb)
    :type fgdb_path: str

    :param gpkg_path: file path of the GeoPackage (.gpkg)
    :type gpkg_path: str

    :param overwrite: flag indicating whether to overwrite existing files
    :type overwrite: bool

    :param layer_list: list of existing layers in the GeoPackage
    :type layer_list: List[str]

    :param where: optional SQL WHERE clause used to filter features, e.g. ``"POP > 1000"``
    :type where: str, optional

    :param clip: optional bounding box or geometry to clip features to; see
        :func:`resolve_clip` for accepted values. A bounding box is interpreted in the
        layer's CRS; a geometry with a CRS is reprojected to the layer's CRS. Attribute
        tables (no geometry) are copied unchanged.

    :param kwargs: additional keyword arguments for geopandas.to_file(). Note that these
        are not applied to attribute layers.
    """
    if not overwrite and fc in layer_list:
        warnings.warn(
            f"Layer {fc} already exists in {gpkg_path}. Skipping...", UserWarning
        )
        return

    read_kwargs: dict[str, Any] = {}
    if where:
        read_kwargs["where"] = where

    clip_to = None
    if clip is not None:
        info = pyogrio.read_info(fgdb_path, layer=fc)
        if info["geometry_type"] is not None:
            clip_to = resolve_clip(clip)
            if isinstance(clip_to, gpd.GeoSeries):
                if clip_to.crs is not None and info["crs"] is not None:
                    clip_to = clip_to.to_crs(info["crs"])
                read_kwargs["mask"] = clip_to.iloc[0]
            else:
                read_kwargs["bbox"] = clip_to

    gdf = gpd.read_file(fgdb_path, layer=fc, **read_kwargs)
    if isinstance(gdf, gpd.GeoDataFrame) and clip_to is not None:
        mask = clip_to if isinstance(clip_to, tuple) else clip_to.iloc[0]
        gdf = gpd.clip(gdf, mask, keep_geom_type=True)

    if isinstance(gdf, pandas.DataFrame):
        # Handle attribute layer
        pyogrio.write_dataframe(gdf, gpkg_path, layer=fc, driver="GPKG", append=True)
    else:
        gdf.to_file(gpkg_path, driver="GPKG", layer=fc, index=False, mode="a", **kwargs)


def _print_selection_summary(selected: list[str], skipped: list[str]) -> None:
    total = len(selected) + len(skipped)
    print(f"Exporting {len(selected)} of {total} layer{'s' * (total != 1)}:")
    for fc in selected:
        print(f"  + {fc}")
    if skipped:
        print(f"Skipping {len(skipped)} layer{'s' * (len(skipped) != 1)}:")
        for fc in skipped:
            print(f"  - {fc}")


def fgdb_to_gpkg(
    fgdb_path: str,
    gpkg_path: str,
    overwrite: bool = True,
    include: Iterable[str] | None = None,
    exclude: Iterable[str] | None = None,
    where: str | None = None,
    clip: ClipLike | None = None,
    dry_run: bool = False,
    **kwargs,
) -> list[str]:
    """
    Converts feature classes within a File GeoDataBase to new layers within a GeoPackage.

    :param fgdb_path: file path of an Esri File GeoDataBase (.gdb)
    :type fgdb_path: str

    :param gpkg_path: file path of an OGC GeoPackage (.gpkg)
    :type gpkg_path: str

    :param overwrite: replaces an existing GeoPackage after all selected layers have been copied,
        defaults to True
    :type overwrite: bool

    :param include: wildcard patterns of layers to export (case-insensitive); all layers if None
    :param exclude: wildcard patterns of layers to skip (case-insensitive)
    :param where: SQL WHERE clause applied to every exported layer
    :param clip: bounding box or geometry to clip features to; see :func:`convert_layer`
    :param dry_run: if True, print what would be exported and skipped, then stop
        without touching the GeoPackage

    :param kwargs: additional keyword arguments to pass to geopandas.to_file()

    :return: names of the layers selected for export
    :rtype: List[str]
    """
    if not os.path.exists(fgdb_path):
        raise FileNotFoundError(f"{fgdb_path} does not exist!")

    try:
        selected, skipped = select_layers(fiona.listlayers(fgdb_path), include, exclude)
        if include or exclude or dry_run:
            _print_selection_summary(selected, skipped)
        if dry_run:
            return selected
        if not selected:
            warnings.warn(
                "No layers matched the include/exclude patterns. Nothing to export.",
                UserWarning,
            )
            return selected

        if clip is not None:
            clip = resolve_clip(clip)  # read a clip file once, not once per layer

        _, layer_list = get_layer_lists(fgdb_path, gpkg_path, overwrite)

        with (
            _export_destination(gpkg_path, overwrite) as output_gpkg_path,
            tqdm(total=len(selected), desc="Converting layers") as progress_bar,
        ):
            for fc in selected:
                convert_layer(
                    fc,
                    fgdb_path,
                    output_gpkg_path,
                    overwrite,
                    layer_list,
                    where=where,
                    clip=clip,
                    **kwargs,
                )
                progress_bar.update(1)

        return selected

    except Exception as e:
        print(f"Error converting {fgdb_path} to {gpkg_path}: {e}")
        raise


def _format_layer_table(layers: list[dict[str, Any]]) -> str:
    headers = ["Layer", "Geometry", "Features", "Fields", "CRS", "Extent"]
    rows = []
    for layer in layers:
        extent = layer["extent"]
        rows.append(
            [
                layer["name"],
                layer["geometry_type"] or "(table)",
                str(layer["feature_count"]),
                str(layer["field_count"]),
                layer["crs"] or "",
                ", ".join(f"{v:.4f}" for v in extent) if extent else "",
            ]
        )
    widths = [max(len(r[i]) for r in [headers, *rows]) for i in range(len(headers))]
    right_aligned = {2, 3}

    def fmt(row: list[str]) -> str:
        cells = [
            cell.rjust(w) if i in right_aligned else cell.ljust(w)
            for i, (cell, w) in enumerate(zip(row, widths))
        ]
        return "  ".join(cells).rstrip()

    lines = [fmt(headers), fmt(["-" * w for w in widths])]
    lines += [fmt(r) for r in rows]
    return "\n".join(lines)


def _list_main(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(
        prog="fgdb-to-gpkg list",
        description="List the layers of an Esri File GeoDatabase without exporting anything",
    )
    parser.add_argument("fgdb_path", type=str, help="path to the File GeoDatabase")
    parser.add_argument(
        "--include",
        action="append",
        metavar="PATTERN",
        help="only list layers matching this wildcard pattern (repeatable)",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        metavar="PATTERN",
        help="hide layers matching this wildcard pattern (repeatable)",
    )
    parser.add_argument("--json", action="store_true", help="print JSON output")
    args = parser.parse_args(argv)

    layers = inspect_fgdb(args.fgdb_path)
    selected, _ = select_layers(
        [layer["name"] for layer in layers], args.include, args.exclude
    )
    layers = [layer for layer in layers if layer["name"] in set(selected)]

    if args.json:
        print(json.dumps(layers, indent=2))
    elif not layers:
        print("No layers found.")
    else:
        print(_format_layer_table(layers))


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "list":
        _list_main(argv[1:])
        return

    parser = argparse.ArgumentParser(
        description="Convert an Esri File GeoDatabase to a GeoPackage",
        epilog="To inspect a File GeoDatabase without exporting, run: "
        "fgdb-to-gpkg list <fgdb_path>",
    )
    parser.add_argument("fgdb_path", type=str, help="path to the File GeoDatabase")
    parser.add_argument("gpkg_path", type=str, help="path to the GeoPackage to create")
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="replace an existing GeoPackage after all selected layers are exported",
    )
    parser.add_argument(
        "--include",
        action="append",
        metavar="PATTERN",
        help="only export layers matching this wildcard pattern, e.g. 'roads_*' "
        "(case-insensitive, repeatable)",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        metavar="PATTERN",
        help="skip layers matching this wildcard pattern (case-insensitive, repeatable)",
    )
    parser.add_argument(
        "--where",
        metavar="SQL",
        help="SQL WHERE clause applied to every exported layer, e.g. \"STATE = 'OR'\"",
    )
    parser.add_argument(
        "--clip",
        metavar="BBOX_OR_FILE",
        help="clip features to a bounding box 'minx,miny,maxx,maxy' (in each layer's "
        "CRS) or to the geometries in a vector file. Use --clip=... when the box "
        "starts with a negative number.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="show which layers would be exported and skipped, then exit",
    )

    args = parser.parse_args(argv)
    fgdb_to_gpkg(
        args.fgdb_path,
        args.gpkg_path,
        args.overwrite,
        include=args.include,
        exclude=args.exclude,
        where=args.where,
        clip=args.clip,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    main()
