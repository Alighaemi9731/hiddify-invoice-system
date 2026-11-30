import hashlib
import runpy
from pathlib import Path

import httpx
import pytest

from app.services.panel_client.admin_api import AdminApiClient
from tests.test_panel_compat_reads import panel, transport


async def test_v14_set_clear_preserves_uuid_login(monkeypatch):
    secret = ""
    def handle(request):
        nonlocal secret
        if "/admin/adminuser/" in request.url.path:
            return httpx.Response(404)
        assert "/invoice/admin-password/agent/" in request.url.path
        assert request.headers["Hiddify-API-Key"] == "owner"
        if request.method == "PATCH":
            import json
            secret = json.loads(request.content)["password"]
        return httpx.Response(200, json={"extension_version": 1, "uuid": "agent", "has_password": bool(secret)})
    transport(monkeypatch, handle)
    async def login(self, panel, uid):
        return not secret
    monkeypatch.setattr(AdminApiClient, "admin_link_login_works", login)
    api = AdminApiClient()
    await api.set_admin_password(panel(), "agent", "blocked-node")
    assert secret == "blocked-node"
    await api.set_admin_password(panel(), "agent", "")
    assert secret == ""
    with pytest.raises(RuntimeError, match="owner"):
        await api.set_admin_password(panel(), "owner", "anything")


def test_installer_checks_layout_and_is_reversible(tmp_path):
    extension = runpy.run_path(str(Path(__file__).resolve().parents[2] / "deploy/hiddify-invoice-compat.py"))
    install = extension["install"]
    package = tmp_path / "hiddifypanel"
    source_file = package / "panel/commercial/restapi/v2/admin/__init__.py"
    source_file.parent.mkdir(parents=True)
    original = 'def init_app(app):\n    app.register_blueprint(bp)\n'
    source_file.write_text(original)
    with pytest.raises(ValueError, match="Unknown panel source"):
        install(package)
    install.__globals__["EXPECTED_SHA256"] = hashlib.sha256(original.encode()).hexdigest()
    assert install(package, check=True)["installed"] is False
    assert source_file.read_text() == original
    assert install(package)["reload_required"] is True
    assert install(package)["reload_required"] is False
    assert install(package, check=True)["installed"] is True
    assert install(package, uninstall=True)["installed"] is False
    assert source_file.read_text() == original
    assert not (package / "invoice_compat.py").exists()


@pytest.mark.parametrize(("capability", "exists", "code"), [
    (200, False, None),
    (200, True, "password_target_unconfirmed"),
    (404, False, "password_extension_unavailable"),
    (403, False, "password_extension_unavailable"),
])
async def test_v14_missing_target_and_extension_are_distinct(monkeypatch, capability, exists, code):
    def handle(request):
        assert request.method == "GET"
        assert request.headers["Hiddify-API-Key"] == "owner"
        if request.url.path.endswith("/invoice/capabilities/"):
            return httpx.Response(capability, json={"extension_version": 1, "password_set_clear": True})
        if request.url.path.endswith("/admin_user/agent/"):
            return httpx.Response(200 if exists else 404)
        return httpx.Response(404)

    transport(monkeypatch, handle)
    api = AdminApiClient()
    if code:
        with pytest.raises(RuntimeError, match=code):
            await api.set_admin_password(panel(), "agent", "")
    else:
        assert await api.set_admin_password(panel(), "agent", "") == "missing"


@pytest.mark.parametrize("existing", [False, True])
async def test_v14_lock_preserves_old_password_or_recovers_timed_out_write(monkeypatch, existing):
    from unittest.mock import AsyncMock

    locked = existing
    intent = AsyncMock()

    def handle(request):
        nonlocal locked
        if "/admin/adminuser/" in request.url.path:
            return httpx.Response(404)
        if request.method == "PATCH":
            assert not existing
            intent.assert_awaited_once()
            locked = True
            raise httpx.ReadTimeout("committed before the HTTP reply", request=request)
        return httpx.Response(200, json={"extension_version": 1, "uuid": "agent", "has_password": locked})

    transport(monkeypatch, handle)

    async def login(self, panel, uid):
        return not locked

    monkeypatch.setattr(AdminApiClient, "admin_link_login_works", login)
    outcome = await AdminApiClient().set_admin_password(panel(), "agent", "test-lock", before_lock_write=intent)
    assert outcome == ("unchanged" if existing else "updated")
    assert intent.await_count == int(not existing)


async def test_v12_absent_admin_does_not_reach_edit_form(monkeypatch):
    def handle(request):
        assert request.method == "GET"
        if request.url.path.endswith("/admin/adminuser/"):
            return httpx.Response(200, text="<html><table></table></html>")
        assert request.url.path.endswith("/admin_user/agent/")
        return httpx.Response(404)

    transport(monkeypatch, handle)
    assert await AdminApiClient().set_admin_password(panel(), "agent", "test-lock") == "missing"


async def test_uuid_login_requires_a_recognized_same_origin_result(monkeypatch):
    p = panel()
    p.admin_link = lambda uid: f"{p.proxy_base}/{uid}/"
    def handle(request):
        assert request.url.host == "panel.example"
        return httpx.Response(302, headers={"Location": "https://other.example/admin/"})
    transport(monkeypatch, handle)
    with pytest.raises(RuntimeError, match="password_link_redirect"):
        await AdminApiClient().admin_link_login_works(p, "agent")
