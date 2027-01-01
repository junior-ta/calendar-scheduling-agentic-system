"""Single-origin browser endpoints for the synthetic calendar."""

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Callable, Literal

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from agent.errors import ToolError
from agent.llm import BULLSAI_BASE_URL, BULLSAI_MODEL_ID, GatewayModel, Model
from agent.local_model import LocalEndpoint
from agent.tools import CalendarStore
from calendar_web.reviews import Reviews, display_event

ROOT = Path(__file__).resolve().parents[1]
STATIC = Path(__file__).with_name("static")


class LocalSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: Literal["local"]


class BullsAISelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: Literal["bullsai"]
    api_key: SecretStr = Field(min_length=1, max_length=4096)
    model_id: str = Field(default=BULLSAI_MODEL_ID, min_length=1, max_length=150,
                          pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$")

    @field_validator("api_key")
    @classmethod
    def validate_key(cls, key):
        if not all("!" <= char <= "~" for char in key.get_secret_value()):
            raise ValueError("Enter a valid API key.")
        return key

    def create_model(self) -> Model:
        return GatewayModel(BULLSAI_BASE_URL, self.model_id, self.api_key.get_secret_value(),
                            reasoning_effort="low", direct=True)


class SchedulingText(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=10000)
    model: Annotated[LocalSelection | BullsAISelection, Field(discriminator="provider")] = (
        LocalSelection(provider="local")
    )

    @field_validator("text")
    @classmethod
    def strip_text(cls, text):
        if not text.strip():
            raise ValueError("Enter a scheduling request.")
        return text.strip()


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["approve", "cancel"]


def create_app(*, data_dir: Path = ROOT / "data", log_dir: Path = ROOT / "runs" / "web",
               port: int = 8000, model_factory: Callable[[], Model] | None = None,
               health_check: Callable[[], str] | None = None, review_seconds: float = 600) -> FastAPI:
    store = CalendarStore(data_dir)
    factory = model_factory or (lambda: LocalEndpoint.from_environment().create_model())
    health = health_check or (lambda: LocalEndpoint.from_environment().select_model())
    reviews = Reviews(store, log_dir, review_seconds)

    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            reviews.close()

    app = FastAPI(lifespan=lifespan, openapi_url=None)
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    if port == 80:
        hosts.update({"127.0.0.1", "localhost"})

    @app.middleware("http")
    async def local_requests(request: Request, call_next):
        host = request.headers.get("host")
        if host not in hosts:
            return JSONResponse({"message": "Use the calendar's loopback address."}, status_code=403)
        if request.method == "POST":
            media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if request.headers.get("origin") != f"http://{host}" or media_type != "application/json":
                return JSONResponse({"message": "Same-origin JSON required."}, status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        return response

    @app.exception_handler(ToolError)
    async def tool_error(request, exc):
        status = {"busy": 409, "review_missing": 404, "review_closed": 409}.get(exc.code, 503)
        return JSONResponse({"message": str(exc), "error_code": exc.code}, status_code=status)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exc):
        # Validation errors can contain the original payload, including a key.
        return JSONResponse({"message": "Check the request and model settings."}, status_code=422)

    @app.get("/")
    def home():
        return FileResponse(STATIC / "index.html")

    @app.get("/api/calendar")
    def calendar():
        policy = store.load_policy()
        snapshot = store.load()
        return {"events": [display_event(event, policy.tz) for event in snapshot.events],
                "timezone": policy.timezone_name,
                "initial_week": "2026-11-09", "initial_day": "2026-11-10",
                "sample_request": (ROOT / "demo" / "request.txt").read_text(encoding="utf-8").strip()}

    @app.get("/api/health")
    def model_health():
        try:
            return {"available": True, "model": health()}
        except ToolError as exc:
            return {"available": False, "message": str(exc), "error_code": exc.code}

    @app.post("/api/requests", status_code=202)
    def submit(body: SchedulingText):
        selection = body.model
        selected_factory = selection.create_model if isinstance(selection, BullsAISelection) else factory
        return reviews.start(body.text, selection.provider, selected_factory)

    @app.get("/api/requests/{run_id}")
    def status(run_id: str):
        return reviews.status(run_id)

    @app.post("/api/requests/{run_id}/decision", status_code=202)
    def decide(run_id: str, body: Decision):
        return reviews.decide(run_id, body.decision)

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app
