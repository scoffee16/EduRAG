"""Version 1 API router."""

from __future__ import annotations

from fastapi import APIRouter

from edurage.api.v1.endpoints import (
    auth,
    courses,
    documents,
    health,
    history,
    query,
    showcase,
    upload,
)

router = APIRouter()
router.include_router(auth.router)
router.include_router(showcase.router)
router.include_router(health.router)
router.include_router(upload.router)
router.include_router(query.router)
router.include_router(history.router)
router.include_router(documents.router)
router.include_router(courses.router)
