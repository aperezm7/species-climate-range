"""HTTP API for climatic suitability."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from services.model.score import score_point
from services.model.train import Artifact, train
from src.grid import locate
from src.settings import load_settings

QUESTION = "Where is climatic suitability highest for a focal species?"
FIXTURE_LATITUDE = -14.0
FIXTURE_LONGITUDE = -68.0
LATITUDE_RANGE = "-90 to 90"
LONGITUDE_RANGE = "-180 to 180"
INSIDE_FIXTURE = "Try latitude -14 and longitude -68, a point inside the fixture box."
RANGE_ERROR_TYPES = {
    "greater_than_equal",
    "less_than_equal",
    "greater_than",
    "less_than",
}


class SuitabilityRequest(BaseModel):
    """WGS84 point to score. Decimal degrees."""

    latitude: float = Field(
        ...,
        ge=-90,
        le=90,
        description=(
            "Latitude in decimal degrees (WGS84). "
            f"Expected range is {LATITUDE_RANGE}. "
            "Example inside the fixture box: -14. Invalid example: 120."
        ),
        examples=[FIXTURE_LATITUDE, 120.0],
    )
    longitude: float = Field(
        ...,
        ge=-180,
        le=180,
        description=(
            "Longitude in decimal degrees (WGS84). "
            f"Expected range is {LONGITUDE_RANGE}. "
            "Example inside the fixture box: -68. Invalid example: 200."
        ),
        examples=[FIXTURE_LONGITUDE, 200.0],
    )


class SuitabilityResponse(BaseModel):
    scientific_name: str
    common_name: str
    latitude: float
    longitude: float
    bio1_celsius: float
    bio12_mm: float
    suitability: float
    spatial_block_auc: float
    cv_mode: str
    n_presence: int
    n_background: int
    data_mode: str


class CellCount(BaseModel):
    lat_cell: int
    lon_cell: int
    n_records: int


class CellsResponse(BaseModel):
    cell_size_degrees: int
    cells: list[CellCount]


class CoordinateFieldError(BaseModel):
    field: str = Field(description="Request field that failed: latitude, longitude, or body.")
    expected_range: str = Field(description="Inclusive decimal-degree range for that field.")
    suggestion: str = Field(description="A concrete value to send instead.")
    message: str = Field(description="Why this value was rejected.")


class SuitabilityValidationError(BaseModel):
    """422 when a coordinate is off the globe or has the wrong type."""

    detail: list[CoordinateFieldError]


class ModeledBox(BaseModel):
    min_longitude: float = Field(description="West edge of the modeled box, decimal degrees.")
    min_latitude: float = Field(description="South edge of the modeled box, decimal degrees.")
    max_longitude: float = Field(description="East edge of the modeled box, decimal degrees.")
    max_latitude: float = Field(description="North edge of the modeled box, decimal degrees.")


class SuggestedPoint(BaseModel):
    latitude: float = Field(description="Latitude inside the modeled box.", examples=[FIXTURE_LATITUDE])
    longitude: float = Field(description="Longitude inside the modeled box.", examples=[FIXTURE_LONGITUDE])


class OutsideBoxDetail(BaseModel):
    message: str = Field(description="Names the modeled box and a point inside it.")
    box: ModeledBox
    suggestion: SuggestedPoint


class OutsideBoxResponse(BaseModel):
    """404 when the point is outside the modeled box."""

    detail: OutsideBoxDetail


def _degree(value: float) -> str:
    return f"{value:.4f}".rstrip("0").rstrip(".")


def _field_name(location: tuple[Any, ...]) -> str:
    for part in reversed(location):
        if part in {"latitude", "longitude"}:
            return str(part)
    if location:
        return str(location[-1])
    return "body"


def _problem(field: str, kind: str) -> dict[str, str]:
    if field == "latitude":
        expected = LATITUDE_RANGE
        if kind == "type":
            message = f"latitude must be a number. Expected range is {expected}."
            suggestion = f"Send latitude as a number from -90 to 90. {INSIDE_FIXTURE}"
        elif kind == "missing":
            message = f"latitude is required. Expected range is {expected}."
            suggestion = f"Include latitude as a number from -90 to 90. {INSIDE_FIXTURE}"
        else:
            message = f"latitude is off the globe. Expected range is {expected}."
            suggestion = f"Use a latitude from -90 to 90. {INSIDE_FIXTURE}"
        return {"expected_range": expected, "message": message, "suggestion": suggestion}
    if field == "longitude":
        expected = LONGITUDE_RANGE
        if kind == "type":
            message = f"longitude must be a number. Expected range is {expected}."
            suggestion = f"Send longitude as a number from -180 to 180. {INSIDE_FIXTURE}"
        elif kind == "missing":
            message = f"longitude is required. Expected range is {expected}."
            suggestion = f"Include longitude as a number from -180 to 180. {INSIDE_FIXTURE}"
        else:
            message = f"longitude is off the globe. Expected range is {expected}."
            suggestion = f"Use a longitude from -180 to 180. {INSIDE_FIXTURE}"
        return {"expected_range": expected, "message": message, "suggestion": suggestion}
    expected = f"latitude {LATITUDE_RANGE} and longitude {LONGITUDE_RANGE}"
    return {
        "expected_range": expected,
        "message": f"The body must be a JSON object with numeric coordinates. Expected range is {expected}.",
        "suggestion": f"Send latitude and longitude as numbers. {INSIDE_FIXTURE}",
    }


def coordinate_errors(exc: RequestValidationError) -> list[dict[str, str]]:
    problems: list[dict[str, str]] = []
    for error in exc.errors():
        field = _field_name(tuple(error.get("loc") or ()))
        err_type = str(error.get("type") or "")
        if err_type == "missing":
            kind = "missing"
        elif err_type in RANGE_ERROR_TYPES:
            kind = "range"
        else:
            kind = "type"
        item = _problem(field, kind)
        problems.append(
            {
                "field": field,
                "expected_range": item["expected_range"],
                "suggestion": item["suggestion"],
                "message": item["message"],
            }
        )
    if problems:
        return problems
    fallback = _problem("body", "type")
    return [
        {
            "field": "body",
            "expected_range": fallback["expected_range"],
            "suggestion": fallback["suggestion"],
            "message": fallback["message"],
        }
    ]


def suggested_point(artifact: Artifact) -> tuple[float, float]:
    """Prefer the fixture example when it falls inside this model."""
    status, _values = locate(artifact.grid, FIXTURE_LONGITUDE, FIXTURE_LATITUDE)
    if status != "outside":
        return FIXTURE_LATITUDE, FIXTURE_LONGITUDE
    left, bottom, right, top = artifact.grid.bounds
    return (bottom + top) / 2.0, (left + right) / 2.0


def outside_box_detail(artifact: Artifact) -> dict[str, Any]:
    left, bottom, right, top = artifact.grid.bounds
    latitude, longitude = suggested_point(artifact)
    message = (
        "Point is outside the modeled box "
        f"(longitude {_degree(left)} to {_degree(right)}, "
        f"latitude {_degree(bottom)} to {_degree(top)}). "
        f"Try latitude {_degree(latitude)} and longitude {_degree(longitude)}, "
        "which is inside the box."
    )
    return {
        "message": message,
        "box": {
            "min_longitude": left,
            "min_latitude": bottom,
            "max_longitude": right,
            "max_latitude": top,
        },
        "suggestion": {"latitude": latitude, "longitude": longitude},
    }


def _artifact() -> Artifact:
    artifact = getattr(app.state, "artifact", None)
    if artifact is None:
        raise HTTPException(status_code=503, detail="Model is not ready.")
    return artifact


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = load_settings()
    artifact = train(settings)
    if settings.database_url:
        from services.data.db import replace_occurrences

        replace_occurrences(settings.database_url, artifact.occurrences)
    app.state.artifact = artifact
    yield


app = FastAPI(
    title="Species climate range",
    summary=QUESTION,
    version="0.1.0",
    lifespan=lifespan,
)


@app.exception_handler(RequestValidationError)
async def suitability_validation_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    if request.url.path != "/suitability":
        return await request_validation_exception_handler(request, exc)
    return JSONResponse(status_code=422, content={"detail": coordinate_errors(exc)})


@app.get("/")
def root() -> dict:
    artifact = getattr(app.state, "artifact", None)
    species = artifact.settings.scientific_name if artifact else None
    return {
        "question": QUESTION,
        "scientific_name": species,
        "endpoints": {
            "health": "/health",
            "suitability": "POST /suitability",
            "map": "GET /map",
            "cells": "GET /cells",
            "docs": "/docs",
        },
    }


@app.get("/health")
def health() -> dict:
    artifact = _artifact()
    left, bottom, right, top = artifact.grid.bounds
    return {
        "status": "ok",
        "scientific_name": artifact.settings.scientific_name,
        "common_name": artifact.settings.common_name,
        "data_mode": artifact.settings.data_mode,
        "model_ready": True,
        "spatial_block_auc": artifact.metrics["spatial_block_auc"],
        "cv_mode": artifact.metrics["cv_mode"],
        "n_presence": artifact.metrics["n_presence"],
        "n_background": artifact.metrics["n_background"],
        "bbox": {
            "min_longitude": left,
            "min_latitude": bottom,
            "max_longitude": right,
            "max_latitude": top,
        },
    }


@app.post(
    "/suitability",
    response_model=SuitabilityResponse,
    summary="Score climatic suitability at one coordinate",
    description=(
        "Latitude and longitude are decimal degrees (WGS84). "
        f"Latitude must be from {LATITUDE_RANGE} and longitude from {LONGITUDE_RANGE}. "
        "A point inside the fixture box is latitude -14, longitude -68. "
        "An invalid example is latitude 120, longitude 200. "
        "Off-globe values and wrong types return 422 with the field, the expected range, and a suggestion. "
        "A point outside the modeled box returns 404 naming that box and suggesting a point inside it."
    ),
    responses={
        404: {
            "model": OutsideBoxResponse,
            "description": (
                "The point is outside the modeled box. "
                "The body names that box and suggests a point inside it. "
                "A cell inside the box with no climate value is also 404, "
                'with detail "No climate value at this location."'
            ),
            "content": {
                "application/json": {
                    "examples": {
                        "outside_modeled_box": {
                            "summary": "Outside the modeled box",
                            "description": "The box edges come from the fitted grid. The suggestion is inside it.",
                            "value": {
                                "detail": {
                                    "message": (
                                        "Point is outside the modeled box "
                                        "(longitude -70.5 to -49.5, latitude -15.5 to 5.5). "
                                        "Try latitude -14 and longitude -68, which is inside the box."
                                    ),
                                    "box": {
                                        "min_longitude": -70.5,
                                        "min_latitude": -15.5,
                                        "max_longitude": -49.5,
                                        "max_latitude": 5.5,
                                    },
                                    "suggestion": {
                                        "latitude": FIXTURE_LATITUDE,
                                        "longitude": FIXTURE_LONGITUDE,
                                    },
                                }
                            },
                        }
                    }
                }
            },
        },
        422: {
            "model": SuitabilityValidationError,
            "description": (
                "Latitude or longitude is off the globe or has the wrong type. "
                "Each error names the field, the expected range, and a suggestion."
            ),
            "content": {
                "application/json": {
                    "examples": {
                        "off_globe": {
                            "summary": "Off the globe",
                            "value": {
                                "detail": [
                                    {
                                        "field": "latitude",
                                        "expected_range": LATITUDE_RANGE,
                                        "suggestion": f"Use a latitude from -90 to 90. {INSIDE_FIXTURE}",
                                        "message": f"latitude is off the globe. Expected range is {LATITUDE_RANGE}.",
                                    }
                                ]
                            },
                        },
                        "wrong_type": {
                            "summary": "Wrong type",
                            "value": {
                                "detail": [
                                    {
                                        "field": "latitude",
                                        "expected_range": LATITUDE_RANGE,
                                        "suggestion": f"Send latitude as a number from -90 to 90. {INSIDE_FIXTURE}",
                                        "message": f"latitude must be a number. Expected range is {LATITUDE_RANGE}.",
                                    }
                                ]
                            },
                        },
                    }
                }
            },
        },
    },
)
def suitability(
    body: Annotated[
        SuitabilityRequest,
        Body(
            openapi_examples={
                "inside_fixture_box": {
                    "summary": "Inside the fixture box",
                    "description": "Latitude -14 and longitude -68 fall inside the committed fixture grid.",
                    "value": {"latitude": FIXTURE_LATITUDE, "longitude": FIXTURE_LONGITUDE},
                },
                "invalid": {
                    "summary": "Invalid coordinates",
                    "description": (
                        "Latitude 120 is outside -90 to 90 and longitude 200 is outside -180 to 180. "
                        "The response is 422 and includes a suggestion."
                    ),
                    "value": {"latitude": 120.0, "longitude": 200.0},
                },
            }
        ),
    ],
) -> dict:
    artifact = _artifact()
    status, _values = locate(artifact.grid, body.longitude, body.latitude)
    if status == "outside":
        raise HTTPException(status_code=404, detail=outside_box_detail(artifact))
    try:
        return score_point(artifact, body.latitude, body.longitude)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/map")
def suitability_map() -> FileResponse:
    artifact = _artifact()
    path = artifact.suitability_path
    if not path.is_file():
        raise HTTPException(status_code=503, detail="Suitability GeoTIFF is not ready.")
    return FileResponse(
        path,
        media_type="image/tiff",
        filename="suitability.tif",
    )


@app.get("/cells", response_model=CellsResponse)
def cells() -> dict:
    artifact = _artifact()
    if not artifact.settings.database_url:
        raise HTTPException(status_code=503, detail="DATABASE_URL is not set.")
    from services.data.db import fetch_cell_counts

    try:
        counts = fetch_cell_counts(artifact.settings.database_url)
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Could not query occurrences.") from exc
    return {"cell_size_degrees": 1, "cells": counts}
