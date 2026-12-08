from __future__ import annotations

import json
import os
import threading
import time
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request as UrlRequest, urlopen
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile, status
from fastapi.responses import FileResponse
from sqlalchemy import delete, event, func, inspect, select, update
from sqlalchemy.orm import Session

from .analytics import break_even, load_analysis, market_context, score_study, serialize_study, summarize_signals
from .auth import COOKIE_NAME, clear_session_cookie, get_account_from_request, hash_password, new_session, normalize_email, require_account, set_session_cookie, verify_password
from .dataset_import import normalize_rows, read_rows
from .db import Base, ROOT, engine, get_session
from .models import Account, AccountSession, Observation, SignalBatch, Study, utc_now
from .place_category_model import classify_place_names
from .salary_model import estimate_salary
from .schemas import AccountCredentials, DatasetImportResult, DatasetPreview, PlaceCategoryRequest, SalaryEstimateRequest, StudyComparison, StudyCreate, StudyUpdate
from .transit_sources import sources_for_city

MAX_UPLOAD_BYTES = int(os.getenv("SPOTWISE_MAX_UPLOAD_MB", "50")) * 1024 * 1024
MAX_UPLOAD_ROWS = int(os.getenv("SPOTWISE_MAX_UPLOAD_ROWS", "100000"))
_cassandra_cluster = None
_geocode_cache: dict[str, tuple[float, dict]] = {}
_geocode_lock = threading.Lock()
_last_geocode_request = 0.0
CITY_LEVEL_AREA_ALIASES = {
    "bengaluru": {"bengaluru", "bangalore", "banglore"},
    "mumbai": {"mumbai", "bombay"},
    "chennai": {"chennai", "madras"},
    "kolkata": {"kolkata", "calcutta"},
    "delhi ncr": {"delhi ncr", "delhi", "new delhi"},
}
MAP_CITY_CENTERS = {
    "ahmedabad": (23.0225, 72.5714), "bengaluru": (12.9716, 77.5946),
    "chennai": (13.0827, 80.2707), "delhi ncr": (28.6139, 77.2090),
    "hyderabad": (17.3850, 78.4867), "kolkata": (22.5726, 88.3639),
    "mumbai": (19.0760, 72.8777), "pune": (18.5204, 73.8567),
}
ALLOWED_CATEGORIES = {
    "footfall", "competition", "traffic", "parking", "transit",
    "worker_supply", "salary", "cost_of_living", "rent",
}


@event.listens_for(engine, "connect")
def _enable_sqlite_foreign_keys(connection, _record):
    if engine.dialect.name == "sqlite":
        cursor = connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    (ROOT / "data").mkdir(exist_ok=True)
    Base.metadata.create_all(bind=engine)
    _migrate_account_ownership()
    yield


app = FastAPI(
    title="SpotWise API",
    description="Business location research API with saved studies and user-imported local market signals.",
    version="1.0.0",
    lifespan=lifespan,
)


def _migrate_account_ownership() -> None:
    """Add nullable ownership columns to databases created before accounts existed."""
    inspector = inspect(engine)
    with engine.begin() as connection:
        for table in ("studies", "signal_batches"):
            if table not in inspector.get_table_names():
                continue
            columns = {column["name"] for column in inspector.get_columns(table)}
            if "owner_id" not in columns:
                connection.exec_driver_sql(
                    f"ALTER TABLE {table} ADD COLUMN owner_id INTEGER REFERENCES accounts(id) ON DELETE CASCADE"
                )


def optional_account(request: Request, session: Session = Depends(get_session)) -> Account | None:
    return get_account_from_request(request, session)


def signed_in_account(account: Account | None = Depends(optional_account)) -> Account:
    return require_account(account)


def _public_account(account: Account) -> dict:
    return {"id": account.id, "email": account.email, "created_at": account.created_at.isoformat() + "Z"}


@app.get("/api/v1/auth/me", tags=["accounts"])
def account_me(account: Account | None = Depends(optional_account)):
    return {"authenticated": account is not None, "account": _public_account(account) if account else None}


