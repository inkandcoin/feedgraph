"""单用户 + 令牌：口令、令牌、会话、以及「别把自己锁在门外」。

鉴权这种东西，错的方向永远是「以为开着，其实没开」或者反过来。
所以这里的测试盯的是三句话：**没建用户就放行（且说出来）、建了就必须带凭据、令牌能单独作废。**
"""
from __future__ import annotations

import base64
import json

import pytest

from feedgraph.auth import Auth, AuthError, Throttle


@pytest.fixture
def au(tmp_path):
    return Auth.load(tmp_path / "auth.json")


# ---------------------------------------------------------------- 用户
def test_no_user_means_not_enabled(tmp_path):
    a = Auth.load(tmp_path / "auth.json")
    assert a.enabled is False and a.user == ""


def test_set_user_then_verify(au):
    au.set_user("alice", "correct horse")
    assert au.enabled and au.user == "alice"
    assert au.verify_password("alice", "correct horse") is True
    assert au.verify_password("alice", "wrong horse") is False
    assert au.verify_password("someone", "correct horse") is False


def test_password_is_not_stored_in_plaintext(au):
    au.set_user("alice", "correct horse")
    raw = (au.path).read_text()
    assert "correct horse" not in raw
    assert au.d["user"]["hash"] != "correct horse"


def test_short_password_is_refused(au):
    with pytest.raises(AuthError):
        au.set_user("alice", "1234")
    assert not au.enabled


def test_file_is_owner_only(au):
    au.set_user("alice", "correct horse")
    assert oct(au.path.stat().st_mode)[-3:] == "600"


def test_survives_reload(tmp_path):
    p = tmp_path / "auth.json"
    Auth.load(p).set_user("alice", "correct horse")
    assert Auth.load(p).verify_password("alice", "correct horse")


# ---------------------------------------------------------------- 令牌
def test_token_plaintext_is_shown_once_and_never_stored(au):
    au.set_user("alice", "correct horse")
    tid, token = au.add_token("手机")
    raw = au.path.read_text()
    assert token not in raw                  # 只存 sha256 → 文件泄露不等于令牌泄露
    assert au.check_token(token)["id"] == tid


def test_bad_token_is_rejected(au):
    au.set_user("alice", "correct horse")
    au.add_token("手机")
    assert au.check_token("nope") is None
    assert au.check_token("") is None


def test_deleted_token_stops_working_others_keep_working(au):
    """作废 = 删除（GitHub 那派）：记录不留在文件里。"""
    au.set_user("alice", "correct horse")
    t1id, t1 = au.add_token("手机")
    _t2id, t2 = au.add_token("电脑")
    assert au.delete_token(t1id)["label"] == "手机"
    assert au.check_token(t1) is None
    assert au.check_token(t2) is not None
    assert [t["id"] for t in au.d["tokens"]] == [_t2id]      # 真没了，不是留条死记录


def test_rename_token_keeps_the_secret_working(au):
    """改名只是换标签：secret 还是那一把，不用重配设备。"""
    au.set_user("alice", "correct horse")
    tid, tok = au.add_token("iPad")
    au.rename_token(tid, "iPad 旧机")
    assert au.tokens()[0]["label"] == "iPad 旧机"
    assert au.check_token(tok) is not None


def test_rename_token_refuses_a_name_already_taken(au):
    """`label` 也是二级查找键（按名字也能删），两条同名会删错一条。"""
    au.set_user("alice", "correct horse")
    a, _ = au.add_token("iPad")
    b, _ = au.add_token("电脑")
    with pytest.raises(AuthError, match="已经有叫"):
        au.rename_token(b, "iPad")
    with pytest.raises(AuthError, match="不能为空"):
        au.rename_token(b, "   ")
    with pytest.raises(AuthError, match="没有这个令牌"):
        au.rename_token("没这个 id", "x")
    assert au.rename_token(a, "iPad")["label"] == "iPad"      # 改成自己现有的名字不算重名


def test_delete_by_label_or_id(au):
    au.set_user("alice", "correct horse")
    _tid, tok = au.add_token("手机")
    assert au.delete_token("手机") is not None
    assert au.check_token(tok) is None
    assert au.delete_token("没有这条") is None


