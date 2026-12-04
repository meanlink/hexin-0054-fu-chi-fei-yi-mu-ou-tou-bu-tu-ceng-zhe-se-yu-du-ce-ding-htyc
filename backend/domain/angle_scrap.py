"""校准板沾灰后的测角标废与角度补测领域逻辑。

状态口径：
- 标废以“轮次”(sample_angle_rounds) 组织：一次标废开启开放轮次，同一轮内追加标废并入。
- 标废生效即抬升 coating_samples.analysis_epoch 并把试样置为 angle_pending；
  旧分解任务携带旧 epoch，晚完成时在 samples.execute / execute_round 中被代次守卫丢弃。
- 被撤读数原样保留在 coating_samples.scan_values；撤读瞬间的判定快照入
  sample_verdict_snapshots；标废事件入 sample_angle_scrap_events（原读数与判定留底）。
- 只有轮次内全部失准角度都有补测值后才入队重分解；补测提交按 (sample, angle) upsert，
  完成轮次的重复提交走幂等返回，绝不重复入队/开单。
"""

from psycopg.types.json import Jsonb

from core.errors import DomainError
from core.jobs import enqueue

from domain import heads, sample_store, samples, zone_policy

TASK = "remeasure_angle_round"
ANGLE_COUNT = 5
ZONE_COUNT = 8


# --------------------------------------------------------------------------- #
# 请求体归一化（兼容多种自然的请求形状）
# --------------------------------------------------------------------------- #

def _angle_index(value):
    if isinstance(value, bool):
        raise DomainError(422, "角度序号必须是 0..4 的整数")
    if isinstance(value, int):
        index = value
    elif isinstance(value, float) and value.is_integer():
        index = int(value)
    elif isinstance(value, str) and value.strip().lstrip("-").isdigit():
        index = int(value.strip())
    else:
        raise DomainError(422, "角度序号必须是 0..4 的整数")
    if not 0 <= index < ANGLE_COUNT:
        raise DomainError(422, f"角度序号必须在 0..{ANGLE_COUNT - 1} 之间")
    return index


def _angle_list(value):
    if value is None:
        return []
    if isinstance(value, (int, float, str)) and not isinstance(value, bool):
        return [_angle_index(value)]
    if isinstance(value, (list, tuple)):
        return [_angle_index(item) for item in value]
    raise DomainError(422, "angles 必须是角度序号或角度序号列表")


def parse_scrap_angles(body):
    if not isinstance(body, dict):
        raise DomainError(422, "请求体必须是 JSON 对象")
    angles = _angle_list(body.get("angles"))
    if body.get("angle") is not None:
        angles.extend(_angle_list(body.get("angle")))
    if not angles:
        raise DomainError(422, "请至少指定一个受校准板沾灰影响的测角（angles: [0..4]）")
    return sorted(set(angles))


def _reflectance_row(values, where):
    if not isinstance(values, (list, tuple)) or len(values) != ZONE_COUNT:
        raise DomainError(422, f"{where} 必须包含 {ZONE_COUNT} 个区域反射值")
    row = []
    for pos, value in enumerate(values):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise DomainError(422, f"{where} 第 {pos + 1} 个反射值必须是数字")
        number = float(value)
        if number != number or number in (float("inf"), float("-inf")) or not 0.0 <= number <= 1.0:
            raise DomainError(422, f"{where} 第 {pos + 1} 个反射值必须在 0..1 之间")
        row.append(number)
    return row


def _reading_from_object(item):
    if not isinstance(item, dict):
        raise DomainError(422, "补测读数必须是 {angle, values:[8]} 对象")
    angle = item.get("angle", item.get("angle_index", item.get("ordinal")))
    if angle is None:
        raise DomainError(422, "补测读数缺少 angle（0..4）")
    angle = _angle_index(angle)
    values = item.get("values", item.get("reflectance", item.get("reading", item.get("row", item.get("scan")))))
    return angle, _reflectance_row(values, f"角度 {angle} 的补测读数")


