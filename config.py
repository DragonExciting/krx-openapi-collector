"""
설정 저장/불러오기 (프로그램 폴더의 settings.json).

AUTH_KEY 와 DB 비밀번호는 Windows DPAPI 로 암호화해 저장한다(secure.py) → 이 PC·이 계정에서만 복호화된다.
"""
from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

import secure
from db import DbConfig
from specs import SPECS

log = logging.getLogger("krx")

SETTINGS_PATH = Path(__file__).with_name("settings.json")


@dataclass(slots=True)
class Settings:
    auth_key: str = ""
    db: DbConfig = field(default_factory=DbConfig)
    start: str = ""  # YYYY-MM-DD (빈 값이면 화면에서 기본값)
    end: str = ""
    api_ids: list[str] = field(default_factory=lambda: [s.api_id for s in SPECS])
    workers: int = 4
    per_sec: float = 8.0
    skip_weekends: bool = True
    skip_done: bool = True

    @classmethod
    def load(cls, path: Path = SETTINGS_PATH) -> "Settings":
        s = cls()
        try:
            data = json.loads(path.read_text("utf-8"))
        except FileNotFoundError:
            return s
        except (OSError, ValueError) as e:
            log.warning("설정 파일을 읽지 못해 기본값을 씁니다: %s", e)
            return s
        for f in fields(cls):
            if f.name in data and f.name not in ("db", "auth_key"):
                default, value = getattr(s, f.name), data[f.name]
                if isinstance(default, (list, bool)) and not isinstance(value, type(default)):
                    continue  # "false" → True, "abc" → ['a','b','c'] 같은 잘못된 변환 방지
                try:
                    setattr(s, f.name, type(default)(value))
                except (TypeError, ValueError):
                    pass
        # 설정 저장 뒤 specs.py 에 새로 추가된 API 는 기본 선택
        known = set(data.get("known_api_ids") or s.api_ids)
        s.api_ids += [spec.api_id for spec in SPECS if spec.api_id not in known and spec.api_id not in s.api_ids]
        s.auth_key = secure.decrypt(data.get("auth_key", ""))
        db = data.get("db") or {}
        for f in fields(DbConfig):
            if f.name in db and f.name != "password":
                setattr(s.db, f.name, type(getattr(s.db, f.name))(db[f.name]))
        password = secure.decrypt(db.get("password", ""))
        if password:  # 복호화 실패(다른 PC/계정) 시 기본값 유지
            s.db.password = password
        return s

    def save(self, path: Path = SETTINGS_PATH):
        data = asdict(self)
        data["auth_key"] = secure.encrypt(self.auth_key)
        data["db"]["password"] = secure.encrypt(self.db.password)
        data["known_api_ids"] = [spec.api_id for spec in SPECS]
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