@app.post("/api/v1/auth/signup", status_code=status.HTTP_201_CREATED, tags=["accounts"])
def account_signup(body: AccountCredentials, request: Request, response: Response, session: Session = Depends(get_session)):
    email = normalize_email(body.email)
    if session.scalar(select(Account.id).where(Account.email == email)) is not None:
        raise HTTPException(status_code=409, detail="An account with this email already exists. Sign in instead.")
    account = Account(email=email, password_hash=hash_password(body.password))
    session.add(account)
    session.flush()
    if (session.scalar(select(func.count(Account.id))) or 0) == 1:
        # Preserve a pre-account single-user installation by giving its local
        # studies and imported batches to the first account created.
        session.execute(update(Study).where(Study.owner_id.is_(None)).values(owner_id=account.id))
        session.execute(update(SignalBatch).where(SignalBatch.owner_id.is_(None)).values(owner_id=account.id))
    token = new_session(session, account)
    session.commit()
    session.refresh(account)
    set_session_cookie(response, token, request)
    return {"authenticated": True, "account": _public_account(account)}


@app.post("/api/v1/auth/login", tags=["accounts"])
def account_login(body: AccountCredentials, request: Request, response: Response, session: Session = Depends(get_session)):
    email = normalize_email(body.email)
    account = session.scalar(select(Account).where(Account.email == email))
    if account is None or not verify_password(body.password, account.password_hash):
        raise HTTPException(status_code=401, detail="Email or password is incorrect.")
    token = new_session(session, account)
    session.commit()
    set_session_cookie(response, token, request)
    return {"authenticated": True, "account": _public_account(account)}


@app.post("/api/v1/auth/logout", tags=["accounts"])
def account_logout(request: Request, response: Response, session: Session = Depends(get_session)):
    token = request.cookies.get(COOKIE_NAME)
    if token:
        import hashlib
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        record = session.scalar(select(AccountSession).where(AccountSession.token_hash == token_hash))
        if record:
            session.delete(record)
            session.commit()
    clear_session_cookie(response, request)
    return {"authenticated": False}


def get_data() -> dict:
    try:
        return load_analysis()
    except FileNotFoundError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


def get_cassandra_session():
    """Create a lazy, process-wide Cassandra session when the optional store is configured."""
    global _cassandra_cluster
    contact_points = [value.strip() for value in os.getenv("SPOTWISE_CASSANDRA_CONTACT_POINTS", "").split(",") if value.strip()]
    if not contact_points:
        raise HTTPException(status_code=503, detail="The distributed summary store is not configured. Set SPOTWISE_CASSANDRA_CONTACT_POINTS to enable it.")
    try:
        from cassandra.cluster import Cluster
        if _cassandra_cluster is None:
            port = int(os.getenv("SPOTWISE_CASSANDRA_PORT", "9042"))
            _cassandra_cluster = Cluster(contact_points, port=port, connect_timeout=3)
        return _cassandra_cluster.connect("spotwise")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Cassandra is unavailable or its SpotWise schema has not been initialized.") from exc


def as_public_batch(batch: SignalBatch) -> dict:
    return {
        "id": batch.id,
        "name": batch.name,
        "category": batch.category,
        "filename": batch.filename,
        "source": batch.source,
        "row_count": batch.row_count,
        "imported_at": batch.imported_at.isoformat() + "Z",
    }


@app.get("/api/v1/health", tags=["system"])
def health(session: Session = Depends(get_session)):
    session.execute(select(func.count(Study.id)))
    return {"status": "ok", "database": engine.dialect.name, "analysis_file": load_analysis() is not None}


@app.get("/api/v1/markets", tags=["analysis"])
def markets(session: Session = Depends(get_session), data: dict = Depends(get_data), account: Account | None = Depends(optional_account)):
    default_businesses = [
        "Cafe / restaurant", "Retail shop", "Bakery / dessert shop", "Grocery / convenience store",
        "Clothing / fashion retail", "Pharmacy", "Salon / wellness", "Fitness studio",
        "Healthcare clinic", "Tutoring / education center", "Electronics shop",
        "Home goods / furniture", "Pet care / veterinary", "Coworking space",
        "Hotel / guesthouse", "Repair / local service", "Other local service",
    ]
    owner_id = account.id if account else None
    uploaded_markets = set(session.scalars(
        select(Observation.city).join(SignalBatch).where(SignalBatch.owner_id == owner_id).distinct()
    )) if owner_id is not None else set()
    imported_businesses = sorted({
        value.strip() for value in session.scalars(
            select(Observation.detail).join(SignalBatch).where(
                Observation.category == "competition", Observation.detail.is_not(None), SignalBatch.owner_id == owner_id
            )
        ) if value and value.strip()
    }, key=str.casefold) if owner_id is not None else []
    jobs = data.get("jobs", {}).get("cities", [])
    rail = data.get("rail", {}).get("cities", [])
    market_names = {item["name"] for item in jobs} | uploaded_markets
    coverage = []
    for city in sorted(market_names, key=str.casefold):
        signals = []
        if any(item["name"].casefold() == city.casefold() for item in jobs):
            signals.append("city-level jobs")
        if any(item["name"].casefold() == city.casefold() for item in rail):
            signals.append("2015 rail")
        if city.casefold() == "mumbai":
            signals.append("Mumbai-only residential rent")
        local_categories = sorted(set(session.scalars(
            select(Observation.category).join(SignalBatch).where(
                func.lower(Observation.city) == city.casefold(), SignalBatch.owner_id == owner_id
            )
        ))) if owner_id is not None else []
        if local_categories:
            signals.append(f"{len(local_categories)} imported local signal(s)")
        coverage.append({"city": city, "signals": signals or ["user-uploaded data only"]})
    return {
        "markets": sorted(market_names, key=str.casefold),
        "market_coverage": coverage,
        "business_types": default_businesses + [item for item in imported_businesses if item.casefold() not in {name.casefold() for name in default_businesses}],
        "dataset_business_types": imported_businesses,
    }


