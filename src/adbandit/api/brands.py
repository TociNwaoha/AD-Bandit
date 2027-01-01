"""What the brand agent will know and remember. People can read and correct all of it."""

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from adbandit.api.deps import Access, Editor, Viewer
from adbandit.api.workspaces import Out
from adbandit.audit import record
from adbandit.errors import Conflict, NotFound
from adbandit.models import Brand, BrandMemory, Change, Experiment, now

router = APIRouter(prefix="/workspaces/{workspace_id}/brands", tags=["brands"])


class Profile(BaseModel):
    summary: str = Field(default="", max_length=5000)
    products: list[str] = []
    audience: str = Field(default="", max_length=2000)
    tone_of_voice: str = Field(default="", max_length=2000)
    words_to_avoid: list[str] = []
    website: str = Field(default="", max_length=2000)


class BrandIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    profile: Profile = Profile()


class BrandOut(Out):
    id: UUID
    name: str
    profile: Profile


class MemoryIn(BaseModel):
    kind: Literal["fact", "rule", "lesson"]
    content: str = Field(min_length=1, max_length=5000)
    experiment_id: UUID | None = None


class MemoryOut(Out):
    id: UUID
    kind: str
    content: str
    source: str
    experiment_id: UUID | None
    created_at: datetime
    replaced_at: datetime | None


class ExperimentIn(BaseModel):
    hypothesis: str = Field(min_length=1, max_length=2000)
    expected: str = Field(min_length=1, max_length=2000)
    change_id: UUID | None = None


class ResultIn(BaseModel):
    verdict: Literal["worked", "failed", "unclear"]
    outcome: str = Field(min_length=1, max_length=5000)
    what_went_wrong: str | None = Field(default=None, max_length=5000)
    evidence: dict[str, Any] = {}


class ExperimentOut(Out):
    id: UUID
    change_id: UUID | None
    hypothesis: str
    expected: str
    outcome: str | None
    what_went_wrong: str | None
    verdict: str
    evidence: dict[str, Any]
    created_at: datetime
    closed_at: datetime | None


def _brand(access: Access, brand_id: UUID) -> Brand:
    brand = access.session.get(Brand, brand_id)
    if brand is None:
        raise NotFound("brand not found")
    return brand


def _check_name_is_free(access: Access, name: str, brand_id: UUID | None = None) -> None:
    other = access.session.scalars(select(Brand).where(Brand.name == name)).first()
    if other and other.id != brand_id:
        raise Conflict("a brand with this name already exists")


@router.post("", status_code=201, response_model=BrandOut)
def create_brand(body: BrandIn, access: Editor) -> Brand:
    _check_name_is_free(access, body.name)
    brand = Brand(workspace_id=access.workspace_id, **body.model_dump())
    access.session.add(brand)
    access.session.flush()
    record(access.session, access.workspace_id, access.actor, "brand.created", brand.id)
    access.session.commit()
    return brand


@router.get("", response_model=list[BrandOut])
def list_brands(access: Viewer) -> Any:
    return access.session.scalars(select(Brand).order_by(Brand.name)).all()


@router.put("/{brand_id}", response_model=BrandOut)
def update_brand(brand_id: UUID, body: BrandIn, access: Editor) -> Brand:
    brand = _brand(access, brand_id)
    _check_name_is_free(access, body.name, brand_id)
    before = {"name": brand.name, "profile": brand.profile}
    brand.name, brand.profile = body.name, body.profile.model_dump()
    record(
        access.session,
        access.workspace_id,
        access.actor,
        "brand.updated",
        brand.id,
        {"before": before},
    )
    access.session.commit()
    return brand


@router.post("/{brand_id}/memories", status_code=201, response_model=MemoryOut)
def add_memory(
    brand_id: UUID, body: MemoryIn, access: Editor, replaces: UUID | None = None
) -> BrandMemory:
    """Remember something. Pass `replaces` to correct an older memory and keep its history."""
    _brand(access, brand_id)
    if body.experiment_id:
        _experiment(access, brand_id, body.experiment_id)
    if replaces:
        old = _memory(access, brand_id, replaces)
        if old.replaced_at:
            raise Conflict("this memory was already replaced")
        old.replaced_at = now()
    memory = BrandMemory(
        workspace_id=access.workspace_id, brand_id=brand_id, source="user", **body.model_dump()
    )
    access.session.add(memory)
    access.session.commit()
    return memory


@router.get("/{brand_id}/memories", response_model=list[MemoryOut])
def list_memories(brand_id: UUID, access: Viewer, include_replaced: bool = False) -> Any:
    _brand(access, brand_id)
    query = (
        select(BrandMemory).where(BrandMemory.brand_id == brand_id).order_by(BrandMemory.created_at)
    )
    if not include_replaced:
        query = query.where(BrandMemory.replaced_at.is_(None))
    return access.session.scalars(query).all()


@router.delete("/{brand_id}/memories/{memory_id}", status_code=204)
def forget(brand_id: UUID, memory_id: UUID, access: Editor) -> None:
    access.session.delete(_memory(access, brand_id, memory_id))
    record(access.session, access.workspace_id, access.actor, "memory.deleted", memory_id)
    access.session.commit()


@router.post("/{brand_id}/experiments", status_code=201, response_model=ExperimentOut)
def start_experiment(brand_id: UUID, body: ExperimentIn, access: Editor) -> Experiment:
    _brand(access, brand_id)
    if body.change_id and access.session.get(Change, body.change_id) is None:
        raise NotFound("change not found")
    experiment = Experiment(
        workspace_id=access.workspace_id, brand_id=brand_id, **body.model_dump()
    )
    access.session.add(experiment)
    access.session.commit()
    return experiment


@router.get("/{brand_id}/experiments", response_model=list[ExperimentOut])
def list_experiments(brand_id: UUID, access: Viewer) -> Any:
    _brand(access, brand_id)
    return access.session.scalars(
        select(Experiment)
        .where(Experiment.brand_id == brand_id)
        .order_by(Experiment.created_at.desc())
    ).all()


@router.post("/{brand_id}/experiments/{experiment_id}/result", response_model=ExperimentOut)
def record_result(
    brand_id: UUID, experiment_id: UUID, body: ResultIn, access: Editor
) -> Experiment:
    experiment = _experiment(access, brand_id, experiment_id)
    if experiment.verdict != "open":
        raise HTTPException(409, "this experiment already has a result")
    for key, value in body.model_dump().items():
        setattr(experiment, key, value)
    experiment.closed_at = now()
    access.session.commit()
    return experiment


def _memory(access: Access, brand_id: UUID, memory_id: UUID) -> BrandMemory:
    memory = access.session.get(BrandMemory, memory_id)
    if memory is None or memory.brand_id != brand_id:
        raise NotFound("memory not found")
    return memory


def _experiment(access: Access, brand_id: UUID, experiment_id: UUID) -> Experiment:
    experiment = access.session.get(Experiment, experiment_id)
    if experiment is None or experiment.brand_id != brand_id:
        raise NotFound("experiment not found")
    return experiment
