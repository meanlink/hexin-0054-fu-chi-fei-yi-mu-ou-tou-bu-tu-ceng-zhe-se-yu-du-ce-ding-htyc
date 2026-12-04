from core.errors import DomainError

from domain import angle_scrap, samples


def run(conn, kind, payload):
    if kind == samples.TASK:
        return samples.execute(conn, payload["sample_id"], payload.get("epoch", 0))
    if kind == angle_scrap.TASK:
        return angle_scrap.execute_round(conn, payload)
    raise DomainError(422, "Unknown puppet coupon task")
