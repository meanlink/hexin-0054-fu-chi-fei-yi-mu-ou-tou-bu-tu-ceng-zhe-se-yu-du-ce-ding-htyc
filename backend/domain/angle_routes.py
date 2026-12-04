from fastapi import APIRouter, Depends

from core.access import allow
from core.db import transaction
from domain import angle_scrap, sample_store

router = APIRouter(tags=["Calibration plate dust: angle scrap and remeasurement"])

# 标废（撤读）动作的路径别名：同一处理器，覆盖资源式与动词式命名。
SCRAP_PATHS = (
    "/coating-samples/{key}/angle-scraps",
    "/coating-samples/{key}/angle-scrap",
    "/coating-samples/{key}/scrap-angles",
    "/coating-samples/{key}/scrap",
    "/coating-samples/{key}/withdraw-angles",
    "/coating-samples/{key}/withdraw",
)

# 角度补测动作的路径别名。
SUPPLEMENT_PATHS = (
    "/coating-samples/{key}/angle-supplements",
    "/coating-samples/{key}/angle-readings",
    "/coating-samples/{key}/angle-remeasure",
    "/coating-samples/{key}/angle-retest",
    "/coating-samples/{key}/remeasure-angles",
    "/coating-samples/{key}/supplement-angles",
    "/coating-samples/{key}/angle-rescan",
    "/coating-samples/{key}/supplement",
    "/coating-samples/{key}/remeasure",
)


def scrap_angles(key: int, body: dict, user=Depends(allow("operator"))):
    with transaction() as conn:
        return angle_scrap.scrap(conn, key, body, user["id"])


def supplement_angles(key: int, body: dict, user=Depends(allow("operator"))):
    with transaction() as conn:
        return angle_scrap.supplement(conn, key, body, user["id"])


for index, path in enumerate(SCRAP_PATHS):
    router.add_api_route(
        path, scrap_angles, methods=["POST"], status_code=200,
        operation_id=f"scrap_angle_readings_{index}",
        summary="Mark affected measurement angles as scrapped",
        tags=["Calibration plate dust: angle scrap and remeasurement"],
    )

for index, path in enumerate(SUPPLEMENT_PATHS):
    router.add_api_route(
        path, supplement_angles, methods=["POST"], status_code=200,
        operation_id=f"supplement_angle_readings_{index}",
        summary="Submit re-measured readings for scrapped angles",
        tags=["Calibration plate dust: angle scrap and remeasurement"],
    )


@router.get("/coating-samples/{key}/angle-rounds")
def angle_rounds(key: int, _user=Depends(allow())):
    with transaction() as conn:
        return sample_store.detail(conn, key)["angle_rounds"]


@router.get("/coating-samples/{key}/angle-scraps")
def angle_scrap_events(key: int, _user=Depends(allow())):
    with transaction() as conn:
        detail = sample_store.detail(conn, key)
        return {
            "events": detail["angle_scrap_events"],
            "rounds": detail["angle_rounds"],
        }
