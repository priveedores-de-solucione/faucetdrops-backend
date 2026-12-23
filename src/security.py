"""
Access control for the main FaucetDrops backend.

Rule: every request that changes something is REFUSED unless it is listed in POLICIES.
So a new endpoint that someone forgets to protect is closed, not open.

Who the caller is comes only from the signed session token of the wallet backend
(Authorization: Bearer <token>), never from an address in the body or the URL.
"""
from __future__ import annotations

import base64
import hmac
import os
import time
from contextvars import ContextVar
from typing import Any, Awaitable, Callable, Optional

from fastapi import HTTPException
from jose import JWTError, jwt
from starlette.requests import HTTPConnection
from web3 import Web3

SESSION_PUBLIC_KEY = base64.b64decode(os.environ["SESSION_PUBLIC_KEY_B64"]).decode()
SESSION_ISSUER = "faucetdrops-wallet"
PLATFORM_OWNER = os.environ["PLATFORM_OWNER"].strip()
SERVICE_API_KEY = os.getenv("SERVICE_API_KEY", "")
TELEGRAM_WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "")

if not Web3.is_address(PLATFORM_OWNER):
    raise RuntimeError("PLATFORM_OWNER must be an EVM address")

# Verified caller of the current request (None = not logged in)
CURRENT_SESSION: ContextVar[Optional[str]] = ContextVar("CURRENT_SESSION", default=None)

_db = None
_faucet_admin_check: Callable[[int, str, str], Awaitable[bool]] | None = None
_quiz_creator_lookup: Callable[[str], Awaitable[Optional[str]]] | None = None


def configure(db, faucet_admin_check, quiz_creator_lookup) -> None:
    global _db, _faucet_admin_check, _quiz_creator_lookup
    _db, _faucet_admin_check, _quiz_creator_lookup = db, faucet_admin_check, quiz_creator_lookup


# ─────────────────────────────────────────────────────────────── session

def verify_session_token(token: str) -> str:
    """Returns the wallet address that owns this session, or raises 401."""
    try:
        claims = jwt.decode(token, SESSION_PUBLIC_KEY, algorithms=["ES256"], issuer=SESSION_ISSUER)
    except JWTError:
        raise HTTPException(401, "Invalid or expired session. Please log in again.")
    if claims.get("purpose") != "session" or not claims.get("sub"):
        raise HTTPException(401, "Invalid session")
    return claims["sub"]


def same(a: Any, b: Any) -> bool:
    """EVM addresses ignore case. Solana/Stellar addresses do not."""
    a, b = str(a or ""), str(b or "")
    if not a or not b:
        return False
    if a.startswith(("0x", "0X")) or b.startswith(("0x", "0X")):
        return a.lower() == b.lower()
    return a == b


def owns(session: str, address: Any) -> bool:
    """True if this session controls `address` (its own, or a linked Solana/Stellar one)."""
    if same(session, address):
        return True
    if not address or str(address).lower().startswith("0x"):
        return False
    res = _db.table("wallets").select("solana_address, stellar_address").eq("address", session).execute()
    row = res.data[0] if res.data else {}
    return same(address, row.get("solana_address")) or same(address, row.get("stellar_address"))


def is_platform_owner(session: Optional[str]) -> bool:
    return same(session, PLATFORM_OWNER)


def public_profile(profile: Optional[dict]) -> Optional[dict]:
    """Hides private fields unless the caller is looking at their own profile."""
    if not isinstance(profile, dict):
        return profile
    session = CURRENT_SESSION.get()
    if session and (same(session, profile.get("wallet_address")) or is_platform_owner(session)):
        return profile
    hidden = {"email", "telegram_user_id", "twitter_id", "discord_id", "farcaster_id"}
    return {k: v for k, v in profile.items() if k not in hidden}


# ─────────────────────────────────────────────────────────────── rate limit

_hits: dict[str, list[float]] = {}


def rate_limit(key: str, limit: int, window: int) -> None:
    now = time.monotonic()
    if len(_hits) > 50_000:
        for k in [k for k, v in _hits.items() if not v or now - v[-1] > 3600]:
            _hits.pop(k, None)
    recent = [t for t in _hits.get(key, []) if now - t < window]
    if len(recent) >= limit:
        raise HTTPException(429, "Too many requests. Please slow down.")
    recent.append(now)
    _hits[key] = recent


# ─────────────────────────────────────────────────────────────── request context

