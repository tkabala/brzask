"""API tokens, stored as hashes."""

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from brzask.db.models import ApiToken, TokenScope, User


class ApiTokenRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def add(
        self,
        *,
        user_id: int,
        profile_id: int,
        name: str,
        prefix: str,
        token_hash: str,
        scope: TokenScope,
    ) -> ApiToken:
        token = ApiToken(
            user_id=user_id,
            profile_id=profile_id,
            name=name,
            prefix=prefix,
            token_hash=token_hash,
            scope=scope,
        )
        self.session.add(token)
        self.session.flush()
        return token

    def get_by_name(self, user_id: int, name: str) -> ApiToken | None:
        query = select(ApiToken).where(ApiToken.user_id == user_id, ApiToken.name == name)
        return self.session.scalars(query).one_or_none()

    def find_usable(self, token_hash: str) -> ApiToken | None:
        """The token with this hash, unless it was revoked."""
        query = select(ApiToken).where(
            ApiToken.token_hash == token_hash, ApiToken.revoked_at.is_(None)
        )
        return self.session.scalars(query).one_or_none()

    def find(self) -> Sequence[ApiToken]:
        query = select(ApiToken).join(ApiToken.user).order_by(User.username, ApiToken.name)
        return self.session.scalars(query).all()

    def touch(self, token: ApiToken, used_at: datetime) -> None:
        token.last_used_at = used_at
        self.session.flush()

    def revoke(self, token: ApiToken, revoked_at: datetime) -> None:
        if token.revoked_at is None:
            token.revoked_at = revoked_at
            self.session.flush()