@app.get("/api/v1/areas", tags=["analysis"])
def areas(city: str = Query(min_length=2, max_length=90), session: Session = Depends(get_session), data: dict = Depends(get_data), account: Account | None = Depends(optional_account)):
    owner_id = account.id if account else None
    values = set(session.scalars(
        select(Observation.area).join(SignalBatch).where(
            func.lower(Observation.city) == city.casefold(), Observation.area != "Citywide", SignalBatch.owner_id == owner_id
        )
    )) if owner_id is not None else set()
    if owner_id is not None:
        values.update(session.scalars(select(Study.area).where(
            func.lower(Study.city) == city.casefold(), Study.area.is_not(None), Study.owner_id == owner_id
        )))
    if city.casefold() == "mumbai":
        values.update(item["name"] for item in data.get("rentals", {}).get("localities", []))
    if city.casefold() in {"bengaluru", "bangalore"}:
        values.update(item["market"] for item in data.get("commercialRentBenchmarks", {}).get("records", []))
    city_labels = CITY_LEVEL_AREA_ALIASES.get(city.strip().casefold(), {city.strip().casefold()})
    values = {area for area in values if area.strip().casefold() not in city_labels}
    return {"city": city, "areas": sorted(values, key=str.casefold)}


@app.get("/api/v1/map/location", tags=["maps"])
def map_location(query: str = Query(min_length=2, max_length=180)):
    """Resolve an explicitly submitted market search through public Nominatim."""
    global _last_geocode_request
    key = " ".join(query.casefold().split())
    now = time.monotonic()
    cached = _geocode_cache.get(key)
    if cached and now - cached[0] < 86_400:
        return cached[1]
    with _geocode_lock:
        now = time.monotonic()
        cached = _geocode_cache.get(key)
        if cached and now - cached[0] < 86_400:
            return cached[1]
        remaining = 1.05 - (now - _last_geocode_request)
        if remaining > 0:
            raise HTTPException(status_code=429, detail="Map lookup is limited to one request per second. Wait a moment and try again.")
        params = urlencode({"q": query, "format": "jsonv2", "limit": 1, "countrycodes": "in"})
        geocoder_url = os.getenv("SPOTWISE_MAP_GEOCODER_URL", "https://nominatim.openstreetmap.org/search").rstrip("?")
        request = UrlRequest(
            f"{geocoder_url}?{params}",
            headers={"User-Agent": "SpotWise/1.0 (https://github.com/bhuvanteja-0722/SpotWise)"},
        )
        _last_geocode_request = now
        try:
            with urlopen(request, timeout=8) as response:
                result = json.loads(response.read().decode("utf-8"))
        except (URLError, TimeoutError, json.JSONDecodeError):
            # Keep the map useful when the public geocoder is temporarily unavailable.
            # This is explicitly a city-center fallback, never an area-level estimate.
            city = query.rsplit(",", 2)[-2].strip().casefold() if "," in query else key
            aliases = {"bangalore": "bengaluru", "new delhi": "delhi ncr", "delhi": "delhi ncr"}
            city = aliases.get(city, city)
            center = MAP_CITY_CENTERS.get(city)
            if center is None:
                raise HTTPException(status_code=503, detail="Map search is unavailable. Open the selected place in an external map search.")
            payload = {"latitude": center[0], "longitude": center[1], "label": f"{city.title()} city center", "precision": "city_center_fallback"}
            _geocode_cache[key] = (time.monotonic(), payload)
            return payload
        if not result:
            raise HTTPException(status_code=404, detail="No map location matched. Try adding a neighborhood or nearby landmark.")
        place = result[0]
        payload = {"latitude": float(place["lat"]), "longitude": float(place["lon"]), "label": place.get("display_name", query), "precision": "geocoded"}
        if len(_geocode_cache) > 512:
            _geocode_cache.clear()
        _geocode_cache[key] = (time.monotonic(), payload)
        return payload