def parse_readings(body):
    """Return a deduped list of (angle, eight_values) for a supplementary submission."""
    if not isinstance(body, dict):
        raise DomainError(422, "请求体必须是 JSON 对象")
    raw_readings = body.get("readings", body.get("supplements", body.get("rows")))
    if raw_readings is None and isinstance(body.get("angles"), list) and body["angles"] \
            and isinstance(body["angles"][0], dict):
        raw_readings = body["angles"]

    readings = []
    if raw_readings is not None:
        if not isinstance(raw_readings, (list, tuple)):
            raise DomainError(422, "readings 必须是读数列表")
        for item in raw_readings:
            if isinstance(item, (list, tuple)) and len(item) == 2 and isinstance(item[1], (list, tuple)):
                angle = _angle_index(item[0])
                readings.append((angle, _reflectance_row(item[1], f"角度 {angle} 的补测读数")))
            else:
                readings.append(_reading_from_object(item))

    if body.get("angle") is not None and body.get("values") is not None:
        readings.append((_angle_index(body["angle"]),
                         _reflectance_row(body["values"], f"角度 {body.get('angle')} 的补测读数")))

    scan = body.get("scan")
    selector = body.get("touched_angles", body.get("angle_indices"))
    if scan is not None:
        if not isinstance(scan, (list, tuple)) or len(scan) != ANGLE_COUNT:
            raise DomainError(422, f"scan 必须是 {ANGLE_COUNT} 行、每行 {ZONE_COUNT} 个值的矩阵")
        rows = [_reflectance_row(row, f"scan 第 {i + 1} 行") for i, row in enumerate(scan)]
        if selector is not None:
            indices = _angle_list(selector)
        else:
            indices = list(range(ANGLE_COUNT))
        for angle in indices:
            readings.append((angle, rows[angle]))

    if not readings:
        raise DomainError(422, "请提交至少一个失准角度的补测读数")

    merged = {}
    order = []
    for angle, values in readings:
        if angle not in merged:
            order.append(angle)
        merged[angle] = values
    return [(angle, merged[angle]) for angle in sorted(order)]


# --------------------------------------------------------------------------- #
# 保护范围：已交回样的原试样、回样件、已留样头版一律不改测
# --------------------------------------------------------------------------- #

def guard_untouchable(conn, sample):
    if sample["state"] == "archived":
        raise DomainError(409, "该试样已随头版留样归档，测角不再标废改测")
    if heads.selection(conn, sample["head_id"]) is not None:
        raise DomainError(409, "该头版已有唯一留样归档，受影响测角不再改测")
    if conn.execute("SELECT 1 FROM coat_rework WHERE replacement_id=%s LIMIT 1",
                    (sample["id"],)).fetchone() is not None:
        raise DomainError(409, "回样件是独立新试样，不参与测角标废与补测")
    if conn.execute(
        "SELECT 1 FROM coat_rework WHERE source_sample_id=%s AND replacement_id IS NOT NULL LIMIT 1",
        (sample["id"],),
    ).fetchone() is not None:
        raise DomainError(409, "该原试样已交回样，按规则不再改测受影响角度")


def snapshot_verdict(conn, sample, epoch):
    zones = conn.execute(
        "SELECT s.zone, s.background_mean, s.bleed_peak, s.needs_touchup, z.label "
        "FROM sample_zone_analysis s "
        "JOIN coating_samples c ON c.id = s.sample_id "
        "JOIN head_zones z ON z.head_id = c.head_id AND z.ordinal = s.zone "
        "WHERE s.sample_id=%s ORDER BY s.zone",
        (sample["id"],),
    ).fetchall()
    conn.execute(
        "INSERT INTO sample_verdict_snapshots("
        "sample_id,epoch,state,background_error,sparse_peak,decomposition_error,low_rank,zones,trigger) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'angle_scrap')",
        (sample["id"], epoch, sample["state"], sample["background_error"], sample["sparse_peak"],
         sample["decomposition_error"], sample["low_rank"],
         Jsonb([dict(zone) for zone in zones])),
    )


def cancel_awaiting_orders(conn, sample_id, reason):
    return conn.execute(
        "UPDATE coat_rework SET state='cancelled', cancelled_at=now(), cancel_reason=%s "
        "WHERE source_sample_id=%s AND state='awaiting' "
        "RETURNING id, source_sample_id, head_id, scope, zones, state",
        (reason or "calibration_plate_dust", sample_id),
    ).fetchall()


# --------------------------------------------------------------------------- #
# 标废
# --------------------------------------------------------------------------- #