class Ctx:
    def __init__(self, conn: HTTPConnection):
        self.conn = conn
        self.session: Optional[str] = None
        self.is_service = False
        self._body: Optional[dict] = None

    async def body(self) -> dict:
        if self._body is None:
            ctype = self.conn.headers.get("content-type", "").lower()
            data: Any = {}
            if self.conn.method in ("GET", "HEAD"):
                pass
            elif ctype.startswith(("multipart/form-data", "application/x-www-form-urlencoded")):
                form = await self.conn.form()
                # A repeated field could be read differently here and in the endpoint
                seen = [k for k, v in form.multi_items() if isinstance(v, str)]
                if len(seen) != len(set(seen)):
                    raise HTTPException(400, "Repeated form field")
                data = {k: v for k, v in form.multi_items() if isinstance(v, str)}
            elif await self.conn.body():
                try:
                    data = await self.conn.json()
                except Exception:
                    raise HTTPException(400, "Invalid JSON body")
            self._body = data if isinstance(data, dict) else {}
        return self._body

    async def field_values(self, name: str) -> list:
        """The field wherever it was sent. All copies are checked, so an address in the
        URL cannot hide a different one in the body."""
        values = list(self.conn.query_params.getlist(name))
        for src in (self.conn.path_params, await self.body()):
            if src.get(name) not in (None, ""):
                values.append(src[name])
        return values

    async def field(self, name: str) -> Any:
        values = await self.field_values(name)
        return values[0] if values else None

    def need_session(self) -> str:
        if not self.session:
            raise HTTPException(401, "Please log in")
        return self.session


Check = Callable[[Ctx], Awaitable[None]]


# ─────────────────────────────────────────────────────────────── checks

async def public(ctx: Ctx) -> None:
    ip = ctx.conn.headers.get("x-forwarded-for", "").split(",")[-1].strip() or (
        ctx.conn.client.host if ctx.conn.client else "?")
    rate_limit(f"public:{ip}", 120, 60)


async def session(ctx: Ctx) -> None:
    ctx.need_session()


async def admin(ctx: Ctx) -> None:
    """Platform owner session, or our own server with X-Service-Key."""
    if ctx.is_service:
        return
    if not is_platform_owner(ctx.need_session()):
        raise HTTPException(403, "Admins only")


async def telegram_webhook(ctx: Ctx) -> None:
    sent = ctx.conn.headers.get("x-telegram-bot-api-secret-token", "")
    if not TELEGRAM_WEBHOOK_SECRET or not hmac.compare_digest(sent.encode(), TELEGRAM_WEBHOOK_SECRET.encode()):
        raise HTTPException(403, "Forbidden")


def actor(*fields: str) -> Check:
    """Each of these fields must be present and must be the caller's own address."""
    async def check(ctx: Ctx) -> None:
        me = ctx.need_session()
        for f in fields:
            values = await ctx.field_values(f)
            if not values:
                raise HTTPException(400, f"{f} is required")
            if not all(owns(me, v) for v in values):
                raise HTTPException(403, f"{f} is not the wallet you are logged in with")
    return check


def limit(count: int, window: int, name: str) -> Check:
    async def check(ctx: Ctx) -> None:
        rate_limit(f"{name}:{ctx.need_session()}", count, window)
    return check


def quest_creator_of(address: Any) -> Optional[str]:
    """Creator of a stored quest, or None if there is no such quest."""
    raw = str(address or "")
    keys = {raw}
    if Web3.is_address(raw):
        keys |= {raw.lower(), Web3.to_checksum_address(raw)}
    res = _db.table("quests").select("creator_address").in_("faucet_address", list(keys)).execute()
    return res.data[0].get("creator_address") if res.data else None


def _is_quest_admin(address: Any, me: str) -> bool:
    if is_platform_owner(me) or owns(me, quest_creator_of(address)):
        return True
    if not Web3.is_address(str(address)):
        return False
    res = (_db.table("quest_admins").select("id")
           .eq("quest_address", Web3.to_checksum_address(address))
           .eq("admin_address", Web3.to_checksum_address(me)).execute())
    return bool(res.data)


def quest_creator(field: str) -> Check:
    async def check(ctx: Ctx) -> None:
        me = ctx.need_session()
        for address in await ctx.field_values(field) or [None]:
            creator = quest_creator_of(address)
            if creator is None:
                raise HTTPException(404, "Quest not found")
            if not owns(me, creator) and not is_platform_owner(me):
                raise HTTPException(403, "Only the quest creator can do this")
    return check


def quest_admin(field: str) -> Check:
    async def check(ctx: Ctx) -> None:
        if not _is_quest_admin(await ctx.field(field), ctx.need_session()):
            raise HTTPException(403, "Only quest admins can do this")
    return check