@app.get("/api/v1/map/observations", tags=["maps"])
def map_observations(
    city: str = Query(min_length=2, max_length=90),
    latitude: float = Query(ge=-90, le=90),
    longitude: float = Query(ge=-180, le=180),
    radius_km: float = Query(default=1, gt=0, le=50),
    session: Session = Depends(get_session),
    account: Account = Depends(signed_in_account),
):
    """Return only the signed-in account's geocoded rows for map markers."""
    import math
    latitude_margin = radius_km / 110.574
    longitude_margin = radius_km / (111.320 * max(abs(math.cos(math.radians(latitude))), 0.01))
    rows = session.scalars(
        select(Observation).join(SignalBatch, Observation.batch_id == SignalBatch.id).where(
            func.lower(Observation.city) == city.casefold(),
            SignalBatch.owner_id == account.id,
            Observation.latitude.between(latitude - latitude_margin, latitude + latitude_margin),
            Observation.longitude.between(longitude - longitude_margin, longitude + longitude_margin),
        ).order_by(Observation.id.desc()).limit(1000)
    )
    return {"city": city, "features": [
        {
            "latitude": row.latitude,
            "longitude": row.longitude,
            "category": row.category,
            "name": row.name or row.detail or row.metric,
            "detail": row.detail,
            "value": row.value,
            "unit": row.unit,
            "observed_at": row.observed_at.isoformat() if row.observed_at else None,
        }
        for row in rows
    ]}


@app.post("/api/v1/workforce/salary-estimate", tags=["workforce"])
def workforce_salary_estimate(body: SalaryEstimateRequest):
    try:
        return estimate_salary(body.city, body.job_title, body.skills, body.experience_years)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=503, detail="Salary model has not been trained. See the README training instructions.") from exc


@app.post("/api/v1/business/classify", tags=["business intelligence"])
def business_category_suggestions(body: PlaceCategoryRequest):
    try:
        return classify_place_names([name.strip() for name in body.names], body.city)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=503, detail="Place category model is not available. See the README model training instructions.") from exc


@app.get("/api/v1/dashboard", tags=["analysis"])
def dashboard(
    city: str = Query(default="Mumbai", min_length=2, max_length=90),
    area: str | None = Query(default=None, max_length=120),
    business_type: str | None = Query(default=None, max_length=80),
    session: Session = Depends(get_session),
    data: dict = Depends(get_data),
    account: Account | None = Depends(optional_account),
):
    owner_id = account.id if account else None
    return {
        "analysis": data,
        "selected_city": city,
        "selected_area": area,
        "market_context": market_context(data, city),
        "uploaded_signals": summarize_signals(session, city, area, business_type=business_type, owner_id=owner_id),
        "transit_sources": sources_for_city(city),
        "study_count": session.scalar(select(func.count(Study.id)).where(Study.owner_id == owner_id)) if owner_id is not None else 0,
        "dataset_count": session.scalar(select(func.count(SignalBatch.id)).where(SignalBatch.owner_id == owner_id)) if owner_id is not None else 0,
    }


@app.get("/api/v1/signals", tags=["analysis"])
def signals(
    city: str = Query(min_length=2, max_length=90),
    area: str | None = Query(default=None, max_length=120),
    business_type: str | None = Query(default=None, max_length=80),
    radius_km: float | None = Query(default=None, gt=0, le=50),
    latitude: float | None = Query(default=None, ge=-90, le=90),
    longitude: float | None = Query(default=None, ge=-180, le=180),
    session: Session = Depends(get_session),
    account: Account | None = Depends(optional_account),
):
    if (latitude is None) != (longitude is None):
        raise HTTPException(status_code=422, detail="Latitude and longitude must be provided together")
    return summarize_signals(session, city, area, radius_km, latitude, longitude, business_type, owner_id=account.id if account else None)


