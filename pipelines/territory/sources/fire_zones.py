"""CAL FIRE / San Diego Fire Hazard Severity Zones.

Uses a manual file in data/manual/fhsz/ when present, otherwise fetches official San Diego
Fire Hazard Severity Zone polygons from the public ArcGIS FeatureServer (cached under
data/raw/fire_zones/<date>/fhsz_sd.geojson for offline repeatability).
"""
from __future__ import annotations

import json
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Iterable

import geopandas as gpd
import shapely

from territory.net import DATA_DIR
from territory.sources.base import (
    AwaitingManualDownload, CONF_SPATIAL, NO_MATCH, Match, RawRecord, SignalCandidate,
    SourceAdapter,
)

MANUAL_DIR = DATA_DIR / "manual" / "fhsz"
ARCGIS_URL = (
    "https://services1.arcgis.com/SIYkiqjmENweC50g/arcgis/rest/services/"
    "FIRE_HAZARD_SEVERITY_ZONES_SD_/FeatureServer/0/query"
)
EXTENSIONS = (".geojson", ".json", ".gpkg", ".shp", ".zip")
CLASS_COLUMNS = (
    "HAZ_CLASS", "HAZ_CODE", "HAZCLASS", "FHSZ", "FHSZ_DESCRIPTION", "FHSZ_DESC",
    "HAZARD", "FEATURE_NM", "GRIDCODE", "Class", "CLASS",
)


def normalize_hazard_class(raw: object) -> str:
    text = str(raw or "").strip()
    s = " ".join(text.lower().replace("_", " ").split())
    if "fire hazard" in s or s in ("vh", "3", "vhfhsz", "h", "2", "hfhsz", "m", "1", "mfhsz"):
        if "very high" in s or s in ("vh", "3", "vhfhsz"):
            return "Very High"
        if "high" in s or s in ("h", "2", "hfhsz"):
            return "High"
        if "moderate" in s or s in ("m", "1", "mfhsz"):
            return "Moderate"
    return text


def find_file(folder: Path) -> Path | None:
    if not folder.exists():
        return None
    files = sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in EXTENSIONS)
    return files[0] if files else None


def fetch_arcgis_geojson(conn, run_date) -> Path:
    cache_dir = DATA_DIR / "raw" / "fire_zones" / str(run_date)
    out_path = cache_dir / "fhsz_sd.geojson"
    if out_path.exists() and out_path.stat().st_size > 100:
        return out_path
    row = conn.execute(
        "select ST_XMin(e), ST_YMin(e), ST_XMax(e), ST_YMax(e) "
        "from (select ST_Extent(geom) as e from parcels where geom is not null) t"
    ).fetchone()
    if not row or row[0] is None:
        raise AwaitingManualDownload("no parcel geometries loaded")
    bbox = json.dumps({
        "xmin": float(row[0]) - 0.02, "ymin": float(row[1]) - 0.02,
        "xmax": float(row[2]) + 0.02, "ymax": float(row[3]) + 0.02,
        "spatialReference": {"wkid": 4326},
    })
    params = urllib.parse.urlencode({
        "where": "1=1", "geometry": bbox, "geometryType": "esriGeometryEnvelope",
        "inSR": "4326", "spatialRel": "esriSpatialRelIntersects",
        "outFields": "*", "outSR": "4326", "f": "geojson",
    })
    req = urllib.request.Request(f"{ARCGIS_URL}?{params}", headers={"User-Agent": "territory-signals/1.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read()
    data = json.loads(raw.decode("utf-8"))
    if not data.get("features"):
        raise AwaitingManualDownload("ArcGIS FHSZ returned 0 features")
    cache_dir.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(raw)
    return out_path


class FireZonesAdapter(SourceAdapter):
    source_key = "fire_zones"

    def __init__(self, ctx):
        super().__init__(ctx)
        self._match: dict[str, Match] = {}

    def fetch(self, run_id: str) -> Iterable[RawRecord]:
        if self.ctx.manual_dir is not None:
            folder = Path(self.ctx.manual_dir)
            path = find_file(folder)
            if path is None:
                raise AwaitingManualDownload(str(folder))
        else:
            path = find_file(MANUAL_DIR)
            if path is None:
                try:
                    path = fetch_arcgis_geojson(self.ctx.conn, self.ctx.run_date)
                except AwaitingManualDownload:
                    raise
                except Exception as exc:
                    raise AwaitingManualDownload(f"ArcGIS FHSZ unavailable: {exc}") from exc

        zones = gpd.read_file(path)
        if zones.crs is None:
            raise ValueError(f"{path.name} has no CRS; cannot place it on parcels")
        col = next((c for c in CLASS_COLUMNS if c in zones.columns), None)
        if col is None:
            raise ValueError(f"no hazard-class column found in {path.name}; columns: {list(zones.columns)}")
        zones = zones.to_crs(2230)
        zones["geometry"] = zones.geometry.make_valid()
        rows = self.ctx.conn.execute(
            "select apn, ST_AsBinary(ST_Transform(geom, 2230)) from parcels where geom is not null "
            "order by apn").fetchall()
        parcels = gpd.GeoDataFrame({"apn": [r[0] for r in rows]},
                                   geometry=[shapely.from_wkb(bytes(r[1])) for r in rows], crs=2230)
        parcels["geometry"] = parcels.geometry.make_valid()
        inter = gpd.overlay(parcels, zones[[col, "geometry"]], how="intersection", keep_geom_type=False)
        inter["area"] = inter.geometry.area
        inter = inter[inter["area"] > 0].sort_values(["apn", "area"], ascending=[True, False])
        best = inter.drop_duplicates("apn")
        self.notes["source file"] = path.name
        self.notes["hazard class column"] = col
        self.notes["parcels in the territory"] = len(parcels)
        for r in best.itertuples():
            cls = normalize_hazard_class(getattr(r, col))
            self._match[r.apn] = Match(r.apn, "spatial", CONF_SPATIAL)
            yield RawRecord(self.source_key, r.apn, {"apn": r.apn, "hazard_class": cls,
                                                    "source_file": path.name})

    def match(self, raw: RawRecord) -> Match:
        return self._match.get(raw.source_record_id, NO_MATCH)

    def normalize(self, raw: RawRecord) -> Iterable[SignalCandidate]:
        m = self.match(raw)
        if not m.apn:
            return
        yield SignalCandidate(
            "fire_hazard_zone", "risk", self.source_key, raw.source_record_id, m.confidence,
            m.method, m.apn, self.ctx.run_date,
            details={"hazard_class": raw.payload["hazard_class"],
                     "source_file": raw.payload["source_file"]})
