import asyncio
import json
import logging
import time
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session
from telethon import errors, functions
from telethon.tl.types import User, ChannelParticipantsAdmins

from app.core.db import get_db
from app.models import models
from app.services.telegram_service import TelegramService

router = APIRouter()
logger = logging.getLogger(__name__)

# In-memory store for active/recent DM outreach jobs
dm_jobs: Dict[str, Dict[str, Any]] = {}


class DmScanRequest(BaseModel):
    group_link: str
    search_tags: str
    limit_messages: int = 300


class DmTarget(BaseModel):
    user_id: int
    username: Optional[str] = None
    name: Optional[str] = None
    lang: Optional[str] = "en"


def detect_language(text: str) -> str:
    """Detect language code (e.g. 'es', 'fr', 'pt', 'ar', 'en') using Google Translate GTX."""
    try:
        q = urllib.parse.quote(text[:300])
        url = f"https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&tl=en&dt=t&q={q}"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if isinstance(data, list) and len(data) > 2 and isinstance(data[2], str):
                return data[2].lower()
    except Exception:
        pass
    return "en"


def translate_text(text: str, target_lang: str) -> str:
    """Translate text into target_lang using Google Translate GTX. Falls back to original on error."""
    if not target_lang or target_lang == "en":
        return text
    try:
        q = urllib.parse.quote(text)
        url = f"https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&tl={urllib.parse.quote(target_lang)}&dt=t&q={q}"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=6) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if isinstance(data, list) and data[0]:
                translated = "".join(part[0] for part in data[0] if part and part[0])
                if translated.strip():
                    return translated.strip()
    except Exception as e:
        logger.warning(f"Translation to '{target_lang}' failed, using original text: {e}")
    return text


class DmStartRequest(BaseModel):
    targets: List[DmTarget]
    message_text: str
    batch_size: int = 15
    delay_seconds: int = 60
    media_path: Optional[str] = None
    media_url: Optional[str] = None