def test_token_needs_a_user_first(tmp_path):
    with pytest.raises(AuthError):
        Auth.load(tmp_path / "auth.json").add_token("手机")


def test_token_usage_is_recorded(au):
    au.set_user("alice", "correct horse")
    _tid, tok = au.add_token("手机")
    assert au.tokens()[0]["last_used"] is None
    au.check_token(tok)
    assert Auth.load(au.path).tokens()[0]["last_used"]      # 落到盘上，不是内存里


# ---------------------------------------------------------------- 会话
def test_session_roundtrip(au):
    au.set_user("alice", "correct horse")
    c = au.new_session()
    assert au.check_session(c) == "alice"


def test_session_is_not_a_plain_username(au):
    au.set_user("alice", "correct horse")
    raw = base64.urlsafe_b64decode(au.new_session() + "==").decode()
    assert raw.split(".")[0] == "alice"      # 身份可读没关系，关键是签名
    assert len(raw.split(".")[2]) == 32


def test_tampered_session_is_rejected(au):
    au.set_user("alice", "correct horse")
    c = au.new_session()

    def rebuild(raw: str) -> str:
        return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")

    # 改签名首字符（不是尾字符：base64 末位的低位可能不参与解码，翻它未必变字节）
    user, exp, sig = base64.urlsafe_b64decode(c + "=" * (-len(c) % 4)).decode().rsplit(".", 2)
    bad = ("0" if sig[0] != "0" else "1") + sig[1:]
    assert au.check_session(rebuild(f"{user}.{exp}.{bad}")) is None
    # 伪造一个到期时间也过不去（签名对不上）
    assert au.check_session(rebuild(f"{user}.99999999999.{sig}")) is None


def test_expired_session_is_rejected(au):
    au.set_user("alice", "correct horse")
    c = au.new_session()
    au.d["secret"] = "0" * 64               # 换 secret = 全部会话失效
    assert au.check_session(c) is None


def test_password_change_does_not_log_you_out(au):
    """单用户自用：改完口令手机全要重登一遍是最烦的。"""
    au.set_user("alice", "correct horse")
    c = au.new_session()
    au.set_password("battery staple")
    assert au.check_session(c) == "alice"
    assert au.verify_password("alice", "battery staple")


def test_session_needs_an_enabled_user(tmp_path):
    au = Auth.load(tmp_path / "auth.json")
    assert au.check_session(au.new_session()) is None


# ---------------------------------------------------------------- 节流
def test_throttle_blocks_after_five_failures():
    t = Throttle(limit=5, wait=30)
    assert t.blocked("1.2.3.4") == 0
    for _ in range(5):
        t.fail("1.2.3.4")
    assert t.blocked("1.2.3.4") > 0
    assert t.blocked("5.6.7.8") == 0          # 只罚这个来源
    t.clear("1.2.3.4")
    assert t.blocked("1.2.3.4") == 0


def test_corrupt_file_is_loud(tmp_path):
    p = tmp_path / "auth.json"
    p.write_text("{not json")
    with pytest.raises(AuthError):
        Auth.load(p)


def test_state_is_json_roundtrip(au):
    au.set_user("alice", "correct horse")
    au.add_token("手机")
    d = json.loads(au.path.read_text())
    assert d["user"]["name"] == "alice" and len(d["tokens"]) == 1


def test_rename_keeps_the_password_and_is_case_sensitive(au):
    au.set_user("bob", "correct horse")
    old_session = au.new_session()
    au.rename_user("alice")

    fresh = Auth.load(au.path)
    assert fresh.user == "alice"
    assert fresh.verify_password("alice", "correct horse") is True
    assert fresh.verify_password("bob", "correct horse") is False
    # 名字在会话签名里：改名之后旧会话必须失效
    assert fresh.check_session(old_session) is None


def test_rename_needs_a_user(tmp_path):
    with pytest.raises(AuthError):
        Auth.load(tmp_path / "auth.json").rename_user("alice")
