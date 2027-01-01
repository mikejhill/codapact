"""``--pick``: which object the keys belong to, and what an unknown key does."""

from __future__ import annotations

from typing import Any

import pytest

from codapact.core.errors import CodapactError
from codapact.model.api import Api, Operation, OperationKind, PagePagination
from codapact.model.types import (
    Alias,
    Field,
    ListOf,
    MapOf,
    Nullable,
    Primitive,
    Record,
    Ref,
    ScalarKind,
    TypeExpr,
    Union,
    Variant,
)
from codapact.runtime.picking import PickError, drop_keys, picker

TEXT = Primitive(ScalarKind.STRING)


def record(title: str, /, **fields: TypeExpr) -> Record:
    return Record(title, tuple(Field(key, kind, required=False) for key, kind in fields.items()))


API = Api(
    "bank",
    "1",
    types=(
        record("Account", id=TEXT, name=TEXT, note=Nullable(TEXT), owner=Ref("OwnerOrBot")),
        record("Owner", display_name=TEXT),
        record("Bot", label=TEXT),
        Union("OwnerOrBot", (Variant(Ref("Owner")), Variant(Ref("Bot")))),
        Alias("Accounts", ListOf(Ref("Account"))),
        record("One", data=Ref("OneData")),
        record("OneData", account=Ref("Account")),
        record("Many", accounts=Ref("Accounts"), total=TEXT),
        record("MonthData", month=Ref("Month")),
        record("Month", month=TEXT, income=TEXT, note=TEXT, categories=ListOf(Ref("Account"))),
        record("MonthOut", data=Ref("MonthData")),
        record("Loose", rows=ListOf(MapOf(TEXT))),
    ),
    operations=tuple(
        Operation(name, OperationKind.QUERY, (), Ref(result), pagination=paging)
        for name, result, paging in (
            ("one", "One", None),
            ("many", "Many", PagePagination("page", ("accounts",))),
            ("month", "MonthOut", None),
            ("loose", "Loose", None),
        )
    ),
)
ACCOUNT = {"id": "a", "name": "Cash", "owner": {"display_name": "Mo"}, "tags": []}
MONTH = {"month": "May", "income": 5, "categories": [{"id": "c", "name": "Rent", "balance": 1}]}


def pick(value: Any, fields: str, operation: str = "none", **more: Any) -> Any:
    chosen = picker(fields, lambda: API, operation, **more)
    assert chosen is not None
    return chosen.result(value)


@pytest.mark.parametrize("operation", ["one", "none"])
def test_a_wrapped_record_is_picked_from_not_its_wrapper_or_lists(operation: str) -> None:
    value = {"data": {"account": ACCOUNT}}
    assert pick(value, "id, name", operation) == {"id": "a", "name": "Cash"}
    assert pick(value, "account.name", operation) == {"account.name": "Cash"}
    assert pick(value, "data.account.id", operation) == {"data.account.id": "a"}
    versioned = {"data": {"account": ACCOUNT, "server_knowledge": 3}}
    assert pick(versioned, "id", operation) == {"id": "a"}
    assert pick(versioned, "server_knowledge", operation) == {"server_knowledge": 3}


@pytest.mark.parametrize("operation", ["month", "none"])
def test_a_record_with_a_list_is_not_unwrapped_to_the_list(operation: str) -> None:
    value = {"data": {"month": MONTH}}
    assert pick(value, "income", operation) == {"income": 5}
    assert pick(value, "categories[].name", operation) == {"categories[].name": ["Rent"]}
    with pytest.raises(PickError, match=r"'balance'; did you mean categories\[\]\.balance\?"):
        pick(value, "balance", operation)


def test_an_optional_key_the_record_leaves_out_is_null_not_the_nested_one() -> None:
    value = {"data": {"month": {"categories": [{"note": "x"}], "income": 5, "month": "May"}}}
    assert pick(value, "note", "month") == {"note": None}


def test_rows_are_picked_from_their_envelope() -> None:
    value = {"accounts": [ACCOUNT, {"id": "b"}], "total": 2}
    assert pick(value, "id", "many") == [{"id": "a"}, {"id": "b"}]
    assert pick(value, "name", "none") == [{"name": "Cash"}, {"name": None}]
    assert pick(value, "total", "many") == {"total": 2}
    assert pick({"data": {"items": [{"id": 1}], "cursor": 3}}, "id") == [{"id": 1}]
    assert pick([{"id": 1, "x": 2}], "id") == [{"id": 1}]


