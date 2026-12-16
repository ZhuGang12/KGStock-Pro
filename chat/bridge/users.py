# -*- coding: utf-8 -*-
from __future__ import annotations

import json
import secrets
import time
from pathlib import Path

CODE_TTL = 24 * 3600
NOTICE_COOLDOWN = 600


def _default_path() -> Path:
    return Path(__file__).resolve().parent.parent.parent / "data" / "feishu_users.json"


class UserStore:

    def __init__(self, path=None, now=time.time) -> None:
        self.path = Path(path) if path is not None else _default_path()
        self._now = now
        self._admitted: dict[str, dict] = {}
        self._pending: dict[str, dict] = {}
        self._load()


    def is_admitted(self, open_id: str) -> bool:
        return open_id in self._admitted

    def recently_requested(self, open_id: str) -> bool:
        entry = self._live_pending(open_id)
        return bool(entry) and (self._now() - entry["requested_at"]) < NOTICE_COOLDOWN

    def pending_codes(self) -> dict[str, str]:
        return {oid: e["code"] for oid, e in self._pending.items() if self._live(oid, e)}

    def pending_snapshot(self) -> list[dict]:
        out = []
        for oid, e in sorted(self._pending.items(), key=lambda kv: kv[1]["requested_at"]):
            if not self._live(oid, e):
                continue
            age = int((self._now() - e["requested_at"]) / 60)
            out.append({"open_id": oid, "code": e["code"], "age_minutes": age})
        return out

    def admitted_snapshot(self) -> list[dict]:
        return [
            {"open_id": oid, "added_at": int(e.get("added_at", 0))}
            for oid, e in sorted(self._admitted.items(), key=lambda kv: kv[1].get("added_at", 0))
        ]


    def request(self, open_id: str) -> str | None:
        if open_id in self._admitted:
            return None
        entry = self._live_pending(open_id)
        if entry:
            return entry["code"]
        code = self._new_code()
        self._pending[open_id] = {"code": code, "requested_at": self._now()}
        self._save()
        return code

    def approve(self, code: str) -> str | None:
        arg = str(code or "").strip()
        for oid, entry in list(self._pending.items()):
            if entry["code"] == arg and self._live(oid, entry):
                self._pending.pop(oid)
                self._admitted[oid] = {"added_at": self._now()}
                self._save()
                return oid
        return None

    def admit(self, open_id: str) -> bool:
        open_id = str(open_id or "").strip()
        if not open_id or open_id in self._admitted:
            return False
        self._pending.pop(open_id, None)
        self._admitted[open_id] = {"added_at": self._now()}
        self._save()
        return True

    def revoke(self, open_id: str) -> bool:
        if open_id not in self._admitted:
            return False
        self._admitted.pop(open_id)
        self._save()
        return True


    def _live(self, open_id: str, entry: dict) -> bool:
        return (self._now() - entry["requested_at"]) < CODE_TTL

    def _live_pending(self, open_id: str) -> dict | None:
        entry = self._pending.get(open_id)
        if not entry:
            return None
        if not self._live(open_id, entry):
            self._pending.pop(open_id, None)
            self._save()
            return None
        return entry

    def _new_code(self) -> str:
        taken = {e["code"] for e in self._pending.values()}
        while True:
            code = "".join(secrets.choice("0123456789") for _ in range(6))
            if code not in taken:
                return code

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            self._admitted = dict(raw.get("admitted") or {})
            self._pending = dict(raw.get("pending") or {})
        except (OSError, ValueError, AttributeError):
            self._admitted, self._pending = {}, {}

    def _save(self) -> None:
        payload = {"admitted": self._admitted, "pending": self._pending}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(self.path)
        except OSError:
            pass
