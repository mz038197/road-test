"""學生選組、交件、看自己這組的紀錄（road-test ADR 0001、0004，router ADR 0080）。

身分來自學生 cookie 和注入的 Student Check 用戶端，背後是回答 router 合約範例檔的假 router（見 conftest）：
STUDENT 是 56 班的學生 1234。
"""
from conftest import (CLASSMATE, ENDED_STUDENT, STUDENT, NO_CLASS_KEY, OTHER_CLASS_STUDENT, TEACHER_KEY, as_student, bearer,
                      model, run_queue, signed_in)


def add_group(client, class_id: int, name: str, **fields) -> int:
    response = client.post(f"/api/teacher/classes/{class_id}/groups", json={"name": name, **fields},
                           headers=signed_in(TEACHER_KEY))
    assert response.status_code == 201
    return response.json()["id"]


def test_a_student_whose_class_has_no_groups_is_told_the_road_test_is_not_open(client) -> None:
    response = client.get("/api/student", headers=as_student(STUDENT))

    assert response.status_code == 200
    body = response.json()
    assert body["groups"] == [] and body["member"] is None
    assert body["message"] == "這一班還沒開放路考"


def join(client, group_id: int, key=STUDENT):
    return client.post("/api/student/group", json={"group_id": group_id}, headers=as_student(key))


def hand_in(client, key=STUDENT, kind: str = "mock", conf: float = 0.35):
    """這個學生交件（正式路考預設勾了確認）。"""
    data = {"kind": kind, "conf": str(conf), **({"confirm": "true"} if kind == "final" else {})}
    return client.post("/api/submissions", data=data, files={"model": ("best.onnx", model(), "application/octet-stream")},
                       headers=as_student(key))


def records(client, key=STUDENT) -> list[dict]:
    response = client.get("/api/student/records", headers=as_student(key))
    assert response.status_code == 200
    return response.json()


def test_a_student_picks_a_group_of_their_class_and_is_locked_in(open_site) -> None:
    client = open_site()
    first = add_group(client, 56, "第 1 組")
    second = add_group(client, 56, "第 2 組")

    seen = client.get("/api/student", headers=as_student(STUDENT)).json()
    assert [g["name"] for g in seen["groups"]] == ["第 1 組", "第 2 組"] and seen["message"] == ""
    joined = join(client, first)
    assert joined.status_code == 201
    assert joined.json() == {"group_id": first, "group_name": "第 1 組", "display_name": "小明"}

    again = join(client, second)
    assert again.status_code == 409, "選好之後就鎖定，不能自己換組"
    member = open_site().get("/api/student", headers=as_student(STUDENT)).json()["member"]  # 重開機之後還在
    assert member == {"group_id": first, "group_name": "第 1 組", "display_name": "小明"}


def test_a_student_cannot_pick_a_group_of_another_class(client) -> None:
    other = add_group(client, 57, "第 1 組")

    response = join(client, other)

    assert response.status_code == 404
    assert client.get("/api/student", headers=as_student(STUDENT)).json()["member"] is None


def test_a_student_must_pick_a_group_before_handing_in(client) -> None:
    add_group(client, 56, "第 1 組")

    response = hand_in(client)

    assert response.status_code == 409
    assert "選組" in response.json()["detail"]


def test_a_hand_in_records_the_class_the_group_and_the_student(client) -> None:
    group = add_group(client, 56, "第 1 組")
    join(client, group)
    join(client, group, key=CLASSMATE)

    sid = hand_in(client).json()["id"]
    run_queue(client)

    [record] = records(client, CLASSMATE)  # 同組的組員也看得到
    assert record["id"] == sid
    assert (record["class_id"], record["group_id"], record["group"], record["student_id"]) == (56, group, "第 1 組", 1234)
    assert record["status"] == "done" and record["score"] is not None


def open_final(client, class_id: int, is_open: bool = True) -> None:
    response = client.put(f"/api/teacher/classes/{class_id}/final", json={"open": is_open}, headers=signed_in(TEACHER_KEY))
    assert response.status_code == 200


def test_the_final_switch_belongs_to_each_class(client) -> None:
    join(client, add_group(client, 56, "第 1 組"))
    join(client, add_group(client, 57, "第 1 組"), key=OTHER_CLASS_STUDENT)
    open_final(client, 56)

    assert client.get("/api/student", headers=as_student(STUDENT)).json()["final_open"] is True
    assert hand_in(client, kind="mock").status_code == 400, "56 班開放正式路考時模擬路考暫停"
    assert hand_in(client, kind="final").status_code == 201
    assert hand_in(client, OTHER_CLASS_STUDENT, kind="final").status_code == 400, "57 班還沒開放"
    assert hand_in(client, OTHER_CLASS_STUDENT, kind="mock").status_code == 201


