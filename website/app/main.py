import asyncio
import httpx
import io
import re
import secrets
from time import time
from uuid import uuid4
from urllib.parse import quote, urlparse
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.gzip import GZipMiddleware
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session
from .community import router as community_router, ensure_flight_form, enqueue_flight, memberships
from .crew_bridge import router as crew_bridge_router
from .gallery import router as gallery_router
from .config import get_settings
from .database import Base, SessionLocal, engine, get_db
from .discord_gateway import start_discord_gateway
from .models import AnonymousFeedback, AuditLog, Booking, Feedback, Flight, FlightStatus, ModerationAction, NotificationLog, Redemption, Reward, SheetSyncEvent, SiteAnnouncement, CommunityNewsArticle, Status, Tier, TierConfig, Transaction, User, WebSession
from .oauth import discord_announce_booking, discord_announce_update, discord_authorize, discord_custom_emoji_assets, discord_custom_emojis, discord_dm, discord_guild_member, discord_guild_roles, discord_identity, discord_member_roles, discord_remove_skymiles_roles, discord_scheduled_events, discord_server_name, discord_set_medallion_roles, discord_sync_skymiles_roles, expected_skymiles_role_ids, roblox_authorize, roblox_identity
from .security import check_csrf, consume_oauth, csrf_token, current_user, linked_user_from_session, oauth_values, permission
from .session import DatabaseSessionMiddleware
from .site_announcements import announcement_for_page
from .skymiles_messages import SKYMILES_WELCOME_MESSAGE
from .amex_membership import dashboard_card
from .sheet_sync import add_transaction, enqueue_member_update, enqueue_registration, process_outbox_once, reconcile_outbox

ROOT = Path(__file__).resolve().parents[1]
# Any application, template, or stylesheet change creates a new release notice key.
ASSET_VERSION = str(int(max(
    path.stat().st_mtime
    for folder in (ROOT / "app", ROOT / "templates", ROOT / "static")
    for path in folder.rglob("*") if path.is_file()
)))
settings = get_settings()
templates = Jinja2Templates(directory=ROOT / "templates", context_processors=[announcement_for_page])
limiter = Limiter(key_func=get_remote_address)
FLIGHT_TERMINAL_GRACE = timedelta(minutes=10)
PUBLIC_SITE_URL = "https://roblox-delta-web.vercel.app"


@asynccontextmanager
async def lifespan(app):
    # Vercel functions are short-lived and may start concurrently. Schema
    # migrations, daemon loops, and a permanent Discord Gateway must run in a
    # release job or the always-on deltaptfs-bot—not during function startup.
    if settings.is_serverless:
        yield
        return
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        if not db.scalar(select(TierConfig.id).limit(1)):
            tier_defaults = [
                (Tier.MEMBER, 0, 0, 0, "Start earning toward Medallion Status with every eligible community journey.", ["Earn and redeem SkyMiles", "Member rewards catalog"]),
                (Tier.SILVER, 0, 2500, 0, "The stepping stone to Medallion Status, with elevated recognition on eligible community trips.", ["Complimentary upgrade eligibility", "Priority boarding"]),
                (Tier.GOLD, 0, 5000, 0, "Unlock a broader suite of priority services and recognition throughout the community.", ["Unlimited complimentary upgrade eligibility", "Sky Priority-style community services"]),
                (Tier.PLATINUM, 0, 7500, 0, "The final step before Diamond, with customizable benefits and premium community recognition.", ["Unlimited complimentary upgrade eligibility", "Choice Benefits", "Priority services"]),
                (Tier.DIAMOND, 0, 10000, 0, "Our highest roleplay Medallion tier, recognizing the community's most engaged travelers.", ["Highest upgrade priority", "Highest Medallion boarding priority", "Customizable Choice Benefits"]),
            ]
            for tier, miles, mqp, segments, description, benefits in tier_defaults:
                db.add(TierConfig(tier=tier, miles_threshold=miles, mqp_threshold=mqp, segments_threshold=segments, description=description, benefits=benefits, enrollment_cost=miles))
            for name, desc, cost in [("Priority Boarding","Board first at a community flight.",2500),("Flight Upgrade","Upgrade an eligible roleplay itinerary.",5000),("Exclusive Discord Role","Unlock a distinguished community role.",10000),("Special Aircraft Access","Access a featured community aircraft.",15000)]: db.add(Reward(name=name, description=desc, miles_cost=cost, active=True))
            db.commit()
    await expire_medallions_once()
    expiration_task = asyncio.create_task(medallion_expiration_worker())
    reminder_task = asyncio.create_task(flight_reminder_worker())
    sheet_sync_task = asyncio.create_task(sheet_sync_worker())
    discord_gateway = await start_discord_gateway(settings)
    try:
        yield
    finally:
        expiration_task.cancel()
        reminder_task.cancel()
        sheet_sync_task.cancel()
        if discord_gateway:
            await discord_gateway.close()


app = FastAPI(title="Delta SkyMiles | Roblox", lifespan=lifespan)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, lambda r, e: JSONResponse({"detail":"Too many requests"}, 429))
app.add_middleware(DatabaseSessionMiddleware, secure=settings.cookie_secure, max_age=30*86400)
app.add_middleware(GZipMiddleware, minimum_size=800)
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
app.include_router(community_router)
app.include_router(crew_bridge_router)
app.include_router(gallery_router)
from .news import router as news_router, published_articles
app.include_router(news_router)


@app.middleware("http")
async def cache_static_assets(request: Request, call_next):
    """Cache deployment assets and avoid retransmitting large CSS/SVG files."""
    response=await call_next(request)
    if request.url.path.startswith("/static/"):
        response.headers["Cache-Control"]="public, max-age=3600, stale-while-revalidate=86400"
    return response


def context(request, **values):
    user=values.get("user")
    show_tutorial=bool(user and (request.query_params.get("tutorial") == "1" or user.tutorial_completed_at is None))
    show_feedback=False
    if user and not show_tutorial and not request.session.get("feedback_prompted") and secrets.randbelow(4)==0:
        request.session["feedback_prompted"]=True; show_feedback=True
    discord_roles=[]; discord_role_details=[]
    role_sync_state=getattr(user,"_discord_sync_state","unavailable") if user else "unavailable"
    if show_tutorial:
        host_avatar = user.discord_avatar_url if user and user.discord_user_id == "1263248306264608871" else None
        if not host_avatar:
            try:
                with Session(engine) as tutorial_db:
                    host = tutorial_db.scalar(select(User).where(User.discord_user_id == "1263248306264608871"))
                    host_avatar = host.discord_avatar_url if host else None
            except SQLAlchemyError:
                host_avatar = None
        if not host_avatar or not host_avatar.startswith(("https://cdn.discordapp.com/", "https://media.discordapp.net/")):
            host_avatar = "/static/avatar.svg"
        values.setdefault("tutorial_grey_avatar", host_avatar)
    if user:
        discord_role_details=getattr(user,"_discord_role_details",[])
        if not discord_role_details:
            role_names={settings.discord_member_role_id:"SkyMiles Member"}
            role_names.update({role_id:f"{tier.title()} Medallion" for tier,role_id in settings.medallion_role_ids.items() if role_id})
            role_names.update({role_id:"Ownership" for role_id in settings.ids(settings.owner_discord_role_ids)})
            role_names.update({role_id:"Staff Admin" for role_id in settings.ids(settings.admin_discord_role_ids)})
            role_names.update({role_id:"Staff" for role_id in settings.ids(settings.staff_discord_role_ids)})
            discord_role_details=[{"id":role_id,"name":role_names[role_id],"color":0} for role_id in user.discord_role_ids or [] if role_id in role_names]
        discord_roles=[role["name"] for role in discord_role_details]
    # Rendering cached Crew display roles never grants access. Form/admin access is
    # determined separately by live Discord membership checks.
    cached=request.session.get("crew_profile_roles")
    if user and isinstance(cached,dict) and cached.get("user_id")==user.discord_user_id:
        values.setdefault("crew_role_details",cached.get("roles",[]))
        values.setdefault("crew_member",bool(cached.get("member")))
        values.setdefault("crew_roles_status","verified" if time()-float(cached.get("checked_at",0))<180 else "stale")
    return {"request":request,"csrf":csrf_token(request),"settings":settings,"asset_version":ASSET_VERSION,"show_feedback":show_feedback,"show_tutorial":show_tutorial,"discord_roles":discord_roles,"discord_role_details":discord_role_details,"role_sync_state":role_sync_state,**values}


# Decorative role labels only. Staff/Form authorization continues to use Discord checks.
CREW_DISPLAY_NAMES={
    "1554665018690248714":"Board of Directors",
    "1554666461644197988":"Leadership",
    "1554666482988875788":"Human Resources",
    "1554669633573888010":"Delta Crew",
    "1554671178893885480":"Awaiting Verification",
}
MAIN_DISPLAY_NAMES={
    "1539005297417519205":"Founders",
    "1539005030189891684":"Leadership",
    "1539016506216812567":"Human Resources",
    "1539968936681148456":"Delta Crew",
    "1539005061609422849":"SkyMiles",
    "1539005068916031518":"Customers",
}


def main_role_labels(role_ids: list[str] | None) -> list[dict]:
    return [{"name":MAIN_DISPLAY_NAMES[role],"id":role,"color":0}
            for role in (role_ids or []) if role in MAIN_DISPLAY_NAMES]


async def main_roles_for_display(request: Request, user: User) -> list[dict]:
    """Display the member's entire known guild-role catalog, not only staff badges."""
    fallback=main_role_labels(user.discord_role_ids)
    cached=request.session.get("main_profile_roles")
    if isinstance(cached,dict) and cached.get("user_id")==user.discord_user_id:
        if time()-float(cached.get("checked_at",0))<300:
            return cached.get("roles",fallback)
    roles=fallback
    if settings.discord_bot_token and settings.discord_guild_id:
        try:
            catalog=await asyncio.wait_for(discord_guild_roles(settings),timeout=3)
            roles=display_discord_roles(user.discord_role_ids or [],catalog) or fallback
        except Exception:
            pass
    request.session["main_profile_roles"]={"user_id":user.discord_user_id,
                                           "roles":roles,"checked_at":time()}
    return roles


async def crew_roles_for_display(request: Request, discord_id: str) -> dict:
    """Fetch real Crew guild membership, caching it for 180 seconds only for display."""
    empty={"roles":[],"member":False,"status":"unavailable"}
    if not (settings.discord_crew_guild_id and settings.discord_crew_bot_token):
        return {**empty,"status":"not_configured"}
    cache=request.session.get("crew_profile_roles")
    if isinstance(cache,dict) and cache.get("user_id")==str(discord_id):
        if time()-float(cache.get("checked_at",0))<180:
            return {"roles":cache.get("roles",[]),"member":bool(cache.get("member")),"status":"verified"}
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            response=await client.get(
                f"https://discord.com/api/v10/guilds/{settings.discord_crew_guild_id}/members/{discord_id}",
                headers={"Authorization":"Bot "+settings.discord_crew_bot_token})
        if response.status_code==404:
            result={"roles":[],"member":False,"status":"verified"}
        elif response.status_code==200:
            ids=set(map(str,response.json().get("roles",[])))
            details=[{"name":name,"id":role_id,"color":0}
                     for role_id,name in CREW_DISPLAY_NAMES.items() if role_id in ids]
            result={"roles":details,"member":True,"status":"verified"}
        else:
            return {**empty,"status":"unavailable"}
    except (httpx.HTTPError,ValueError):
        return {**empty,"status":"unavailable"}
    request.session["crew_profile_roles"]={"user_id":str(discord_id),"checked_at":time(),
                                            "roles":result["roles"],"member":result["member"]}
    return result


def qualifies_for_tier(user: User, tier: TierConfig) -> bool:
    """Medallion Status is earned from the published MQP threshold."""
    return user.medallion_qualifying_points >= tier.mqp_threshold


def membership_is_one_day_old(user: User, now: datetime | None = None) -> bool:
    joined=user.created_at
    if joined.tzinfo is None: joined=joined.replace(tzinfo=timezone.utc)
    return (now or datetime.now(timezone.utc)) >= joined + timedelta(days=1)


TIER_ORDER = {Tier.MEMBER: 0, Tier.SILVER: 1, Tier.GOLD: 2, Tier.PLATINUM: 3, Tier.DIAMOND: 4}


def is_tier_upgrade(current: Tier, desired: Tier) -> bool:
    """Members may move upward during a status year, but never sideways or down."""
    return TIER_ORDER[desired] > TIER_ORDER[current]


def display_discord_roles(member_role_ids: list[str], catalog: list[dict]) -> list[dict]:
    """Map authoritative member role IDs to display-safe guild role metadata."""
    member_ids=set(member_role_ids or [])
    return [{"id":str(role["id"]),"name":str(role["name"]),"color":int(role.get("color",0))} for role in catalog if str(role["id"]) in member_ids and role.get("name")!="@everyone"]


def assigned(value) -> str: return str(value) if value not in {None,""} else "To Be Assigned"


def confirmation_number() -> str: return "DL"+secrets.token_hex(5).upper()


def validated_roblox_game_url(value:str) -> str:
    """Accept only HTTPS Roblox links; never encode an arbitrary site in a boarding QR."""
    parsed=urlparse(value.strip())
    hostname=(parsed.hostname or "").lower()
    if parsed.scheme!="https" or parsed.username or parsed.password or not (hostname=="roblox.com" or hostname.endswith(".roblox.com")):
        raise ValueError("Enter a valid https://www.roblox.com game or share link")
    return value.strip()


def release_expired_restriction(user:User,db:Session) -> None:
    if user.account_status!=Status.ACTIVE and not user.permanent_ban and user.restricted_until and user.restricted_until<=datetime.now(timezone.utc):
        user.account_status=Status.ACTIVE; user.restricted_until=None; user.restriction_reason=None
        enqueue_member_update(db,user,"Temporary restriction expired",user); db.commit()


async def notify_member(db:Session,user:User,flight:Flight|None,booking:Booking|None,kind:str,content:str,event_key:str):
    """Deliver at most one event notification and always retain its outcome."""
    log=NotificationLog(user_id=user.id,flight_id=flight.id if flight else None,booking_id=booking.id if booking else None,notification_type=kind,event_key=event_key,delivery_status="PENDING",error=None)
    try: db.add(log); db.commit()
    except IntegrityError: db.rollback(); return
    try: await discord_dm(settings,user.discord_user_id,content)
    except Exception as exc: log.delivery_status="FAILED"; log.error=str(exc)[:1000]
    else: log.delivery_status="DELIVERED"
    db.commit()


async def emoji_map() -> dict[str,str]:
    try: return await discord_custom_emojis(settings)
    except Exception: return {}


def em(emojis:dict,name:str,fallback:str) -> str:
    return emojis.get(name.lower(),fallback)


