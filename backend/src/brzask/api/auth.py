"""Authentication: who may use the API, and logging in and out.

AUTH_MODE=password: a session cookie from `POST /api/v1/auth/login`.
AUTH_MODE=header: the user name in AUTH_HEADER, set by a reverse proxy that
authenticates; believed only from TRUSTED_PROXIES.
AUTH_MODE=none: everyone who reaches the server may do everything.

In the first two, requests that change something also send a CSRF token in
`X-CSRF-Token`: the browser sends the cookies on its own, even for a page on
another site, but that page cannot learn the token. Scripts and agents send an
API token instead (`Authorization: Bearer brz_...`), which no browser sends on
its own, so it needs no CSRF token; a `read` token may only read, and record
that its user read something (ADR 0030). A `feed`
token opens nothing here: it travels in the feed's URL, where readers and
logs keep it, so it opens only `/feed`.
"""

import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Annotated, Any, Final, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Request, Response, status
from fastapi.security import APIKeyCookie, HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from brzask.api import problems
from brzask.api.deps import NO_NUL, DbSession, Sessions
from brzask.api.problems import ProblemError
from brzask.config.settings import AuthSettings
from brzask.db.models import TokenScope, User, UserRole
from brzask.services import auth, tokens, users

SESSION_COOKIE = "brzask_session"
CSRF_HEADER = "X-CSRF-Token"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

# A route's `openapi_extra` key: the route only records that its user read
# something, so a `read` or `propose` token may call it (ADR 0030).
RECORDS_READING_KEY: Final = "x-brzask-records-reading"
RECORDS_READING: Final[dict[str, Any]] = {RECORDS_READING_KEY: True}

bearer_token = HTTPBearer(
    auto_error=False,
    description=(
        "An API token from `brzask tokens create`; a read token may only read, and "
        "record a view of a brief."
    ),
)
session_cookie = APIKeyCookie(
    name=SESSION_COOKIE,
    auto_error=False,
    description="Set by POST /api/v1/auth/login. Requests that change something "
    f"also send the CSRF token in {CSRF_HEADER}.",
)


@dataclass
class Auth:
    """How this process authenticates, from AUTH_* settings."""

    settings: AuthSettings
    # From BASE_URL: the path prefix (`/brzask` or "") and the full public address.
    root_path: str = ""
    public_url: str | None = None
    throttle: auth.LoginThrottle = field(default_factory=auth.LoginThrottle)
    # One password check at a time: checking the throttle and counting a failure
    # are then one step, so parallel tries cannot all slip under the limit.
    login_lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def mode(self) -> Literal["password", "header", "none"]:
        return self.settings.mode

    @property
    def secret(self) -> str | None:
        secret = self.settings.session_secret
        return secret.get_secret_value() if secret else None

    def signing_secret(self) -> str:
        """The secret, which the settings require for every mode but none."""
        if self.secret is None:
            raise RuntimeError(f"AUTH_MODE={self.mode} without AUTH_SESSION_SECRET")
        return self.secret

    def open_url(self, profile_id: int, article_id: int, t: int | None = None) -> str:
        """The path that opens an article and records the open in `profile_id`, prefix
        included, at second `t` of a video when given; signed, so it works without
        a session."""
        path = f"{self.root_path}/open?p={profile_id}&id={article_id}"
        if t is not None:
            path = f"{path}&t={t}"
        if self.secret is None:
            return path
        sig = auth.link_signature(self.secret, article_id, t, profile_id=profile_id)
        return f"{path}&sig={sig}"


def get_auth(request: Request) -> Auth:
    current: Auth = request.app.state.auth
    return current


AuthConfig = Annotated[Auth, Depends(get_auth)]
SessionCookie = Annotated[str | None, Depends(session_cookie)]
Bearer = Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_token)]