@app.get("/api/v1/data-sources", tags=["datasets"])
def data_sources(session: Session = Depends(get_session), data: dict = Depends(get_data), account: Account | None = Depends(optional_account)):
    uploaded = list(session.scalars(
        select(SignalBatch).where(SignalBatch.owner_id == account.id).order_by(SignalBatch.imported_at.desc())
    )) if account else []
    return {"kaggle_sources": data.get("sources", []), "uploaded_sources": [as_public_batch(item) for item in uploaded]}


@app.get("/api/v1/bigdata/summaries", tags=["big data pipeline"])
def bigdata_summaries(
    city: str = Query(min_length=2, max_length=90),
    category: str = Query(min_length=2, max_length=40),
):
    """Read the Spark-produced, area-level summary from optional Cassandra storage."""
    session = get_cassandra_session()
    try:
        rows = session.execute(
            "SELECT city, category, metric, area, unit, record_count, average_value, median_value, total_value, minimum_value, maximum_value, refreshed_at "
            "FROM area_signal_summary WHERE city = %s AND category = %s",
            (city, category.casefold()),
        )
        return {"city": city, "category": category.casefold(), "items": [
            {
                "city": row.city, "category": row.category, "metric": row.metric,
                "area": row.area, "unit": row.unit, "record_count": row.record_count,
                "average_value": row.average_value, "median_value": row.median_value,
                "total_value": row.total_value, "minimum_value": row.minimum_value,
                "maximum_value": row.maximum_value,
                "refreshed_at": row.refreshed_at.isoformat() if row.refreshed_at else None,
            }
            for row in rows
        ]}
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Could not read the requested Cassandra summaries. Check its status, schema, and city/category values.") from exc


def _read_and_clean_upload(category: str, filename: str, content: bytes, skip_duplicates: bool, normalize_labels: bool, dataset_city: str | None = None) -> dict:
    try:
        if Path(filename).suffix.casefold() == ".zip" and category != "transit":
            raise ValueError("Static GTFS ZIP files can only be imported as Public transport signals.")
        rows = read_rows(filename, content, MAX_UPLOAD_ROWS, dataset_city)
        return normalize_rows(rows, category, skip_duplicates, normalize_labels, MAX_UPLOAD_ROWS)
    except OverflowError as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    except UnicodeDecodeError as exc:
        raise HTTPException(status_code=415, detail="Text files must use UTF-8 encoding.") from exc
    except (ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        if isinstance(exc, HTTPException):
            raise
        raise HTTPException(status_code=422, detail=f"Could not read this file: {exc}") from exc


def _validate_import_category(category: str) -> str:
    category = category.strip().casefold()
    if category not in ALLOWED_CATEGORIES:
        raise HTTPException(status_code=422, detail=f"Choose a category from: {', '.join(sorted(ALLOWED_CATEGORIES))}")
    return category


async def _read_upload_file(file: UploadFile) -> tuple[str, bytes]:
    filename = Path(file.filename or "upload.csv").name[:180]
    content = await file.read(MAX_UPLOAD_BYTES + 1)
    await file.close()
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail=f"The file exceeds the {MAX_UPLOAD_BYTES // (1024 * 1024)} MB upload limit.")
    if not Path(filename).suffix:
        raise HTTPException(status_code=415, detail="Include a supported file extension: CSV, XLSX, JSON, JSONL, Parquet, or static GTFS ZIP.")
    return filename, content


@app.post("/api/v1/datasets/preview", response_model=DatasetPreview, tags=["datasets"])
async def preview_dataset(
    category: str = Form(...),
    dataset_city: str = Form(default="", max_length=90),
    skip_duplicates: bool = Form(default=True),
    normalize_labels: bool = Form(default=True),
    file: UploadFile = File(...),
    _account: Account = Depends(signed_in_account),
):
    category = _validate_import_category(category)
    filename, content = await _read_upload_file(file)
    scan = _read_and_clean_upload(category, filename, content, skip_duplicates, normalize_labels, dataset_city)
    return DatasetPreview(
        filename=filename, format=Path(filename).suffix.lstrip(".").upper(),
        **{key: scan[key] for key in ("scanned_rows", "clean_rows", "skipped_invalid_rows", "duplicates_removed", "geocoded_rows", "timestamped_rows", "minimum_value", "median_value", "maximum_value", "errors", "sample_rows")},
    )


