from fastapi import APIRouter

from domain import angle_routes, pattern_routes, sample_routes

router = APIRouter()
router.include_router(pattern_routes.router)
router.include_router(sample_routes.router)
router.include_router(angle_routes.router)
