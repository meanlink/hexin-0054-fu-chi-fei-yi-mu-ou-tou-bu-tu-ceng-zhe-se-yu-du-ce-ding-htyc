from core.errors import DomainError
from core.jobs import enqueue

from domain import heads, sample_store, zone_policy

TASK = "separate_coating_bleed"


def queue(conn, head_id, body, actor):
    head = heads.get(conn, head_id, lock=True)
    if heads.selection(conn, head_id) is not None:
        raise DomainError(409, "An archived head pattern no longer needs experimental samples")
    recipe = heads.recipe(conn, body.recipe_id)
    if recipe["substrate"] != head["substrate"]:
        raise DomainError(409, "The coupon substrate must match the puppet head")
    thickness = round(recipe["coat_mm"] * body.coats, 8)
    if thickness > head["thickness_limit_mm"]:
        raise DomainError(409, "Projected coating would exceed the interchangeable head seam allowance")

    job = enqueue(conn, TASK, {})
    record = sample_store.create(conn, head_id, actor, body, thickness, job["id"])
    conn.execute(
        "UPDATE jobs SET payload=jsonb_build_object('sample_id',%s::bigint,'epoch',0) WHERE id=%s",
        (record["id"], job["id"]),
    )
    return record


def open_source_order(conn, sample_id, head_id, state, regions, *, epoch=0, round_id=None):
    """Create the rework order implied by a verdict, with one active order per source sample.

    Returns the order id (existing active order is reused so retries never duplicate tickets).
    """
    if state == "ready":
        return None
    full = state == "rework_full"
    zones = list(range(8)) if full else [int(i) for i, _, _, hit in regions if hit]
    existing = conn.execute(
        "SELECT id FROM coat_rework WHERE source_sample_id=%s AND state IN ('awaiting','measured') "
        "ORDER BY id FOR UPDATE",
        (sample_id,),
    ).fetchone()
    if existing is not None:
        return existing["id"]
    row = conn.execute(
        "INSERT INTO coat_rework(source_sample_id,head_id,scope,zones,epoch,round_id) "
        "VALUES (%s,%s,%s,%s,%s,%s) RETURNING id",
        (sample_id, head_id, "full" if full else "local", zones, epoch, round_id),
    ).fetchone()
    return row["id"]


def execute(conn, sample_id, expected_epoch=0):
    sample = sample_store.get(conn, sample_id, lock=True)
    # 标废生效会抬升判定代次：入队时的旧分解即使晚完成，也不得覆盖新状态或开单。
    if sample["analysis_epoch"] != expected_epoch:
        return {
            "skipped": "stale_analysis_epoch",
            "sample_id": sample_id,
            "expected_epoch": expected_epoch,
            "current_epoch": sample["analysis_epoch"],
        }
    head = heads.get(conn, sample["head_id"])
    measured_zones = heads.zones(conn, head["id"])
    state, metrics, regions = zone_policy.classify(
        sample["scan_values"], [z["aim_reflectance"] for z in measured_zones], head)
    sample_store.apply(conn, sample_id, state, metrics, regions)
    open_source_order(conn, sample_id, head["id"], state, regions, epoch=expected_epoch)
    # 该试样本身是某张回样单的回样件时，回样扫描结论用来关闭原单。
    conn.execute("UPDATE coat_rework SET state=%s WHERE replacement_id=%s AND state='measured'",
                 ("succeeded" if state == "ready" else "superseded", sample_id))
    return sample_store.detail(conn, sample_id)