@dataclass(frozen=True, slots=True)
class Identity:
    """Who a request comes from."""

    actor: str  # as the change log records it: "user:<name>", "token:<name>"
    user_id: int
    username: str
    role: UserRole
    csrf_token: str | None = None  # None when no CSRF check applies (mode none, tokens)
    expires_at: datetime | None = None  # end of a password session
    read_only: bool = False  # a read token
    profile_id: int | None = None  # a token's profile: the only one it reaches


def _of(user: User, **fields: Any) -> Identity:
    return Identity(
        actor=fields.pop("actor", f"user:{user.username}"),
        user_id=user.id,
        username=user.username,
        role=user.role,
        **fields,
    )


def peer(request: Request) -> str | None:
    """The address the connection comes from, not what any header claims."""
    return request.client.host if request.client else None


def proxy_user(request: Request, config: Auth) -> str | None:
    """The user name a trusted proxy sent (mode header), or None."""
    if config.mode != "header" or not auth.is_trusted(
        peer(request), config.settings.trusted_proxies
    ):
        return None
    return request.headers.get(config.settings.header, "").strip() or None


def identify(
    request: Request, session: DbSession, config: Auth, token: str | None
) -> Identity | None:
    """Who sent the request, or None when it is not authenticated.

    A brzask token in `Authorization` is judged alone: a wrong token is not
    saved by a session cookie or a proxy's user sent along. Any other
    `Authorization` header belongs to someone else, such as a proxy passing
    on its own credentials, and is ignored. A disabled user is nobody.
    """
    if config.mode == "none":
        return _of(users.first_admin(session))
    bearer = _brzask_token(request.headers.get("authorization", ""))
    if bearer is not None:
        return _token_identity(session, bearer)
    if config.mode == "header":
        name = proxy_user(request, config)
        user = users.find_enabled(session, name) if name else None
        if name is None or user is None:
            return None
        return _of(user, csrf_token=auth.header_csrf_token(config.signing_secret(), name))
    if token is None:
        return None
    login = auth.current_login(session, token, datetime.now(UTC))
    if login is None:
        return None
    return _of(
        login.user,
        csrf_token=auth.csrf_token(config.signing_secret(), token),
        expires_at=login.expires_at,
    )


def _brzask_token(authorization: str) -> str | None:
    """The token in `Bearer brz_...`, or None for any other value."""
    scheme, _, value = authorization.partition(" ")
    value = value.strip()
    if scheme.lower() != "bearer" or not value.startswith(tokens.TOKEN_PREFIX):
        return None
    return value


def _token_identity(session: DbSession, value: str) -> Identity | None:
    token = tokens.authenticate_token(session, value, datetime.now(UTC))
    if token is None or token.scope is TokenScope.FEED:
        return None
    return _of(
        token.user,
        actor=f"token:{token.name}",
        read_only=token.scope is not TokenScope.WRITE,
        profile_id=token.profile_id,
    )


def records_reading(request: Request) -> bool:
    """Whether the matched route only records that its user read something."""
    route = request.scope.get("route")
    extra = getattr(route, "openapi_extra", None) or {}
    return extra.get(RECORDS_READING_KEY) is True


def require_user(
    request: Request,
    sessions: Sessions,
    config: AuthConfig,
    token: SessionCookie,
    _bearer: Bearer,  # declares the scheme in the document; read in `identify`
) -> None:
    """Let the request through only when it is authenticated (always when AUTH_MODE=none)."""
    # A transaction of its own, committed at once: the route's may last while a
    # site or the embedding API answers, and must not keep the session row
    # locked (its last use may have been written) for that long.
    with sessions.begin() as session:
        identity = identify(request, session, config, token)
        refused = proxy_refusal(request, session, config) if identity is None else None
    if identity is None:
        if refused is not None:
            raise ProblemError(HTTPStatus.FORBIDDEN, refused)
        if config.mode == "header":
            raise ProblemError(
                HTTPStatus.UNAUTHORIZED,
                f"No {config.settings.header} from a trusted proxy; sign in through it.",
            )
        raise ProblemError(HTTPStatus.UNAUTHORIZED, "Log in first.")
    if identity.read_only and request.method not in SAFE_METHODS and not records_reading(request):
        raise ProblemError(HTTPStatus.FORBIDDEN, "This token may only read.")
    if (
        identity.csrf_token is not None
        and request.method not in SAFE_METHODS
        and not auth.same_token(identity.csrf_token, request.headers.get(CSRF_HEADER))
    ):
        raise ProblemError(
            HTTPStatus.FORBIDDEN, f"Missing or wrong {CSRF_HEADER}; reload and try again."
        )
    request.state.identity = identity


