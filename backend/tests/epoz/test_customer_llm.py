from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.config import Settings
from epoz.checks import customer_llm
from epoz.checks.pkg import ChunkRef
from epoz.checks.rules import Res
from tests.epoz.test_customer_sources import document

CONDITIONS = "Место поставки — склад заказчика. Доставка за счёт поставщика."
CONTRACT = "Место поставки — склад поставщика. Покупатель вывозит товар самостоятельно."


@pytest.mark.parametrize(
    ("update", "accepted"),
    [
        ({}, True),
        ({"criterion": "5.4"}, False),
        ({"contract_quote": CONDITIONS}, False),
        ({"verdict": "fail"}, False),
        ({"verdict": "insufficient"}, False),
    ],
)
async def test_delivery_validates_rule_status_and_quotes(
    monkeypatch: pytest.MonkeyPatch, update: dict[str, Any], accepted: bool
) -> None:
    conditions = document(1, CONDITIONS, "note")
    contract = document(2, CONTRACT, "contract")
    conditions.chunks = [ChunkRef(1, 0, CONDITIONS, 1)]
    contract.chunks = [ChunkRef(2, 0, CONTRACT, 2)]
    ask = AsyncMock(
        return_value=(
            {
                "criterion": "5.3",
                "verdict": "difference",
                "explanation": "Склады поставки различаются.",
                "conditions_quote": CONDITIONS,
                "contract_quote": CONTRACT,
                **update,
            },
            32,
            {"eval_count": 95},
        )
    )
    monkeypatch.setattr(customer_llm, "ask_json", ask)
    res = Res()

    assert (
        await customer_llm.compare_delivery(
            Settings(epoz_use_llm=True, epoz_customer_use_llm=True), res, conditions, contract
        )
        is accepted
    )
    assert ask.await_args.kwargs["model"] == "qwen3:4b"
    assert ask.await_args.kwargs["num_ctx"] == 4096
    assert res.values["model_review"]["eval_count"] == 95
    if accepted:
        assert res.finish("").status == "warn"
        assert [(quote["file_id"], quote["page"]) for quote in res.quotes] == [(1, 1), (2, 2)]
    else:
        assert not res.items
        assert not res.quotes
        assert res.values["model_review"]["state"] == "invalid"


@pytest.mark.parametrize(
    ("rule_quote", "status"),
    [
        ("Документ качества передают вместе с продукцией.", "warn"),
        ("Придуманное требование.", "insufficient"),
    ],
)
async def test_goz_difference_requires_real_regulatory_quote(
    monkeypatch: pytest.MonkeyPatch, rule_quote: str, status: str
) -> None:
    rule = "Документ качества передают вместе с продукцией."
    text = "Документ качества передают через десять дней после поставки продукции."
    contract = document(2, text, "contract")
    contract.chunks = [ChunkRef(2, 0, text, 1)]
    monkeypatch.setattr(
        customer_llm,
        "ask_json",
        AsyncMock(
            return_value=(
                {
                    "clause": "19.2.1",
                    "verdict": "difference",
                    "explanation": "Документ передаётся после поставки.",
                    "rule_quote": rule_quote,
                    "contract_quote": text,
                },
                43,
                {},
            )
        ),
    )
    res = Res()

    await customer_llm.review_goz_clause(Settings(), res, contract, "19.2.1", rule, "")

    assert res.finish("").status == status
    assert bool(res.quotes) is (status == "warn")
