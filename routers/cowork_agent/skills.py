"""
Skill endpoints: what a project's agents load, and installing skills.

``GET /api/xo-projects/{project_id}/skills`` lists the skills each installed
runtime loads for the project, read where it loads them
(``skill_inventory``).

``GET /api/skills/catalog`` lists installable skills; ``POST
/api/skills/install`` installs either a catalogued skill (``{name, project?}``:
runs its server-defined commands, blocking, and returns a pass/fail summary
with step counts) or skills from a GitHub preview (``{preview_id, skills,
project?, replace?}``). Clients send only a skill name for the catalog —
commands live in ``config/skills/catalog.json``, and neither command text nor
command output is echoed back (output can leak embedded paths/tokens);
failed-step output goes to the server log instead.

``POST /api/skills/sources/preview`` shallow-clones a github.com repo and
lists its skills, pinned to a commit, for the person to confirm
(``skill_sources``: nothing from the repo runs).

With ``project`` an install goes into the project's ``.agents/skills``,
otherwise into ``~/.agents/skills``; either way each skill is linked into
every installed runtime (``links``).

The ``GET /api/skills`` stub in ``misc.py`` is a separate frontend contract
and stays untouched.
"""

import asyncio
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, model_validator

from routers.cowork_agent.bff.errors import ForbidExtra, http_error
from services.cowork_agent import skill_catalog, skill_inventory, skill_sources
from services.errors import ServiceError
from services.project_files.address import project_root

router = APIRouter()


class InstallRequest(BaseModel):
    name: Optional[str] = None
    project: Optional[str] = Field(None, min_length=1, max_length=200)
    preview_id: Optional[str] = Field(None, max_length=64)
    skills: Optional[list[str]] = Field(None, max_length=skill_sources.MAX_SKILLS)
    replace: bool = False

    @model_validator(mode="after")
    def _one_source(self) -> "InstallRequest":
        if (self.name is None) == (self.preview_id is None):
            raise ValueError("Send either name (a catalog skill) or preview_id (a GitHub preview).")
        if self.preview_id is not None and not self.skills:
            raise ValueError("Choose at least one skill from the preview.")
        return self


class PreviewRequest(ForbidExtra):
    repo: str = Field(min_length=1, max_length=500)
    ref: Optional[str] = Field(None, max_length=200)


def _project_folder(project: Optional[str]):
    return project_root(project)[1] if project is not None else None


@router.get("/api/xo-projects/{project_id}/skills")
async def project_skills(project_id: str) -> dict:
    try:
        pid, root = project_root(project_id)
    except ServiceError as exc:
        raise http_error(exc)
    return await asyncio.to_thread(skill_inventory.listing, pid, root)


@router.get("/api/skills/catalog")
def list_catalog():
    return [
        {
            "name": entry["name"],
            "description": entry["description"],
            "steps_total": len(entry["commands"]),
            "timeout_seconds": entry["timeout_seconds"],
            "scopes": entry["scopes"],
            "skills": entry["skills"],
        }
        for entry in skill_catalog.load_catalog().values()
    ]


@router.post("/api/skills/sources/preview")
async def preview_source(body: PreviewRequest) -> dict:
    try:
        return await skill_sources.preview(body.repo, body.ref)
    except ServiceError as exc:
        raise http_error(exc)


@router.post("/api/skills/install")
async def install_skill(req: InstallRequest):
    try:
        project = _project_folder(req.project)
        if req.preview_id is not None:
            return await skill_sources.install(req.preview_id, req.skills or [], project, req.replace)
    except ServiceError as exc:
        raise http_error(exc)
    try:
        result = await skill_catalog.install(req.name, project=project)
    except skill_catalog.UnknownSkillError:
        raise HTTPException(
            status_code=404,
            detail=f"unknown skill {req.name!r}: add it to config/skills/catalog.json first",
        )
    except skill_catalog.InstallInProgressError:
        raise HTTPException(
            status_code=409,
            detail=f"an install for {req.name!r} is already running",
        )
    except skill_catalog.ScopeUnsupportedError:
        raise HTTPException(
            status_code=409,
            detail={"code": "scope_unsupported", "message": f"{req.name!r} can only be installed for this "
                                                            "machine, not into a project."},
        )
    # Per-step stdout/stderr stays server-side (see module docstring).
    return {key: result[key] for key in ("name", "ok", "summary", "steps_total", "steps_run", "links")}
