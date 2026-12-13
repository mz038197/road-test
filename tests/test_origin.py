"""VC-170：寫入請求（不是 GET 的請求）的 Origin 一定要是路考網站自己的 origin。

cookie 是 SameSite=Lax，別的 *.vanscoding.com 頁面送來的請求也會帶上 cookie，所以要看 Origin 標頭。
"""
import pytest
from fastapi.testclient import TestClient

from conftest import (CLASS_ID, FRAME_COUNT, SITE, STUDENT, TEACHER_KEY, as_group, as_student, model, records, seat,
                      signed_in)

OTHER_SITE = "https://quiz.vanscoding.com"


def groups(client) -> list:
    return client.get(f"/api/teacher/classes/{CLASS_ID}", headers=signed_in(TEACHER_KEY)).json()["groups"]


@pytest.mark.parametrize("origin", [OTHER_SITE, "null", "https://testserver.evil.test"])
def test_a_teacher_write_from_another_origin_is_refused(client, origin):
    headers = {**signed_in(TEACHER_KEY), "Origin": origin}
    response = client.post(f"/api/teacher/classes/{CLASS_ID}/groups", json={"name": "01"}, headers=headers)
    assert response.status_code == 403
    assert groups(client) == []


def test_a_teacher_write_without_an_origin_is_refused(client):
    with TestClient(client.app, base_url=SITE) as no_origin:  # 這個用戶端不帶 Origin 標頭
        response = no_origin.post(f"/api/teacher/classes/{CLASS_ID}/groups", json={"name": "01"},
                                  headers=signed_in(TEACHER_KEY))
    assert response.status_code == 403
    assert groups(client) == []


def test_a_teacher_write_from_the_site_still_works(client):
    response = client.post(f"/api/teacher/classes/{CLASS_ID}/groups", json={"name": "01"},
                           headers={**signed_in(TEACHER_KEY), "Origin": SITE})
    assert response.status_code == 201
    assert [g["name"] for g in groups(client)] == ["01"]


def test_a_teacher_change_from_another_site_is_refused(client):
    seat(client)
    group = groups(client)[0]
    response = client.put(f"/api/teacher/classes/{CLASS_ID}/groups/{group['id']}", json={"name": "改名"},
                          headers={**signed_in(TEACHER_KEY), "Origin": OTHER_SITE})
    assert response.status_code == 403
    assert groups(client)[0]["name"] == group["name"]


def test_a_student_write_from_another_site_is_refused(client):
    gid = client.post(f"/api/teacher/classes/{CLASS_ID}/groups", json={"name": "01"},
                      headers=signed_in(TEACHER_KEY)).json()["id"]
    response = client.post("/api/student/group", json={"group_id": gid},
                           headers={**as_student(STUDENT), "Origin": OTHER_SITE})
    assert response.status_code == 403
    assert client.get("/api/student", headers=as_student(STUDENT)).json()["member"] is None


def test_signing_out_from_another_site_is_refused_and_keeps_the_cookie(client):
    response = client.post("/auth/logout", headers={**signed_in(TEACHER_KEY), "Origin": OTHER_SITE},
                           follow_redirects=False)
    assert response.status_code == 403
    assert "set-cookie" not in response.headers


def test_signing_out_from_the_site_still_works(client):
    response = client.post("/auth/logout", headers=signed_in(TEACHER_KEY), follow_redirects=False)
    assert response.status_code == 303


def test_reading_from_another_site_is_not_checked(client):
    response = client.get(f"/api/teacher/classes/{CLASS_ID}", headers={**signed_in(TEACHER_KEY), "Origin": OTHER_SITE})
    assert response.status_code == 200


def test_the_public_url_decides_the_site_origin(open_site):
    """正式環境在代理後面，請求自己的網址不可靠：Origin 要等於 ROAD_TEST_PUBLIC_URL 的 origin。"""
    client = open_site(public_url="https://lukao.vanscoding.com/")
    path, body = f"/api/teacher/classes/{CLASS_ID}/groups", {"name": "01"}

    assert client.post(path, json=body, headers={**signed_in(TEACHER_KEY), "Origin": SITE}).status_code == 403
    response = client.post(path, json=body,
                           headers={**signed_in(TEACHER_KEY), "Origin": "https://lukao.vanscoding.com"})
    assert response.status_code == 201


# main 從環境變數決定網站自己的 origin


@pytest.fixture
def built(monkeypatch, data_dir):
    """main.build_app 開的網站；env 是要設定的環境變數。"""
    from road_test.web import main

    monkeypatch.setenv("ROAD_TEST_DATA", str(data_dir))
    monkeypatch.setattr(main, "frame_count", lambda video: FRAME_COUNT)
    for name in ("FLY_APP_NAME", "ROAD_TEST_ROUTER", "ROAD_TEST_PUBLIC_URL"):
        monkeypatch.delenv(name, raising=False)

    def build(**env) -> TestClient:
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        return TestClient(main.build_app(main.settings.from_env({}, 2)), base_url=SITE, follow_redirects=False)

    return build


def signs_out_from(site: TestClient, origin: str) -> bool:
    return site.post("/auth/logout", headers={"Origin": origin}).status_code == 303


def test_production_takes_the_origin_of_the_default_public_url(built):
    site = built(ROAD_TEST_ROUTER="real")
    assert signs_out_from(site, "https://lukao.vanscoding.com")
    assert not signs_out_from(site, SITE)


def test_production_takes_the_origin_of_road_test_public_url(built):
    site = built(ROAD_TEST_ROUTER="real", ROAD_TEST_PUBLIC_URL="https://road.example.test/")
    assert signs_out_from(site, "https://road.example.test")
    assert not signs_out_from(site, "https://lukao.vanscoding.com")


def test_local_development_with_the_fake_router_takes_the_request_origin(built):
    site = built(ROAD_TEST_ROUTER="fake")
    assert signs_out_from(site, SITE)
    assert not signs_out_from(site, "https://lukao.vanscoding.com")


def test_a_refused_write_still_has_the_content_security_policy(client):
    response = client.post("/auth/logout", headers={"Origin": OTHER_SITE}, follow_redirects=False)
    assert response.status_code == 403
    assert "Content-Security-Policy" in response.headers


def test_a_model_upload_from_another_site_is_refused(client):
    seat(client)
    response = client.post("/api/submissions", data={"kind": "mock"}, headers={**as_group("01"), "Origin": OTHER_SITE},
                           files={"model": ("best.onnx", model(), "application/octet-stream")})
    assert response.status_code == 403
    assert records(client, "01") == []