def test_final_tries_are_counted_per_group(client) -> None:
    group = add_group(client, 56, "第 1 組")
    join(client, group)
    join(client, group, key=CLASSMATE)
    open_final(client, 56)

    assert client.get("/api/student", headers=as_student(STUDENT)).json()["finals_left"] == 1
    assert hand_in(client, kind="final").status_code == 201
    run_queue(client)
    refused = hand_in(client, CLASSMATE, kind="final")
    assert refused.status_code == 409, "同組的組員共用正式路考次數"
    client.put(f"/api/teacher/classes/56/groups/{group}", json={"final_tries": 2}, headers=signed_in(TEACHER_KEY))
    assert client.get("/api/student", headers=as_student(CLASSMATE)).json()["finals_left"] == 1
    assert hand_in(client, CLASSMATE, kind="final").status_code == 201


def test_a_student_sees_only_their_own_groups_records_and_results(client) -> None:
    mine, theirs = add_group(client, 56, "第 1 組"), add_group(client, 56, "第 2 組")
    join(client, mine)
    join(client, theirs, key=CLASSMATE)
    ours = hand_in(client).json()["id"]
    other = hand_in(client, CLASSMATE).json()["id"]
    run_queue(client)

    assert [r["id"] for r in records(client)] == [ours]
    assert [r["id"] for r in records(client, CLASSMATE)] == [other]
    for path in (f"/api/submissions/{other}", f"/api/submissions/{other}/detections",
                 f"/api/submissions/{other}/rescore?conf=0.5"):
        assert client.get(path, headers=as_student(STUDENT)).status_code == 404, path
    assert client.get(f"/api/submissions/{ours}", headers=as_student(STUDENT)).json()["result"] is not None
    assert client.get(f"/api/submissions/{ours}", headers=as_student(OTHER_CLASS_STUDENT)).status_code == 404, "別班也看不到"
    assert client.get(f"/api/submissions/{ours}").status_code in (401, 403), "沒帶金鑰看不到"


def test_the_signed_video_url_goes_only_to_those_who_can_see_the_result(client, data_dir) -> None:
    (data_dir / "videos").mkdir()
    (data_dir / "videos" / "Mini.mp4").write_bytes(b"mp4")
    join(client, add_group(client, 56, "第 1 組"))
    join(client, add_group(client, 56, "第 2 組"), key=CLASSMATE)
    sid = hand_in(client).json()["id"]
    run_queue(client)

    url = client.get(f"/api/submissions/{sid}", headers=as_student(STUDENT)).json()["video_url"]
    assert client.get(url).status_code == 200, "<video> 不能帶標頭，簽章網址本身就能播"
    refused = client.get(f"/api/submissions/{sid}", headers=as_student(CLASSMATE))
    assert refused.status_code == 404 and "video_url" not in refused.json()
    assert client.get(f"/api/submissions/{sid}/video").status_code == 403, "沒有簽章不能播"


def test_a_refused_student_is_asked_to_sign_in_again(client) -> None:
    for path in ("/api/student", "/api/student/records"):
        response = client.get(path, headers=as_student(ENDED_STUDENT))
        assert response.status_code == 401
        assert "這堂課已經結束" in response.json()["detail"]
    refused = hand_in(client, ENDED_STUDENT)
    assert refused.status_code == 401 and "這堂課已經結束" in refused.json()["detail"]


def test_a_teacher_cannot_join_or_hand_in(client) -> None:
    group = add_group(client, 56, "第 1 組")
    teacher = signed_in(TEACHER_KEY)

    assert client.get("/api/student", headers=bearer(TEACHER_KEY)).status_code == 401
    assert client.get("/api/student", headers=teacher).status_code == 403
    assert client.post("/api/student/group", json={"group_id": group}, headers=teacher).status_code == 403
    assert client.post("/api/submissions", data={"kind": "mock"}, headers=teacher,
                       files={"model": ("best.onnx", model(), "application/octet-stream")}).status_code == 403


def test_the_teacher_of_the_class_can_see_its_results(client) -> None:
    join(client, add_group(client, 56, "第 1 組"))
    sid = hand_in(client).json()["id"]
    run_queue(client)

    seen = client.get(f"/api/submissions/{sid}", headers=signed_in(TEACHER_KEY))
    assert seen.status_code == 200 and seen.json()["student_id"] == 1234
    assert client.get(f"/api/submissions/{sid}", headers=signed_in(NO_CLASS_KEY)).status_code == 404