def test_an_unknown_key_is_an_error_that_says_what_there_is() -> None:
    value = {"accounts": [ACCOUNT], "total": 2}
    with pytest.raises(PickError) as error:
        pick(value, "id,nme", "many")
    assert str(error.value) == (
        "pick: no result has the key 'nme'; did you mean name? "
        "Available keys: id, name, owner, tags, note"
    )
    with pytest.raises(PickError) as error:
        pick(value, "qqq,zzz", "many")
    assert "'qqq', 'zzz'. Available keys: id" in str(error.value)
    assert str(error.value).endswith("accounts, total")  # the keys around the rows count too
    with pytest.raises(PickError, match=r"did you mean owner\.display_name\?"):
        pick(value, "displayName", "many")
    wide = {f"key{n}": n for n in range(40)}
    with pytest.raises(PickError, match=r"key29, \.\.\. \(40 keys\)$"):
        pick(wide, "zzz")


def test_other_spellings_of_a_key_find_it_when_only_one_matches() -> None:
    value = {"display_name": "Mo", "statusCategory": {"iconUrl": "u"}}
    assert pick(value, "displayName,status_category.icon_url") == {
        "displayName": "Mo",
        "status_category.icon_url": "u",
    }
    with pytest.raises(PickError):
        pick({"fooBar": 1, "foo_bar": 2}, "FooBar")
    with pytest.raises(PickError):
        pick({"_": 1}, "-")


def test_what_the_data_cannot_tell_is_not_an_error() -> None:
    assert pick({"owner": None, "id": 1}, "owner.name,owner.tags[].id") == {
        "owner.name": None,
        "owner.tags[].id": None,
    }
    assert pick({"tags": [], "id": 1}, "tags[].id,tags[0].id") == {
        "tags[].id": [],
        "tags[0].id": None,
    }
    assert pick({"tags": None}, "tags[].id,tags[0]") == {"tags[].id": [], "tags[0]": None}
    assert pick([], "id") == []
    assert pick({"user": None}, "id") == {"user": None}
    assert pick({"data": None}, "account.id", "one") == {"data": None}
    assert pick(["a", "b"], "id") == ["a", "b"]
    assert pick("text", "id") == "text"
    assert pick([{"id": 1}, "raw"], "id") == [{"id": 1}, "raw"]


def test_an_empty_list_is_checked_against_the_contract() -> None:
    empty = {"accounts": [], "total": 0}
    assert pick(empty, "id,owner.label", "many") == []
    with pytest.raises(PickError, match="did you mean name"):
        pick(empty, "nme", "many")
    assert pick({"rows": []}, "id", "loose") == []


def test_lists_and_indexes_inside_a_record() -> None:
    value = {"rows": [{"cells": [{"n": 1}, {"n": 2}]}, {"cells": [{"n": 3}]}], "id": 1, "x": {}}
    picked = pick(value, "rows[].cells[].n,rows[-1].cells[0].n")
    assert picked == {"rows[].cells[].n": [1, 2, 3], "rows[-1].cells[0].n": 3}
    for wrong in ("id[0]", "rows[].nope", "rows.cells"):
        with pytest.raises(PickError):
            pick(value, wrong)
    with pytest.raises(CodapactError, match="cannot read"):
        pick(value, "rows[*].id")


def test_the_contract_follows_paging_and_queries() -> None:
    def shown(value: Any, fields: str, query: str) -> Any:
        return pick(value, fields, "many", extract=query)

    assert shown([{"id": 1}], "note", "accounts") == [{"note": None}]
    assert shown([{"id": 1}], "note", "accounts[]") == [{"note": None}]
    assert shown({"id": 1}, "note", "accounts[0]") == {"note": None}
    with pytest.raises(PickError):
        shown([{"id": 1}], "total", "accounts[]")
    items = picker("note,owner.label", lambda: API, "many", items=True)
    assert items is not None
    assert items.item({"id": 1}) == {"note": None, "owner.label": None}
    items.check()
    wrong = picker("nme", None, "many", items=True)
    assert wrong is not None
    wrong.item({"name": 1})
    with pytest.raises(PickError):
        wrong.check()
    assert picker(" , ", lambda: API, "many") is None


def test_slim_covers_both_spellings_and_spares_picked_keys() -> None:
    value = {"avatarUrls": 1, "user": {"avatar_urls": 2, "self": 3, "id": 4}}
    assert drop_keys(value, ("avatarUrls", "self")) == {"user": {"id": 4}}
    keep = picker("user.avatar_urls", None, "none")
    assert drop_keys(value, ("avatarUrls", "self"), keep) == {
        "avatarUrls": 1,
        "user": {"avatar_urls": 2, "id": 4},
    }
    assert drop_keys(value, ("avatarUrls",), keep) is value


