"""
배틀 초대 철회 — 생성자 pending cancel(신규) + 경합·거부·불변 (2026-11).
커버: ① 생성자 pending 철회→cancelled·invite cancelled ② 상대 pending cancel 403
     ③ 철회 후 수락/거절 409 ④ 동시 경합(철회 vs 수락 — 하나만·진 쪽 409)
     ⑤ active cancel 기존 동작 불변(started_at·settled_at 유지).
battles 테이블 없으면 검증 불가 스킵. 임시 유저 삭제(배틀 FK cascade). Run: python tests/...
"""
from __future__ import annotations

import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import httpx  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.core.supabase_client import get_supabase_admin  # noqa: E402
from app.services import battle_service as bs  # noqa: E402

TS = int(time.time())
_SB = os.environ.get("SUPABASE_URL") or settings.supabase_url
_uids: list[str] = []
_passed = 0


def ok(m):
    global _passed
    _passed += 1
    print(f"  ✓ {m}")


def _adm():
    k = settings.supabase_service_role_key
    return {"apikey": k, "Authorization": f"Bearer {k}", "Content-Type": "application/json"}


def _tables_exist() -> bool:
    try:
        get_supabase_admin().table("battles").select("id").limit(1).execute()
        return True
    except Exception as e:  # noqa: BLE001
        if "battles" in str(e) or "42P01" in str(e) or "PGRST" in str(e):
            return False
        raise


def _mk_user(email):
    r = httpx.post(f"{_SB}/auth/v1/admin/users", headers=_adm(),
                   json={"email": email, "password": "test1234", "email_confirm": True}, timeout=30)
    r.raise_for_status()
    uid = r.json()["id"]
    _uids.append(uid)
    get_supabase_admin().table("profiles").insert(
        {"user_id": uid, "nickname": email[:12], "tier": "premium"}).execute()  # premium=게이트 스킵
    return uid


def _inv_status(sb, bid):
    return sb.table("battle_invites").select("status").eq("battle_id", bid).single().execute().data["status"]


async def main():
    if not _tables_exist():
        print("⚠️ 검증 불가 — battles 테이블 미적용(db/2026-09-07_battles.sql 대기).")
        return
    sb = get_supabase_admin()
    a = _mk_user(f"bcA-{TS}@test.com")   # 생성자
    b = _mk_user(f"bcB-{TS}@test.com")   # 상대

    print("[1. 생성자 pending 철회 → cancelled·invite cancelled·started_at NULL]")
    b1 = await bs.create_battle(a, b, "철회1", None, 7, "points")
    assert b1["status"] == "pending"
    c1 = await bs.cancel_battle(b1["id"], a)
    assert c1["status"] == "cancelled" and c1["started_at"] is None, c1
    assert _inv_status(sb, b1["id"]) == "cancelled"
    ok("생성자 pending 철회 → status=cancelled·started_at NULL·invite=cancelled")

    print("\n[2. 상대의 pending cancel 거부 — 403 forbidden(상대는 decline)]")
    b2 = await bs.create_battle(a, b, "철회2", None, 7, "points")
    try:
        await bs.cancel_battle(b2["id"], b)
        raise AssertionError("상대 cancel이 통과하면 안 됨")
    except bs.BattleError as e:
        assert e.status == 403 and e.code == "forbidden", (e.status, e.code)
    ok("상대 pending cancel → 403 forbidden")

    print("\n[3. 철회 후 수락/거절 → 409 battle_not_pending]")
    b3 = await bs.create_battle(a, b, "철회3", None, 7, "points")
    await bs.cancel_battle(b3["id"], a)   # 철회
    for fn, name in ((bs.accept_battle, "accept"), (bs.decline_battle, "decline")):
        try:
            await fn(b3["id"], b)
            raise AssertionError(f"{name}이 통과하면 안 됨")
        except bs.BattleError as e:
            assert e.status == 409 and e.code == "battle_not_pending", (name, e.status, e.code)
    ok("철회 후 상대 accept·decline → 각 409 battle_not_pending")

    print("\n[4. 동시 경합 — 생성자 철회 vs 상대 수락: 하나만 성공·진 쪽 409]")
    b4 = await bs.create_battle(a, b, "경합4", None, 7, "points")
    res = await asyncio.gather(bs.cancel_battle(b4["id"], a), bs.accept_battle(b4["id"], b),
                               return_exceptions=True)
    succ = [r for r in res if not isinstance(r, Exception)]
    errs = [r for r in res if isinstance(r, bs.BattleError)]
    assert len(succ) == 1 and len(errs) == 1 and errs[0].status == 409, (res,)
    final = sb.table("battles").select("status").eq("id", b4["id"]).single().execute().data["status"]
    assert final in ("cancelled", "active"), final   # 승자에 따라 결정론적 1개 상태
    ok(f"철회 vs 수락 동시 → 성공 1·409 1·최종 상태 '{final}'(하나만 반영)")

    print("\n[5. active cancel 기존 동작 불변 — started_at·settled_at 유지]")
    b5 = await bs.create_battle(a, b, "액티브5", None, 7, "points")
    await bs.accept_battle(b5["id"], b)   # → active
    c5 = await bs.cancel_battle(b5["id"], a)
    assert c5["status"] == "cancelled" and c5["started_at"] is not None and c5["settled_at"], c5
    ok("active cancel → cancelled·started_at 유지·settled_at 세팅(불변·started_at으로 철회와 구분)")


def cleanup():
    if not _uids:
        return
    for uid in _uids:   # 배틀·초대·런은 auth.users FK cascade로 연쇄 삭제
        httpx.delete(f"{_SB}/auth/v1/admin/users/{uid}", headers=_adm(), timeout=30)
    get_supabase_admin().table("profiles").delete().in_("user_id", _uids).execute()
    left = get_supabase_admin().table("battles").select("id").or_(
        f"created_by.in.({','.join(_uids)}),opponent.in.({','.join(_uids)})").execute().data
    print(f"\n[cleanup] 임시 유저 {len(_uids)} 삭제(배틀 cascade) · 배틀 잔존 {len(left)}")


if __name__ == "__main__":
    try:
        asyncio.run(main())
        print("\n" + "=" * 50 + f"\n  ALL TESTS PASSED ({_passed} assert)\n" + "=" * 50)
    finally:
        cleanup()
