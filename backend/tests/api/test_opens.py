from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from brzask.db.models import Article, ProfileArticle
from brzask.services.auth import link_signature
from tests.api.conftest import SECRET
from tests.factories import Factories


def opened_at(session: Session, article: Article) -> object:
    session.expire_all()
    return session.scalar(
        select(ProfileArticle.opened_at).where(ProfileArticle.article_id == article.id)
    )


@pytest.fixture
def no_redirects(client: TestClient) -> TestClient:
    client.follow_redirects = False
    return client


def test_first_open_redirects_and_records(
    no_redirects: TestClient, make: Factories, session: Session
) -> None:
    article = make.article(link="https://news.example/story", digest_date=date(2026, 10, 21))
    session.commit()

    response = no_redirects.get("/open", params={"id": article.id})

    assert response.status_code == 302
    assert response.headers["location"] == "https://news.example/story"
    assert response.headers["cache-control"] == "no-store"
    assert opened_at(session, article) is not None


def test_repeated_opens_keep_the_first(
    no_redirects: TestClient, make: Factories, session: Session
) -> None:
    article = make.article(link="https://news.example/story")
    session.commit()

    no_redirects.get("/open", params={"id": article.id})
    first = opened_at(session, article)
    response = no_redirects.get("/open", params={"id": article.id})

    assert response.status_code == 302
    assert response.headers["location"] == "https://news.example/story"
    assert opened_at(session, article) == first


def test_head_redirects_without_recording(
    no_redirects: TestClient, make: Factories, session: Session
) -> None:
    article = make.article(link="https://news.example/story")
    session.commit()

    response = no_redirects.head("/open", params={"id": article.id})

    assert response.status_code == 302
    assert response.headers["location"] == "https://news.example/story"
    assert opened_at(session, article) is None


def test_unknown_or_missing_id(no_redirects: TestClient) -> None:
    assert no_redirects.get("/open", params={"id": 999999}).status_code == 404
    assert no_redirects.get("/open").status_code == 422
    assert no_redirects.get("/open", params={"id": "x"}).status_code == 422


def test_never_redirects_to_a_non_web_link(
    no_redirects: TestClient, make: Factories, session: Session
) -> None:
    article = make.article(link="javascript:alert(1)")
    session.commit()

    response = no_redirects.get("/open", params={"id": article.id})

    assert response.status_code == 400
    assert "location" not in response.headers
    assert opened_at(session, article) is None


def test_articles_carry_their_open_url(client: TestClient, make: Factories) -> None:
    article = make.article(digest_date=date(2026, 10, 21))

    body = client.get("/api/v1/profiles/main/digests/2026-10-21").json()

    assert body["articles"][0]["open_url"] == f"/open?p={make.default_profile().id}&id={article.id}"


@pytest.mark.parametrize("base_url_setting", ["https://h.example/brzask"])
def test_open_url_carries_the_prefix(client: TestClient, make: Factories) -> None:
    article = make.article(digest_date=date(2026, 10, 21))

    body = client.get("/brzask/api/v1/profiles/main/digests/2026-10-21").json()

    assert (
        body["articles"][0]["open_url"]
        == f"/brzask/open?p={make.default_profile().id}&id={article.id}"
    )
    assert client.get(body["articles"][0]["open_url"], follow_redirects=False).status_code == 302


VIDEO = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


def test_open_with_t_redirects_to_the_timestamp(
    no_redirects: TestClient, make: Factories, session: Session
) -> None:
    article = make.article(link=VIDEO, digest_date=date(2026, 11, 16))
    session.commit()

    response = no_redirects.get("/open", params={"id": article.id, "t": 754})

    assert response.status_code == 302
    assert response.headers["location"] == f"{VIDEO}&t=754s"
    assert opened_at(session, article) is not None


def test_t_is_within_a_day(no_redirects: TestClient, make: Factories, session: Session) -> None:
    article = make.article(link=VIDEO)
    session.commit()

    for t in (-1, 86_401, "x"):
        assert no_redirects.get("/open", params={"id": article.id, "t": t}).status_code == 422
    assert opened_at(session, article) is None


@pytest.mark.parametrize("auth_settings", ["password"], indirect=True)
def test_signature_for_one_t_does_not_open_another(
    no_redirects: TestClient, make: Factories, session: Session
) -> None:
    article = make.article(link=VIDEO)
    session.commit()
    sig = link_signature(SECRET, article.id, 754)

    assert no_redirects.get(f"/open?id={article.id}&t=754&sig={sig}").status_code == 302
    assert no_redirects.get(f"/open?id={article.id}&t=755&sig={sig}").status_code == 401
    assert no_redirects.get(f"/open?id={article.id}&sig={sig}").status_code == 401


@pytest.mark.parametrize("auth_settings", ["password"], indirect=True)
def test_signature_without_t_does_not_accept_a_t(
    no_redirects: TestClient, make: Factories, session: Session
) -> None:
    article = make.article(link=VIDEO)
    session.commit()
    sig = link_signature(SECRET, article.id)

    assert no_redirects.get(f"/open?id={article.id}&t=754&sig={sig}").status_code == 401
    assert no_redirects.head(f"/open?id={article.id}&t=754&sig={sig}").status_code == 401
    assert opened_at(session, article) is None
    assert no_redirects.get(f"/open?id={article.id}&sig={sig}").status_code == 302


@pytest.mark.parametrize("auth_settings", ["password"], indirect=True)
def test_a_signed_link_records_the_open_in_its_profile(
    no_redirects: TestClient, make: Factories, session: Session
) -> None:
    fun = make.profile(make.owner(), "fun")
    article = make.article(profile=fun)
    make.reader_row(article)  # also in `main`, unopened there
    session.commit()
    sig = link_signature(SECRET, article.id, profile_id=fun.id)

    response = no_redirects.get("/open", params={"p": fun.id, "id": article.id, "sig": sig})

    assert response.status_code == 302
    assert make.reader(article, fun).opened_at is not None
    assert make.reader(article).opened_at is None


@pytest.mark.parametrize("auth_settings", ["password"], indirect=True)
def test_an_old_link_without_p_records_in_the_default_profile(
    no_redirects: TestClient, make: Factories, session: Session
) -> None:
    article = make.article()
    session.commit()
    sig = link_signature(SECRET, article.id)

    response = no_redirects.get("/open", params={"id": article.id, "sig": sig})

    assert response.status_code == 302
    assert make.reader(article).opened_at is not None


@pytest.mark.parametrize("auth_settings", ["password"], indirect=True)
def test_a_signature_for_another_profile_does_not_open(
    no_redirects: TestClient, make: Factories, session: Session
) -> None:
    fun = make.profile(make.owner(), "fun")
    article = make.article(profile=fun)
    session.commit()
    main_sig = link_signature(SECRET, article.id, profile_id=make.default_profile().id)

    response = no_redirects.get("/open", params={"p": fun.id, "id": article.id, "sig": main_sig})

    assert response.status_code == 401
    assert make.reader(article, fun).opened_at is None


@pytest.mark.parametrize("auth_settings", ["password"], indirect=True)
def test_an_unsigned_link_tells_nobody_which_profiles_exist(
    no_redirects: TestClient, make: Factories, session: Session
) -> None:
    article = make.article()
    session.commit()
    known = make.default_profile().id

    for profile_id in (known, known + 1000):
        response = no_redirects.get("/open", params={"p": profile_id, "id": article.id})
        assert response.status_code == 401
