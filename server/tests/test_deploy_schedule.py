"""定时下发（§5.8）。重点是"什么时候**不**发"：发晚了能补，发早了是泄题。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import func, select

from conftest import do_tick
from syncoj_server.models import (
    Contest,
    DeploySchedule,
    DeployTarget,
    DeployTask,
    EventLog,
    iso_utc,
    utcnow,
)
from syncoj_server.services.deploy_schedule import claim, run_due
from syncoj_server.tasks.flush import flush_once

API = "/api/v1/admin"
HOUR = timedelta(hours=1)
SECOND = timedelta(seconds=1)


@pytest.fixture()
def now():
    return utcnow().replace(microsecond=0)


@pytest.fixture()
def ctx(app):
    return app.state.ctx


@pytest.fixture()
def asset(client, admin_headers, contest) -> dict:
    return client.post(
        "%s/contests/%d/assets" % (API, contest["id"]),
        files={"file": ("password.txt", b"open sesame", "text/plain")}, headers=admin_headers,
    ).json()


@pytest.fixture()
def schedule(client, admin_headers, contest, asset):
    def _create(**body):
        payload = {"asset_id": asset["id"]}
        payload.update(body)
        return client.post(
            "%s/contests/%d/deploy-schedules" % (API, contest["id"]),
            json=payload, headers=admin_headers,
        )

    return _create


@pytest.fixture()
def patch(client, admin_headers, contest):
    def _patch(**body):
        response = client.patch(
            "%s/contests/%d" % (API, contest["id"]), json=body, headers=admin_headers
        )
        assert response.status_code == 200, response.text

    return _patch


@pytest.fixture()
def listed(client, admin_headers, contest):
    def _list() -> list:
        response = client.get(
            "%s/contests/%d/deploy-schedules" % (API, contest["id"]), headers=admin_headers
        )
        assert response.status_code == 200, response.text
        return response.json()["items"]

    return _list


def count(ctx, model) -> int:
    with ctx.db.session() as session:
        return session.execute(select(func.count(model.id))).scalar_one()


def categories(ctx) -> list:
    with ctx.db.session() as session:
        return list(session.execute(select(EventLog.category).order_by(EventLog.id)).scalars())


# --------------------------------------------------------------------------- #
# 正常路径
# --------------------------------------------------------------------------- #


def test_follow_start_releases_exactly_once(ctx, now, player, patch, schedule, listed) -> None:
    patch(starts_at=iso_utc(now + HOUR))
    body = schedule(anchor="start").json()
    assert body["release_at"] == iso_utc(now + HOUR)
    assert body["before_start"] is False

    assert run_due(ctx, now + HOUR - SECOND) == []
    assert count(ctx, DeployTask) == 0
    assert len(run_due(ctx, now + HOUR)) == 1
    assert run_due(ctx, now + 2 * HOUR) == []
    assert count(ctx, DeployTarget) == 1
    assert listed() == []


def test_follow_start_moves_with_the_contest(ctx, now, player, patch, schedule, listed) -> None:
    patch(starts_at=iso_utc(now + HOUR))
    assert schedule(anchor="start", offset_minutes=30).status_code == 200
    patch(starts_at=iso_utc(now + 5 * HOUR))
    assert listed()[0]["release_at"] == iso_utc(now + 5 * HOUR + HOUR / 2)
    assert run_due(ctx, now + 5 * HOUR) == []
    assert len(run_due(ctx, now + 6 * HOUR)) == 1


def test_nothing_reaches_the_machine_before_release(
    ctx, client, now, contest, enrolled, schedule
) -> None:
    """没到点时机器那一侧完全看不到它，到点后走普通下发。"""
    assert schedule(anchor="at", release_at=iso_utc(now + HOUR)).status_code == 200
    machine_id = enrolled["machine_id"]
    before = do_tick(client, enrolled["token"], [], machine_id=machine_id)
    assert before["deploy_jobs"] == []
    run_due(ctx, now + HOUR)
    after = do_tick(client, enrolled["token"], [], machine_id=machine_id)
    assert [job["dest"] for job in after["deploy_jobs"]] == ["password.txt"]


def test_maintenance_loop_runs_it(ctx, now, player, schedule) -> None:
    assert schedule(anchor="at", release_at=iso_utc(now + HOUR)).status_code == 200
    with ctx.db.session() as session:
        session.execute(select(DeploySchedule)).scalar_one().release_at = now - SECOND
    flush_once(ctx)
    assert count(ctx, DeployTask) == 1


def test_players_added_later_are_included(
    ctx, client, now, admin_headers, contest, player, schedule
) -> None:
    assert schedule(anchor="at", release_at=iso_utc(now + HOUR)).status_code == 200
    client.post(
        "%s/contests/%d/players" % (API, contest["id"]),
        json=[{"player_no": "S002", "name": "李四"}], headers=admin_headers,
    )
    run_due(ctx, now + HOUR)
    assert count(ctx, DeployTarget) == 2


# --------------------------------------------------------------------------- #
# 时间填错：建的时候挡
# --------------------------------------------------------------------------- #


def test_past_time_is_rejected_not_released_now(ctx, now, player, schedule) -> None:
    response = schedule(anchor="at", release_at=iso_utc(now - HOUR))
    assert response.status_code == 400
    assert response.json()["code"] == "release_time_invalid"
    run_due(ctx, now)
    assert count(ctx, DeployTask) == 0


@pytest.mark.parametrize(
    "body",
    [
        {"anchor": "at"},
        {"anchor": "start"},  # 场次没有开考时间
        {"anchor": "at", "release_at": "tomorrow"},
        {"anchor": "at", "release_at": "2099-01-01T00:00:00Z", "dest_dir": "/etc"},
        {"anchor": "at", "release_at": "2099-01-01T00:00:00Z", "target_kind": "group",
         "target_group": "没有这个组"},
    ],
)
def test_bad_requests(ctx, player, schedule, body) -> None:
    assert schedule(**body).status_code == 400
    assert count(ctx, DeploySchedule) == 0


def test_after_end_is_rejected(now, player, patch, schedule) -> None:
    patch(starts_at=iso_utc(now + HOUR), ends_at=iso_utc(now + 4 * HOUR))
    assert schedule(anchor="at", release_at=iso_utc(now + 4 * HOUR)).status_code == 400
    assert schedule(anchor="start", offset_minutes=180).status_code == 400


def test_before_start_needs_the_contest_slug(ctx, now, player, patch, schedule) -> None:
    patch(starts_at=iso_utc(now + 5 * HOUR))
    early = iso_utc(now + HOUR)
    response = schedule(anchor="at", release_at=early)
    assert response.status_code == 409
    assert response.json()["code"] == "release_before_start"
    wrong = schedule(anchor="at", release_at=early, confirm_before_start="mock")
    assert (wrong.status_code, wrong.json()["code"]) == (400, "name_mismatch")
    assert count(ctx, DeploySchedule) == 0

    body = schedule(anchor="at", release_at=early, confirm_before_start="mock-1").json()
    assert (body["release_at"], body["before_start"]) == (early, True)
    assert len(run_due(ctx, now + HOUR)) == 1


# --------------------------------------------------------------------------- #
# 排好之后情况变了：发的时候再判一遍
# --------------------------------------------------------------------------- #


def test_postponed_contest_defers_fixed_time(ctx, now, player, patch, schedule, listed) -> None:
    patch(starts_at=iso_utc(now + HOUR))
    assert schedule(anchor="at", release_at=iso_utc(now + HOUR)).status_code == 200
    patch(starts_at=iso_utc(now + 3 * HOUR))
    assert listed()[0]["release_at"] == iso_utc(now + 3 * HOUR)
    assert run_due(ctx, now + 2 * HOUR) == []
    assert len(run_due(ctx, now + 3 * HOUR)) == 1


def test_early_confirmation_expires_when_postponed(ctx, now, player, patch, schedule) -> None:
    """确认"提前一小时"不等于确认"提前一整天"。"""
    patch(starts_at=iso_utc(now + 2 * HOUR))
    assert schedule(
        anchor="at", release_at=iso_utc(now + HOUR), confirm_before_start="mock-1"
    ).status_code == 200
    patch(starts_at=iso_utc(now + 26 * HOUR))
    assert run_due(ctx, now + 2 * HOUR) == []
    assert len(run_due(ctx, now + 26 * HOUR)) == 1


@pytest.mark.parametrize("anchor", ["start", "at"])
def test_cleared_start_time_holds(ctx, now, player, patch, schedule, listed, anchor) -> None:
    patch(starts_at=iso_utc(now + HOUR))
    assert schedule(anchor=anchor, release_at=iso_utc(now + HOUR)).status_code == 200
    patch(starts_at=None)
    assert run_due(ctx, now + 9 * HOUR) == []
    assert listed()[0]["release_at"] is None
    assert listed()[0]["hold_reason"] == "场次没有开考时间"


@pytest.mark.parametrize("status", ["draft", "frozen"])
def test_only_running_contests_release(ctx, now, player, patch, schedule, listed, status) -> None:
    assert schedule(anchor="at", release_at=iso_utc(now + HOUR)).status_code == 200
    patch(status=status)
    assert run_due(ctx, now + HOUR) == []
    assert run_due(ctx, now + 2 * HOUR) == []
    assert listed()[0]["hold_reason"]
    # 同一个原因只记一条，不会每 5 秒刷一条
    assert categories(ctx).count("deploy_schedule_held") == 1
    patch(status="running")
    assert len(run_due(ctx, now + 2 * HOUR)) == 1


def test_closed_contest_drops_it_for_good(ctx, now, player, patch, schedule) -> None:
    assert schedule(anchor="at", release_at=iso_utc(now + HOUR)).status_code == 200
    patch(status="closed")
    assert run_due(ctx, now) == []
    assert "deploy_schedule_expired" in categories(ctx)
    patch(status="running")
    assert run_due(ctx, now + 2 * HOUR) == []
    assert count(ctx, DeployTask) == 0
    patch(status="closed")
    assert schedule(anchor="at", release_at=iso_utc(now + HOUR)).status_code == 409


def test_one_broken_row_does_not_block_others(ctx, now, player, schedule) -> None:
    for _ in range(2):
        assert schedule(anchor="at", release_at=iso_utc(now + HOUR)).status_code == 200
    with ctx.db.session() as session:
        first = session.execute(select(DeploySchedule).order_by(DeploySchedule.id)).scalars().first()
        first.target_kind, first.player_ids_json = "player", "not json"
    assert len(run_due(ctx, now + HOUR)) == 1


# --------------------------------------------------------------------------- #
# 撤销、删除、复制
# --------------------------------------------------------------------------- #


def test_revoke_then_never_released(ctx, client, now, admin_headers, player, schedule) -> None:
    created = schedule(anchor="at", release_at=iso_utc(now + HOUR)).json()
    url = "%s/deploy-schedules/%d" % (API, created["id"])
    assert client.delete(url, headers=admin_headers).status_code == 200
    assert run_due(ctx, now + HOUR) == []
    # 再撤一次、或撤一条已发出的：明说没拦下来
    assert client.delete(url, headers=admin_headers).status_code == 409


def test_claim_has_one_winner(ctx, now, player, schedule) -> None:
    created = schedule(anchor="at", release_at=iso_utc(now + HOUR)).json()
    with ctx.db.session() as session:
        assert claim(session, created["id"]) is True
    with ctx.db.session() as session:
        assert claim(session, created["id"]) is False


def test_deleting_the_asset_drops_the_schedule(
    ctx, client, now, admin_headers, player, asset, schedule
) -> None:
    assert schedule(anchor="at", release_at=iso_utc(now + HOUR)).status_code == 200
    client.delete("%s/assets/%d" % (API, asset["id"]), headers=admin_headers)
    assert count(ctx, DeploySchedule) == 0


def test_clone_does_not_carry_schedules(
    ctx, client, now, admin_headers, contest, player, schedule
) -> None:
    assert schedule(anchor="at", release_at=iso_utc(now + HOUR)).status_code == 200
    copy = client.post(
        "%s/contests/%d/clone" % (API, contest["id"]), json={"name": "副本"}, headers=admin_headers
    ).json()
    with ctx.db.session() as session:
        assert session.get(Contest, copy["id"]) is not None
        assert session.execute(select(DeploySchedule.contest_id)).scalars().all() == [contest["id"]]