def scrap(conn, key, body, actor):
    angles = parse_scrap_angles(body)
    reason = str(body.get("reason") or body.get("note") or "").strip()[:250]

    sample = sample_store.get(conn, key)
    heads.get(conn, sample["head_id"], lock=True)
    sample = sample_store.get(conn, key, lock=True)
    guard_untouchable(conn, sample)

    open_round = conn.execute(
        "SELECT * FROM sample_angle_rounds WHERE sample_id=%s AND status='open' FOR UPDATE",
        (key,),
    ).fetchone()

    if open_round is None:
        epoch = int(sample["analysis_epoch"]) + 1
        rnd = conn.execute(
            "INSERT INTO sample_angle_rounds(sample_id,epoch,withdrawn_angles,filled_angles) "
            "VALUES (%s,%s,%s,'{}') RETURNING *",
            (key, epoch, angles),
        ).fetchone()
        # 撤读前的旧分解结果与判定留底（原 scan_values 始终不改动）。
        snapshot_verdict(conn, sample, epoch)
        cancelled = cancel_awaiting_orders(conn, key, reason)
    else:
        epoch = int(open_round["epoch"])
        union = sorted(set(int(a) for a in open_round["withdrawn_angles"]) | set(angles))
        rnd = conn.execute(
            "UPDATE sample_angle_rounds SET withdrawn_angles=%s WHERE id=%s RETURNING *",
            (union, open_round["id"]),
        ).fetchone()
        cancelled = []

    event = conn.execute(
        "INSERT INTO sample_angle_scrap_events(sample_id,round_id,epoch,angles,reason,actor_id) "
        "VALUES (%s,%s,%s,%s,%s,%s) RETURNING *",
        (key, rnd["id"], epoch, angles, reason, actor),
    ).fetchone()

    pending = [int(a) for a in rnd["withdrawn_angles"]]
    conn.execute(
        "UPDATE coating_samples SET state='angle_pending', pending_angles=%s, analysis_epoch=%s "
        "WHERE id=%s",
        (pending, epoch, key),
    )

    detail = sample_store.detail(conn, key)
    return {
        **detail,
        "angle_action": {
            "action": "angle_scrap",
            "event": sample_store.json_safe(event),
            "round_id": rnd["id"],
            "epoch": epoch,
            "withdrawn_angles": pending,
            "cancelled_orders": sample_store.json_safe(cancelled),
        },
    }


# --------------------------------------------------------------------------- #
# 补测
# --------------------------------------------------------------------------- #

def _idempotent_retry(conn, key, readings):
    rnd = conn.execute(
        "SELECT * FROM sample_angle_rounds WHERE sample_id=%s ORDER BY id DESC LIMIT 1 FOR UPDATE",
        (key,),
    ).fetchone()
    if rnd is None:
        raise DomainError(409, "该试样没有标废轮次，无需角度补测")
    for angle, values in readings:
        stored = conn.execute(
            "SELECT values FROM sample_angle_supplements WHERE sample_id=%s AND angle=%s",
            (key, angle),
        ).fetchone()
        if stored is None or [float(v) for v in stored["values"]] != values:
            raise DomainError(
                409, "该补测轮次已经完成；若校准板仍有沾灰，请先对新的失准角度提交标废")
    detail = sample_store.detail(conn, key)
    return {
        **detail,
        "angle_action": {
            "action": "angle_supplement",
            "completed": True,
            "idempotent_retry": True,
            "round_id": rnd["id"],
            "job_id": rnd["job_id"],
            "remaining_angles": [],
        },
    }