@router.post("/scan")
async def scan_group_for_dm_leads(
    payload: DmScanRequest,
    db: Session = Depends(get_db)
) -> Any:
    """
    Scan a Telegram group or channel for users who talked about the given search tag(s),
    and return them highlighted for personal DM outreach.
    """
    account = db.query(models.TelegramAccount).filter(models.TelegramAccount.is_connected == True).first()
    if not account or not account.session_string:
        raise HTTPException(status_code=400, detail="No connected Telegram account found. Please connect in Settings.")

    raw_tags = [t.strip().lower() for t in payload.search_tags.split(",") if t.strip()]
    if not raw_tags:
        raise HTTPException(status_code=400, detail="Please enter at least one search tag.")

    link = payload.group_link.strip()
    if not link:
        raise HTTPException(status_code=400, detail="Please enter a group or channel link.")

    service = TelegramService(
        session_string=account.session_string,
        api_id=account.api_id,
        api_hash=account.api_hash
    )

    try:
        await service.connect()
        me = await service.client.get_me()

        # Resolve group/channel entity WITHOUT triggering ResolveUsernameRequest rate limits:
        # 1. Check existing dialogs first (zero FloodWait risk)
        target_ref: Any = link
        if link.lstrip("-").isdigit():
            target_ref = int(link)
        elif "t.me/" in link and not ("t.me/+" in link or "t.me/joinchat/" in link):
            target_ref = link.split("t.me/")[-1].split("/")[0].split("?")[0]
        elif link.startswith("@"):
            target_ref = link[1:]

        entity = None
        target_lower = str(target_ref).lower().lstrip("@")
        async for d in service.client.iter_dialogs():
            d_username = (getattr(d.entity, "username", None) or "").lower()
            d_title = (getattr(d, "name", None) or getattr(d.entity, "title", None) or "").lower()
            d_entity_id = str(getattr(d.entity, "id", ""))
            if (
                str(d.id) == str(target_ref)
                or d_entity_id == str(target_ref).lstrip("-100")
                or (d_username and d_username == target_lower)
                or (d_title and d_title == target_lower)
            ):
                entity = d.entity
                break

        if entity is None and not str(target_ref).lstrip("-").isdigit():
            try:
                search_res = await service.client(functions.contacts.SearchRequest(q=target_lower, limit=10))
                for ch in getattr(search_res, "chats", []):
                    ch_user = (getattr(ch, "username", None) or "").lower()
                    if ch_user == target_lower:
                        entity = ch
                        break
            except Exception as search_err:
                logger.debug(f"contacts.SearchRequest fallback notice: {search_err}")

        if entity is None:
            try:
                entity = await service.client.get_entity(target_ref)
            except errors.FloodWaitError as fwe:
                raise HTTPException(
                    status_code=429,
                    detail=f"Telegram rate-limited username lookup for {fwe.seconds}s. Please pick a group from the synced dropdown or wait for the cooldown."
                )

        group_title = getattr(entity, "title", None) or getattr(entity, "username", None) or str(link)

        # Fetch group/channel admins & creators so we never target them
        admin_ids = set()
        try:
            async for admin in service.client.iter_participants(entity, filter=ChannelParticipantsAdmins):
                admin_ids.add(admin.id)
        except Exception as admin_err:
            logger.debug(f"Could not fetch admin list (normal for some channels): {admin_err}")

        # Track how many times each user posts about the tags (exclude repeat posters/sellers)
        tag_hit_counts: Dict[int, int] = {}
        leads_by_user: Dict[int, Dict[str, Any]] = {}
        scanned_count = 0
        max_msgs = max(50, min(payload.limit_messages, 1000))

        seller_phrases = [
            "dm me", "pm me", "contact me", "inbox me", "whatsapp", "wa.link",
            "t.me/", "we offer", "our service", "price list", "24/7 support",
            "available now", "free trial available", "reseller panel"
        ]

        for tag in raw_tags:
            async for msg in service.client.iter_messages(entity, search=tag, limit=250):
                scanned_count += 1
                text = (msg.message or "").strip()
                if not text:
                    continue

                # Skip replies (usually experts/admins answering someone else's query)
                if msg.is_reply or msg.reply_to_msg_id:
                    continue

                text_lower = text.lower()

                # Skip promotional/seller messages
                if any(phrase in text_lower for phrase in seller_phrases):
                    continue

                if tag not in text_lower:
                    continue

                sender = await msg.get_sender()
                if not isinstance(sender, User):
                    continue
                if sender.bot or sender.deleted or (me and sender.id == me.id):
                    continue
                if sender.id in admin_ids:
                    continue

                tag_hit_counts[sender.id] = tag_hit_counts.get(sender.id, 0) + 1
                if sender.id not in leads_by_user:
                    full_name = f"{sender.first_name or ''} {sender.last_name or ''}".strip() or sender.username or f"User {sender.id}"
                    leads_by_user[sender.id] = {
                        "user_id": sender.id,
                        "username": sender.username,
                        "name": full_name,
                        "matched_tag": tag,
                        "message_snippet": text[:180],
                        "message_date": msg.date.isoformat() if msg.date else None,
                    }

        # Only keep users who mentioned the tag ONCE (in need, not repeat promoters/experts)
        filtered_leads = []
        for uid, lead in leads_by_user.items():
            if tag_hit_counts.get(uid, 0) == 1:
                lead["detected_lang"] = detect_language(lead["message_snippet"])
                filtered_leads.append(lead)

        return {
            "group_title": group_title,
            "scanned_messages": scanned_count,
            "search_tags": raw_tags,
            "leads": filtered_leads,
        }
    except Exception as e:
        logger.error(f"DM scan error: {e}")
        raise HTTPException(status_code=400, detail=f"Failed to scan group/channel: {str(e)}")
    finally:
        await service.disconnect()


