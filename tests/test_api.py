import json
from pathlib import Path

from fastapi.testclient import TestClient
from rasterio.io import MemoryFile

from services.gateway.app import app

ROOT = Path(__file__).resolve().parents[1]
POINTS = json.loads((ROOT / "tests" / "fixtures" / "expected_points.json").read_text(encoding="utf-8"))


def test_suitability_map_and_missing_database(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_MODE", "fixture")
    monkeypatch.setenv("ARTIFACT_DIR", str(tmp_path))
    monkeypatch.setenv("DATABASE_URL", "")
    with TestClient(app) as client:
        health = client.get("/health")
        assert health.status_code == 200
        body = health.json()
        assert body["model_ready"] is True
        assert body["scientific_name"] == "Panthera onca"
        assert body["cv_mode"] == "spatial_block"

        high = client.post("/suitability", json=POINTS["high"])
        low = client.post("/suitability", json=POINTS["low"])
        assert high.status_code == 200
        assert low.status_code == 200
        high_body = high.json()
        low_body = low.json()
        assert 0.0 <= low_body["suitability"] < high_body["suitability"] <= 1.0
        assert high_body["suitability"] > 0.7
        assert low_body["suitability"] < 0.3
        assert high_body["bio1_celsius"] == 26.0
        assert low_body["bio12_mm"] == 600.0

        missing = client.post("/suitability", json={"latitude": 0, "longitude": 0})
        assert missing.status_code == 404
        missing_detail = missing.json()["detail"]
        box = missing_detail["box"]
        suggestion = missing_detail["suggestion"]
        assert box["min_longitude"] <= suggestion["longitude"] <= box["max_longitude"]
        assert box["min_latitude"] <= suggestion["latitude"] <= box["max_latitude"]
        assert suggestion == {"latitude": -14.0, "longitude": -68.0}
        assert "modeled box" in missing_detail["message"]
        for edge in box.values():
            assert f"{edge:.4f}".rstrip("0").rstrip(".") in missing_detail["message"]

        rejected = client.post("/suitability", json={"latitude": 120, "longitude": 10})
        assert rejected.status_code == 422

        cells = client.get("/cells")
        assert cells.status_code == 503

        raster = client.get("/map")
        assert raster.status_code == 200
        assert raster.headers["content-type"].startswith("image/tiff")
        with MemoryFile(raster.content) as mem:
            with mem.open() as dataset:
                assert dataset.count == 1
                assert dataset.crs.to_epsg() == 4326
                assert dataset.width > 1 and dataset.height > 1
                assert dataset.nodata == -9999


def test_bad_body_returns_suggestion(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_MODE", "fixture")
    monkeypatch.setenv("ARTIFACT_DIR", str(tmp_path))
    monkeypatch.setenv("DATABASE_URL", "")
    with TestClient(app) as client:
        off_globe = client.post("/suitability", json={"latitude": 120, "longitude": 10})
        assert off_globe.status_code == 422
        latitude_error = next(item for item in off_globe.json()["detail"] if item["field"] == "latitude")
        assert latitude_error["expected_range"] == "-90 to 90"
        assert "suggestion" in latitude_error
        assert "-14" in latitude_error["suggestion"]
        assert "-68" in latitude_error["suggestion"]

        wrong_type = client.post("/suitability", json={"latitude": "south", "longitude": -68})
        assert wrong_type.status_code == 422
        type_error = next(item for item in wrong_type.json()["detail"] if item["field"] == "latitude")
        assert type_error["field"] == "latitude"
        assert type_error["expected_range"] == "-90 to 90"
        assert "-14" in type_error["suggestion"]
        assert "-68" in type_error["suggestion"]

        schema = client.get("/openapi.json").json()
        operation = schema["paths"]["/suitability"]["post"]
        examples = operation["requestBody"]["content"]["application/json"]["examples"]
        assert examples["inside_fixture_box"]["value"] == {"latitude": -14.0, "longitude": -68.0}
        invalid = examples["invalid"]["value"]
        assert invalid["latitude"] == 120.0
        assert invalid["longitude"] == 200.0
        latitude = schema["components"]["schemas"]["SuitabilityRequest"]["properties"]["latitude"]
        longitude = schema["components"]["schemas"]["SuitabilityRequest"]["properties"]["longitude"]
        assert latitude["minimum"] == -90
        assert latitude["maximum"] == 90
        assert longitude["minimum"] == -180
        assert longitude["maximum"] == 180
        assert "description" in latitude and "-90" in latitude["description"]
        assert "description" in longitude and "-180" in longitude["description"]
        assert -14.0 in latitude["examples"] and 120.0 in latitude["examples"]
        assert -68.0 in longitude["examples"] and 200.0 in longitude["examples"]
        assert "422" in operation["responses"]
        assert "404" in operation["responses"]
        validation = schema["components"]["schemas"]["CoordinateFieldError"]["properties"]
        assert "field" in validation and "expected_range" in validation and "suggestion" in validation
        outside = schema["components"]["schemas"]["OutsideBoxDetail"]["properties"]
        assert "box" in outside and "suggestion" in outside and "message" in outside