def proxy_refusal(request: Request, session: DbSession, config: Auth) -> str | None:
    """Why a trusted proxy's user gets no access, or None when that is not the reason.

    A wrong brzask token is refused as such, whoever the proxy names.
    """
    name = proxy_user(request, config)
    if name is None or _brzask_token(request.headers.get("authorization", "")) is not None:
        return None
    return users.refusal(session, name)


def require_admin(request: Request) -> None:
    """The shared sources, the pipelines and their history are an admin's."""
    identity: Identity = request.state.identity
    if identity.role is not UserRole.ADMIN:
        raise ProblemError(
            HTTPStatus.FORBIDDEN,
            "This account cannot change the shared sources or the pipelines.",
        )


def get_actor(request: Request) -> str:
    """Who to record changes as; set by `require_user`."""
    identity: Identity = request.state.identity
    return identity.actor


Actor = Annotated[str, Depends(get_actor)]


def is_admin(request: Request) -> bool:
    identity: Identity = request.state.identity
    return identity.role is UserRole.ADMIN


# Whether the caller is an admin: only admins bring a dead feed back for everyone.
IsAdmin = Annotated[bool, Depends(is_admin)]


# --- Routes ------------------------------------------------------------------------

router = APIRouter(prefix="/auth", tags=["auth"])


class Credentials(BaseModel):
    username: str = Field(min_length=1, max_length=100, pattern=NO_NUL)
    password: str = Field(min_length=1, max_length=1000, pattern=NO_NUL)


class SessionOut(BaseModel):
    mode: Literal["password", "header", "none"]
    authenticated: bool = Field(description="Whether this request may use the API.")
    user: str | None = Field(None, description="Who is logged in.")
    role: Literal["admin", "member"] | None = Field(None, description="What they may do.")
    detail: str | None = Field(
        None, description="Why a user the proxy names may not log in, and how to fix it."
    )
    csrf_token: str | None = Field(
        description=f"Send in {CSRF_HEADER} with requests that change something."
    )
    expires_at: datetime | None = None


def _client(request: Request, config: Auth) -> str:
    return auth.client_address(
        peer(request), request.headers.get("X-Forwarded-For"), config.settings.trusted_proxies
    )


def _over_https(request: Request, config: Auth) -> bool:
    """Whether the browser reached us over HTTPS: here, at a trusted proxy, or as
    BASE_URL says."""
    if request.url.scheme == "https" or (config.public_url or "").startswith("https://"):
        return True
    if not auth.is_trusted(peer(request), config.settings.trusted_proxies):
        return False
    # The proxy closest to us wrote the last value.
    forwarded = request.headers.get("X-Forwarded-Proto", "").split(",")[-1].strip()
    return forwarded.lower() == "https"


def public_origin(request: Request, config: Auth) -> str:
    """Scheme and host the browser or reader used, e.g. `https://news.example`.

    For absolute links, as in a feed. Those of BASE_URL when it is set;
    otherwise the scheme follows a trusted proxy's X-Forwarded-Proto and the
    host is the Host header the proxy passed on.
    """
    if config.public_url is not None:
        parts = urlsplit(config.public_url)
        return f"{parts.scheme}://{parts.netloc}"
    scheme = "https" if _over_https(request, config) else request.url.scheme
    host = request.headers.get("host") or request.url.netloc
    return f"{scheme}://{host}"