async def run_dm_outreach_worker(
    job_id: str,
    session_string: str,
    api_id: Optional[str],
    api_hash: Optional[str],
    targets: List[Dict[str, Any]],
    message_text: str,
    batch_size: int,
    delay_seconds: int,
    media_path: Optional[str],
    media_url: Optional[str],
):
    job = dm_jobs[job_id]
    service = TelegramService(session_string=session_string, api_id=api_id, api_hash=api_hash)

    try:
        await service.connect()

        for idx, target in enumerate(targets):
            if job["status"] == "stopped":
                break

            user_id = target["user_id"]
            username = target.get("username")
            name = target.get("name") or username or f"User {user_id}"
            job["current_target"] = name

            # Enforce batch limit (e.g. 15 at a go)
            if idx >= batch_size:
                break

            peer = user_id if user_id else username
            personalized_text = message_text.replace("{name}", name)
            target_lang = (target.get("lang") or "en").lower()
            if target_lang and target_lang != "en":
                personalized_text = translate_text(personalized_text, target_lang)

            try:
                success, _, err_msg = await service.send_humanized_message(
                    peer_id=peer,
                    template_text=personalized_text,
                    group_name=name,
                    simulate_typing=True,
                    typing_duration=1.5,
                    media_path=media_path,
                    media_url=media_url,
                )

                if success:
                    job["success_count"] += 1
                    job["logs"].append({
                        "user_id": user_id,
                        "name": name,
                        "username": username,
                        "status": "success",
                        "error": None,
                        "sent_at": datetime.utcnow().isoformat(),
                    })
                else:
                    err_lower = (err_msg or "").lower()
                    is_block = any(k in err_lower for k in ["block", "peerflood", "flood", "spam", "privacy"])
                    if is_block:
                        job["blocked_count"] += 1
                        job["spambot_alert"] = (
                            f"Block/Spam restriction detected on {name}: {err_msg}. "
                            "Please reach out to @SpamBot on Telegram before continuing."
                        )
                    else:
                        job["failed_count"] += 1

                    job["logs"].append({
                        "user_id": user_id,
                        "name": name,
                        "username": username,
                        "status": "blocked" if is_block else "failed",
                        "error": err_msg,
                        "sent_at": datetime.utcnow().isoformat(),
                    })

                    if "peerflood" in err_lower or "spam" in err_lower:
                        job["status"] = "blocked_alert"
                        break

            except (errors.UserIsBlockedError, errors.YouBlockedUserError) as be:
                job["blocked_count"] += 1
                job["spambot_alert"] = f"User {name} blocked you ({be}). Check @SpamBot if restrictions apply."
                job["logs"].append({
                    "user_id": user_id,
                    "name": name,
                    "username": username,
                    "status": "blocked",
                    "error": f"User blocked you: {be}",
                    "sent_at": datetime.utcnow().isoformat(),
                })
            except errors.PeerFloodError:
                job["blocked_count"] += 1
                job["spambot_alert"] = (
                    "Telegram PeerFloodError: Your account is temporarily limited from sending DMs. "
                    "Please message @SpamBot on Telegram to lift the restriction before sending more."
                )
                job["logs"].append({
                    "user_id": user_id,
                    "name": name,
                    "username": username,
                    "status": "blocked",
                    "error": "PeerFloodError: Account restricted — contact @SpamBot",
                    "sent_at": datetime.utcnow().isoformat(),
                })
                job["status"] = "blocked_alert"
                break
            except Exception as e:
                job["failed_count"] += 1
                job["logs"].append({
                    "user_id": user_id,
                    "name": name,
                    "username": username,
                    "status": "failed",
                    "error": str(e),
                    "sent_at": datetime.utcnow().isoformat(),
                })

            job["processed"] += 1

            # Wait 1-minute interval between DMs (unless last item or stopped)
            if idx < min(len(targets), batch_size) - 1 and job["status"] == "running":
                wait_sec = max(10, delay_seconds)
                remaining = float(wait_sec)
                while remaining > 0 and job["status"] == "running":
                    step = min(remaining, 2.0)
                    await asyncio.sleep(step)
                    remaining -= step

        if job["status"] == "running":
            job["status"] = "completed"
    except Exception as e:
        logger.error(f"DM outreach worker error: {e}")
        job["status"] = "failed"
        job["spambot_alert"] = str(e)
    finally:
        await service.disconnect()


@router.post("/start")
async def start_dm_outreach(
    payload: DmStartRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db)
) -> Any:
    """
    Start a personal DM outreach batch (default: 15 at a go, 60-second interval).
    """
    account = db.query(models.TelegramAccount).filter(models.TelegramAccount.is_connected == True).first()
    if not account or not account.session_string:
        raise HTTPException(status_code=400, detail="No connected Telegram account found.")

    if not payload.targets:
        raise HTTPException(status_code=400, detail="No DM targets selected.")

    batch_size = max(1, min(payload.batch_size, 15))
    selected_targets = [t.model_dump() for t in payload.targets[:batch_size]]
    job_id = uuid.uuid4().hex[:10]

    dm_jobs[job_id] = {
        "job_id": job_id,
        "status": "running",
        "total": len(selected_targets),
        "processed": 0,
        "success_count": 0,
        "failed_count": 0,
        "blocked_count": 0,
        "spambot_alert": None,
        "current_target": None,
        "logs": [],
        "created_at": time.time(),
    }

    background_tasks.add_task(
        run_dm_outreach_worker,
        job_id,
        account.session_string,
        account.api_id,
        account.api_hash,
        selected_targets,
        payload.message_text.strip(),
        batch_size,
        max(10, payload.delay_seconds),
        payload.media_path,
        payload.media_url,
    )

    return dm_jobs[job_id]


@router.get("/status/{job_id}")
def get_dm_outreach_status(job_id: str) -> Any:
    job = dm_jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="DM job not found")
    return job


@router.post("/stop/{job_id}")
def stop_dm_outreach(job_id: str) -> Any:
    job = dm_jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="DM job not found")
    job["status"] = "stopped"
    return job
