"""Data access, one repository per aggregate.

Repositories take a `Session`, flush when callers need generated values, and
never commit: the service calling them owns the transaction. Time windows are
passed in as explicit `since` timestamps rather than computed from `now()`, so
the same queries work when re-running past days.
"""

from brzask.repositories.articles import ArticleRepository
from brzask.repositories.briefs import BriefRepository
from brzask.repositories.changes import ChangeRepository
from brzask.repositories.contents import ContentRepository
from brzask.repositories.conversations import ConversationRepository
from brzask.repositories.deep_dives import DeepDiveRepository
from brzask.repositories.embeddings import EmbeddingRepository
from brzask.repositories.interests import InterestRepository
from brzask.repositories.login_sessions import LoginSessionRepository
from brzask.repositories.profile_articles import ProfileArticleRepository
from brzask.repositories.runs import RunRepository
from brzask.repositories.settings import SettingRepository
from brzask.repositories.sources import SourceRepository
from brzask.repositories.subscriptions import SubscriptionRepository
from brzask.repositories.tokens import ApiTokenRepository
from brzask.repositories.users import UserRepository

__all__ = [
    "ApiTokenRepository",
    "ArticleRepository",
    "BriefRepository",
    "ChangeRepository",
    "ContentRepository",
    "ConversationRepository",
    "DeepDiveRepository",
    "EmbeddingRepository",
    "InterestRepository",
    "LoginSessionRepository",
    "ProfileArticleRepository",
    "RunRepository",
    "SettingRepository",
    "SourceRepository",
    "SubscriptionRepository",
    "UserRepository",
]