def _set_cookie(request: Request, response: Response, config: Auth, token: str) -> None:
    max_age = int(auth.SESSION_LIFETIME.total_seconds())
    setting = config.settings.cookie_secure
    # Browsers drop a Secure cookie that arrives over plain HTTP, even from
    # localhost (seen in Chrome 155), so `auto` follows how the request came.
    secure = setting == "true" or (setting == "auto" and _over_https(request, config))
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=max_age,
        httponly=True,
        secure=secure,
        samesite="lax",
        path=cookie_path(config),
    )
    if config.root_path:
        # A cookie from before the app moved under its prefix has Path=/; browsers
        # send it last and the server reads the last one, so it would always win.
        response.delete_cookie(SESSION_COOKIE, path="/")


def cookie_path(config: Auth) -> str:
    """The session cookie belongs to the path the app is served at."""
    return f"{config.root_path}/"


@router.post(
    "/login",
    summary="Log in with the password",
    responses=problems.responses(
        HTTPStatus.BAD_REQUEST, HTTPStatus.UNAUTHORIZED, HTTPStatus.TOO_MANY_REQUESTS
    ),
)
def login(
    request: Request,
    response: Response,
    session: DbSession,
    config: AuthConfig,
    credentials: Credentials,
) -> SessionOut:
    """Sets the session cookie. After too many wrong passwords, 429 with Retry-After."""
    if config.mode != "password":
        raise ProblemError(HTTPStatus.BAD_REQUEST, f"AUTH_MODE is {config.mode}: no password.")
    # Counted per address and per user name: guessing one user's password from
    # many addresses is limited too.
    keys = (_client(request, config), f"user:{credentials.username.strip().lower()}")
    with config.login_lock:
        wait = config.throttle.retry_after(*keys)
        if wait is not None:
            raise ProblemError(
                HTTPStatus.TOO_MANY_REQUESTS,
                "Too many wrong passwords; try again later.",
                headers={"Retry-After": str(wait)},
            )
        user = users.authenticate(session, credentials.username, credentials.password)
        if user is None:
            config.throttle.failed(*keys)
            raise ProblemError(HTTPStatus.UNAUTHORIZED, "Wrong user name or password.")
        config.throttle.succeeded(*keys)
    new = auth.log_in(session, user, datetime.now(UTC))
    csrf = auth.csrf_token(config.signing_secret(), new.token)
    _set_cookie(request, response, config, new.token)
    return SessionOut(
        mode=config.mode,
        authenticated=True,
        user=user.username,
        role=user.role.value,
        csrf_token=csrf,
        expires_at=new.expires_at,
    )


@router.post(
    "/logout",
    summary="Log out",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_user)],
    responses=problems.responses(HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN),
)
def logout(
    response: Response, session: DbSession, config: AuthConfig, token: SessionCookie
) -> None:
    """Ends the session, here and wherever its cookie was copied."""
    if token is not None:
        auth.log_out(session, token)
    response.delete_cookie(SESSION_COOKIE, path=cookie_path(config))
    if config.root_path:
        # A cookie set before the app moved under its prefix still has Path=/.
        response.delete_cookie(SESSION_COOKIE, path="/")


@router.get("/session", summary="Whether this browser is logged in")
def get_session_state(request: Request, session: DbSession, config: AuthConfig) -> SessionOut:
    """Never fails: tells the page whether to show the login screen."""
    # Read directly, not as a security dependency: this route needs no login.
    identity = identify(request, session, config, request.cookies.get(SESSION_COOKIE))
    if identity is None:
        return SessionOut(
            mode=config.mode,
            authenticated=False,
            csrf_token=None,
            detail=proxy_refusal(request, session, config),
        )
    return SessionOut(
        mode=config.mode,
        authenticated=True,
        user=identity.username,
        role=identity.role.value,
        csrf_token=identity.csrf_token,
        expires_at=identity.expires_at,
    )
