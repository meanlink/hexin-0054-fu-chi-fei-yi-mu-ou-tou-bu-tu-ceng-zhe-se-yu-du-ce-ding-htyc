from datetime import datetime, date
from decimal import Decimal

from core.errors import DomainError


def json_safe(value):
    """Convert psycopg row values (timestamps/Decimals) into JSON-native data."""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {k: json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    return value


def get(conn, key, *, lock=False):
    sql = "SELECT * FROM coating_samples WHERE id=%s" + (" FOR UPDATE" if lock else "")
    row = conn.execute(sql, (key,)).fetchone()
    if not row:
        raise DomainError(404, "Puppet coating sample not found")
    return row


def _zone_analysis(conn, key):
    return conn.execute(
        "SELECT s.*,z.label FROM sample_zone_analysis s JOIN coating_samples c ON c.id=s.sample_id "
        "JOIN head_zones z ON z.head_id=c.head_id AND z.ordinal=s.zone WHERE s.sample_id=%s ORDER BY s.zone",
        (key,),
    ).fetchall()


def _rework_orders(conn, key):
    return conn.execute(
        "SELECT * FROM coat_rework WHERE source_sample_id=%s ORDER BY id", (key,)
    ).fetchall()


def _current_rework(orders):
    active = [o for o in orders if o["state"] in ("awaiting", "measured")]
    if active:
        return active[-1]
    return orders[-1] if orders else None


def _angle_detail(conn, key):
    rounds = conn.execute(
        "SELECT * FROM sample_angle_rounds WHERE sample_id=%s ORDER BY id", (key,)
    ).fetchall()
    events = conn.execute(
        "SELECT * FROM sample_angle_scrap_events WHERE sample_id=%s ORDER BY id", (key,)
    ).fetchall()
    snapshots = conn.execute(
        "SELECT * FROM sample_verdict_snapshots WHERE sample_id=%s ORDER BY id", (key,)
    ).fetchall()
    supplements = conn.execute(
        "SELECT * FROM sample_angle_supplements WHERE sample_id=%s ORDER BY angle", (key,)
    ).fetchall()
    events_by_round = {}
    for event in events:
        events_by_round.setdefault(event["round_id"], []).append(event)
    supplements_by_round = {}
    for item in supplements:
        supplements_by_round.setdefault(item["round_id"], []).append(item)
    round_views = []
    for rnd in rounds:
        round_views.append({
            **rnd,
            "scrap_events": events_by_round.get(rnd["id"], []),
            "supplements": supplements_by_round.get(rnd["id"], []),
        })
    return {
        "angle_rounds": round_views,
        "angle_scrap_events": events,
        "angle_supplements": supplements,
        "verdict_snapshots": snapshots,
    }


def detail(conn, key):
    row = get(conn, key)
    regions = _zone_analysis(conn, key)
    orders = _rework_orders(conn, key)
    angle = _angle_detail(conn, key)
    return json_safe({
        **row,
        "zone_analysis": regions,
        "rework": _current_rework(orders),
        "rework_orders": orders,
        **angle,
    })


def create(conn, head_id, actor, body, thickness, job_id):
    return conn.execute(
        "INSERT INTO coating_samples(head_id,recipe_id,job_id,sample_code,operator_id,coats,thickness_mm,scan_values) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *",
        (head_id, body.recipe_id, job_id, body.sample_code, actor, body.coats, thickness,
         [x for angle in body.scan for x in angle]),
    ).fetchone()


def apply(conn, key, state, metrics, regions):
    """Replace the current verdict for a sample (initial analysis or angle-round recompute)."""
    conn.execute(
        "UPDATE coating_samples SET state=%s,background_error=%s,sparse_peak=%s,decomposition_error=%s,"
        "low_rank=%s WHERE id=%s",
        (state, metrics["background_error"], metrics["sparse_peak"], metrics["decomposition_error"],
         metrics["low_rank"], key),
    )
    conn.execute("DELETE FROM sample_zone_analysis WHERE sample_id=%s", (key,))
    with conn.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO sample_zone_analysis(sample_id,zone,background_mean,bleed_peak,needs_touchup) "
            "VALUES (%s,%s,%s,%s,%s)", [(key, *row) for row in regions],
        )
