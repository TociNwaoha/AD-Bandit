from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text

from adbandit.api import brands, campaigns, connections, reports, workspaces
from adbandit.api.deps import Db
from adbandit.errors import Conflict, LimitExceeded, NotFound

app = FastAPI(title="Ad Bandit", version="0.1.0")
for module in (workspaces, connections, campaigns, reports, brands):
    app.include_router(module.router, prefix="/v1")


@app.exception_handler(NotFound)
def _not_found(request: Request, error: NotFound) -> JSONResponse:
    return JSONResponse({"detail": str(error)}, 404)


@app.exception_handler(Conflict)
def _conflict(request: Request, error: Conflict) -> JSONResponse:
    return JSONResponse({"detail": str(error)}, 409)


@app.exception_handler(LimitExceeded)
def _limit(request: Request, error: LimitExceeded) -> JSONResponse:
    return JSONResponse({"detail": "blocked by limits", "problems": error.problems}, 422)


@app.get("/healthz")
def health(session: Db) -> dict[str, str]:
    session.execute(text("SELECT 1"))
    return {"status": "ok"}