@app.post("/api/v1/datasets/import", status_code=status.HTTP_201_CREATED, response_model=DatasetImportResult, tags=["datasets"])
async def import_dataset(
    category: str = Form(...),
    name: str = Form(..., min_length=2, max_length=120),
    source: str = Form(default="User supplied dataset", max_length=240),
    dataset_city: str = Form(default="", max_length=90),
    skip_duplicates: bool = Form(default=True),
    normalize_labels: bool = Form(default=True),
    file: UploadFile = File(...),
    session: Session = Depends(get_session),
    account: Account = Depends(signed_in_account),
):
    category = _validate_import_category(category)
    filename, content = await _read_upload_file(file)
    scan = _read_and_clean_upload(category, filename, content, skip_duplicates, normalize_labels, dataset_city)
    observations = scan["observations"]
    errors = scan["errors"]
    duplicates = scan["duplicates_removed"]
    if not observations:
        raise HTTPException(status_code=422, detail={"message": "No usable rows found.", "errors": errors[:10]})

    batch = SignalBatch(name=name.strip(), category=category, filename=filename, source=source.strip() or "User supplied dataset", row_count=len(observations), owner_id=account.id)
    session.add(batch)
    session.flush()
    for observation in observations:
        observation.batch_id = batch.id
    session.add_all(observations)
    session.commit()
    session.refresh(batch)
    warnings = [f"{len(errors):,} invalid row(s) were skipped; first issue: {errors[0]}."] if errors else []
    if duplicates:
        warnings.append(f"{duplicates:,} exact duplicate row(s) were removed.")
    warnings.append("Rows were validated and normalized into the local database; the original file is not retained.")
    return DatasetImportResult(
        id=batch.id, name=batch.name, category=batch.category, row_count=batch.row_count,
        imported_at=batch.imported_at.isoformat() + "Z", warnings=warnings,
        scanned_rows=scan["scanned_rows"], skipped_invalid_rows=scan["skipped_invalid_rows"], duplicates_removed=duplicates,
        geocoded_rows=scan["geocoded_rows"], timestamped_rows=scan["timestamped_rows"],
        minimum_value=scan["minimum_value"], median_value=scan["median_value"], maximum_value=scan["maximum_value"],
    )


@app.get("/api/v1/transport-sources", tags=["datasets"])
def transport_sources(city: str = Query(min_length=2, max_length=90)):
    return {"city": city, "feeds": sources_for_city(city)}

@app.delete("/api/v1/data-sources/{batch_id}", tags=["datasets"])
def delete_dataset(batch_id: int, session: Session = Depends(get_session), account: Account = Depends(signed_in_account)):
    batch = session.scalar(select(SignalBatch).where(SignalBatch.id == batch_id, SignalBatch.owner_id == account.id))
    if batch is None:
        raise HTTPException(status_code=404, detail="Dataset import not found")
    name = batch.name
    session.delete(batch)
    session.commit()
    return {"deleted": True, "name": name}


@app.get("/api/v1/studies", tags=["studies"])
def list_studies(session: Session = Depends(get_session), account: Account | None = Depends(optional_account)):
    if account is None:
        return {"studies": []}
    studies = list(session.scalars(select(Study).where(Study.owner_id == account.id).order_by(Study.updated_at.desc())))
    return {"studies": [serialize_study(session, study) for study in studies]}


@app.post("/api/v1/studies", status_code=status.HTTP_201_CREATED, tags=["studies"])
def create_study(body: StudyCreate, session: Session = Depends(get_session), data: dict = Depends(get_data), account: Account = Depends(signed_in_account)):
    study = Study(
        name=body.name.strip(), city=body.city.strip(), area=body.area.strip() if body.area else None,
        business_type=body.business_type.strip(), radius_km=body.radius_km, latitude=body.latitude,
        longitude=body.longitude, assumptions_json=json.dumps(body.assumptions), weights_json=json.dumps(body.weights),
        owner_id=account.id,
    )
    session.add(study)
    session.flush()
    study.results_json = json.dumps(score_study(session, study, data), ensure_ascii=False)
    session.commit()
    session.refresh(study)
    return serialize_study(session, study)


@app.get("/api/v1/studies/{study_id}", tags=["studies"])
def get_study(study_id: int, session: Session = Depends(get_session), account: Account = Depends(signed_in_account)):
    study = session.scalar(select(Study).where(Study.id == study_id, Study.owner_id == account.id))
    if study is None:
        raise HTTPException(status_code=404, detail="Study not found")
    return serialize_study(session, study)