def quest_free_or_mine(*fields: str) -> Check:
    """For saves that can overwrite: an existing quest may only be changed by its creator."""
    async def check(ctx: Ctx) -> None:
        me = ctx.need_session()
        for f in fields:
            for address in await ctx.field_values(f):
                creator = quest_creator_of(address)
                if creator and not owns(me, creator) and not is_platform_owner(me):
                    raise HTTPException(403, "This quest belongs to someone else")
    return check


def row_free_or_mine(table: str, owner_col: str) -> Check:
    async def check(ctx: Ctx) -> None:
        me, address = ctx.need_session(), str(await ctx.field("faucetAddress") or "")
        keys = {address, address.lower()}
        if Web3.is_address(address):
            keys.add(Web3.to_checksum_address(address))
        res = _db.table(table).select(owner_col).in_("faucet_address", list(keys)).execute()
        if res.data and not owns(me, res.data[0].get(owner_col)):
            raise HTTPException(403, "This faucet belongs to someone else")
    return check


async def faucet_admin(ctx: Ctx) -> None:
    """Asks the contract itself whether the caller is its owner or admin."""
    me = ctx.need_session()
    address, chain = await ctx.field("faucetAddress"), await ctx.field("chainId")
    if not Web3.is_address(str(address)) or chain is None:
        raise HTTPException(400, "faucetAddress and chainId are required")
    if not await _faucet_admin_check(int(chain), Web3.to_checksum_address(address), Web3.to_checksum_address(me)):
        raise HTTPException(403, "Only the faucet owner or an admin can do this")


async def quiz_creator(ctx: Ctx) -> None:
    me = ctx.need_session()
    creator = await _quiz_creator_lookup(str(ctx.conn.path_params.get("code", "")).upper())
    if creator is None:
        raise HTTPException(404, "Quiz not found")
    if not owns(me, creator) and not is_platform_owner(me):
        raise HTTPException(403, "Only the quiz creator can do this")


def _submission(submission_id: Any) -> dict:
    res = (_db.table("submissions").select("wallet_address, faucet_address, task_id, status")
           .eq("submission_id", str(submission_id)).execute())
    if not res.data:
        raise HTTPException(404, "Submission not found")
    return res.data[0]


async def submission_owner(ctx: Ctx) -> None:
    """The submission must be the caller's, still open, and for the same quest and task.
    Before, a player could use an easy task to approve a different, bigger one."""
    me = ctx.need_session()
    sid = await ctx.field("submissionId") or await ctx.field("submission_id")
    row = _submission(sid)
    if not owns(me, row["wallet_address"]):
        raise HTTPException(403, "This submission belongs to someone else")
    if row["status"] not in ("pending", "auto_verifying"):
        raise HTTPException(409, "This submission was already processed")
    faucet = await ctx.field("faucetAddress") or await ctx.field("faucet_address")
    if faucet and not same(faucet, row["faucet_address"]):
        raise HTTPException(400, "Submission is for a different quest")
    task = await ctx.field("taskId")
    if task and str(task) != str(row["task_id"]):
        raise HTTPException(400, "Submission is for a different task")


async def submission_owner_or_quest_admin(ctx: Ctx) -> None:
    me = ctx.need_session()
    row = _submission(ctx.conn.path_params["submission_id"])
    if not owns(me, row["wallet_address"]) and not _is_quest_admin(row["faucet_address"], me):
        raise HTTPException(403, "Not your submission")


# ─────────────────────────────────────────────────────────────── the table

LLM = limit(15, 3600, "llm")          # costs you AI credits
GAS = limit(30, 3600, "gas")          # the backend pays gas
UPLOAD = limit(40, 3600, "upload")