def supplement(conn, key, body, actor):
    readings = parse_readings(body)

    sample_store.get(conn, key)
    sample = sample_store.get(conn, key, lock=True)
    if sample["state"] == "archived" or heads.selection(conn, sample["head_id"]) is not None:
        raise DomainError(409, "头版已留样归档，不能再补测角度")

    rnd = conn.execute(
        "SELECT * FROM sample_angle_rounds WHERE sample_id=%s AND status='open' FOR UPDATE",
        (key,),
    ).fetchone()
    if rnd is None:
        # 轮次已完成：重复提交相同补测值是重试，幂等返回且绝不重复开单。
        return _idempotent_retry(conn, key, readings)

    withdrawn = [int(a) for a in rnd["withdrawn_angles"]]
    for angle, _values in readings:
        if angle not in withdrawn:
            raise DomainError(
                409, f"角度 {angle} 不在本轮标废范围 {withdrawn} 内，只允许补测失准角度")

    for angle, values in readings:
        conn.execute(
            "INSERT INTO sample_angle_supplements(sample_id,angle,values,round_id,epoch,actor_id) "
            "VALUES (%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT (sample_id,angle) DO UPDATE SET "
            "values=EXCLUDED.values, round_id=EXCLUDED.round_id, epoch=EXCLUDED.epoch, "
            "actor_id=EXCLUDED.actor_id, updated_at=now()",
            (key, angle, values, rnd["id"], rnd["epoch"], actor),
        )

    filled = {int(a) for a in rnd["filled_angles"]} | {angle for angle, _ in readings}
    missing = sorted(set(withdrawn) - filled)

    if missing:
        conn.execute("UPDATE sample_angle_rounds SET filled_angles=%s WHERE id=%s",
                     (sorted(filled), rnd["id"]))
        conn.execute("UPDATE coating_samples SET pending_angles=%s WHERE id=%s", (missing, key))
        detail = sample_store.detail(conn, key)
        return {
            **detail,
            "angle_action": {
                "action": "angle_supplement",
                "completed": False,
                "round_id": rnd["id"],
                "filled_angles": sorted(filled),
                "remaining_angles": missing,
            },
        }

    # 五个角度已补齐（所有失准角度均有本轮补测值）：完成轮次并入队重新分解。
    conn.execute(
        "UPDATE sample_angle_rounds SET filled_angles=%s, status='completed', completed_at=now() "
        "WHERE id=%s",
        (withdrawn, rnd["id"]),
    )
    conn.execute("UPDATE coating_samples SET pending_angles='{}', state='queued' WHERE id=%s", (key,))
    job = enqueue(conn, TASK, {"sample_id": key, "round_id": rnd["id"], "epoch": rnd["epoch"]})
    conn.execute("UPDATE sample_angle_rounds SET job_id=%s WHERE id=%s", (job["id"], rnd["id"]))

    detail = sample_store.detail(conn, key)
    return {
        **detail,
        "angle_action": {
            "action": "angle_supplement",
            "completed": True,
            "idempotent_retry": False,
            "round_id": rnd["id"],
            "job": dict(job),
            "job_id": job["id"],
            "remaining_angles": [],
        },
    }


# --------------------------------------------------------------------------- #
# Worker：补齐五角后的重新分解
# --------------------------------------------------------------------------- #

def effective_matrix(conn, sample):
    """原读数为底，补测角度行覆盖被撤角度，得到当前有效的 5x8 矩阵（按角度展平）。"""
    original = [float(v) for v in sample["scan_values"]]
    rows = [original[i * ZONE_COUNT:(i + 1) * ZONE_COUNT] for i in range(ANGLE_COUNT)]
    supplements = conn.execute(
        "SELECT angle, values FROM sample_angle_supplements WHERE sample_id=%s",
        (sample["id"],),
    ).fetchall()
    for item in supplements:
        rows[int(item["angle"])] = [float(v) for v in item["values"]]
    return [value for row in rows for value in row]


def execute_round(conn, payload):
    try:
        round_id = int(payload["round_id"])
        expected_epoch = int(payload["epoch"])
    except (KeyError, TypeError, ValueError):
        raise DomainError(422, "Invalid angle round task payload") from None

    rnd = conn.execute("SELECT * FROM sample_angle_rounds WHERE id=%s FOR UPDATE",
                       (round_id,)).fetchone()
    if rnd is None:
        raise DomainError(404, "Angle remeasure round not found")
    sample = sample_store.get(conn, rnd["sample_id"], lock=True)

    # 代次守卫：轮次完成后若又发生新标废（epoch 抬升），这份旧重分解结果必须作废。
    if rnd["status"] != "completed" or sample["analysis_epoch"] != expected_epoch:
        return {
            "skipped": "stale_angle_round",
            "round_id": round_id,
            "expected_epoch": expected_epoch,
            "current_epoch": sample["analysis_epoch"],
        }

    matrix = effective_matrix(conn, sample)
    head = heads.get(conn, sample["head_id"])
    measured_zones = heads.zones(conn, head["id"])
    state, metrics, regions = zone_policy.classify(
        matrix, [z["aim_reflectance"] for z in measured_zones], head)
    sample_store.apply(conn, sample["id"], state, metrics, regions)
    order_id = samples.open_source_order(
        conn, sample["id"], head["id"], state, regions,
        epoch=expected_epoch, round_id=round_id,
    )
    conn.execute(
        "UPDATE sample_angle_rounds SET result_state=%s, metrics=%s, rework_order_id=%s WHERE id=%s",
        (state, Jsonb(metrics), order_id, round_id),
    )
    return sample_store.detail(conn, sample["id"])