@app.get("/robots.txt", include_in_schema=False)
def robots_txt():
    """Allow public homepage crawling without indexing private member screens."""
    return Response(
        content=(
            "User-agent: *\n"
            "Allow: /\n"
            "Disallow: /admin\n"
            "Disallow: /owner\n"
            "Disallow: /auth/\n"
            "Disallow: /api/\n"
            "Disallow: /login\n"
            "Disallow: /signup\n"
            "Disallow: /signin/\n"
            "Disallow: /dashboard\n"
            "Disallow: /skymiles\n"
            "Disallow: /miles\n"
            "Disallow: /profile\n"
            "Disallow: /trips\n"
            "Disallow: /rewards\n"
            "Disallow: /forms\n"
            f"Sitemap: {PUBLIC_SITE_URL}/sitemap.xml\n"
        ),
        media_type="text/plain",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/sitemap.xml", include_in_schema=False)
def sitemap_xml():
    """Only list the public homepage, never an account or staff route."""
    return Response(
        content=(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            f"  <url><loc>{PUBLIC_SITE_URL}/</loc></url>\n"
            f"  <url><loc>{PUBLIC_SITE_URL}/partnerships</loc></url>\n"
            f"  <url><loc>{PUBLIC_SITE_URL}/experience</loc></url>\n"
            "</urlset>\n"
        ),
        media_type="application/xml",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/health")
def health(): return JSONResponse({"status":"ok"},headers={"Cache-Control":"no-store"})


@app.get("/api/cron/maintenance")
async def serverless_maintenance(request:Request):
    """Run bounded maintenance from Vercel Cron or the always-on Delta bot."""
    if len(settings.cron_secret) < 32:
        raise HTTPException(503,"CRON_SECRET must contain at least 32 characters")
    authorization=request.headers.get("authorization","")
    expected=f"Bearer {settings.cron_secret}"
    if not secrets.compare_digest(authorization,expected):
        raise HTTPException(401,"Invalid maintenance authorization")
    expired=await expire_medallions_once(limit=5)
    reminders=await send_flight_reminders_once(limit=5)
    sheet_sync=await process_outbox_once(settings,limit=5)
    return JSONResponse({"status":"ok","medallions_expired":expired,"reminders_processed":reminders,"sheet_sync":sheet_sync},headers={"Cache-Control":"no-store"})


@app.get("/api/discord-emojis")
async def web_discord_emojis(request:Request,db:Session=Depends(get_db)):
    current_user(request,db)
    try: return JSONResponse(await discord_custom_emoji_assets(settings),headers={"Cache-Control":"private, max-age=300"})
    except Exception: return JSONResponse({})


@app.get("/core-partnerships", response_class=HTMLResponse)
@app.get("/partnerships", response_class=HTMLResponse)
async def core_partnerships(request: Request, db: Session = Depends(get_db)):
    """Public partner spotlight for the Virgin Atlantic Roblox collaboration."""
    user = linked_user_from_session(request, db)
    guest = request.session.get("forms_identity")
    viewer = {"id": user.discord_user_id, "name": user.discord_display_name} if user else guest
    member_main = bool(
        (user and user.discord_verified_at and user.discord_role_ids)
        or (isinstance(guest, dict) and guest.get("main_member"))
        or request.session.get("discord_join_status") in ("joined", "already_member")
    )
    return templates.TemplateResponse("core_partnerships.html", context(
        request, viewer=viewer, profile_user=user, main_discord_member=member_main,
        discord_href="https://discord.com/channels/" + settings.discord_guild_id if member_main and settings.discord_guild_id else settings.discord_invite_url,
        access=permission(user, settings) if user else "MEMBER",
    ))


@app.get("/experience", response_class=HTMLResponse)
async def cabin_experience(request: Request, db: Session = Depends(get_db)):
    """Public, full-photo gallery for our independent Roblox flight community."""
    user = linked_user_from_session(request, db)
    guest = request.session.get("forms_identity")
    viewer = {"id": user.discord_user_id, "name": user.discord_display_name} if user else guest
    member_main = bool(
        (user and user.discord_verified_at and user.discord_role_ids)
        or (isinstance(guest, dict) and guest.get("main_member"))
        or request.session.get("discord_join_status") in ("joined", "already_member")
    )
    return templates.TemplateResponse("cabin_experience.html", context(
        request, viewer=viewer, profile_user=user,
        main_discord_member=member_main,
        discord_href=("https://discord.com/channels/" + settings.discord_guild_id
                      if member_main and settings.discord_guild_id
                      else settings.discord_invite_url),
        access=permission(user, settings) if user else "MEMBER",
    ))


@app.get("/account/panel", response_class=HTMLResponse)
async def account_panel(request: Request, db: Session = Depends(get_db)):
    """Refresh account display on demand without blocking public page loads.

    Resolve assets only through the authenticated Discord ID; display lookups
    do not grant permissions or create a new SkyMiles/Roblox account.
    """
    user = linked_user_from_session(request, db)
    if user:
        user = current_user(request, db)
    guest = request.session.get("forms_identity")
    viewer = {"id": user.discord_user_id, "name": user.discord_display_name} if user else guest
    if (not isinstance(viewer, dict) or not str(viewer.get("id", "")).isdecimal()
            or not 15 <= len(str(viewer.get("id", ""))) <= 22):
        raise HTTPException(401, "Please sign in with Discord")
    discord_id = str(viewer["id"])
    roles = []
    main_status = "unavailable"
    member = None
    try:
        member = await asyncio.wait_for(discord_guild_member(settings, discord_id), timeout=4)
        if member is not None:
            main_status = "verified" if member else "not_member"
            ids = [str(role) for role in member.get("roles", [])]
            roles = main_role_labels(ids)
            try:
                catalog = await asyncio.wait_for(discord_guild_roles(settings), timeout=3)
                roles = display_discord_roles(ids, catalog) or roles
            except (httpx.HTTPError, TimeoutError, ValueError):
                pass
    except (httpx.HTTPError, TimeoutError, ValueError):
        pass
    crew = await crew_roles_for_display(request, discord_id)
    avatar = user.discord_avatar_url if user else viewer.get("avatar")
    if member and member.get("user"):
        viewer = {**viewer, "name": discord_server_name(member["user"], member)}
        raw_user = member["user"]
        if member.get("avatar"):
            avatar = f"https://cdn.discordapp.com/guilds/{settings.discord_guild_id}/users/{discord_id}/avatars/{member['avatar']}.png"
        elif raw_user.get("avatar"):
            avatar = f"https://cdn.discordapp.com/avatars/{discord_id}/{raw_user['avatar']}.png"
    return templates.TemplateResponse("_account_panel.html", context(
        request, viewer=viewer, profile_user=user, profile_main_roles=roles,
        account_name=viewer.get("name", "Delta Member"), account_avatar=avatar,
        main_roles_status=main_status, crew_role_details=crew["roles"],
        crew_member=crew["member"], crew_roles_status=crew["status"],
        access=permission(user, settings) if user else "MEMBER",
    ), headers={"Cache-Control": "private, no-store", "Vary": "Cookie"})


@app.get("/", response_class=HTMLResponse)
@app.get("/home", response_class=HTMLResponse)
async def homepage(request: Request, db: Session = Depends(get_db)):
    user=linked_user_from_session(request,db)
    guest=request.session.get("forms_identity")
    viewer={"id":user.discord_user_id,"name":user.discord_display_name} if user else guest
    member_main=bool((user and user.discord_verified_at and user.discord_role_ids) or
                     (isinstance(guest,dict) and guest.get("main_member")) or
                     request.session.get("discord_join_status") in ("joined","already_member"))
    # Do not hold the public homepage for remote Discord role API calls.
    # Only show a recently verified session snapshot; member/staff endpoints
    # continue making their normal authorization checks independently.
    crew={"roles":[],"member":False,"status":"unavailable"}
    crew_cache=request.session.get("crew_profile_roles")
    if (isinstance(crew_cache,dict) and isinstance(viewer,dict)
            and crew_cache.get("user_id")==str(viewer.get("id"))
            and time()-float(crew_cache.get("checked_at",0) or 0)<180):
        crew={"roles":crew_cache.get("roles",[]),
              "member":bool(crew_cache.get("member")),"status":"verified"}
    main_roles=main_role_labels(user.discord_role_ids) if user else []
    return templates.TemplateResponse("homepage.html", context(
        request,viewer=viewer,profile_user=user,profile_main_roles=main_roles,
        crew_role_details=crew["roles"],crew_member=crew["member"],crew_roles_status=crew["status"],
        main_discord_member=member_main,
        discord_href="https://discord.com/channels/"+settings.discord_guild_id if member_main and settings.discord_guild_id else settings.discord_invite_url,
        auth=permission(user,settings) if user else "MEMBER",
        featured_news=published_articles(db, limit=1)
    ))



def safe_login_target(target: str | None, default: str = "/dashboard") -> str:
    """Return an internal destination only; never redirect OAuth users off-site."""
    if not isinstance(target, str) or not target.startswith("/") or target.startswith("//") or (
        "\\" in target or any(ord(char) < 32 for char in target) or len(target) > 300
    ):
        return default
    parsed = urlparse(target)
    if parsed.scheme or parsed.netloc or parsed.fragment or parsed.path in ("/login", "/signup", "/signin/success"):
        return default
    return target


@app.get("/login", response_class=HTMLResponse)
def login(request: Request, next: str = "/dashboard", mode: str = "login",
          intent: str = "", db: Session=Depends(get_db)):
    target = safe_login_target(next)
    if target.startswith("/forms"):
        target = "/dashboard"
    user = linked_user_from_session(request, db)
    if user and user.account_status == Status.ACTIVE:
        # Preserve the session while replaying the welcome screen and audio.
        return queue_signin_success(
            request, display_name=user.discord_display_name or user.roblox_display_name or "Member",
            destination=target, kind="already", join_status="already_member",
        )
    return templates.TemplateResponse("login.html", context(
        request, login_next=target,
        login_mode="signup" if mode == "signup" else "login",
        login_intent="community" if intent == "community" else "skymiles",
        discord_login_href="/auth/discord/community?next=" + quote(target, safe="") if intent == "community" else "/auth/discord/login?next=" + quote(target, safe=""),
        signup_href=("/join" if target == "/welcome" else "/auth/discord/community?next=" + quote(target, safe="")) if intent == "community" else "/auth/roblox?next=" + quote(target, safe=""),
        discord_connected=bool(request.session.get("forms_identity") or request.query_params.get("discord_connected")),
        community_join_unconfirmed=bool(intent == "community" and request.query_params.get("join") == "unconfirmed"),
    ))


@app.get("/signup")
def signup(request: Request, next: str = "/welcome"):
    """Use the existing polished login/sign-up UI for general Discord community enrollment."""
    target = safe_login_target(next, "/welcome")
    warning = "&join=unconfirmed" if request.query_params.get("join") == "unconfirmed" else ""
    return RedirectResponse(
        "/login?mode=signup&intent=community&next=" + quote(target, safe="") + warning, 303
    )


@app.get("/auth/roblox")
@limiter.limit("10/minute")
def start_roblox(request: Request, next: str = "/dashboard", db: Session = Depends(get_db)):
    target = safe_login_target(next)
    user = linked_user_from_session(request, db)
    if user and user.account_status == Status.ACTIVE:
        return queue_signin_success(
            request, display_name=user.discord_display_name or user.roblox_display_name or "Member",
            destination=target, kind="already", join_status="already_member",
        )
    if not settings.roblox_client_id or not settings.roblox_group_id: raise HTTPException(503, "Roblox OAuth is not configured")
    request.session["login_return"] = target
    state, challenge = oauth_values(request, "roblox")
    return RedirectResponse(roblox_authorize(settings, state, challenge))


@app.get("/auth/roblox/callback")
@limiter.limit("10/minute")
async def roblox_callback(request: Request, code: str, state: str, db: Session=Depends(get_db)):
    verifier = consume_oauth(request, "roblox", state)
    login_return = safe_login_target(request.session.get("login_return"))
    try: identity = await roblox_identity(settings, code, verifier)
    except Exception: return RedirectResponse("/error?kind=roblox", 303)
    if not identity["membership"]:
        request.session.clear(); return templates.TemplateResponse("restricted.html", context(request, kind="roblox"), status_code=403)
    role = identity["membership"]["role"]
    request.session["pending_roblox"] = {**identity, "membership":True, "role":role.get("name"), "rank":int(role.get("rank",0))}
    existing = db.scalar(select(User).where(User.roblox_user_id == identity["id"]))
    if existing:
        release_expired_restriction(existing,db)
        existing.roblox_username, existing.roblox_display_name, existing.roblox_avatar_url = identity["username"], identity["display_name"], identity["avatar"]
        existing.roblox_group_role, existing.roblox_group_rank = role.get("name"), int(role.get("rank",0)); db.commit()
        request.session["link_user_id"] = existing.id
        if existing.discord_verified_at and existing.account_status == Status.ACTIVE:
            request.session.clear(); request.session["user_id"]=existing.id; request.session["authorization"]=permission(existing,settings); request.session["theme"]=existing.theme_preference
            return queue_signin_success(
                request, display_name=existing.discord_display_name or existing.roblox_display_name or "Member",
                destination=login_return, kind="skymiles", join_status="already_member",
            )
    return RedirectResponse("/connect-discord", 303)


@app.get("/connect-discord", response_class=HTMLResponse)
def connect_discord(request: Request):
    pending = request.session.get("pending_roblox")
    if not pending: return RedirectResponse("/",303)
    return templates.TemplateResponse("connect.html", context(request, roblox=pending))


@app.get("/auth/discord")
@limiter.limit("10/minute")
def start_discord(request: Request):
    if not request.session.get("pending_roblox"): raise HTTPException(401, "Verify Roblox first")
    state, challenge = oauth_values(request, "discord")
    return RedirectResponse(discord_authorize(settings, state, challenge))


@app.get("/join")
def join_discord(request: Request):
    """Discord OAuth consent -> approved main-server join -> welcome page."""
    if not (settings.discord_client_id and settings.discord_client_secret and settings.discord_bot_token and settings.discord_guild_id):
        # Never leave visitors on a blank OAuth 503 screen.
        return RedirectResponse(settings.discord_invite_url, 303)
    return RedirectResponse("/auth/discord/community", 303)


@app.get("/auth/discord/community")
@limiter.limit("10/minute")
def start_discord_community_join(request: Request, next: str = "/welcome"):
    """General community Discord OAuth; preserve only approved internal return routes."""
    if not (settings.discord_client_id and settings.discord_client_secret and settings.discord_bot_token and settings.discord_guild_id):
        return RedirectResponse(settings.discord_invite_url, 303)
    request.session["community_login_return"] = next if next in ("/welcome", "/flights") else "/welcome"
    request.session["discord_community_join"] = True
    state, challenge = oauth_values(request, "discord")
    return RedirectResponse(discord_authorize(settings, state, challenge))


@app.get("/welcome", response_class=HTMLResponse)
def welcome_discord(request: Request, db: Session=Depends(get_db)):
    """Only report main-server membership when Discord actually confirmed it."""
    member=linked_user_from_session(request,db)
    guest = request.session.get("forms_identity")
    if not guest and not request.session.get("user_id"):
        return RedirectResponse("/join", 303)
    join_status = request.session.get("discord_join_status", "not_confirmed")
    if join_status == "joined":
        title, message = "Welcome to Delta Air Lines!", "Discord confirmed your server join. Complete any required server verification to access restricted roles and forms."
    elif join_status == "already_member":
        title, message = "Welcome Back!", "You're already a member of our Delta Air Lines Discord community."
    else:
        title, message = "Discord Authorization Complete", "Your server membership could not be confirmed. Open Discord using the invite below and finish joining before completing forms."
    viewer = {"name":member.discord_display_name} if member else ({"name": guest.get("name", "Member")} if isinstance(guest, dict) else None)
    return templates.TemplateResponse("welcome.html", {
        "request": request, "viewer": viewer, "title": title, "message": message,
        "joined": join_status in {"joined", "already_member"},
        "settings": settings
    })


@app.get("/auth/discord/forms")
@limiter.limit("10/minute")
def start_discord_forms_login(request: Request, next: str = "/forms", force: bool=False, db: Session=Depends(get_db)):
    if not settings.discord_client_id or not settings.discord_bot_token: raise HTTPException(503, "Discord OAuth is not configured")
    target=next if next.startswith("/") and not next.startswith("//") and not next.startswith("/\\") and "\\" not in next and not any(c in next for c in ("\r","\n")) else "/forms"
    if not force:
        linked=linked_user_from_session(request,db)
        if linked and linked.account_status==Status.ACTIVE:
            return RedirectResponse(target,303)
        if request.session.get("forms_identity"):
            if target.startswith(("/dashboard","/miles","/trips","/rewards","/settings")):
                return RedirectResponse("/login?discord_connected=1",303)
            return RedirectResponse(target,303)
    request.session["discord_login_for_forms"]=True
    request.session["forms_login_return"]=target[:300]
    state, challenge=oauth_values(request,"discord")
    return RedirectResponse(discord_authorize(settings,state,challenge))


@app.get("/auth/discord/login")
@limiter.limit("10/minute")
def start_discord_login(request: Request, next: str = "/dashboard", db: Session=Depends(get_db)):
    target=safe_login_target(next)
    user=linked_user_from_session(request,db)
    if user and user.account_status==Status.ACTIVE:
        return queue_signin_success(
            request, display_name=user.discord_display_name or user.roblox_display_name or "Member",
            destination=target, kind="already", join_status="already_member",
        )
    if not settings.discord_client_id or not settings.discord_guild_id: raise HTTPException(503,"Discord OAuth is not configured")
    request.session["login_return"]=target
    request.session["discord_login_only"]=True
    state, challenge = oauth_values(request, "discord")
    return RedirectResponse(discord_authorize(settings, state, challenge))


def queue_signin_success(request: Request, *, display_name: str, destination: str,
                         kind: str, join_status: str = "not_confirmed") -> RedirectResponse:
    """One-shot confirmation following a validated OAuth callback."""
    request.session["signin_celebration"]={
        "name":display_name[:100], "destination":destination,
        "kind":kind, "join_status":join_status,
        "event_id":secrets.token_urlsafe(12)
    }
    request.scope["rotate_session"]=True
    return RedirectResponse("/signin/success",303)


@app.get("/signin/success", response_class=HTMLResponse)
def signin_success(request: Request, db: Session=Depends(get_db)):
    event=request.session.get("signin_celebration")
    user=linked_user_from_session(request,db)
    guest=request.session.get("forms_identity")
    if not event:
        return RedirectResponse("/dashboard" if user else "/forms" if guest else "/",303)
    if not user and not isinstance(guest,dict):
        return RedirectResponse("/",303)
    destination=str(event.get("destination") or "/forms")
    if not destination.startswith("/") or destination.startswith("//") or destination.startswith("/\\"):
        destination="/dashboard" if user else "/forms"
    viewer={"name":user.discord_display_name,"id":user.discord_user_id} if user else guest
    return templates.TemplateResponse("signin_success.html",context(
        request,viewer=viewer,event=event,destination=destination,
        display_name=event.get("name") or (viewer or {}).get("name","Member"),
        has_skymiles=bool(user), profile_user=user,
        auth=permission(user,settings) if user else "MEMBER",
    ),headers={"Cache-Control":"private, no-store"})


@app.get("/signin/finish")
def finish_signin_celebration(request: Request):
    """Continue to the original protected destination after OAuth completes."""
    event = request.session.pop("signin_celebration", None) or {}
    # New Discord-only visitors return to the SkyMiles enrollment screen,
    # not to member-only pages that would cause another login redirect.
    if event.get("kind") == "discord":
        destination = str(event.get("destination", ""))
        if not destination.startswith("/login?") or "\\" in destination or len(destination) > 300:
            destination = "/login?mode=signup"
    else:
        destination = safe_login_target(event.get("destination"), "/dashboard")
    if not request.session.get("user_id") and not request.session.get("forms_identity"):
        return RedirectResponse("/login?next=" + quote(destination, safe=""), 303)
    return RedirectResponse(destination, 303)


def next_number(db):
    last = db.scalar(select(User.skymiles_number).order_by(User.id.desc()).limit(1))
    return f"SM-{(int(last.split('-')[1]) + 1 if last else 1):08d}"


@app.get("/auth/discord/callback")
@limiter.limit("10/minute")
async def discord_callback(request: Request, code: str, state: str, db: Session=Depends(get_db)):
    pending = request.session.get("pending_roblox")
    login_return = safe_login_target(request.session.get("login_return"))
    direct_login = bool(request.session.pop("discord_login_only",False))
    forms_login = bool(request.session.pop("discord_login_for_forms",False))
    community_login = bool(request.session.pop("discord_community_join",False))
    if not pending and not direct_login and not forms_login and not community_login:
        raise HTTPException(401, "Verification session expired")
    verifier = consume_oauth(request, "discord", state)
    try: identity = await discord_identity(settings, code, verifier)
    except Exception: return RedirectResponse("/error?kind=discord",303)
    if community_login:
        community_return = request.session.pop("community_login_return", "/welcome")
        if community_return not in ("/welcome", "/flights"):
            community_return = "/welcome"
        join_status = identity.get("join_status", "not_confirmed")
        if join_status not in ("joined", "already_member"):
            request.session.clear()
            return RedirectResponse("/signup?join=unconfirmed", 303)
        # Discord identity is verified, and Discord confirmed this main-guild
        # membership. Community registration requires no role eligibility.
        existing = db.scalar(select(User).where(User.discord_user_id == identity["id"]))
        linked = bool(
            existing and existing.account_status == Status.ACTIVE
            and not existing.permanent_ban
            and (not existing.restricted_until or existing.restricted_until <= datetime.now(timezone.utc))
        )
        request.session.clear()
        if linked:
            request.session["user_id"] = existing.id
            request.session["authorization"] = permission(existing, settings)
            request.session["theme"] = existing.theme_preference
        else:
            request.session["forms_identity"] = {
                "id": identity["id"], "name": identity["display_name"][:100],
                "main_member": True,
            }
        request.session["discord_join_status"] = join_status
        return queue_signin_success(
            request, display_name=identity["display_name"],
            destination=community_return, kind="community", join_status=join_status,
        )
    if forms_login:
        roles=await memberships(identity["id"])
        # Newly added Discord members can briefly be absent from guild role
        # lookups due to membership propagation. Retry once, still fail closed.
        if not roles and identity.get("join_status") == "joined":
            await asyncio.sleep(0.4)
            roles=await memberships(identity["id"])
        if not roles:
            request.session.clear()
            return templates.TemplateResponse("restricted.html", context(request, kind="forms"), status_code=403)
        target=request.session.pop("forms_login_return","/forms")
        sky_user=db.scalar(select(User).where(User.discord_user_id==identity["id"]))
        account_linked=bool(sky_user and sky_user.account_status==Status.ACTIVE
                            and not sky_user.permanent_ban
                            and (not sky_user.restricted_until or sky_user.restricted_until<=datetime.now(timezone.utc))
                            and "airlines" in roles)
        if account_linked:
            sky_user.discord_username=identity["username"]
            sky_user.discord_display_name=identity["display_name"]
            sky_user.discord_avatar_url=identity["avatar"]
            sky_user.discord_role_ids=list(roles["airlines"])
            sky_user.discord_verified_at=datetime.now(timezone.utc)
            db.commit()
        request.session.clear()
        if account_linked:
            request.session["user_id"]=sky_user.id
            request.session["authorization"]=permission(sky_user,settings)
            request.session["theme"]=sky_user.theme_preference
        else:
            request.session["forms_identity"]={"id":identity["id"],"name":identity["display_name"][:100],
                                               "main_member":"airlines" in roles}
        request.session["discord_join_status"]=identity.get("join_status", "not_confirmed")
        return queue_signin_success(
            request,display_name=identity["display_name"],
            destination=target,kind="community" if target == "/welcome" else "skymiles" if account_linked else "forms",
            join_status=identity.get("join_status","not_confirmed")
        )
    if not identity["member"]: return templates.TemplateResponse("restricted.html", context(request, kind="discord"), status_code=403)
    if direct_login:
        user=db.scalar(select(User).where(User.discord_user_id==identity["id"]))
        if not user:
            # Discord sign-in is valid, but SkyMiles enrollment still requires
            # Roblox verification. Keep the Discord identity; do not create an
            # unverified or duplicate SkyMiles record.
            request.session.clear()
            request.session["forms_identity"]={"id":identity["id"],"name":identity["display_name"][:100]}
            request.session["discord_join_status"]=identity.get("join_status","not_confirmed")
            return queue_signin_success(
                request,display_name=identity["display_name"],
                destination="/login?discord_connected=1&mode=signup&next=" + quote(login_return, safe=""),kind="discord",
                join_status=identity.get("join_status","not_confirmed")
            )
        release_expired_restriction(user,db)
        if user.account_status != Status.ACTIVE: raise HTTPException(403,"Account suspended")
        user.discord_username=identity["username"]; user.discord_display_name=identity["display_name"]; user.discord_avatar_url=identity["avatar"]; user.discord_role_ids=identity["member"].get("roles",[]); user.discord_verified_at=datetime.now(timezone.utc)
        try: user.discord_role_ids=await discord_sync_skymiles_roles(settings,user.discord_user_id,user.tier.name if user.tier!=Tier.MEMBER else None)
        except Exception: pass
        db.commit()
        request.session.clear(); request.session["user_id"]=user.id; request.session["authorization"]=permission(user,settings); request.session["theme"]=user.theme_preference
        request.session["discord_join_status"]=identity.get("join_status","not_confirmed")
        return queue_signin_success(request,display_name=user.discord_display_name,
                                    destination=login_return,kind="skymiles",
                                    join_status=identity.get("join_status","not_confirmed"))
    existing_roblox = db.scalar(select(User).where(User.roblox_user_id == pending["id"]))
    existing_discord = db.scalar(select(User).where(User.discord_user_id == identity["id"]))
    if existing_discord and (not existing_roblox or existing_discord.id != existing_roblox.id): return templates.TemplateResponse("error.html", context(request, title="Account Already Linked", message="That Discord account is already linked to another SkyMiles membership."), status_code=409)
    user = existing_roblox
    created_new = user is None
    if user:
        user.discord_user_id=identity["id"]; user.discord_username=identity["username"]; user.discord_display_name=identity["display_name"]; user.discord_avatar_url=identity["avatar"]; user.discord_role_ids=identity["member"].get("roles",[]); user.discord_verified_at=datetime.now(timezone.utc)
    else:
        user=User(roblox_user_id=pending["id"],roblox_username=pending["username"],roblox_display_name=pending["display_name"],roblox_avatar_url=pending["avatar"],roblox_group_role=pending["role"],roblox_group_rank=pending["rank"],discord_user_id=identity["id"],discord_username=identity["username"],discord_display_name=identity["display_name"],discord_avatar_url=identity["avatar"],discord_role_ids=identity["member"].get("roles",[]),skymiles_number=next_number(db),miles_balance=settings.welcome_bonus_miles,lifetime_miles=max(0,settings.welcome_bonus_miles))
        db.add(user)
        db.flush()
        enqueue_registration(db,user)
        if settings.welcome_bonus_miles:
            add_transaction(db,user,type="WELCOME_BONUS",description="SkyMiles welcome bonus",reference="WEBSITE-REGISTRATION",miles_change=settings.welcome_bonus_miles,balance_before=0,balance_after=settings.welcome_bonus_miles)
    try: db.commit()
    except IntegrityError: db.rollback(); raise HTTPException(409,"Account link conflict")
    db.refresh(user)
    try:
        user.discord_role_ids=await discord_sync_skymiles_roles(settings,user.discord_user_id,user.tier.name if user.tier!=Tier.MEMBER else None); db.commit()
    except Exception: pass  # Account creation must survive a temporary Discord role outage.
    if created_new:
        # New registration only; never re-DM a returning member.
        # Closed DMs or Discord downtime must not block successful enrollment.
        try:
            await discord_dm(settings, user.discord_user_id, SKYMILES_WELCOME_MESSAGE)
        except Exception:
            pass
    request.session.clear(); request.session["user_id"]=user.id; request.session["authorization"]=permission(user,settings); request.session["theme"]=user.theme_preference
    request.session["discord_join_status"]=identity.get("join_status","not_confirmed")
    return queue_signin_success(request,display_name=user.discord_display_name,
                                destination=login_return + ("&tutorial=1" if "?" in login_return else "?tutorial=1") if created_new and login_return == "/dashboard" else login_return,
                                kind="signup" if created_new else "skymiles",join_status=identity.get("join_status","not_confirmed"))


async def refresh_discord_authorization(user: User, db: Session) -> str:
    if settings.discord_bot_token:
        roles=None
        try:
            tier_name=user.tier.name if user.tier!=Tier.MEMBER else None
            member=await discord_guild_member(settings,user.discord_user_id)
            roles=[str(role_id) for role_id in member.get("roles",[])] if member is not None else None
            if roles is None: raise RuntimeError("Discord roles could not be read")
            if member.get("user"):
                user.discord_display_name=discord_server_name(member["user"],member)
            guild_avatar=member.get("avatar")
            if guild_avatar:
                user.discord_avatar_url=f"https://cdn.discordapp.com/guilds/{settings.discord_guild_id}/users/{user.discord_user_id}/avatars/{guild_avatar}.png"
            actual=set(roles); expected=expected_skymiles_role_ids(settings,tier_name); managed={settings.discord_member_role_id,*settings.medallion_role_ids.values()}-{""}
            user.discord_role_ids=roles if expected.issubset(actual) and not actual & (managed-expected) else await discord_sync_skymiles_roles(settings,user.discord_user_id,tier_name)
            user._discord_sync_state="synced"; db.commit()
        except Exception:
            if roles is not None:
                user.discord_role_ids=roles; db.commit()  # Discord answered authoritatively even if managed-role repair failed.
            user._discord_sync_state="error"  # Retain cache only when Discord itself is unreachable.
    else: user._discord_sync_state="unavailable"
    try:
        catalog=await discord_guild_roles(settings)
        member_role_ids=set(user.discord_role_ids or [])
        user._discord_role_details=display_discord_roles(list(member_role_ids),catalog)
    except Exception: user._discord_role_details=[]
    return permission(user,settings)


async def member_page(request: Request, template: str, db: Session):
    user=current_user(request,db)
    last_sync=float(request.session.get("discord_sync_checked_at",0) or 0)
    if time()-last_sync<30:
        user._discord_sync_state="synced"
        try: user._discord_role_details=display_discord_roles(user.discord_role_ids or [],await discord_guild_roles(settings))
        except Exception: user._discord_role_details=[]
        auth=permission(user,settings)
    else:
        auth=await refresh_discord_authorization(user,db); request.session["discord_sync_checked_at"]=time()
    if getattr(user,"_discord_role_details",None):
        request.session["main_profile_roles"]={"user_id":user.discord_user_id,
            "roles":user._discord_role_details,"checked_at":time()}
    await crew_roles_for_display(request,user.discord_user_id)
    transactions=db.scalars(select(Transaction).where(Transaction.user_id==user.id).order_by(Transaction.created_at.desc()).limit(20)).all() if template in {"dashboard.html","activity.html"} else []
    rewards=db.scalars(select(Reward).where(Reward.active.is_(True))).all() if template=="rewards.html" else []
    tiers=db.scalars(select(TierConfig).order_by(TierConfig.mqp_threshold)).all() if template=="miles.html" else []
    return templates.TemplateResponse(template, context(request,user=user,transactions=transactions,rewards=rewards,tiers=tiers,auth=auth,amex_card=dashboard_card(db,user) if template=="dashboard.html" else None))


@app.get("/dashboard", response_class=HTMLResponse)
@app.get("/skymiles", response_class=HTMLResponse)
async def dashboard(request:Request,db:Session=Depends(get_db)): return await member_page(request,"dashboard.html",db)
@app.get("/miles", response_class=HTMLResponse)
async def miles(request:Request,db:Session=Depends(get_db)): return await member_page(request,"miles.html",db)
@app.get("/activity", response_class=HTMLResponse)
async def activity(request:Request,db:Session=Depends(get_db)): return await member_page(request,"activity.html",db)
@app.get("/rewards", response_class=HTMLResponse)
async def rewards(request:Request,db:Session=Depends(get_db)): return await member_page(request,"rewards.html",db)
@app.get("/profile", response_class=HTMLResponse)
async def profile(request:Request,db:Session=Depends(get_db)): return await member_page(request,"profile.html",db)


@app.post("/tutorial/complete")
@limiter.limit("10/minute")
def tutorial_complete(request:Request,csrf:str=Form(...),db:Session=Depends(get_db)):
    check_csrf(request,csrf); user=current_user(request,db)
    user.tutorial_completed_at=datetime.now(timezone.utc); db.commit()
    return RedirectResponse("/dashboard",303)


@app.get("/trips",response_class=HTMLResponse)
async def my_trips(request:Request,db:Session=Depends(get_db)):
    user=current_user(request,db); auth=await refresh_discord_authorization(user,db)
    trips=db.execute(select(Booking,Flight).join(Flight,Booking.flight_id==Flight.id).where(Booking.user_id==user.id).order_by(Flight.starts_at.desc())).all()
    return templates.TemplateResponse("trips.html",context(request,user=user,trips=trips,auth=auth,now=datetime.now(timezone.utc)))


@app.get("/trips/{confirmation}",response_class=HTMLResponse)
async def trip_detail(request:Request,confirmation:str,db:Session=Depends(get_db)):
    user=current_user(request,db); auth=await refresh_discord_authorization(user,db)
    row=db.execute(select(Booking,Flight).join(Flight,Booking.flight_id==Flight.id).where(Booking.user_id==user.id,Booking.confirmation_number==confirmation)).first()
    if not row: raise HTTPException(404,"Trip not found")
    booking,flight=row; refund_until=booking.created_at+timedelta(hours=24); refund_eligible=datetime.now(timezone.utc)<=refund_until and booking.status=="CONFIRMED"
    catalog={item["id"]:item for item in eligible_amenities(user)}
    boarding_time=flight.starts_at-timedelta(minutes=30)
    zone={"Delta One":"1","First Class":"2","Delta Comfort":"3","Delta Main":"5"}.get(booking.cabin,"To Be Assigned")
    return templates.TemplateResponse("trip_detail.html",context(request,user=user,booking=booking,flight=flight,refund_until=refund_until,refund_eligible=refund_eligible,amenity_catalog=catalog,boarding_time=boarding_time,zone=zone,auth=auth))


@app.get("/trips/{confirmation}/qr.svg")
async def trip_game_qr(request:Request,confirmation:str,db:Session=Depends(get_db)):
    """Generate a private booking QR that resolves only to the staff-approved Roblox URL."""
    user=current_user(request,db)
    row=db.execute(select(Booking,Flight).join(Flight,Booking.flight_id==Flight.id).where(Booking.user_id==user.id,Booking.confirmation_number==confirmation)).first()
    if not row: raise HTTPException(404,"Trip not found")
    _,flight=row
    if not flight.roblox_game_url: raise HTTPException(404,"The Roblox game link has not been assigned")
    try:
        import qrcode
        import qrcode.image.svg
        image=qrcode.make(flight.roblox_game_url,image_factory=qrcode.image.svg.SvgPathImage,box_size=8,border=3)
        output=io.BytesIO(); image.save(output)
    except Exception as exc: raise HTTPException(503,"The boarding QR code is temporarily unavailable") from exc
    return Response(output.getvalue(),media_type="image/svg+xml",headers={"Cache-Control":"private, max-age=300","Content-Disposition":f'inline; filename="{confirmation}-boarding-qr.svg"'})


@app.get("/settings", response_class=HTMLResponse)
async def account_settings(request:Request,db:Session=Depends(get_db)):
    user=current_user(request,db)
    auth=await refresh_discord_authorization(user,db)
    return templates.TemplateResponse("settings.html",context(request,user=user,theme=request.session.get("theme","light"),auth=auth))


@app.post("/settings/theme")
def update_theme(request:Request,theme:str=Form(...),csrf:str=Form(...),db:Session=Depends(get_db)):
    check_csrf(request,csrf); user=current_user(request,db)
    if theme not in {"light","dark","system"}: raise HTTPException(422,"Invalid theme")
    request.session["theme"]=theme; user.theme_preference=theme; db.commit()
    return RedirectResponse("/settings?theme_saved=1",303)


def ensure_anonymous_feedback_table(db: Session):
    # Serialize the additive first-use migration on PostgreSQL.
    from sqlalchemy import inspect, text
    connection = db.connection()
    if inspect(connection).has_table("anonymous_feedback"):
        return
    if connection.dialect.name == "postgresql":
        connection.execute(text("SELECT pg_advisory_xact_lock(784260193)"))
    AnonymousFeedback.__table__.create(bind=connection, checkfirst=True)


@app.post("/feedback")
@limiter.limit("3/day")
def submit_feedback(request:Request,website_rating:int=Form(...),community_rating:int=Form(...),message:str=Form(""),csrf:str=Form(...),db:Session=Depends(get_db)):
    check_csrf(request,csrf)
    if website_rating not in range(1,6) or community_rating not in range(1,6): raise HTTPException(422,"Ratings must be between 1 and 5 stars")
    clean=message.strip()
    if len(clean)>1500: raise HTTPException(422,"Feedback must not exceed 1,500 characters")
    # No account ID, session ID or IP address is stored with the response.
    ensure_anonymous_feedback_table(db)
    db.add(AnonymousFeedback(website_rating=website_rating,community_rating=community_rating,message=clean))
    db.commit()
    if "application/json" in request.headers.get("accept",""):
        return JSONResponse({"ok":True})
    return RedirectResponse("/home?feedback_received=1",303)


@app.post("/settings/quit")
@limiter.limit("2/hour")
async def quit_skymiles(request:Request,confirmation:str=Form(...),csrf:str=Form(...),db:Session=Depends(get_db)):
    check_csrf(request,csrf); user=current_user(request,db)
    if confirmation.strip().upper() != "QUIT": raise HTTPException(422,"Type QUIT to confirm")
    old_balance=user.miles_balance; old_tier=user.tier.value
    if old_balance:
        add_transaction(db,user,type="MEMBERSHIP_ENDED",description="SkyMiles forfeited when membership ended",reference="MEMBERSHIP-QUIT",miles_change=-old_balance,balance_before=old_balance,balance_after=0,actor=user)
    user.miles_balance=0; user.lifetime_miles=0; user.medallion_qualifying_points=0; user.segments_flown=0
    user.tier=Tier.MEMBER; user.medallion_expires_at=None; user.account_status=Status.DISABLED
    enqueue_member_update(db,user,"Member voluntarily left SkyMiles",user)
    db.add(AuditLog(staff_user_id=user.id,target_user_id=user.id,action="MEMBERSHIP_ENDED",old_value={"status":"ACTIVE","tier":old_tier,"miles_balance":old_balance},new_value={"status":"DISABLED","tier":Tier.MEMBER.value,"miles_balance":0},reason="Member voluntarily left the SkyMiles program",security_metadata={"ip":request.client.host if request.client else None,"self_service":True}))
    try:
        if not await discord_remove_skymiles_roles(settings,user.discord_user_id): raise HTTPException(503,"Discord role synchronization is not configured")
    except HTTPException: db.rollback(); raise
    except Exception as exc: db.rollback(); raise HTTPException(502,"Could not remove the Discord roles; your membership was not changed") from exc
    db.commit()
    request.session.clear()
    response=RedirectResponse("/?membership_ended=1",303); response.delete_cookie("skymiles_session"); return response


@app.get("/medallions/{tier_name}", response_class=HTMLResponse)
async def medallion_detail(request:Request,tier_name:str,db:Session=Depends(get_db)):
    user=current_user(request,db)
    auth=await refresh_discord_authorization(user,db)
    try: desired=Tier[tier_name.upper()]
    except KeyError: raise HTTPException(404,"Medallion tier not found")
    if desired == Tier.MEMBER: raise HTTPException(404,"Medallion tier not found")
    tier=db.scalar(select(TierConfig).where(TierConfig.tier==desired))
    if not tier: raise HTTPException(404,"Medallion tier not found")
    qualifies=qualifies_for_tier(user,tier)
    return templates.TemplateResponse("medallion_detail.html",context(request,user=user,tier=tier,qualifies=qualifies,one_day_eligible=membership_is_one_day_old(user),can_upgrade=is_tier_upgrade(user.tier,desired),auth=auth))


def eligible_amenities(user: User) -> list[dict]:
    amenities = [{"id":"wifi","name":"Wi-Fi","emoji":"WiFi","description":"Connectivity when offered on the assigned aircraft."},{"id":"personal_screen","name":"Personal Entertainment Screen","emoji":"PersonalScreen","description":"Seatback entertainment when available."},{"id":"in_seat_power","name":"In-Seat Power","emoji":"InSeatPower","description":"Power at the assigned seat."},{"id":"usb_power","name":"USB Power","emoji":"USBPower","description":"USB charging at the assigned seat."},{"id":"snacks","name":"Snacks","emoji":"Snacks","description":"Complimentary roleplay snack service."}]
    if user.tier in {Tier.GOLD, Tier.PLATINUM, Tier.DIAMOND}: amenities += [{"id":"satellite_tv","name":"Satellite TV","emoji":"Satelite","description":"Live television when available."},{"id":"meal","name":"Meal","emoji":"food","description":"Meal service for this itinerary."}]
    if user.tier in {Tier.PLATINUM, Tier.DIAMOND}: amenities.append({"id":"lie_flat_bed","name":"Lie-Flat Bed","emoji":"Bed","description":"Lie-flat seating when assigned."})
    return amenities


def next_medallion_expiration(now: datetime | None = None) -> datetime:
    """Return next January 1 at midnight Eastern, stored as UTC."""
    eastern = ZoneInfo("America/New_York")
    current = (now or datetime.now(timezone.utc)).astimezone(eastern)
    return datetime(current.year + 1, 1, 1, 0, 0, tzinfo=eastern).astimezone(timezone.utc)


async def expire_medallions_once(limit:int|None=None) -> int:
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        query=select(User).where(User.tier != Tier.MEMBER, User.medallion_expires_at.is_not(None), User.medallion_expires_at <= now).order_by(User.medallion_expires_at)
        if limit is not None: query=query.limit(limit)
        expired = db.scalars(query).all()
        for user in expired:
            old_tier = user.tier.value
            user.tier = Tier.MEMBER
            user.medallion_expires_at = None
            db.add(AuditLog(staff_user_id=user.id,target_user_id=user.id,action="MEDALLION_EXPIRED",old_value={"tier":old_tier},new_value={"tier":Tier.MEMBER.value},reason="Annual Medallion term ended at midnight Eastern on January 1",security_metadata={"automatic":True}))
            enqueue_member_update(db,user,"Medallion status expired",user)
        db.commit()
        identities = [(user.discord_user_id, user.id) for user in expired]
    for discord_user_id, _ in identities:
        try: await discord_set_medallion_roles(settings, discord_user_id, None)
        except Exception: pass
    return len(identities)


async def medallion_expiration_worker():
    while True:
        await asyncio.sleep(3600)
        await expire_medallions_once()


async def sheet_sync_worker():
    """Drain the durable outbox without delaying or rolling back web writes."""
    while True:
        try:
            await process_outbox_once(settings)
        except Exception:
            # Individual delivery errors are recorded on each outbox row.  This
            # catch keeps an unexpected worker error from stopping later retries.
            pass
        await asyncio.sleep(max(5, settings.sheet_sync_interval_seconds))


async def send_flight_reminders_once(limit:int=100) -> int:
    """Send one idempotent reminder batch; safe for a scheduled invocation."""
    now=datetime.now(timezone.utc)
    with SessionLocal() as db:
        rows=db.execute(select(Booking,Flight,User).join(Flight,Booking.flight_id==Flight.id).join(User,Booking.user_id==User.id).outerjoin(NotificationLog,and_(NotificationLog.booking_id==Booking.id,NotificationLog.notification_type=="FLIGHT_REMINDER")).where(Booking.status=="CONFIRMED",Flight.status.in_([FlightStatus.SCHEDULED,FlightStatus.DELAYED]),Flight.starts_at>now,Flight.starts_at<=now+timedelta(hours=24),NotificationLog.id.is_(None)).order_by(Flight.starts_at).limit(limit)).all()
        emojis=await emoji_map()
        for booking,flight,user in rows:
            content=f"{em(emojis,'Timer','⏱️')} Delta Air Lines | Flight Reminder\n\nYour upcoming flight is approaching.\n\n{em(emojis,'Plane','✈️')} Flight: Delta {flight.flight_number}\n{em(emojis,'Maps','🗺️')} Route: {flight.departure_airport} → {flight.destination_airport}\n{em(emojis,'Schedule','📅')} Departure: {flight.starts_at.strftime('%b %d, %Y at %H:%M UTC')}\n{em(emojis,'Parking','🅿️')} Gate: {assigned(flight.gate)}\n{em(emojis,'Nametag','🏷️')} Seat: {assigned(booking.seat)}\n{em(emojis,{'Delta Main':'DeltaMain','Delta Comfort':'Comfort','First Class':'FirstClass','Delta One':'DeltaOne'}.get(booking.cabin,'DeltaMain'),'💺')} Cabin: {assigned(booking.cabin)}\n\nPlease be ready before the scheduled departure time.\n\n{em(emojis,'WingPinLogo','🔺')} Keep Climbing, Delta Air Lines."
            await notify_member(db,user,flight,booking,"FLIGHT_REMINDER",content,f"booking:{booking.id}:reminder:24h")
    return len(rows)


async def flight_reminder_worker():
    """Always-on deployment worker; disabled automatically on Vercel."""
    while True:
        await send_flight_reminders_once()
        await asyncio.sleep(900)


async def sync_flights(db: Session) -> int:
    events = await discord_scheduled_events(settings)
    for event in events:
        if not event.get("scheduled_start_time"): continue
        flight = db.scalar(select(Flight).where(Flight.discord_event_id == str(event["id"])))
        if not flight:
            flight = Flight(discord_event_id=str(event["id"]), name=event["name"], starts_at=datetime.fromisoformat(event["scheduled_start_time"].replace("Z","+00:00")))
            db.add(flight)
        flight.name = event["name"]
        flight.description = event.get("description") or "Community flight"
        flight.location = (event.get("entity_metadata") or {}).get("location") or "Delta Roblox Community"
        flight.starts_at = datetime.fromisoformat(event["scheduled_start_time"].replace("Z","+00:00"))
        flight.ends_at = datetime.fromisoformat(event["scheduled_end_time"].replace("Z","+00:00")) if event.get("scheduled_end_time") else None
        flight.image_url = f"https://cdn.discordapp.com/guild-events/{event['id']}/{event['image']}.png" if event.get("image") else None
        if event.get("status") == 4: flight.status = FlightStatus.COMPLETED
    db.commit()
    return len(events)


@app.get("/flights", response_class=HTMLResponse)
async def flights(request: Request, db: Session = Depends(get_db)):
    """Show published flight departures to authenticated community members.

    Discord-only community membership is enough to view flight schedules.
    Existing SkyMiles authentication is still required for actual bookings.
    """
    user = linked_user_from_session(request, db)
    guest = request.session.get("forms_identity")
    discord_member = bool(
        isinstance(guest, dict)
        and str(guest.get("id", "")).isdecimal()
        and request.session.get("discord_join_status") in ("joined", "already_member")
    )
    if not user and not discord_member:
        return RedirectResponse("/login?intent=community&next=%2Fflights", 303)
    auth = await refresh_discord_authorization(user, db) if user else "MEMBER"
    sync_error = False
    try:
        await sync_flights(db)
    except Exception:
        sync_error = True  # Continue displaying the previously published departures.
    terminal_cutoff = datetime.now(timezone.utc) - FLIGHT_TERMINAL_GRACE
    available = db.scalars(
        select(Flight)
        .where(
            Flight.status.in_([FlightStatus.SCHEDULED, FlightStatus.DELAYED]),
            or_(
                Flight.starts_at >= terminal_cutoff,
                and_(Flight.status == FlightStatus.DELAYED, Flight.updated_at >= terminal_cutoff),
            ),
        )
        .order_by(Flight.starts_at.asc())
    ).all()
    member_bookings = db.scalars(select(Booking).where(Booking.user_id == user.id)).all() if user else []
    bookings = {booking.flight_id: booking for booking in member_bookings}
    return templates.TemplateResponse("flights.html", context(
        request, user=user, flights=available, bookings=bookings,
        amenities=eligible_amenities(user) if user else [],
        auth=auth, can_book=bool(user), sync_error=sync_error,
        community_member=discord_member or bool(user),
    ))


@app.post("/flights/{flight_id}/book")
@limiter.limit("10/minute")
async def book_flight(request:Request,flight_id:int,csrf:str=Form(...),amenities:list[str]=Form(default=[]),db:Session=Depends(get_db)):
    check_csrf(request,csrf); user=current_user(request,db)
    if user.account_status!=Status.ACTIVE or user.permanent_ban or (user.restricted_until and user.restricted_until>datetime.now(timezone.utc)): raise HTTPException(403,"Your SkyMiles account is restricted")
    flight=db.get(Flight,flight_id)
    if not flight or flight.status in {FlightStatus.CANCELLED,FlightStatus.COMPLETED}: raise HTTPException(400,"This flight is not available for booking")
    allowed={item["id"] for item in eligible_amenities(user)}
    selected=[item for item in amenities if item in allowed]
    existing=db.scalar(select(Booking).where(Booking.flight_id==flight.id,Booking.user_id==user.id))
    cabin={Tier.DIAMOND:"Delta One",Tier.PLATINUM:"First Class",Tier.GOLD:"Delta Comfort"}.get(user.tier,"Delta Main")
    if existing:
        if existing.status!="CONFIRMED": existing.created_at=datetime.now(timezone.utc); existing.miles_refunded=0
        existing.amenities=selected; existing.status="CONFIRMED"; existing.cancelled_at=None
    else:
        existing=Booking(flight_id=flight.id,user_id=user.id,amenities=selected,confirmation_number=confirmation_number(),cabin=cabin,carry_on="1 Carry-On",checked_bags="To Be Assigned",miles_used=0)
        db.add(existing)
    db.commit()
    try:
        await discord_announce_booking(settings,discord_user_id=user.discord_user_id,display_name=user.discord_display_name,flight_number=flight.flight_number or flight.name,route=f"{flight.departure_airport or 'TBA'} → {flight.destination_airport or 'TBA'}")
    except Exception:
        pass  # A Discord outage must not undo a confirmed booking.
    emojis=await emoji_map(); depart=flight.starts_at.strftime("%b %d, %Y at %H:%M UTC"); arrival=flight.ends_at.strftime("%b %d, %Y at %H:%M UTC") if flight.ends_at else "To Be Assigned"
    cabin_emoji={"Delta Main":"DeltaMain","Delta Comfort":"Comfort","First Class":"FirstClass","Delta One":"DeltaOne"}.get(existing.cabin,"DeltaMain")
    content=f"{em(emojis,'CheckMark','✅')} Delta Air Lines | Booking Confirmed\n\nYour Delta Air Lines reservation has been confirmed.\n\n{em(emojis,'Ticket','🎟️')} Confirmation Number: {existing.confirmation_number}\n{em(emojis,'Plane','✈️')} Flight: Delta {flight.flight_number}\n{em(emojis,'Maps','🗺️')} Route: {flight.departure_airport} → {flight.destination_airport}\n{em(emojis,'Schedule','📅')} Departure: {depart}\n{em(emojis,'Schedule','📅')} Arrival: {arrival}\n{em(emojis,'Plane','✈️')} Aircraft: {assigned(flight.aircraft)}\n{em(emojis,'Parking','🅿️')} Gate: {assigned(flight.gate)}\n{em(emojis,cabin_emoji,'💺')} Cabin: {assigned(existing.cabin)}\n{em(emojis,'CreditCard','💳')} SkyMiles Used: {existing.miles_used:,}\n\n{em(emojis,'WingPinLogo','🔺')} Keep Climbing, Delta Air Lines."
    await notify_member(db,user,flight,existing,"BOOKING_CONFIRMED",content,f"booking:{existing.id}:confirmed:{existing.created_at.isoformat()}")
    return RedirectResponse(f"/trips/{existing.confirmation_number}?booked=1",303)


@app.post("/flights/{flight_id}/cancel")
@limiter.limit("10/minute")
async def cancel_booking(request:Request,flight_id:int,csrf:str=Form(...),db:Session=Depends(get_db)):
    """Release a reservation and every flight-only amenity before departure."""
    check_csrf(request,csrf); user=current_user(request,db)
    flight=db.get(Flight,flight_id)
    booking=db.scalar(select(Booking).where(Booking.flight_id==flight_id,Booking.user_id==user.id).with_for_update())
    if not flight or not booking or booking.status!="CONFIRMED": raise HTTPException(404,"Active booking not found")
    if flight.starts_at<=datetime.now(timezone.utc): raise HTTPException(409,"This flight has already departed and can no longer be cancelled")
    eligible=datetime.now(timezone.utc)<=booking.created_at+timedelta(hours=24)
    refunded=booking.miles_used if eligible else 0; forfeited=booking.miles_used-refunded
    if refunded:
        before=user.miles_balance; user.miles_balance+=refunded
        add_transaction(db,user,type="BOOKING_REFUND",description=f"Refund for cancelled flight {flight.flight_number}",reference=booking.confirmation_number,miles_change=refunded,balance_before=before,balance_after=user.miles_balance,actor=user)
    booking.status="CANCELLED"; booking.amenities=[]; booking.cancelled_at=datetime.now(timezone.utc); booking.miles_refunded=refunded; db.commit()
    try: await discord_announce_update(settings,title="Flight Booking Cancelled",description=f"{user.discord_display_name} left {flight.flight_number}. Their flight-only amenities were returned.")
    except Exception: pass
    emojis=await emoji_map(); content=f"{em(emojis,'CheckMark','✅')} Delta Air Lines | Cancellation Confirmed\n\nYour reservation has been cancelled successfully.\n\n{em(emojis,'Plane','✈️')} Flight: Delta {flight.flight_number}\n{em(emojis,'Maps','🗺️')} Route: {flight.departure_airport} → {flight.destination_airport}\n{em(emojis,'Ticket','🎟️')} Confirmation Number: {booking.confirmation_number}\n{em(emojis,'Schedule','📅')} Original Departure: {flight.starts_at.strftime('%b %d, %Y at %H:%M UTC')}\n\n{em(emojis,'CreditCard','💳')} SkyMiles Refunded: {refunded:,}\n{em(emojis,'Warning','⚠️')} SkyMiles Forfeited: {forfeited:,}\n\n{em(emojis,'WingPinLogo','🔺')} Keep Climbing, Delta Air Lines."
    await notify_member(db,user,flight,booking,"CANCELLATION_CONFIRMED",content,f"booking:{booking.id}:cancelled")
    if refunded:
        refund_content=f"{em(emojis,'CreditCard','💳')} Delta Air Lines | Refund Confirmed\n\nYour SkyMiles refund has been processed.\n\n{em(emojis,'Ticket','🎟️')} Confirmation Number: {booking.confirmation_number}\n{em(emojis,'Plane','✈️')} Flight: Delta {flight.flight_number}\n{em(emojis,'Maps','🗺️')} Route: {flight.departure_airport} → {flight.destination_airport}\n{em(emojis,'CreditCard','💳')} SkyMiles Refunded: {refunded:,}\n{em(emojis,'CreditCard','💳')} Updated Balance: {user.miles_balance:,}\n\n{em(emojis,'WingPinLogo','🔺')} Keep Climbing, Delta Air Lines."
        await notify_member(db,user,flight,booking,"REFUND_CONFIRMED",refund_content,f"booking:{booking.id}:refund:{booking.cancelled_at.isoformat()}")
    return RedirectResponse(f"/trips/{booking.confirmation_number}?cancelled=1",303)


@app.post("/tiers/{tier_name}/join")
@limiter.limit("5/minute")
async def join_tier(request:Request,tier_name:str,csrf:str=Form(...),db:Session=Depends(get_db)):
    check_csrf(request,csrf); user=current_user(request,db)
    try: desired=Tier[tier_name.upper()]
    except KeyError: raise HTTPException(404,"Medallion tier not found")
    with db.begin_nested():
        user=db.scalar(select(User).where(User.id==user.id).with_for_update())
        config=db.scalar(select(TierConfig).where(TierConfig.tier==desired))
        if not is_tier_upgrade(user.tier,desired): raise HTTPException(409,"You can only upgrade to a higher Medallion level during the current status year")
        if not membership_is_one_day_old(user): raise HTTPException(403,"Medallion Status becomes available after your first full day as a SkyMiles member")
        if not config or not qualifies_for_tier(user,config): raise HTTPException(403,"You must meet the MQP requirement for this Medallion level")
        previous_tier=user.tier.value
        user.tier=desired; user.medallion_expires_at=next_medallion_expiration()
        db.add(AuditLog(staff_user_id=user.id,target_user_id=user.id,action="MEDALLION_ENROLLMENT",old_value={"tier":previous_tier},new_value={"tier":desired.value,"expires_at":user.medallion_expires_at.isoformat()},reason="Member activated eligible MQP status",security_metadata={"self_service":True}))
        enqueue_member_update(db,user,"Medallion tier changed",user)
    try:
        if not await discord_set_medallion_roles(settings,user.discord_user_id,desired.name): raise HTTPException(503,"Discord role synchronization is not configured")
    except HTTPException: db.rollback(); raise
    except Exception as exc: db.rollback(); raise HTTPException(502,"Could not assign the exact Discord Medallion role; status was not changed") from exc
    db.commit()
    return RedirectResponse(f"/medallions/{desired.name}?joined=1",303)


@app.post("/rewards/{reward_id}/redeem")
@limiter.limit("5/minute")
def redeem(request:Request,reward_id:int,csrf:str=Form(...),db:Session=Depends(get_db)):
    check_csrf(request,csrf); user=current_user(request,db)
    with db.begin_nested():
        reward=db.scalar(select(Reward).where(Reward.id==reward_id,Reward.active.is_(True)).with_for_update())
        locked=db.scalar(select(User).where(User.id==user.id).with_for_update())
        if not reward: raise HTTPException(404,"Reward unavailable")
        if locked.miles_balance < reward.miles_cost: raise HTTPException(400,"Not Enough Miles")
        if reward.quantity is not None and reward.quantity < 1: raise HTTPException(400,"Reward unavailable")
        before=locked.miles_balance; locked.miles_balance-=reward.miles_cost
        if reward.quantity is not None: reward.quantity-=1
        add_transaction(db,locked,type="REWARD_REDEMPTION",description=reward.name,reference=f"REWARD-{reward.id}",miles_change=-reward.miles_cost,balance_before=before,balance_after=locked.miles_balance,actor=locked); db.add(Redemption(user_id=locked.id,reward_id=reward.id,miles_cost=reward.miles_cost))
    db.commit(); return RedirectResponse("/rewards?redeemed=1",303)


async def require_staff(request,db):
    user=current_user(request,db)
    auth=await refresh_discord_authorization(user,db)
    if auth not in {"STAFF","ADMIN","OWNER"}: raise HTTPException(403,"Access denied")
    return user


async def require_admin(request,db):
    user=await require_staff(request,db)
    if permission(user,settings) not in {"ADMIN","OWNER"}: raise HTTPException(403,"Staff Admin access denied")
    return user


async def require_owner(request,db):
    user=await require_staff(request,db)
    if permission(user,settings) != "OWNER": raise HTTPException(403,"Ownership access denied")
    return user


def panel_path(auth: str) -> str:
    return "/owner" if auth=="OWNER" else "/admin" if auth=="ADMIN" else "/staff"


def persist_qualification_adjustment(db:Session,user_id:int,mqp:int,segments:int) -> tuple[User,dict,dict]:
    """Atomically persist qualification totals and verify the committed row."""
    target=db.scalar(select(User).where(User.id==user_id).with_for_update())
    if not target: raise HTTPException(404,"Member not found")
    before={"mqp":int(target.medallion_qualifying_points or 0),"segments":int(target.segments_flown or 0)}
    after={"mqp":before["mqp"]+mqp,"segments":before["segments"]+segments}
    result=db.execute(update(User).where(User.id==target.id).values(medallion_qualifying_points=after["mqp"],segments_flown=after["segments"]))
    if result.rowcount!=1: db.rollback(); raise HTTPException(409,"The qualification update could not be applied")
    db.flush(); db.refresh(target)
    if target.medallion_qualifying_points!=after["mqp"] or target.segments_flown!=after["segments"]: raise HTTPException(500,"Qualification verification failed")
    return target,before,after


async def render_staff_panel(request:Request,q:str,db:Session,required:str,directory_page:int=1):
    actor=await ({"STAFF":require_staff,"ADMIN":require_admin,"OWNER":require_owner}[required])(request,db); users=[]
    # Authorization above already checked live Discord roles. Avoid another
    # network fetch solely to decorate the staff page.
    if q: users=db.scalars(select(User).where(or_(User.discord_display_name.ilike(f"%{q}%"),User.discord_username.ilike(f"%{q}%"),User.discord_user_id==q,User.roblox_username.ilike(f"%{q}%"),User.roblox_user_id==q,User.skymiles_number.ilike(f"%{q}%"))).limit(25)).all()
    terminal_cutoff=datetime.now(timezone.utc)-FLIGHT_TERMINAL_GRACE
    flights=db.scalars(select(Flight).where(or_(Flight.status.in_([FlightStatus.SCHEDULED,FlightStatus.DELAYED]),Flight.updated_at>terminal_cutoff)).order_by(Flight.starts_at.desc()).limit(20)).all() if required in {"ADMIN","OWNER"} else []
    flight_logs=db.scalars(select(Flight).where(Flight.status.in_([FlightStatus.CANCELLED,FlightStatus.COMPLETED]),Flight.updated_at<=terminal_cutoff).order_by(Flight.updated_at.desc()).limit(100)).all() if required in {"ADMIN","OWNER"} else []
    feedback=[]
    if required=="OWNER":
        feedback=[(row,None) for row in db.scalars(select(Feedback).order_by(Feedback.created_at.desc()).limit(50)).all()]
        ensure_anonymous_feedback_table(db)
        feedback.extend((row,None) for row in db.scalars(select(AnonymousFeedback).order_by(AnonymousFeedback.created_at.desc()).limit(50)).all())
        feedback=sorted(feedback,key=lambda pair:pair[0].created_at,reverse=True)[:50]
    last_award=func.max(Transaction.created_at).label("last_award")
    directory_total=db.scalar(select(func.count(User.id)).where(User.account_status==Status.ACTIVE)) or 0
    directory_page=max(1,min(directory_page, max(1,(directory_total+23)//24)))
    member_directory=db.execute(select(User,last_award)
        .outerjoin(Transaction,(Transaction.user_id==User.id) & (Transaction.miles_change>0))
        .where(User.account_status==Status.ACTIVE)
        .group_by(User.id)
        .order_by(last_award.desc().nullslast(),User.created_at.desc())
        .limit(24).offset((directory_page-1)*24)).all()
    guild_roles=[]
    if required=="OWNER" and request.query_params.get("show_roles") == "1":
        try: guild_roles=await discord_guild_roles(settings)
        except Exception: pass
    audit_logs=db.scalars(select(AuditLog).order_by(AuditLog.created_at.desc()).limit(50)).all() if required=="OWNER" else []
    moderation_logs=db.scalars(select(ModerationAction).order_by(ModerationAction.created_at.desc()).limit(50)).all() if required=="OWNER" else []
    notification_logs=db.scalars(select(NotificationLog).order_by(NotificationLog.created_at.desc()).limit(50)).all() if required=="OWNER" else []
    sheet_sync_counts={}; sheet_sync_logs=[]
    if required=="OWNER":
        sheet_sync_counts={status:count for status,count in db.execute(select(SheetSyncEvent.status,func.count()).group_by(SheetSyncEvent.status)).all()}
        sheet_sync_logs=db.scalars(select(SheetSyncEvent).order_by(SheetSyncEvent.updated_at.desc()).limit(100)).all()
    lookup_ids=set()
    if required=="OWNER":
        lookup_ids={item.staff_user_id for item in audit_logs} | {item.target_user_id for item in audit_logs if item.target_user_id}
    user_map={item.id:item for item in db.scalars(select(User).where(User.id.in_(lookup_ids))).all()} if lookup_ids else {}
    member_bookings={member.id:[] for member in users}
    moderation={member.id:[] for member in users}
    if users:
        ids=[member.id for member in users]
        # Batch related records rather than causing 2x queries per member.
        for booking,flight in db.execute(select(Booking,Flight).join(Flight,Booking.flight_id==Flight.id)
                                         .where(Booking.user_id.in_(ids)).order_by(Booking.created_at.desc())
                                         .limit(180)).all():
            if len(member_bookings[booking.user_id])<10: member_bookings[booking.user_id].append((booking,flight))
        for item in db.scalars(select(ModerationAction).where(ModerationAction.user_id.in_(ids))
                               .order_by(ModerationAction.created_at.desc()).limit(250)).all():
            if len(moderation[item.user_id])<20: moderation[item.user_id].append(item)
    flight_form=request.session.pop("flight_form",{})
    flight_form_error=request.session.pop("flight_form_error",None)
    announcement_settings=db.scalar(select(SiteAnnouncement).where(SiteAnnouncement.id==1))
    owner_news_articles=db.scalars(select(CommunityNewsArticle).order_by(CommunityNewsArticle.updated_at.desc()).limit(20)).all() if required=="OWNER" else []
    announcement_can_save=(required=="OWNER" or not announcement_settings
        or not announcement_settings.enabled or announcement_settings.updated_by==actor.id)
    announcement_can_remove=bool(announcement_settings and announcement_settings.message.strip()
        and (required=="OWNER" or announcement_settings.updated_by==actor.id))
    return templates.TemplateResponse("admin.html",context(request,user=actor,users=users,member_directory=member_directory,guild_roles=guild_roles,flights=flights,flight_logs=flight_logs,feedback=feedback,audit_logs=audit_logs,moderation_logs=moderation_logs,notification_logs=notification_logs,sheet_sync_counts=sheet_sync_counts,sheet_sync_logs=sheet_sync_logs,user_map=user_map,member_bookings=member_bookings,moderation=moderation,flight_form=flight_form,flight_form_error=flight_form_error,panel_level=required,auth=permission(actor,settings),announcement_settings=announcement_settings,owner_news_articles=owner_news_articles,announcement_can_save=announcement_can_save,announcement_can_remove=announcement_can_remove,directory_total=directory_total,directory_page=directory_page,directory_pages=max(1,(directory_total+23)//24),guild_roles_loaded=request.query_params.get("show_roles") == "1"))


@app.get("/staff",response_class=HTMLResponse)
async def staff_panel(request:Request,q:str="",directory_page:int=1,db:Session=Depends(get_db)): return await render_staff_panel(request,q,db,"STAFF",directory_page)


@app.get("/admin",response_class=HTMLResponse)
async def admin(request:Request,q:str="",directory_page:int=1,db:Session=Depends(get_db)): return await render_staff_panel(request,q,db,"ADMIN",directory_page)


@app.get("/owner",response_class=HTMLResponse)
async def owner_panel(request:Request,q:str="",directory_page:int=1,db:Session=Depends(get_db)): return await render_staff_panel(request,q,db,"OWNER",directory_page)


@app.post("/owner/news/publish")
@limiter.limit("6/minute")
async def owner_publish_community_news(
    request: Request,
    title: str = Form(...),
    body: str = Form(...),
    published: str = Form(""),
    csrf: str = Form(...),
    db: Session = Depends(get_db),
):
    """Owner writes a standalone article, not the short site-wide banner."""
    check_csrf(request, csrf)
    actor = await require_owner(request, db)
    title = " ".join(title.split())
    body = body.replace("\r\n", "\n").strip()
    word_count = len(body.split())
    if not 1 <= len(title) <= 180:
        raise HTTPException(422, "News title must be 1–180 characters.")
    if not 1 <= word_count <= 10_000:
        raise HTTPException(422, "News body must contain 1–10,000 words.")
    if len(body.encode("utf-8")) > 500_000:
        raise HTTPException(413, "News is too large to save.")
    article = CommunityNewsArticle(
        title=title, body=body, published=(published == "on"),
        author_id=actor.id,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    db.add(article)
    db.flush()
    db.add(AuditLog(
        staff_user_id=actor.id, target_user_id=None, action="COMMUNITY_NEWS_CREATED",
        old_value=None, new_value={"id": article.id, "title": title, "published": article.published, "words": word_count},
        reason="Ownership saved community news article",
        security_metadata={"ip": request.client.host if request.client else None},
    ))
    db.commit()
    return RedirectResponse("/owner?news_saved=1#news-article-editor", 303)


@app.post("/owner/news/{article_id}/visibility")
@limiter.limit("10/minute")
async def owner_toggle_community_news(
    request: Request,
    article_id: int,
    csrf: str = Form(...),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    actor = await require_owner(request, db)
    article = db.scalar(select(CommunityNewsArticle).where(CommunityNewsArticle.id == article_id).with_for_update())
    if not article:
        raise HTTPException(404, "News article not found")
    was_published = article.published
    article.published = not was_published
    article.updated_at = datetime.now(timezone.utc)
    db.add(AuditLog(
        staff_user_id=actor.id, target_user_id=None, action="COMMUNITY_NEWS_VISIBILITY",
        old_value={"id": article.id, "published": was_published},
        new_value={"id": article.id, "published": article.published},
        reason="Ownership changed community news visibility",
        security_metadata={"ip": request.client.host if request.client else None},
    ))
    db.commit()
    return RedirectResponse("/owner?news_saved=1#news-article-editor", 303)


@app.post("/owner/announcement")
@app.post("/admin/announcement")
@app.post("/staff/announcement")
@limiter.limit("10/minute")
async def owner_save_site_announcement(
    request: Request,
    message: str = Form(""),
    tone: str = Form("UPDATE"),
    enabled: str = Form(""),
    link_label: str = Form(""),
    link_path: str = Form(""),
    csrf: str = Form(...),
    db: Session = Depends(get_db),
):
    """Publish a single banner; other staff cannot overwrite another person's active post."""
    check_csrf(request, csrf)
    panel = request.url.path.split("/")[1]
    if panel == "owner":
        actor = await require_owner(request, db)
    elif panel == "admin":
        actor = await require_admin(request, db)
    else:
        actor = await require_staff(request, db)
    message = " ".join(message.split())
    tone = tone.upper().strip()
    link_label = " ".join(link_label.split())
    link_path = link_path.strip()
    active = enabled == "on"

    if len(message) > 220 or (active and not message):
        raise HTTPException(422, "Enter an announcement of 1–220 characters before publishing.")
    if tone not in {"UPDATE", "EVENT", "IMPORTANT"}:
        raise HTTPException(422, "Invalid announcement type.")
    if len(link_label) > 32 or len(link_path) > 255:
        raise HTTPException(422, "Announcement link label or path is too long.")
    # No javascript:, redirect tricks, external domains, backslashes or control
    # characters. Announcements only link to safe internal website pages.
    if link_path and (
        not re.fullmatch(r"/[A-Za-z0-9/_?=#&.%-]*", link_path)
        or link_path.startswith("//")
        or re.search(r"%(?:0[0-9a-f]|2f|5c)", link_path, re.IGNORECASE)
    ):
        raise HTTPException(422, "Use an internal path such as /flights or /core-partnerships.")
    if bool(link_label) != bool(link_path):
        raise HTTPException(422, "Provide both the link label and destination, or leave both empty.")

    announcement = db.scalar(select(SiteAnnouncement).where(SiteAnnouncement.id == 1).with_for_update())
    if (panel != "owner" and announcement and announcement.enabled
            and announcement.updated_by != actor.id):
        raise HTTPException(403, "Only the member who posted this announcement can change it.")
    before = ({
        "enabled": announcement.enabled,
        "message": announcement.message,
        "tone": announcement.tone,
        "link_label": announcement.link_label,
        "link_path": announcement.link_path,
    } if announcement else {})
    if announcement is None:
        announcement = SiteAnnouncement(id=1)
        db.add(announcement)
    announcement.enabled = active
    announcement.message = message
    announcement.tone = tone
    announcement.link_label = link_label
    announcement.link_path = link_path
    announcement.updated_by = actor.id
    announcement.updated_at = datetime.now(timezone.utc)
    db.add(AuditLog(
        staff_user_id=actor.id, target_user_id=None,
        action="SITE_ANNOUNCEMENT_UPDATED",
        old_value=before,
        new_value={
            "enabled":active,"message":message,"tone":tone,
            "link_label":link_label,"link_path":link_path,
        },
        reason=f"{panel.title()} published site announcement" if active else f"{panel.title()} hid site announcement",
        security_metadata={"ip":request.client.host if request.client else None},
    ))
    db.commit()
    return RedirectResponse(f"/{panel}?announcement_saved=1#site-announcement-editor",303)



def _remove_site_announcement_record(db: Session, actor: User, *, owner_override: bool, ip: str | None = None):
    """Remove the single banner atomically, retaining an audit record."""
    announcement = db.scalar(select(SiteAnnouncement).where(SiteAnnouncement.id == 1).with_for_update())
    if not announcement or not announcement.message.strip():
        raise HTTPException(404, "No website announcement is available to remove.")
    if not owner_override and announcement.updated_by != actor.id:
        raise HTTPException(403, "You can only remove an announcement you personally posted.")
    before = {
        "enabled": announcement.enabled,
        "message": announcement.message,
        "tone": announcement.tone,
        "link_label": announcement.link_label,
        "link_path": announcement.link_path,
        "updated_by": announcement.updated_by,
    }
    db.delete(announcement)
    db.add(AuditLog(
        staff_user_id=actor.id, target_user_id=None,
        action="SITE_ANNOUNCEMENT_REMOVED",
        old_value=before,
        new_value={"enabled": False, "removed_by": actor.id},
        reason="Ownership removed website announcement" if owner_override
               else "Publisher removed their own website announcement",
        security_metadata={"ip": ip},
    ))
    db.commit()


@app.post("/owner/announcement/remove")
@app.post("/admin/announcement/remove")
@app.post("/staff/announcement/remove")
@limiter.limit("10/minute")
async def remove_site_announcement(
    request: Request,
    csrf: str = Form(...),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    panel = request.url.path.split("/")[1]
    if panel == "owner":
        actor = await require_owner(request, db)
    elif panel == "admin":
        actor = await require_admin(request, db)
    else:
        actor = await require_staff(request, db)
    _remove_site_announcement_record(
        db, actor, owner_override=(panel == "owner"),
        ip=request.client.host if request.client else None,
    )
    return RedirectResponse(f"/{panel}?announcement_removed=1#site-announcement-editor", 303)


@app.post("/owner/sheet-sync/reconcile")
@limiter.limit("2/hour")
async def owner_reconcile_sheet(request:Request,csrf:str=Form(...),db:Session=Depends(get_db)):
    """Replay canonical snapshots so the bot can upsert missing Sheet rows."""
    check_csrf(request,csrf); actor=await require_owner(request,db)
    counts=reconcile_outbox(db)
    db.add(AuditLog(staff_user_id=actor.id,target_user_id=None,action="SHEET_RECONCILIATION",old_value=None,new_value=counts,reason="Ownership requested Google Sheets reconciliation",security_metadata={"ip":request.client.host if request.client else None}))
    db.commit()
    # The background worker delivers after this authoritative commit; the
    # owner request never waits on Google Sheets or the bot.
    return RedirectResponse(f"/owner?sheet_reconciled=1&members={counts['members']}&transactions={counts['transactions']}",303)


@app.post("/admin/members/{user_id}/miles")
@limiter.limit("20/minute")
async def adjust(request:Request,user_id:int,action:str=Form(...),amount:int=Form(...),reason:str=Form(...),reference:str=Form(""),csrf:str=Form(...),db:Session=Depends(get_db)):
    check_csrf(request,csrf); actor=await require_staff(request,db)
    action=action.upper().strip()
    if action not in {"ADD","REMOVE"} or not reason.strip() or amount<=0 or amount>1_000_000: raise HTTPException(422,"Choose Add or Remove and enter a positive amount with a reason")
    signed_amount=amount if action=="ADD" else -amount
    with db.begin_nested():
        target=db.scalar(select(User).where(User.id==user_id).with_for_update())
        if not target: raise HTTPException(404,"Member not found")
        before=target.miles_balance; target.miles_balance=max(0,before+signed_amount); actual=target.miles_balance-before
        if actual>0: target.lifetime_miles+=actual
        add_transaction(db,target,type="MILES_ADDED" if actual>0 else "MILES_DEDUCTED",description=reason.strip(),reference=reference[:100],miles_change=actual,balance_before=before,balance_after=target.miles_balance,actor=actor); db.add(AuditLog(staff_user_id=actor.id,target_user_id=target.id,action="MILES_ADDED" if actual>0 else "MILES_DEDUCTED",old_value={"balance":before},new_value={"balance":target.miles_balance},reason=reason.strip(),security_metadata={"ip":request.client.host if request.client else None}))
    db.commit()
    try: await discord_announce_update(settings,title="SkyMiles Adjustment",description=f"{actor.discord_display_name} adjusted {target.discord_display_name} by {actual:+,} SkyMiles.",fields=[{"name":"Reason","value":reason.strip()[:1024]},{"name":"New balance","value":f"{target.miles_balance:,}","inline":True}])
    except Exception: pass
    return RedirectResponse(f"{panel_path(permission(actor,settings))}?q={target.skymiles_number}&skymiles_applied=1",303)


@app.post("/admin/members/{user_id}/qualifications")
@limiter.limit("20/minute")
async def adjust_qualifications(request:Request,user_id:int,mqp:int=Form(0),segments:int=Form(0),reason:str=Form(...),reference:str=Form(""),csrf:str=Form(...),db:Session=Depends(get_db)):
    check_csrf(request,csrf); actor=await require_staff(request,db)
    if not reason.strip() or mqp<0 or segments<0 or (mqp==0 and segments==0) or mqp>1_000_000 or segments>10_000:
        raise HTTPException(422,"Enter a positive MQP or segment amount and a reason")
    target,before,after=persist_qualification_adjustment(db,user_id,mqp,segments)
    db.add(AuditLog(staff_user_id=actor.id,target_user_id=target.id,action="QUALIFICATIONS_ADDED",old_value=before,new_value=after,reason=reason.strip(),security_metadata={"ip":request.client.host if request.client else None,"reference":reference[:100]})); enqueue_member_update(db,target,"Medallion qualification updated",actor); db.commit(); db.refresh(target)
    try: await discord_announce_update(settings,title="Medallion Qualifications Added",description=f"{actor.discord_display_name} updated {target.discord_display_name}.",fields=[{"name":"MQP added","value":str(mqp),"inline":True},{"name":"Segments added","value":str(segments),"inline":True},{"name":"Reason","value":reason.strip()[:1024]}])
    except Exception: pass
    return RedirectResponse(f"{panel_path(permission(actor,settings))}?q={target.skymiles_number}&qualifications_applied=1&mqp_total={after['mqp']}&segments_total={after['segments']}",303)


@app.post("/admin/members/{user_id}/moderate")
@limiter.limit("10/minute")
async def moderate_member(request:Request,user_id:int,action:str=Form(...),reason:str=Form(...),flight_id:str=Form(""),moderation_id:str=Form(""),duration_hours:int=Form(0),csrf:str=Form(...),db:Session=Depends(get_db)):
    check_csrf(request,csrf); actor=await require_staff(request,db); level=permission(actor,settings)
    action=action.upper(); reason=reason.strip(); owner_actions={"REMOVE","SUSPEND","BAN_TEMPORARY","BAN_PERMANENT","RESTORE","REVERSE_WARNING"}
    if not reason or action not in {"WARN","NO_SHOW",*owner_actions}: raise HTTPException(422,"Choose a moderation action and enter a reason")
    if action in owner_actions and level!="OWNER": raise HTTPException(403,"Ownership access required")
    target=db.get(User,user_id); flight=db.get(Flight,int(flight_id)) if flight_id.isdigit() else None
    if not target: raise HTTPException(404,"Member not found")
    if action in {"WARN","NO_SHOW"} and not flight and action=="NO_SHOW": raise HTTPException(422,"A no-show must be linked to a flight")
    if action=="NO_SHOW":
        no_show_booking=db.scalar(select(Booking).where(Booking.user_id==target.id,Booking.flight_id==flight.id))
        if not no_show_booking: raise HTTPException(422,"No booking exists for that member and flight")
        no_show_booking.attendance_status="NO_SHOW"
    if action in {"SUSPEND","BAN_TEMPORARY"}:
        if duration_hours<1 or duration_hours>8760: raise HTTPException(422,"Restriction duration must be 1–8,760 hours")
        target.account_status=Status.SUSPENDED; target.restricted_until=datetime.now(timezone.utc)+timedelta(hours=duration_hours); target.restriction_reason=reason; target.permanent_ban=False
    elif action in {"BAN_PERMANENT","REMOVE"}:
        target.account_status=Status.DISABLED; target.permanent_ban=True; target.restricted_until=None; target.restriction_reason=reason
        if action=="REMOVE":
            before=target.miles_balance; target.miles_balance=0
            if before: add_transaction(db,target,type="MEMBERSHIP_REMOVED",description=reason,reference="OWNERSHIP-REMOVAL",miles_change=-before,balance_before=before,balance_after=0,actor=actor)
    elif action=="RESTORE": target.account_status=Status.ACTIVE; target.permanent_ban=False; target.restricted_until=None; target.restriction_reason=None
    elif action=="REVERSE_WARNING":
        previous=db.get(ModerationAction,int(moderation_id)) if moderation_id.isdigit() else None
        if not previous or previous.user_id!=target.id or previous.action not in {"WARN","NO_SHOW"} or previous.reversed_at: raise HTTPException(422,"Choose an active warning to reverse")
        previous.reversed_at=datetime.now(timezone.utc); previous.reversed_by=actor.id
    record=ModerationAction(user_id=target.id,moderator_id=actor.id,flight_id=flight.id if flight else None,action=action,reason=reason); db.add(record); db.flush()
    db.add(AuditLog(staff_user_id=actor.id,target_user_id=target.id,action=f"MODERATION_{action}",old_value=None,new_value={"restriction_until":target.restricted_until.isoformat() if target.restricted_until else None},reason=reason,security_metadata={"flight_id":flight.id if flight else None,"ip":request.client.host if request.client else None}))
    if action in owner_actions: enqueue_member_update(db,target,f"Membership moderation: {action}",actor)
    db.commit()
    emojis=await emoji_map(); count=db.scalar(select(func.count()).select_from(ModerationAction).where(ModerationAction.user_id==target.id,ModerationAction.action=="WARN",ModerationAction.reversed_at.is_(None))) or 0
    title="SkyMiles Warning" if action in {"WARN","NO_SHOW"} else "SkyMiles Account Banned" if action in {"BAN_PERMANENT","REMOVE"} else "SkyMiles Account Suspended" if action in {"SUSPEND","BAN_TEMPORARY"} else "SkyMiles Restriction Reversed"
    content=f"{em(emojis,'Warning','⚠️')} Delta Air Lines | {title}\n\n{em(emojis,'Warning','⚠️')} Reason: {reason}\n{em(emojis,'Plane','✈️')} Related Flight: {flight.flight_number if flight else 'Not Applicable'}\n{em(emojis,'Schedule','📅')} Issued: {datetime.now(timezone.utc).strftime('%b %d, %Y at %H:%M UTC')}\n{em(emojis,'Warning','⚠️')} Current Warning Count: {count}\n{em(emojis,'Timer','⏱️')} Restriction Ends: {target.restricted_until.strftime('%b %d, %Y at %H:%M UTC') if target.restricted_until else 'Permanent' if target.permanent_ban else 'Not Applicable'}\n\n{em(emojis,'Support','🛟')} Contact Delta Support if you believe this is incorrect.\n\n{em(emojis,'WingPinLogo','🔺')} Keep Climbing, Delta Air Lines."
    if action=="NO_SHOW":
        content=f"{em(emojis,'Warning','⚠️')} Delta Air Lines | Missed Flight\n\nOur verified records indicate that you did not attend your scheduled flight and did not cancel before departure.\n\n{em(emojis,'Plane','✈️')} Flight: Delta {flight.flight_number}\n{em(emojis,'Maps','🗺️')} Route: {flight.departure_airport} → {flight.destination_airport}\n{em(emojis,'Schedule','📅')} Departure: {flight.starts_at.strftime('%b %d, %Y at %H:%M UTC')}\n{em(emojis,'Ticket','🎟️')} Confirmation Number: {no_show_booking.confirmation_number}\n{em(emojis,'CreditCard','💳')} SkyMiles Forfeited: {no_show_booking.miles_used:,}\n{em(emojis,'Warning','⚠️')} Account Warning: {reason}\n\nIf you believe this is incorrect, contact Delta Support.\n\n{em(emojis,'WingPinLogo','🔺')} Keep Climbing, Delta Air Lines."
    await notify_member(db,target,flight,None,f"MODERATION_{action}",content,f"moderation:{record.id}")
    if action=="REMOVE":
        try: await discord_remove_skymiles_roles(settings,target.discord_user_id)
        except Exception: pass
    return RedirectResponse(f"{panel_path(level)}?q={target.skymiles_number}&moderation_applied=1",303)


@app.post("/owner/members/{user_id}/access")
@limiter.limit("10/minute")
async def owner_member_access(request:Request,user_id:int,action:str=Form(...),reason:str=Form(...),csrf:str=Form(...),db:Session=Depends(get_db)):
    check_csrf(request,csrf); actor=await require_owner(request,db); action=action.upper().strip(); reason=reason.strip()
    if action not in {"KICK","BAN","RESTORE"} or not reason: raise HTTPException(422,"Choose an action and provide a reason")
    target=db.get(User,user_id)
    if not target: raise HTTPException(404,"Member not found")
    if target.id==actor.id or permission(target,settings)=="OWNER": raise HTTPException(403,"Ownership accounts cannot be changed here")
    old={"status":target.account_status.value}
    for session in db.scalars(select(WebSession)).all():
        if (session.data or {}).get("user_id")==target.id: db.delete(session)
    if action=="BAN": target.account_status=Status.DISABLED
    elif action=="RESTORE": target.account_status=Status.ACTIVE
    db.add(AuditLog(staff_user_id=actor.id,target_user_id=target.id,action=f"MEMBER_{action}",old_value=old,new_value={"status":target.account_status.value,"sessions_revoked":True},reason=reason,security_metadata={"ip":request.client.host if request.client else None}))
    if action=="BAN":
        try:
            if not await discord_remove_skymiles_roles(settings,target.discord_user_id): raise RuntimeError("Discord bot role synchronization is not configured")
        except Exception as exc: db.rollback(); raise HTTPException(502,"Discord roles could not be removed; the ban was not applied") from exc
    elif action=="RESTORE":
        try:
            if not await discord_set_medallion_roles(settings,target.discord_user_id,target.tier.name if target.tier!=Tier.MEMBER else None): raise RuntimeError("Discord bot role synchronization is not configured")
        except Exception as exc: db.rollback(); raise HTTPException(502,"Discord roles could not be restored; the account was not restored") from exc
    enqueue_member_update(db,target,f"Ownership access action: {action}",actor)
    db.commit()
    try: await discord_announce_update(settings,title=f"Member {action.title()}",description=f"{actor.discord_display_name} applied **{action}** to {target.discord_display_name}.",fields=[{"name":"Reason","value":reason[:1024]}])
    except Exception: pass
    return RedirectResponse(f"/owner?q={target.skymiles_number}&access_updated=1",303)


@app.post("/admin/flights/sync")
async def admin_sync_flights(request:Request,csrf:str=Form(...),db:Session=Depends(get_db)):
    check_csrf(request,csrf); actor=await require_admin(request,db)
    await sync_flights(db)
    try: await discord_announce_update(settings,title="Discord Events Synchronized",description=f"{actor.discord_display_name} synchronized scheduled events with the website.")
    except Exception: pass
    return RedirectResponse(f"{panel_path(permission(actor,settings))}?flights_synced=1",303)


@app.post("/admin/flights/create")
async def admin_create_flight(request:Request,flight_number:str=Form(""),departure_airport:str=Form(""),destination_airport:str=Form(""),name:str=Form(""),starts_at:str=Form(""),ends_at:str=Form(""),aircraft:str=Form(""),gate:str=Form(""),roblox_game_url:str=Form(""),discord_event_url:str=Form(""),miles_reward:str=Form(""),description:str=Form(""),csrf:str=Form(...),db:Session=Depends(get_db)):
    check_csrf(request,csrf); actor=await require_admin(request,db)
    submitted={"flight_number":flight_number,"departure_airport":departure_airport,"destination_airport":destination_airport,"name":name,"starts_at":starts_at,"ends_at":ends_at,"aircraft":aircraft,"gate":gate,"roblox_game_url":roblox_game_url,"discord_event_url":discord_event_url,"miles_reward":miles_reward,"description":description}
    def reject(message:str):
        request.session["flight_form"]=submitted; request.session["flight_form_error"]=message
        return RedirectResponse(panel_path(permission(actor,settings))+"#create-flight",303)
    number=" ".join(flight_number.upper().split()); departure=departure_airport.upper().strip(); destination=destination_airport.upper().strip()
    if not re.fullmatch(r"[A-Z]{2,4} ?\d{1,4}",number): return reject("Use a flight number such as DAL 1234.")
    if not re.fullmatch(r"[A-Z0-9]{3,4}",departure) or not re.fullmatch(r"[A-Z0-9]{3,4}",destination): return reject("Use valid 3–4 character airport codes.")
    if departure==destination: return reject("Departure and destination must be different.")
    try: reward=int(miles_reward)
    except (TypeError,ValueError): return reject("Enter a whole-number SkyMiles reward.")
    if reward < 0 or reward > 100_000: return reject("SkyMiles reward must be between 0 and 100,000.")
    try: game_url=validated_roblox_game_url(roblox_game_url)
    except ValueError as exc: return reject(str(exc)+". This link becomes the boarding-pass QR code.")
    event_id=None; event=None
    if discord_event_url.strip():
        match=re.fullmatch(r"https://discord\.com/events/(\d+)/(\d+)/?",discord_event_url.strip())
        if not match or match.group(1)!=settings.discord_guild_id: return reject("Use a scheduled-event link from the configured Discord server.")
        event_id=match.group(2)
        try: event=next((item for item in await discord_scheduled_events(settings) if str(item.get("id"))==event_id),None)
        except Exception: return reject("Discord could not be reached. Your entries were preserved; please try again.")
        if not event: return reject("Discord event not found. Your entries were preserved.")
        if db.scalar(select(Flight.id).where(Flight.discord_event_id==event_id)): return reject("That Discord event is already linked to a flight.")
    if event:
        departure_time=datetime.fromisoformat(event["scheduled_start_time"].replace("Z","+00:00")); arrival_time=datetime.fromisoformat(event["scheduled_end_time"].replace("Z","+00:00")) if event.get("scheduled_end_time") else None; name=(event.get("name") or name).strip(); description=(event.get("description") or description).strip(); location=(event.get("entity_metadata") or {}).get("location") or f"{departure} → {destination}"
    else:
        if not name.strip() or not starts_at: return reject("A title and departure time are required without a Discord event link.")
        try: departure_time=datetime.fromisoformat(starts_at).replace(tzinfo=ZoneInfo("America/New_York")).astimezone(timezone.utc)
        except ValueError: return reject("Enter a valid departure date and time.")
        try: arrival_time=datetime.fromisoformat(ends_at).replace(tzinfo=ZoneInfo("America/New_York")).astimezone(timezone.utc) if ends_at else None
        except ValueError: return reject("Enter a valid arrival date and time.")
        if arrival_time and arrival_time<=departure_time: return reject("Arrival must be after departure.")
        location=f"{departure} → {destination}"
    flight=Flight(discord_event_id=event_id or f"manual-{uuid4().hex[:24]}",flight_number=number,departure_airport=departure,destination_airport=destination,name=name[:120],description=description[:1000],location=location,starts_at=departure_time,ends_at=arrival_time,aircraft=aircraft.strip()[:100] or None,gate=gate.strip()[:30] or None,roblox_game_url=game_url,miles_reward=reward,status=FlightStatus.SCHEDULED,hosted_by_discord_id=actor.discord_user_id)
    db.add(flight); db.flush()
    ensure_flight_form(db, actor.discord_user_id)
    enqueue_flight(db, flight)
    db.add(AuditLog(staff_user_id=actor.id,target_user_id=None,action="FLIGHT_CREATED",old_value=None,new_value={"flight_id":flight.id,"number":number,"route":f"{departure}-{destination}","miles_reward":reward},reason="Staff-created community flight",security_metadata={"ip":request.client.host if request.client else None}))
    db.commit()
    try: await discord_announce_update(settings,title="Flight Created",description=f"{actor.discord_display_name} created {number}: {departure} → {destination}.",fields=[{"name":"SkyMiles reward","value":f"{reward:,}","inline":True},{"name":"Discord event","value":discord_event_url.strip() or "Manual flight"}])
    except Exception: pass
    return RedirectResponse(f"{panel_path(permission(actor,settings))}?flight_created=1&flight_id={flight.id}",303)


@app.post("/admin/flights/{flight_id}/status")
async def admin_flight_status(request:Request,flight_id:int,status:str=Form(...),message:str=Form(""),gate:str=Form(""),aircraft:str=Form(""),starts_at:str=Form(""),ends_at:str=Form(""),csrf:str=Form(...),db:Session=Depends(get_db)):
    check_csrf(request,csrf); actor=await require_admin(request,db)
    try: new_status=FlightStatus[status.upper()]
    except KeyError: raise HTTPException(422,"Invalid flight status")
    flight=db.get(Flight,flight_id)
    if not flight: raise HTTPException(404,"Flight not found")
    event_token=secrets.token_hex(6); old={"status":flight.status.value,"message":flight.status_message,"gate":flight.gate,"aircraft":flight.aircraft,"starts_at":flight.starts_at,"ends_at":flight.ends_at}
    flight.status=new_status; flight.status_message=message.strip()[:500] or None
    flight.gate=gate.strip()[:30] or flight.gate; flight.aircraft=aircraft.strip()[:100] or flight.aircraft
    try:
        if starts_at: flight.starts_at=datetime.fromisoformat(starts_at).replace(tzinfo=ZoneInfo("America/New_York")).astimezone(timezone.utc)
        if ends_at: flight.ends_at=datetime.fromisoformat(ends_at).replace(tzinfo=ZoneInfo("America/New_York")).astimezone(timezone.utc)
    except ValueError: raise HTTPException(422,"Invalid flight schedule date or time")
    db.add(AuditLog(staff_user_id=actor.id,target_user_id=None,action=f"FLIGHT_{new_status.value}",old_value=old,new_value={"status":new_status.value,"message":flight.status_message},reason=message.strip() or f"Flight marked {new_status.value}",security_metadata={"ip":request.client.host if request.client else None,"flight_id":flight.id}))
    db.commit()
    try: await discord_announce_update(settings,title=f"Flight {new_status.value.title()}",description=f"{actor.discord_display_name} updated {flight.flight_number}.",fields=[{"name":"Message","value":flight.status_message or "No additional message"}])
    except Exception: pass
    if new_status in {FlightStatus.CANCELLED,FlightStatus.DELAYED,FlightStatus.COMPLETED}:
        rows=db.execute(select(Booking,User).join(User,Booking.user_id==User.id).where(Booking.flight_id==flight.id,Booking.status=="CONFIRMED")).all(); emojis=await emoji_map()
        for booking,member in rows:
            if new_status==FlightStatus.CANCELLED:
                refund=booking.miles_used; before=member.miles_balance; member.miles_balance+=refund; booking.miles_refunded+=refund; booking.status="CANCELLED"; booking.cancelled_at=datetime.now(timezone.utc)
                if refund: add_transaction(db,member,type="FLIGHT_CANCELLATION_REFUND",description=f"Refund for cancelled flight {flight.flight_number}",reference=booking.confirmation_number,miles_change=refund,balance_before=before,balance_after=member.miles_balance,actor=actor)
                content=f"{em(emojis,'Warning','⚠️')} Delta Air Lines | Flight Cancelled\n\nYour upcoming Delta flight has been cancelled.\n\n{em(emojis,'Plane','✈️')} Flight: Delta {flight.flight_number}\n{em(emojis,'Maps','🗺️')} Route: {flight.departure_airport} → {flight.destination_airport}\n{em(emojis,'Schedule','📅')} Original Departure: {flight.starts_at.strftime('%b %d, %Y at %H:%M UTC')}\n{em(emojis,'Ticket','🎟️')} Confirmation Number: {booking.confirmation_number}\n\nReason:\n{flight.status_message or 'Operational update'}\n\n{em(emojis,'CreditCard','💳')} SkyMiles Refunded: {refund:,}\n\nWe apologize for the inconvenience.\n\n{em(emojis,'WingPinLogo','🔺')} Keep Climbing, Delta Air Lines."
            elif new_status==FlightStatus.DELAYED:
                content=f"{em(emojis,'Timer','⏱️')} Delta Air Lines | Flight Delayed\n\nThere has been an update to your upcoming flight.\n\n{em(emojis,'Plane','✈️')} Flight: Delta {flight.flight_number}\n{em(emojis,'Maps','🗺️')} Route: {flight.departure_airport} → {flight.destination_airport}\n{em(emojis,'Schedule','📅')} Departure: {flight.starts_at.strftime('%b %d, %Y at %H:%M UTC')}\n{em(emojis,'Parking','🅿️')} Gate: {assigned(flight.gate)}\n\nReason:\n{flight.status_message or 'Operational update'}\n\nPlease check My Trips for the latest information.\n\n{em(emojis,'WingPinLogo','🔺')} Keep Climbing, Delta Air Lines."
            else:
                content=f"{em(emojis,'CheckMark','✅')} Delta Air Lines | Flight Completed\n\nThank you for flying with Delta Air Lines.\n\n{em(emojis,'Plane','✈️')} Flight: Delta {flight.flight_number}\n{em(emojis,'Maps','🗺️')} Route: {flight.departure_airport} → {flight.destination_airport}\n{em(emojis,'Schedule','📅')} Date: {flight.starts_at.strftime('%b %d, %Y')}\n{em(emojis,'CreditCard','💳')} SkyMiles Earned: To Be Reviewed\n{em(emojis,'CreditCard','💳')} Updated Balance: {member.miles_balance:,}\n\nYour completed flight appears in My Trips.\n\n{em(emojis,'WingPinLogo','🔺')} Keep Climbing, Delta Air Lines."
                booking.status="COMPLETED"
            db.commit(); await notify_member(db,member,flight,booking,f"FLIGHT_{new_status.value}",content,f"flight:{flight.id}:{new_status.value}:{event_token}:booking:{booking.id}")
            if new_status==FlightStatus.CANCELLED and refund:
                refund_content=f"{em(emojis,'CreditCard','💳')} Delta Air Lines | Refund Confirmed\n\nYour SkyMiles refund has been processed.\n\n{em(emojis,'Ticket','🎟️')} Confirmation Number: {booking.confirmation_number}\n{em(emojis,'Plane','✈️')} Flight: Delta {flight.flight_number}\n{em(emojis,'Maps','🗺️')} Route: {flight.departure_airport} → {flight.destination_airport}\n{em(emojis,'CreditCard','💳')} SkyMiles Refunded: {refund:,}\n{em(emojis,'CreditCard','💳')} Updated Balance: {member.miles_balance:,}\n\n{em(emojis,'WingPinLogo','🔺')} Keep Climbing, Delta Air Lines."
                await notify_member(db,member,flight,booking,"REFUND_CONFIRMED",refund_content,f"flight:{flight.id}:refund:{event_token}:booking:{booking.id}")
    changes=[]
    if old["gate"]!=flight.gate: changes.append(("GATE_CHANGE",f"{em(await emoji_map(),'Parking','🅿️')} Delta Air Lines | Gate Change\n\nYour departure gate has changed.\n\n✈️ Flight: Delta {flight.flight_number}\n🗺️ Route: {flight.departure_airport} → {flight.destination_airport}\n🅿️ Previous Gate: {assigned(old['gate'])}\n🅿️ New Gate: {assigned(flight.gate)}\n📅 Departure: {flight.starts_at.strftime('%b %d, %Y at %H:%M UTC')}"))
    if old["aircraft"]!=flight.aircraft: changes.append(("AIRCRAFT_CHANGE",f"✈️ Delta Air Lines | Aircraft Change\n\nThe aircraft assigned to your flight has changed.\n\n✈️ Flight: Delta {flight.flight_number}\n🗺️ Route: {flight.departure_airport} → {flight.destination_airport}\n✈️ Previous Aircraft: {assigned(old['aircraft'])}\n✈️ New Aircraft: {assigned(flight.aircraft)}\n📅 Departure: {flight.starts_at.strftime('%b %d, %Y at %H:%M UTC')}"))
    if old["starts_at"]!=flight.starts_at or old["ends_at"]!=flight.ends_at: changes.append(("SCHEDULE_CHANGE",f"📅 Delta Air Lines | Schedule Change\n\nYour flight schedule has been updated.\n\n✈️ Flight: Delta {flight.flight_number}\n🗺️ Route: {flight.departure_airport} → {flight.destination_airport}\n📅 Original Departure: {old['starts_at'].strftime('%b %d, %Y at %H:%M UTC')}\n📅 Updated Departure: {flight.starts_at.strftime('%b %d, %Y at %H:%M UTC')}\n📅 Original Arrival: {old['ends_at'].strftime('%b %d, %Y at %H:%M UTC') if old['ends_at'] else 'To Be Assigned'}\n📅 Updated Arrival: {flight.ends_at.strftime('%b %d, %Y at %H:%M UTC') if flight.ends_at else 'To Be Assigned'}"))
    if changes:
        rows=db.execute(select(Booking,User).join(User,Booking.user_id==User.id).where(Booking.flight_id==flight.id,Booking.status=="CONFIRMED")).all()
        for kind,text in changes:
            for booking,member in rows: await notify_member(db,member,flight,booking,kind,text+"\n\n🔺 Keep Climbing, Delta Air Lines.",f"flight:{flight.id}:{kind}:{event_token}:booking:{booking.id}")
    return RedirectResponse(f"{panel_path(permission(actor,settings))}?flight_updated=1",303)


@app.post("/logout")
def logout(request:Request,csrf:str=Form(...)):
    check_csrf(request,csrf); request.session.clear(); response=RedirectResponse("/",303); response.delete_cookie("skymiles_session"); return response


@app.get("/error",response_class=HTMLResponse)
def error(request:Request,kind:str="authentication"): return templates.TemplateResponse("error.html",context(request,title=f"{kind.title()} Verification Failed",message="We couldn't complete secure verification. Please try again."),status_code=400)


def _is_auth_error_page(request: Request) -> bool:
    """Keep sign-in and OAuth failures on their existing dedicated screens."""
    path = request.url.path
    return (path in {"/login", "/signup", "/error"}
            or path.startswith(("/auth/", "/signin/", "/oauth/")))


def _expects_api_error(request: Request) -> bool:
    path = request.url.path
    if path.startswith(("/api/", "/internal/", "/auth/", "/crew/")):
        return True
    if request.headers.get("x-requested-with", "").lower() == "xmlhttprequest":
        return True
    if request.headers.get("sec-fetch-mode", "").lower() in {"cors", "no-cors"}:
        return True
    accept = request.headers.get("accept", "")
    return "application/json" in accept and "text/html" not in accept


def _same_site_error_return(request: Request) -> str | None:
    """Only redirect to safe same-origin pages. Never trust offsite Referer."""
    referrer = request.headers.get("referer", "")
    if not referrer:
        return None
    parsed = urlparse(referrer)
    if parsed.scheme not in {"http", "https"} or parsed.netloc.lower() != request.url.netloc.lower():
        return None
    target = parsed.path or "/"
    if (not target.startswith("/") or target.startswith("//")
            or target in {"/login", "/signup", "/error"}
            or target.startswith(("/auth/", "/signin/", "/oauth/"))):
        return None
    current = request.url.path + ("?" + request.url.query if request.url.query else "")
    result = target + ("?" + parsed.query if parsed.query else "")
    return result if result != current else None


def _website_error_popup(request: Request, title: str, message: str, status_code: int):
    """Preserve the last usable page, displaying the error there as a modal."""
    if _expects_api_error(request):
        return JSONResponse({"detail": message}, status_code=status_code)
    if _is_auth_error_page(request):
        return templates.TemplateResponse(
            "error.html", context(request, title=title, message=message),
            status_code=status_code,
        )
    session = request.scope.get("session")
    destination = _same_site_error_return(request)
    if destination and isinstance(session, dict):
        session["_site_error_popup"] = {"title": title, "message": message}
        return RedirectResponse(destination, status_code=303)
    if request.method != "GET" and isinstance(session, dict):
        session["_site_error_popup"] = {"title": title, "message": message}
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(
        "error.html",
        context(request, title=title, message=message, popup_only=True,
                forced_site_error={"title": title, "message": message}),
        status_code=status_code,
    )


@app.exception_handler(HTTPException)
async def http_error(request: Request, exc: HTTPException):
    if (exc.status_code == 401 and request.method == "GET"
            and not _expects_api_error(request) and not _is_auth_error_page(request)):
        requested = request.url.path + ("?" + request.url.query if request.url.query else "")
        target = safe_login_target(requested)
        intent = "&intent=forms" if target.startswith("/forms") else ""
        return RedirectResponse("/login?next=" + quote(target, safe="") + intent, 303)
    titles = {401: "Session Expired", 403: "Access Denied",
              404: "Page Not Found", 429: "Too Many Requests"}
    return _website_error_popup(
        request, titles.get(exc.status_code, "Something Went Wrong"),
        str(exc.detail), exc.status_code,
    )


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    if _expects_api_error(request):
        return JSONResponse({"detail": exc.errors()}, status_code=422)
    return _website_error_popup(
        request, "Please Check Your Information",
        "Some required information was missing or invalid. Review your entries and try again.",
        422,
    )


@app.exception_handler(RateLimitExceeded)
async def rate_limit_error(request: Request, exc: RateLimitExceeded):
    return _website_error_popup(
        request, "Too Many Requests",
        "Please try again after a short break.", 429,
    )


@app.exception_handler(Exception)
async def server_error(request: Request, exc: Exception):
    return _website_error_popup(
        request, "Server Error",
        "Our flight systems encountered turbulence. Please try again later.", 500,
    )
