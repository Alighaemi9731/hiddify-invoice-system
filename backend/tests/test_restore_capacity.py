"""Scoped v14 activation headroom and compensation after an interrupted restore."""
import json

import httpx
import pytest

from app.models import EnforcementAction, Panel
from app.models.enums import (
    EnforcementActionStatus,
    EnforcementActionType,
    EnforcementState,
)
from app.services import enforcement
from tests.test_enforcement_integrity import _progress, _run, _seed_tree
from tests.test_panel_compat_reads import transport


@pytest.mark.parametrize("case", ["ok", "timeout", "restart", "conflict", "moved", "cleanup_failure"])
def test_scoped_restore_capacity(tmp_path, monkeypatch, case):
    async def body(s, _Session):
        parent, child = await _seed_tree(s)
        parent.admin_uuid = child.parent_admin_uuid = "root"
        child.admin_uuid = "sub"
        parent.enforcement_state = child.enforcement_state = EnforcementState.enforced
        monkeypatch.setattr(Panel, "proxy_path", property(lambda _: "test"))
        limits = {"root": 100, "sub": 50}
        active = {"root": 99, "sub": 49}
        progress = _progress(phase="users", admins_done=["root", "sub"])
        if case in ("restart", "conflict"):
            progress["temporary_active_limits"] = {
                "sub": {"id": child.id, "parent": "root", "before": 50, "raised": 51}
            }
            limits["sub"] = 51 if case == "restart" else 70
        action = EnforcementAction(
            reseller_id=parent.id, action=EnforcementActionType.restore,
            status=EnforcementActionStatus.partial, dry_run=False,
            snapshot={"admins": ["root", "sub"], "password_targets": [],
                      "users": {"a": "sub", "b": "sub", "c": "sub"},
                      "progress": progress},
        )
        s.add(action)
        await s.commit()
        events = []
        enabled = {"c"}
        def handle(request):
            path = request.url.path
            actor = request.headers["Hiddify-API-Key"]
            if path.endswith("/admin/user/"):
                return httpx.Response(404)
            if path.endswith("/admins/"):
                assert actor == "root"
                return httpx.Response(200, json={"me_uuid": "root", "admins": [
                    {"uuid": uid, "parent_uuid": "root" if uid == "sub" else None,
                     "stats": {"active": active[uid]}, "limits": {"max_active_users": cap}}
                    for uid, cap in limits.items()]})
            if "/admin_user/" in path:
                assert actor == "owner"
                uid = path.split("/")[-2]
                if request.method == "PATCH":
                    data = json.loads(request.content)
                    assert set(data) == {"max_active_users"}
                    events.append((uid, data["max_active_users"]))
                    if case == "cleanup_failure" and uid == "sub" and data["max_active_users"] == 50:
                        return httpx.Response(503)
                    limits[uid] = data["max_active_users"]
                return httpx.Response(200, json={
                    "uuid": uid.lower(), "parent_admin_uuid": "owner" if uid == "root" else (
                        "other" if case == "moved" else "root"), "max_active_users": limits[uid]})
            if path.endswith("/users/bulk/"):
                assert actor == "sub"
                assert limits == {"root": 101, "sub": 51}
                assert json.loads(request.content)["action"] == "enable"
                events.append("enable")
                if case == "timeout":
                    raise httpx.ReadTimeout("no response")
                enabled.update(["a", "b"])
                return httpx.Response(200, json={"count": 3})
            if "/user/" in path or "/users/" in path:
                uid = path.split("/")[-2]
                record = {"id": ord(uid), "uuid": uid, "enable": uid in enabled, "added_by_uuid": "sub"}
                return httpx.Response(200, json={"user": record} if "/users/" in path else record)
            raise AssertionError(path)
        transport(monkeypatch, handle)
        await enforcement._process_restore_action(s, action, user_chunk_size=500, admin_parallelism=1)
        await s.refresh(action)
        pending = action.snapshot["progress"].get("temporary_active_limits")
        if case in ("conflict", "moved"):
            assert not events and action.status != EnforcementActionStatus.done
            assert limits["sub"] == (70 if case == "conflict" else 50)
            return
        if case == "restart":
            assert events.pop(0) == ("sub", 50)
        assert events == [("root", 101), ("sub", 51), "enable", ("sub", 50), ("root", 100)]
        if case == "cleanup_failure":
            assert pending and limits["root"] == 100
            assert action.status == EnforcementActionStatus.partial
            return
        assert not pending and limits == {"root": 100, "sub": 50}
        assert (action.status == EnforcementActionStatus.done) == (case != "timeout")
    _run(body, tmp_path, "temporary.db")