def test_items_collected_across_pages_keep_their_contract() -> None:
    def shown(value: Any, fields: str) -> Any:
        return pick(value, fields, "many", items=True)

    assert shown([{"id": 1}], "note") == [{"note": None}]
    for value in ([{"id": 1}], []):
        with pytest.raises(PickError, match="did you mean name"):
            shown(value, "nme")
    none = picker("nme", lambda: API, "many", items=True)
    assert none is not None
    with pytest.raises(PickError):
        none.check()  # an empty stream


def test_lists_of_lists_are_picked_from() -> None:
    assert pick([[{"id": 1, "x": 2}], []], "id") == [[{"id": 1}], []]
    with pytest.raises(PickError):
        pick([[{"id": 1}]], "nme")
    assert pick({"accounts": [[{"id": 1}]]}, "id", "many") == [[{"id": 1}]]


def test_the_contract_rules_out_keys_where_there_is_no_data() -> None:
    with pytest.raises(PickError):
        pick({"accounts": [], "total": 0}, "accounts[].nme", "many")
    with pytest.raises(PickError):
        pick([], "nme", "many", extract="accounts")
    for wrong in ("name[0]", "name.x"):  # a text, not a list or an object
        with pytest.raises(PickError):
            pick({"accounts": [ACCOUNT]}, wrong, "many")
    assert pick({"rows": [], "n": 1}, "rows[].any", "loose") == {"rows[].any": []}


def test_a_wrapper_that_leaves_out_its_own_key_gives_way() -> None:
    api = Api(
        "w",
        "1",
        types=(record("Wrap", name=TEXT, data=Ref("In")), record("In", id=TEXT, name=TEXT)),
        operations=(Operation("get", OperationKind.QUERY, (), Ref("Wrap")),),
    )
    chosen = picker("name", lambda: api, "get")
    assert chosen is not None
    assert chosen.result({"data": {"id": "a", "name": "Cash"}}) == {"name": "Cash"}


def test_a_record_with_an_id_keeps_its_lists() -> None:
    value = {"id": "a", "types": [{"display_name": "x"}]}
    with pytest.raises(PickError, match=r"did you mean types\[\]\.display_name"):
        pick(value, "display_name")


def test_odd_keys_and_huge_indexes_are_pick_errors() -> None:
    with pytest.raises(PickError, match="cannot read"):
        pick([1], f"a[{'9' * 5000}]")
    with pytest.raises(PickError, match="Available keys: 1, b"):
        pick({1: "a", "b": 2}, "zzz")


@pytest.mark.parametrize(
    ("key", "field"),
    [
        ("avatarURLSmall", "avatar_url_small"),
        ("avatar-urls", "avatar_urls"),
        ("icon2x", "icon_2_x"),
        ("16x16", "n16_x_16"),
    ],
)
def test_slim_uses_the_names_records_get(key: str, field: str) -> None:
    assert drop_keys({key: 1, field: 2, "id": 3}, (key,)) == {"id": 3}


def test_slim_keeps_a_key_that_differs_by_its_underscore() -> None:
    assert drop_keys({"_links": 1, "links": 2, "é": 3}, ("_links", "é")) == {"links": 2}


def test_a_query_over_collected_items_keeps_the_contract() -> None:
    def shown(value: Any, fields: str, query: str) -> Any:
        return pick(value, fields, "many", items=True, extract=query)

    assert shown([{"id": 1}], "note", "[]") == [{"note": None}]
    assert shown({"id": 1}, "note", "[0]") == {"note": None}
    with pytest.raises(PickError):
        shown([{"id": 1}], "nme", "[]")


def test_a_key_outside_the_contract_does_not_fail_for_want_of_data() -> None:
    def shown(accounts: Any, fields: str) -> Any:
        return pick({"accounts": accounts, "total": 1}, fields, "many")

    assert shown([{"id": 1, "extra": [{"id": 2}]}], "extra[].id") == [{"extra[].id": [2]}]
    assert shown([{"id": 1, "extra": []}], "extra[].id") == [{"extra[].id": []}]
    assert shown([{"id": 1, "nam": None}], "nam.x") == [{"nam.x": None}]
    assert shown([], "extra[].id") == []


