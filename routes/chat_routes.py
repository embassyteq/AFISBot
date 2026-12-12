import re
from datetime import datetime, timezone
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from routes.shared import cloud, get_current_user

router = APIRouter(prefix="/api/chat")


def _clean_guest_id(raw: str) -> str:
    digits = re.sub(r"[^0-9]", "", str(raw or ""))[:8]
    return f"guest_{digits}" if digits else ""


def _resolve_actor(request: Request, body_guest_id: str = "") -> tuple[str, str, str]:
    user = get_current_user(request)
    if user and user.get("username"):
        uname = str(user["username"]).strip().lower()
        if bool(user.get("is_owner", False)):
            return "admin", uname, uname
        return "user", uname, f"user:{uname}"
    gid = _clean_guest_id(body_guest_id or request.query_params.get("guest_id", ""))
    if not gid:
        return "guest", "Guest", ""
    label = f"Guest #{gid.split('_')[1]}"
    return "guest", label, gid


@router.get("/state")
async def chat_state(request: Request, thread_id: str = "", guest_id: str = ""):
    role, label, actor_thread = _resolve_actor(request, guest_id)
    if not cloud.client:
        return JSONResponse({"ok": False, "role": role, "label": label, "threads": [], "messages": []})

    try:
        if role == "admin":
            res = (
                cloud.client.table("afis_support_chat")
                .select("*")
                .order("id", desc=True)
                .limit(400)
                .execute()
            )
            rows = res.data or []
            threads_map: dict[str, dict] = {}
            for r in rows:
                tid = str(r.get("thread_id") or "")
                if not tid or tid in threads_map:
                    continue
                is_user = tid.startswith("user:")
                display_name = (
                    tid.split(":", 1)[1]
                    if is_user
                    else f"Guest #{tid.split('_', 1)[1] if '_' in tid else tid}"
                )
                threads_map[tid] = {
                    "thread_id": tid,
                    "display_name": display_name,
                    "badge": "USER" if is_user else "GUEST",
                    "last_message": str(r.get("message") or ""),
                    "last_sender": str(r.get("sender_role") or ""),
                    "created_at": str(r.get("created_at") or ""),
                }
            threads = list(threads_map.values())
            active_tid = thread_id.strip()
            msgs = []
            if active_tid:
                m_res = (
                    cloud.client.table("afis_support_chat")
                    .select("*")
                    .eq("thread_id", active_tid)
                    .order("id", desc=False)
                    .limit(120)
                    .execute()
                )
                msgs = m_res.data or []
            return JSONResponse({
                "ok": True,
                "role": "admin",
                "label": label,
                "threads": threads,
                "active_thread": active_tid,
                "messages": msgs,
            })

        if not actor_thread:
            return JSONResponse({"ok": True, "role": role, "label": label, "messages": []})

        m_res = (
            cloud.client.table("afis_support_chat")
            .select("*")
            .eq("thread_id", actor_thread)
            .order("id", desc=False)
            .limit(120)
            .execute()
        )
        return JSONResponse({
            "ok": True,
            "role": role,
            "label": label,
            "thread_id": actor_thread,
            "messages": m_res.data or [],
        })
    except Exception as exc:
        return JSONResponse({"ok": False, "role": role, "label": label, "error": str(exc), "messages": []})


@router.post("/send")
async def chat_send(request: Request):
    try:
        payload = await request.json()
    except Exception:
        payload = {}

    text = str(payload.get("message") or "").strip()
    if not text:
        return JSONResponse({"ok": False, "error": "Message cannot be empty."}, status_code=400)
    if len(text) > 1000:
        text = text[:1000]

    guest_id = str(payload.get("guest_id") or "")
    target_thread = str(payload.get("thread_id") or "").strip()
    role, label, actor_thread = _resolve_actor(request, guest_id)

    if not cloud.client:
        return JSONResponse({"ok": False, "error": "Database unavailable."}, status_code=503)

    if role == "admin":
        if not target_thread:
            return JSONResponse({"ok": False, "error": "Select a user or guest thread first."}, status_code=400)
        tid = target_thread
        sender_name = f"Admin ({label})"
    else:
        if not actor_thread:
            return JSONResponse({"ok": False, "error": "Missing guest session."}, status_code=400)
        tid = actor_thread
        sender_name = label

    try:
        cloud.client.table("afis_support_chat").insert({
            "thread_id": tid,
            "sender_role": role,
            "sender_name": sender_name,
            "message": text,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }).execute()
        return JSONResponse({"ok": True, "thread_id": tid})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
