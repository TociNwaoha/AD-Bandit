import pytest
from sqlalchemy.exc import IntegrityError

from tests.conftest import Shop, sql


def test_memory_is_corrected_and_forgotten(shop: Shop) -> None:
    brand = shop.owner.post(f"{shop.path}/brands", {"name": "Bean", "profile": {"products": ["x"]}})
    url = f"{shop.path}/brands/{brand['id']}/memories"
    old = shop.owner.post(url, {"kind": "fact", "content": "Ships in 5 days"})
    new = shop.owner.post(
        f"{url}?replaces={old['id']}", {"kind": "fact", "content": "Ships in 2 days"}
    )
    shop.owner.post(f"{url}?replaces={old['id']}", {"kind": "fact", "content": "?"}, 409)
    assert [m["id"] for m in shop.owner.get(url)] == [new["id"]]
    assert len(shop.owner.get(f"{url}?include_replaced=true")) == 2
    shop.owner.call("DELETE", f"{url}/{new['id']}", 204)
    assert shop.owner.get(url) == []


def test_experiment_keeps_what_went_wrong(shop: Shop) -> None:
    change = shop.request_launch(shop.draft())[0]
    brand = shop.owner.post(f"{shop.path}/brands", {"name": "Bean"})
    url = f"{shop.path}/brands/{brand['id']}/experiments"
    started = shop.owner.post(
        url, {"hypothesis": "Humor sells", "expected": "+10% clicks", "change_id": change["id"]}
    )
    result = {"verdict": "failed", "outcome": "-4% clicks", "what_went_wrong": "Joke was unclear"}
    shop.owner.post(f"{url}/{started['id']}/result", result, 200)
    shop.owner.post(f"{url}/{started['id']}/result", result, 409)
    assert shop.owner.get(url)[0]["what_went_wrong"] == "Joke was unclear"


def test_agent_lessons_need_evidence(shop: Shop) -> None:
    brand = shop.owner.post(f"{shop.path}/brands", {"name": "Bean"})
    with pytest.raises(IntegrityError, match="evidence"):
        sql(
            """INSERT INTO brand_memories
                 (id, workspace_id, brand_id, kind, content, source, created_at)
               VALUES (gen_random_uuid(), :w, :b, 'lesson', 'Red wins', 'agent', now())""",
            w=shop.id,
            b=brand["id"],
        )