POLICIES: dict[str, tuple[Check, ...]] = {
    # Faucets
    "POST /faucet-x-template":                       (actor("userAddress"),),
    "DELETE /faucet-x-template/{faucetAddress}":     (actor("userAddress"),),
    "POST /delete-faucet-metadata":                  (actor("userAddress"),),
    "POST /generate-new-drop-code":                  (actor("userAddress"),),
    "POST /add-faucet-tasks":                        (actor("userAddress"),),
    "DELETE /faucet-tasks/{faucetAddress}":          (actor("userAddress"),),
    "POST /get-secret-code-for-admin":               (actor("userAddress"),),
    "POST /set-claim-parameters":                    (faucet_admin,),
    "POST /register-faucet":                         (actor("ownerAddress"), row_free_or_mine("userfaucets", "owner_address")),
    "POST /faucet-metadata":                         (actor("createdBy"), row_free_or_mine("faucet_metadata", "created_by")),
    "POST /admin-popup-preference":                  (actor("userAddress"),),
    # Claims (always paid to the logged-in wallet)
    "POST /claim":                                   (actor("userAddress"), GAS),
    "POST /claim-no-code":                           (actor("userAddress"), GAS),
    "POST /claim-on-quest":                          (actor("userAddress"), GAS),
    "POST /claim-custom":                            (actor("userAddress"), GAS),
    # Uploads
    "POST /upload-image":                            (session, UPLOAD),
    "POST /api/upload-image":                        (session, UPLOAD),
    "DELETE /delete-image":                          (admin,),
    # Profiles
    "POST /api/profile/update":                      (actor("wallet_address"),),
    "POST /api/profile/check-availability":          (public,),
    "POST /api/profile/sync":                        (actor("wallet_address"),),
    "POST /api/profile/subscribe":                   (actor("wallet_address"),),
    "POST /api/users":                               (actor("walletAddress"),),
    "POST /api/tasks/verify":                        (actor("walletAddress"),),
    "POST /api/tasks/verify-all":                    (actor("walletAddress"),),
    "POST /api/x-accounts/auth/initiate":            (session,),
    "PUT /api/x-accounts/{account_id}":              (session,),
    "POST /api/wallet/send-transaction":             (actor("wallet_address"),),
    # Quests
    "POST /api/quests":                              (actor("creatorAddress"), quest_free_or_mine("faucetAddress")),
    "POST /api/quests/draft":                        (actor("creatorAddress"), quest_free_or_mine("faucetAddress")),
    "GET /api/quests/drafts/{creator_address}":      (actor("creator_address"),),
    "DELETE /api/quests/draft/{draftId}":            (quest_creator("draftId"),),
    "POST /api/quests/{faucet_address}/admins":      (actor("creator_address"),),
    "DELETE /api/quests/{faucet_address}/admins/{admin_address}": (actor("creator_address"),),
    "POST /api/quests/finalize":                     (actor("creatorAddress"), quest_free_or_mine("faucetAddress", "draftId")),
    "GET /api/quests/{quest_id}/go-live":            (actor("creatorAddress"),),
    "POST /api/quests/{quest_id}/go-live":           (actor("creatorAddress"),),
    "POST /api/quests/{faucet_address}/join":        (actor("walletAddress"), GAS),
    "POST /api/quests/{faucet_address}/checkin":     (actor("walletAddress"), GAS),
    "PUT /api/quests/{faucet_address}":              (quest_creator("faucet_address"),),
    "DELETE /api/quest/{faucet_address}":            (actor("walletAddress"),),
    "POST /api/quests/{faucet_address}/set-funded":  (quest_creator("faucet_address"),),
    "PATCH /api/quests/{faucet_address}/meta":       (actor("adminAddress"),),
    "PATCH /api/quests/{faucet_address}/tasks":      (actor("adminAddress"),),
    "GET /api/quests/{faucet_address}/tasks/editable": (actor("adminAddress"),),
    # Submissions
    "POST /api/quests/{faucet_address}/submissions": (actor("walletAddress"),),
    "GET /api/quests/{faucet_address}/submissions/pending": (quest_admin("faucet_address"),),
    "PUT /api/quests/{faucet_address}/submissions/{submission_id}": (actor("adminAddress"),),
    "DELETE /api/quests/{faucet_address}/submissions/{submission_id}": (submission_owner_or_quest_admin,),
    "POST /api/quests/{faucet_address}/verify-onchain": (actor("mainWallet", "targetAddress"),),
    "POST /api/quests/verify/telegram-join":         (actor("wallet_address"),),
    "POST /api/quests/verify/telegram-message-count": (actor("wallet_address"), submission_owner),
    "POST /api/tasks/verify-x":                      (actor("walletAddress"), submission_owner),
    "POST /api/tasks/verify-x-share":                (actor("walletAddress"), submission_owner),
    "POST /api/tasks/verify-x-comment":              (actor("walletAddress"), submission_owner),
    "POST /api/tasks/verify-x-quote":                (actor("walletAddress"), submission_owner),
    "POST /api/bot/verify-discord":                  (actor("walletAddress"), submission_owner),
    "POST /api/bot/verify-telegram":                 (actor("walletAddress"), submission_owner),
    "POST /api/bot/check-discord-status":            (session,),
    "POST /api/bot/check-telegram-admin":            (session,),
    "POST /api/quests/verify-bot-admin":             (session,),
    "POST /api/telegram/webhook":                    (telegram_webhook,),
    # Quizzes
    "POST /api/quiz/create":                         (actor("creatorAddress"),),
    "POST /api/quiz/generate-ai":                    (actor("creatorAddress"), LLM),
    "POST /api/quiz/generate-from-pdf":              (session, LLM),
    "DELETE /api/quiz/{code}":                       (actor("walletAddress"),),
    "POST /api/quiz/{code}/mark-funded":             (quiz_creator,),
    "POST /api/quiz/{code}/on-chain-start":          (quiz_creator,),
    "POST /api/quiz/{code}/join":                    (actor("walletAddress"), GAS),
    "POST /api/quiz/{code}/claim":                   (actor("walletAddress"), GAS),
    "POST /api/quiz/{code}/claim-ack":               (actor("walletAddress"),),
    # Droplist + store
    "POST /api/droplist/submit":                     (actor("walletAddress"),),
    "POST /api/droplist/generate-signature":         (actor("walletAddress"),),
    "POST /api/droplist/verify-claim":               (actor("walletAddress"),),
    "POST /api/droplist/verify-redemption":          (actor("walletAddress"),),
    "POST /api/droplist/verify-merch-order":         (actor("walletAddress"),),
    "POST /api/droplist/order/{order_id}/confirm-delivery": (actor("walletAddress"),),
    "GET /api/droplist/my-orders":                   (actor("wallet_address"),),
    # Admin
    "POST /api/droplist/config":                     (admin,),
    "POST /admin/update-quest-timings":              (admin,),
    "POST /admin/verify-task":                       (admin,),
    "POST /api/admin/approve-submission":            (admin,),
    "POST /api/admin/send-monthly-greeting":         (admin,),
    "PATCH /api/merch/stock/{item_id}":              (admin,),
    "GET /api/admin/merch-orders":                   (admin,),
    "PATCH /api/admin/merch-orders/{order_id}/status": (admin,),
    "POST /api/telegram/backfill-updates":           (admin,),
    # These GETs leaked every faucet's secret code, or internal details
    "GET /secret-codes":                             (admin,),
    "GET /secret-codes/valid":                       (admin,),
    "GET /secret-code/{faucet_address}":             (admin,),
    "GET /get-secret-code":                          (admin,),
    "GET /debug/drop-code-status/{faucetAddress}":   (admin,),
    "GET /debug/chain-info/{chain_id}":              (admin,),
    "GET /debug/supported-chains":                   (admin,),
    "GET /debug/discord-invite":                     (admin,),
    "GET /debug/env-check":                          (admin,),
    "GET /api/debug/telegram-count":                 (admin,),
    "GET /api/quiz/{code}/debug":                    (admin,),
}