def test_optional_keys_of_records_inside_maps_are_null() -> None:
    api = Api(
        "m",
        "1",
        types=(
            record("Issue", schema=MapOf(Ref("Kind")), id=TEXT),
            record("Kind", type=TEXT, items=TEXT),
            Record("Open", (Field("id", TEXT),), additional=Ref("Kind")),
        ),
        operations=(
            Operation("get", OperationKind.QUERY, (), Ref("Issue")),
            Operation("open", OperationKind.QUERY, (), Ref("Open")),
        ),
    )

    def shown(value: Any, fields: str, operation: str = "get") -> Any:
        chosen = picker(fields, lambda: api, operation)
        assert chosen is not None
        return chosen.result(value)

    issue = {"id": "1", "schema": {"summary": {"type": "string"}}}
    assert shown(issue, "schema.summary.items") == {"schema.summary.items": None}
    for wrong in ("schema.summary.itms", "schema.nothing"):
        with pytest.raises(PickError):
            shown(issue, wrong)
    assert shown({"id": "1", "x": {"type": "t"}}, "x.items", "open") == {"x.items": None}
    with pytest.raises(PickError):
        shown({"id": "1", "schema": None}, "schema.any.itms")


def test_an_untyped_value_leaves_unknown_keys_to_the_data() -> None:
    api = Api(
        "u",
        "1",
        types=(record("Issue", key=TEXT, fields=Primitive(ScalarKind.ANY)),),
        operations=(Operation("get", OperationKind.QUERY, (), Ref("Issue")),),
    )

    def shown(fields: Any, names: str) -> Any:
        chosen = picker(names, lambda: api, "get")
        assert chosen is not None
        return chosen.result({"key": "P-1", "fields": fields})

    assert shown({"statusCategory": 1}, "fields.status_category") == {"fields.status_category": 1}
    assert shown(None, "fields.status") == {"fields.status": None}
    assert shown([], "fields[].name") == {"fields[].name": []}
    for wrong in ("fields.nme", "fields[0]"):
        with pytest.raises(PickError):
            shown({"name": 1}, wrong)


def test_an_index_past_a_missing_text_field_is_refused() -> None:
    with pytest.raises(PickError):
        pick({"accounts": [{"id": "a"}]}, "id,name[0]", "many")
    with pytest.raises(PickError):
        pick({"accounts": [{"id": "a"}]}, "id,note[].x", "many")


def test_optional_and_unknown_keys_of_listed_records() -> None:
    value = {"data": {"month": MONTH}}
    assert pick(value, "categories[].note", "month") == {"categories[].note": [None]}
    with pytest.raises(PickError):
        pick(value, "categories[].nte", "month")
    assert drop_keys(value, ()) is value


@pytest.mark.parametrize("operation", ["month", "none"])
@pytest.mark.parametrize("more", [{}, {"server_knowledge": 3}])
def test_a_record_that_shares_its_wrappers_name(operation: str, more: dict[str, int]) -> None:
    value = {"data": {"month": MONTH, **more}}
    assert pick(value, "month,income", operation) == {"month": "May", "income": 5}
    assert pick(value, "month.month,month.income", operation) == {
        "month.month": "May",
        "month.income": 5,
    }
    if not more:
        assert pick(value, "month", operation) == {"month": "May"}
        with pytest.raises(PickError, match="'incme'; did you mean income"):
            pick(value, "month,incme", operation)


def test_a_list_that_shares_its_wrappers_name_stays_inside_it() -> None:
    value = {"tags": [{"tags": 1, "id": 2}]}
    assert pick(value, "tags") == {"tags": value["tags"]}


def test_keys_the_api_left_out_are_explained() -> None:
    chosen = picker("id,note", lambda: API, "many")
    assert chosen is not None
    assert chosen.result({"accounts": [{"id": 1}]}) == [{"id": 1, "note": None}]
    assert chosen.left_out().startswith("No result has 'note', which reads as null. The API may")
    chosen = picker("id,note", lambda: API, "many")
    assert chosen is not None
    chosen.result({"accounts": [{"id": 1}, {"note": None}]})
    assert chosen.left_out() == ""
    # Sent on request only, like the fields of a Jira issue search.
    with pytest.raises(PickError, match=r"'owner\.nme'.*name the key there"):
        pick({"accounts": [{"id": 1}]}, "owner.nme", "many")
    with pytest.raises(PickError) as error:
        pick({"accounts": [{"id": 1}]}, "nme", "many")
    assert "name the key there" not in str(error.value)