@app.put("/api/v1/studies/{study_id}", tags=["studies"])
def update_study(study_id: int, body: StudyUpdate, session: Session = Depends(get_session), data: dict = Depends(get_data), account: Account = Depends(signed_in_account)):
    study = session.scalar(select(Study).where(Study.id == study_id, Study.owner_id == account.id))
    if study is None:
        raise HTTPException(status_code=404, detail="Study not found")
    updates = body.model_dump(exclude_unset=True)
    if "name" in updates:
        study.name = updates["name"].strip()
    if "assumptions" in updates:
        study.assumptions_json = json.dumps(updates["assumptions"] or {})
    if "weights" in updates:
        study.weights_json = json.dumps(updates["weights"] or {})
    study.updated_at = utc_now()
    study.results_json = json.dumps(score_study(session, study, data), ensure_ascii=False)
    session.commit()
    session.refresh(study)
    return serialize_study(session, study)


@app.delete("/api/v1/studies/{study_id}", tags=["studies"])
def delete_study(study_id: int, session: Session = Depends(get_session), account: Account = Depends(signed_in_account)):
    study = session.scalar(select(Study).where(Study.id == study_id, Study.owner_id == account.id))
    if study is None:
        raise HTTPException(status_code=404, detail="Study not found")
    name = study.name
    session.delete(study)
    session.commit()
    return {"deleted": True, "name": name}


@app.post("/api/v1/studies/compare", tags=["studies"])
def compare_studies(body: StudyComparison, session: Session = Depends(get_session), account: Account = Depends(signed_in_account)):
    if len(set(body.study_ids)) != len(body.study_ids):
        raise HTTPException(status_code=422, detail="Study IDs must be unique")
    studies = list(session.scalars(select(Study).where(Study.id.in_(body.study_ids), Study.owner_id == account.id)))
    by_id = {study.id: study for study in studies}
    missing = [study_id for study_id in body.study_ids if study_id not in by_id]
    if missing:
        raise HTTPException(status_code=404, detail={"missing_study_ids": missing})
    result = []
    for study_id in body.study_ids:
        study = by_id[study_id]
        output = serialize_study(session, study)
        output["results"] = score_study(session, study, load_analysis())
        result.append(output)
    return {"studies": result, "factor_keys": list(dict.fromkeys(key for study in result for key in study["results"]["factor_scores"]))}