def _route_template(conn: HTTPConnection) -> str:
    """Full route path, e.g. "/api/quiz/{code}/claim". Newer FastAPI versions leave the
    router prefix out of route.path, so it is rebuilt from the real URL. If that does
    not add up, the request is refused."""
    route = conn.scope.get("route")
    template = getattr(route, "path_format", None) or getattr(route, "path", None)
    url = conn.scope["path"]
    root = conn.scope.get("root_path") or ""
    if root and url.startswith(root + "/"):
        url = url[len(root):]
    if template:
        concrete = template
        for name, value in conn.path_params.items():
            concrete = concrete.replace("{" + name + "}", str(value))
        if url.endswith(concrete):
            return url[: len(url) - len(concrete)] + template
    print(f"[SECURITY] could not resolve the route for {url}")
    raise HTTPException(403, "This endpoint is not enabled")


async def enforce(conn: HTTPConnection) -> None:
    """Runs before every endpoint (FastAPI(dependencies=[Depends(enforce)]))."""
    if conn.scope["type"] != "http":
        return   # the WebSocket checks the token itself
    ctx = Ctx(conn)
    CURRENT_SESSION.set(None)

    method = "GET" if conn.method == "HEAD" else conn.method
    path = _route_template(conn)
    checks = POLICIES.get(f"{method} {path}")
    if checks is None and method != "GET":
        print(f"[SECURITY] refused {method} {path}: not in POLICIES")
        raise HTTPException(403, "This endpoint is not enabled")

    key = conn.headers.get("x-service-key", "")
    ctx.is_service = bool(SERVICE_API_KEY and key) and hmac.compare_digest(key.encode(), SERVICE_API_KEY.encode())

    scheme, _, token = conn.headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer" and token:
        try:
            ctx.session = verify_session_token(token.strip())
        except HTTPException:
            if checks is not None and public not in checks:
                raise
    CURRENT_SESSION.set(ctx.session)

    if method != "GET" and ctx.session:
        rate_limit(f"write:{ctx.session}", 120, 60)
    for check in checks or ():
        await check(ctx)
