"""单用户 + 令牌：一条口令进后台，一串令牌给机器用。

两种凭据，两种用法，别混：

    会话 cookie  浏览器（画布）。人看的。HttpOnly，不发给机器
    令牌 token   机器（API 推送、RSS 阅读器）。阅读器只认 `?token=`，
                 因为绝大多数阅读器不让你设请求头

**为什么是文件不是数据库**：这是运行时状态，不是图的一部分，也不是可重建的派生。
`data/derive.sqlite` 结构一变就 drop 重建——鉴权数据绝不能住在那里，否则删库重算
会把登录和令牌一起删掉。所以它单独一份 `data/auth.json`（0600）。

口令用 pbkdf2-hmac-sha256 + 随机盐；令牌只存 sha256，**明文只在创建时打印一次**。
`secret` 用来签会话 cookie，存在同一份文件里——重启不把手机上的人踢下线。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import pathlib
import secrets
import time

ITER = 210_000          # pbkdf2 轮数。零依赖，所以只能自己定：
TOKEN_BYTES = 24        # 1 秒左右的口令校验换 6 位随机数的暴力成本，够个人站
SESSION_DAYS = 30


class AuthError(ValueError):
    """口令太短、令牌不存在、还没建用户。消息要能直接念给用户听。"""


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _hash_pw(password: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITER).hex()


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Auth:
    """每次请求调用 `load()` 重新读：CLI 在另一个进程里加令牌，不该要求重启服务。"""

    def __init__(self, path: pathlib.Path | str, data: dict):
        self.path = pathlib.Path(path)
        self.d = data

    # ---------------------------------------------------------------- 读写
    @classmethod
    def load(cls, path: pathlib.Path | str) -> Auth:
        p = pathlib.Path(path)
        if not p.exists():
            return cls(p, {"user": None, "tokens": [], "secret": secrets.token_hex(32)})
        try:
            d = json.loads(p.read_text())
        except json.JSONDecodeError as e:
            raise AuthError(f"{p} 不是合法 JSON：{e}") from e
        d.setdefault("tokens", [])
        d.setdefault("secret", secrets.token_hex(32))
        return cls(p, d)

    def save(self) -> Auth:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.d, ensure_ascii=False, indent=1))
        os.chmod(tmp, 0o600)                 # 令牌哈希与盐不该被同机其他用户读到
        tmp.replace(self.path)
        return self

    # ---------------------------------------------------------------- 用户
    @property
    def enabled(self) -> bool:
        return bool(self.d.get("user"))

    @property
    def user(self) -> str:
        return (self.d.get("user") or {}).get("name", "")

    def set_user(self, name: str, password: str) -> Auth:
        name = (name or "").strip()
        if not name:
            raise AuthError("用户名不能为空")
        self._check_password(password)
        salt = secrets.token_bytes(16)
        self.d["user"] = {"name": name, "salt": salt.hex(),
                          "hash": _hash_pw(password, salt), "created": _now()}
        return self.save()

    def rename_user(self, name: str) -> Auth:
        """只改名字，口令哈希不动。

        名字在会话签名里，所以改名会让已登录的会话失效——这是对的：
        换了身份，旧会话不该继续带着旧名字。
        """
        name = (name or "").strip()
        if not name:
            raise AuthError("用户名不能为空")
        if not self.enabled:
            raise AuthError("还没有用户：先 `feedgraph user set <名字>`")
        self.d["user"]["name"] = name
        return self.save()

    def set_password(self, password: str) -> Auth:
        if not self.enabled:
            raise AuthError("还没有用户：先 `feedgraph user set <名字>`")
        self._check_password(password)
        salt = secrets.token_bytes(16)
        self.d["user"].update({"salt": salt.hex(), "hash": _hash_pw(password, salt)})
        return self.save()                   # 口令换了，旧会话不失效是故意的：见 check_session

    @staticmethod
    def _check_password(password: str) -> None:
        if len(password or "") < 8:
            raise AuthError("口令至少 8 位")

    def verify_password(self, name: str, password: str) -> bool:
        u = self.d.get("user")
        if not u or u.get("name") != (name or "").strip():
            _hash_pw(password or "", b"x" * 16)   # 用户名错也照样花一次时间，别让人timing猜
            return False
        return hmac.compare_digest(_hash_pw(password or "", bytes.fromhex(u["salt"])),
                                   u["hash"])

    # ---------------------------------------------------------------- 令牌
    def add_token(self, label: str) -> tuple[str, str]:
        """返回 (id, 明文)。明文不再落盘——丢了就重新生成一条。"""
        if not self.enabled:
            raise AuthError("还没有用户：先 `feedgraph user set <名字>`")
        token = secrets.token_urlsafe(TOKEN_BYTES)
        tid = secrets.token_hex(4)
        self.d["tokens"].append({"id": tid, "label": (label or "").strip() or "未命名",
                                 "hash": _hash_token(token), "created": _now(),
                                 "last_used": None, "revoked": False})
        self.save()
        return tid, token

    def tokens(self) -> list[dict]:
        # 老文件里可能还留着 `revoked: true` 的记录（早期是软删）。它们一律不出现，
        # 也不用怕：`check_token` 本来就跳过作废的。
        return [t for t in self.d["tokens"] if not t.get("revoked")]

    def delete_token(self, tid: str) -> dict | None:
        """删掉一条令牌，返回被删的那条（给调用方打日志用）。

        **作废就是删除**（GitHub 那派）：留一条没有作废时间的记录，既不能回答
        「它什么时候停的」，还得一直在设置页里堆着。要追溯就翻日志。
        """
        for i, t in enumerate(self.d["tokens"]):
            if t["id"] == tid or t["label"] == tid:
                self.d["tokens"].pop(i)
                self.save()
                return t
        return None

    def rename_token(self, tid: str, label: str) -> dict:
        """改令牌的显示名。secret 和 hash 都不动——只是标签。

        **重名要拒**：`label` 除了显示，还是二级查找键（`delete_token` 和 CLI 都接受
        「按名字」），两条同名的话，按名字删就会删到不确定的那一条。
        """
        name = (label or "").strip()
        if not name:
            raise AuthError("名字不能为空")
        target = None
        for t in self.d["tokens"]:
            if t["id"] == tid or t["label"] == tid:
                target = t
                break
        if target is None:
            raise AuthError(f"没有这个令牌：{tid}")
        if any(t is not target and (t.get("label") or "") == name for t in self.d["tokens"]):
            raise AuthError(f"已经有叫「{name}」的令牌了，换个名字")
        target["label"] = name
        self.save()
        return target

    def check_token(self, token: str) -> dict | None:
        """验令牌并记一次 usage。用 sha256 比对，不存明文也就不怕文件泄露。"""
        if not token:
            return None
        h = _hash_token(token)
        for t in self.d["tokens"]:
            if not t.get("revoked") and hmac.compare_digest(t["hash"], h):
                # 同一分钟内不重复写盘：阅读器按分钟轮询，每次都落盘是没必要的写放大
                now = _now()
                if (t.get("last_used") or "")[:16] != now[:16]:
                    t["last_used"] = now
                    try:
                        self.save()
                    except OSError:   # 只读挂载 / 并发写：验过就算过，别因为记账失败拒服务
                        pass
                return t
        return None

    # ---------------------------------------------------------------- 会话
    def new_session(self) -> str:
        exp = int(time.time()) + SESSION_DAYS * 86400
        body = f"{self.user}.{exp}"
        sig = hmac.new(bytes.fromhex(self.d["secret"]), body.encode(),
                       hashlib.sha256).hexdigest()[:32]
        return base64.urlsafe_b64encode(f"{body}.{sig}".encode()).decode().rstrip("=")

    def check_session(self, value: str) -> str | None:
        """返回用户名，无效返回 None。

        改口令**不**清会话：单用户自用，最烦的就是改完口令手机全要重登一遍。
        要强制下线就换 `secret`（或删 auth.json 里的 secret）。
        """
        if not value or not self.enabled:
            return None
        try:
            raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)).decode()
            user, exp, sig = raw.rsplit(".", 2)
            body = f"{user}.{exp}"
        except (ValueError, UnicodeDecodeError):
            return None
        want = hmac.new(bytes.fromhex(self.d["secret"]), body.encode(),
                        hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(sig, want) or user != self.user:
            return None
        if int(exp) < time.time():
            return None
        return user


class Throttle:
    """登录失败节流：同一来源连续错 5 次要等一会儿。内存里就够，重启即清空。"""

    def __init__(self, limit: int = 5, wait: int = 30):
        self.limit, self.wait = limit, wait
        self.fails: dict[str, list[float]] = {}

    def blocked(self, key: str) -> int:
        hits = [t for t in self.fails.get(key, []) if time.time() - t < self.wait]
        self.fails[key] = hits
        return max(0, int(self.wait - (time.time() - hits[-1]))) if len(hits) >= self.limit else 0

    def fail(self, key: str) -> None:
        self.fails.setdefault(key, []).append(time.time())

    def clear(self, key: str) -> None:
        self.fails.pop(key, None)