@app.get("/api/v1/coverage", tags=["analysis"])
def coverage(city: str = Query(default="Mumbai", min_length=1, max_length=90), session: Session = Depends(get_session), data: dict = Depends(get_data), account: Account | None = Depends(optional_account)):
    # A category uploaded for a different city must never make this city's card appear covered.
    source_options = {
        "Commercial rent": ("Cushman & Wakefield Bengaluru Retail MarketBeat · Q3 2026", "https://assets.cushmanwakefield.com/-/media/cw/marketbeat-pdfs/2026/q3/apac-and-gc/bengaluru-retail-q3-2026.pdf?rev=50b06e88da194a1993c7f4776a06ec74", "12 prime Bengaluru high-street asking-rent benchmarks are included for ground-floor vanilla stores, on carpet-area basis. The source report's market data was collected through 25 September 2026. They do not cover all neighborhoods or unit types. NoBroker, 99acres, MagicBricks, Square Yards, and OLX listing searches are linked in the map panel, but portal listings are not ingested by SpotWise. The CPRI-O office index is shown separately as broad market context."),
        "Footfall": ("City mobility data portals and licensed pedestrian counts", "https://delhi.transportstack.in/data-services", "Some city feeds expose station or hourly counts with approval. No free, current neighborhood-wide feed was verified for all selected cities."),
        "Business competition": ("Overture Maps Places", "https://docs.overturemaps.org/guides/places/", "Global geocoded place listings, released monthly. Filter and deduplicate; listings are not a complete or verified live competitor census."),
        "Road traffic": ("IUDX and city open-data traffic feeds", "https://catalogue.iudx.org.in/", "Catalogues include city traffic resources; data availability, freshness, and access differ by city."),
        "Parking availability": ("IUDX Smart Parking and city mobility feeds", "https://iudx.org.in/cities/", "Some cities publish parking locations or occupancy. Live availability is city-specific and may require access."),
        "Local transit access": ("City-specific GTFS and mobility feeds", "https://mobilitydatabase.org/feeds?q=india", "Choose the selected city's current feed below; schedule feeds describe published service, not live vehicles."),
        "Operating costs and profit": ("MoSPI Consumer Price Index", "https://cpi.mospi.gov.in/", "Monthly consumer price indices give broad inflation/cost context, not business-specific costs or profit. Scenario inputs remain user assumptions."),
        "Worker availability": ("PLFS and city labor datasets", "https://microdata.gov.in/", "Official labor statistics are useful at broader geographies; local worker availability requires more granular data."),
        "Local wage signals": ("SpotWise job-posting benchmark and official labor statistics", "https://microdata.gov.in/", "Job postings are not verified wages or available workers; imported city and role coverage is required."),
        "Cost of living": ("MoSPI CPI and Household Consumption Expenditure Survey", "https://www.mospi.gov.in/", "Official indicators provide broad household context, not neighborhood-specific business operating costs."),
    }
    category_by_name = {
        "Footfall": "footfall", "Business competition": "competition", "Road traffic": "traffic", "Parking availability": "parking",
        "Commercial rent": "rent", "Local transit access": "transit", "Worker availability": "worker_supply",
        "Local wage signals": "salary", "Cost of living": "cost_of_living",
    }
    entries = list(data.get("coverageGaps", [])) + [
        {"name": "Worker availability", "status": "Missing", "need": "City-specific worker supply data; job postings are not worker counts"},
        {"name": "Local wage signals", "status": "Missing", "need": "Recent local wages matched to the role and monthly/annual units"},
        {"name": "Cost of living", "status": "Missing", "need": "Current local prices; CPI is broad context rather than a neighborhood measure"},
    ]
    owner_id = account.id if account else None
    items = []
    imported_categories = set()
    for entry in entries:
        name = entry["name"]
        category = category_by_name.get(name)
        records = 0
        area_records = 0
        if category:
            base_query = select(func.count(Observation.id)).join(SignalBatch).where(
                Observation.category == category, func.lower(Observation.city) == city.strip().lower(),
                SignalBatch.owner_id == owner_id,
            ) if owner_id is not None else None
            records = session.scalar(base_query) or 0 if base_query is not None else 0
            area_records = session.scalar(base_query.where(
                Observation.category == category, func.lower(Observation.city) == city.strip().lower(),
                Observation.area != "Citywide"
            )) or 0 if base_query is not None else 0
        source_name, source_url, source_note = source_options[name]
        if name == "Local transit access":
            city_feeds = sources_for_city(city)
            imported_batches = list(session.scalars(
                select(SignalBatch).join(Observation).where(
                    Observation.category == "transit", func.lower(Observation.city) == city.strip().lower(),
                    SignalBatch.owner_id == owner_id,
                ).distinct().order_by(SignalBatch.imported_at.desc())
            )) if owner_id is not None else []
            selected_feed = None
            if imported_batches:
                for batch in imported_batches:
                    selected_feed = next((feed for feed in city_feeds if any(
                        part.casefold() in batch.name.casefold()
                        for part in feed["name"].replace("·", " ").split()
                        if len(part) > 3 and part.casefold() not in {"gtfs", "schedule", "current", "feed", "transit"}
                    )), None)
                    if selected_feed:
                        break
            selected_feed = selected_feed or next((feed for feed in city_feeds if feed["kind"].startswith("GTFS")), city_feeds[0])
            source_name, source_url = selected_feed["name"], selected_feed["url"]
            source_note = f"{selected_feed['freshness']} {selected_feed['provenance']}"
            if imported_batches:
                source_note += f" Imported in SpotWise: {', '.join(batch.name for batch in imported_batches[:2])}."
        status = "Local data" if records else entry.get("status", "Missing")
        if records:
            imported_categories.add(category)
        items.append({
            **entry, "status": status, "source_name": source_name, "source_url": source_url,
            "source_note": source_note, "record_count": records, "area_record_count": area_records,
        })
    return {"city": city, "items": items, "imported_categories": sorted(imported_categories)}


@app.get("/", include_in_schema=False)
def home():
    return FileResponse(ROOT / "index.html")


@app.get("/app.js", include_in_schema=False)
def frontend_script():
    return FileResponse(ROOT / "app.js", media_type="text/javascript")


@app.get("/styles.css", include_in_schema=False)
def frontend_styles():
    return FileResponse(ROOT / "styles.css", media_type="text/css")


@app.get("/favicon.svg", include_in_schema=False)
def favicon():
    return FileResponse(ROOT / "favicon.svg", media_type="image/svg+xml")


@app.get("/data/import-template.csv", include_in_schema=False)
def import_template():
    return FileResponse(ROOT / "data" / "import-template.csv", media_type="text/csv", filename="spotwise-import-template.csv")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("backend.main:app", host=os.getenv("HOST", "127.0.0.1"), port=int(os.getenv("PORT", "8000")), reload=True)
