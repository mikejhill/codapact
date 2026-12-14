from __future__ import annotations

import argparse
import dataclasses
import io
import json

import jsonschema
import pytest

from codapact.core.errors import ConfigError, TransportError
from codapact.core.net import HttpRequest, HttpResponse
from codapact.model import AuthKind, AuthScheme, Literal, ParamLocation, Primitive, ScalarKind
from codapact.runtime import (
    ApiError,
    AuthError,
    ChainAuth,
    Credential,
    EnvAuth,
    GraphQLResponseError,
    Retry,
    RuntimeClient,
    StaticAuth,
    ValidationError,
)
from codapact.runtime.arguments import NULL, UNSET, call_args
from codapact.runtime.cli import CliRuntime, compact, json_present, json_value, render
from codapact.runtime.codec import Codec
from codapact.shaping.engine import Shaper
from tests.support import FakeTransport, Library, Petstore, json_response, library_api, petstore_api

AUTH = StaticAuth({"token": "secret"})


def petstore_client(handler=None, **options) -> tuple[RuntimeClient, FakeTransport]:
    api = (
        Shaper()
        .apply(
            petstore_api(),
            [{"paginate": {"operations": ["list_pets"], "next": "next_cursor", "items": "items"}}],
        )
        .api
    )
    assert api is not None
    transport = FakeTransport(handler or Petstore())
    options.setdefault("auth", AUTH)
    options.setdefault("middleware", ())
    return RuntimeClient(api, transport=transport, **options), transport


# ---------------------------------------------------------------- codec


def test_codec_maps_wire_names_and_validates() -> None:
    codec = Codec(petstore_api())
    from codapact.model import Ref

    owner = codec.encode({"name": "Ann", "contact_email": "a@b"}, Ref("Owner"))
    assert owner == {"name": "Ann", "contactEmail": "a@b"}
    assert codec.decode(owner, Ref("Owner")) == {"name": "Ann", "contact_email": "a@b"}
    pet = {"id": 1, "name": "M", "status": "available", "extra": True}
    assert codec.decode(pet, Ref("Pet"))["extra"] is True  # unknown fields survive decoding
    with pytest.raises(ValidationError, match=r"\$.status"):
        codec.decode({**pet, "status": "lost"}, Ref("Pet"))
    with pytest.raises(ValidationError, match=r"\$.name: needs at least 1"):
        codec.encode({"id": 1, "name": "", "status": "sold"}, Ref("Pet"))
    with pytest.raises(ValidationError, match="is required"):
        codec.encode({"id": 1}, Ref("Pet"))


def test_codec_unions_by_discriminator() -> None:
    api = library_api()
    codec = Codec(api)
    from codapact.model import Ref

    decoded = codec.decode({"__typename": "Author", "name": "U"}, Ref("DashboardDataResults"))
    assert decoded == {"typename": "Author", "name": "U"}
    with pytest.raises(ValidationError, match="no variant"):
        codec.decode({"__typename": "Robot"}, Ref("DashboardDataResults"))


# ---------------------------------------------------------------- http adapter


def test_http_call_builds_request_and_decodes() -> None:
    client, transport = petstore_client()
    page = client.call("list_pets", {"limit": 2, "status": ["available", "sold"]})
    assert [p["name"] for p in page["items"]] == ["Miso", "Tofu"]
    request = transport.requests[0]
    assert (
        request.url == "https://petstore.example.com/v1/pets?limit=2&status=available&status=sold"
    )
    assert request.headers["Authorization"] == "Bearer secret"
    assert request.headers["User-Agent"].startswith("codapact/")


def test_http_body_errors_and_text() -> None:
    client, transport = petstore_client()
    created = client.call("create_pet", {"body": {"name": "Ramen"}})
    assert created["id"] == 6 and json.loads(transport.requests[0].body or b"") == {"name": "Ramen"}
    with pytest.raises(ApiError) as caught:
        client.call("get_pet", {"pet_id": 99})
    assert caught.value.status == 404 and caught.value.error == "not_found"
    assert caught.value.payload == {"message": "no such pet"}
    assert client.call("delete_pet", {"pet_id": 1}) is None
    assert client.call("health", {}) == "ok"


def test_arguments_are_validated_before_sending() -> None:
    client, transport = petstore_client()
    with pytest.raises(ValidationError, match="must be <= 100"):
        client.call("list_pets", {"limit": 500})
    with pytest.raises(ValidationError, match="unknown arguments"):
        client.call("list_pets", {"color": "red"})
    with pytest.raises(ValidationError, match="is required"):
        client.call("get_pet", {})
    assert transport.requests == []


def test_pagination_follows_cursors() -> None:
    client, _ = petstore_client()
    names = [pet["name"] for pet in client.paginate("list_pets", {"limit": 2})]
    assert names == ["Miso", "Tofu", "Natto", "Udon", "Soba"]
    assert len(list(client.paginate("list_pets", {"limit": 2}, max_items=3))) == 3


def test_auth_failures_and_alternatives() -> None:
    client, _ = petstore_client(auth=StaticAuth({}))
    with pytest.raises(AuthError, match="token"):
        client.call("get_pet", {"pet_id": 1})
    assert client.call("health", {}) == "ok"  # anonymous alternative


def test_auth_providers() -> None:
    bearer = AuthScheme("token", AuthKind.BEARER)
    basic = AuthScheme("basic-auth", AuthKind.BASIC)
    env = EnvAuth(
        "PET", {"PET_TOKEN": "t", "PET_BASIC_AUTH_USERNAME": "u", "PET_BASIC_AUTH_PASSWORD": "p"}
    )
    assert env.credential(bearer) == Credential("t")
    assert env.credential(basic) == Credential("p", "u")
    assert repr(Credential("t")) == "Credential(<redacted>)"
    chain = ChainAuth((StaticAuth({}), env))
    assert chain.credential(bearer) == Credential("t")
    assert ChainAuth().credential(bearer) is None


def test_api_key_locations() -> None:
    import dataclasses

    api = petstore_api()
    api = dataclasses.replace(
        api, auth_schemes=(AuthScheme("token", AuthKind.API_KEY, ParamLocation.QUERY, "key"),)
    )
    transport = FakeTransport(lambda r: json_response(200, {"items": []}))
    client = RuntimeClient(api, transport=transport, auth=AUTH, middleware=())
    client.call("list_pets", {})
    assert transport.requests[0].url.endswith("/pets?key=secret")


def test_retry_only_idempotent_and_honors_retry_after() -> None:
    attempts = []

    def flaky(request: HttpRequest) -> HttpResponse:
        attempts.append(request.method)
        if len(attempts) < 3:
            return json_response(503, None, {"Retry-After": "1"})
        return Petstore()(request)

    sleeps: list[float] = []
    client, _ = petstore_client(flaky, middleware=(Retry(sleep=sleeps.append),))
    assert client.call("get_pet", {"pet_id": 1})["name"] == "Miso"
    assert attempts == ["GET"] * 3 and sleeps == [1.0, 1.0]
    attempts.clear()
    with pytest.raises(ApiError):
        client.call("create_pet", {"body": {"name": "x"}})
    assert attempts == ["POST"]


def test_retry_on_transport_errors() -> None:
    calls = []

    def broken(request: HttpRequest) -> HttpResponse:
        calls.append(1)
        raise TransportError("down")

    client, _ = petstore_client(broken, middleware=(Retry(sleep=lambda _: None, max_retries=1),))
    with pytest.raises(TransportError):
        client.call("get_pet", {"pet_id": 1})
    assert len(calls) == 2


def test_client_requires_base_url() -> None:
    import dataclasses

    with pytest.raises(ConfigError, match="base_url"):
        RuntimeClient(dataclasses.replace(petstore_api(), servers=()))
    with pytest.raises(ConfigError):
        RuntimeClient(petstore_api(), base_url="ftp://nope")


# ---------------------------------------------------------------- graphql adapter


def library_client(handler=None) -> tuple[RuntimeClient, FakeTransport]:
    transport = FakeTransport(handler or Library())
    return RuntimeClient(library_api(), transport=transport, auth=AUTH, middleware=()), transport


def test_graphql_call_sends_document_and_unwraps() -> None:
    client, transport = library_client()
    books = client.call("book_titles", {"genre": "FICTION"})
    assert books == [
        {"id": "1", "title": "The Dispossessed", "genre": "FICTION"},
        {"id": "2", "title": "Earthsea", "genre": "FICTION"},
    ]
    payload = json.loads(transport.requests[0].body or b"")
    assert payload["operationName"] == "BookTitles" and payload["variables"] == {"genre": "FICTION"}


def test_graphql_unions_decode() -> None:
    client, _ = library_client()
    data = client.call("dashboard", {})
    assert data["featured"]["author"] == {"name": "Ursula"}
    assert {r["typename"] for r in data["results"]} == {"Book", "Author"}


def test_graphql_errors_surface() -> None:
    client, _ = library_client(
        lambda r: json_response(200, {"data": None, "errors": [{"message": "boom"}]})
    )
    with pytest.raises(GraphQLResponseError, match="boom"):
        client.call("dashboard", {})
    client, _ = library_client(lambda r: json_response(500, {"data": None}))
    with pytest.raises(ApiError):
        client.call("dashboard", {})
    refused = {"data": None, "errors": [{"message": "unauthorized"}]}
    client, _ = library_client(lambda r: json_response(401, refused))
    with pytest.raises(ApiError) as caught:
        client.call("dashboard", {})
    assert caught.value.status == 401
    client, _ = library_client(lambda r: HttpResponse(403, {}, b"<html>denied</html>"))
    with pytest.raises(ApiError) as caught:
        client.call("dashboard", {})
    assert caught.value.status == 403
    moved = HttpResponse(302, {"Location": "/login?key=SECRET"}, b"")
    client, _ = library_client(lambda r: moved)
    with pytest.raises(ApiError) as caught:
        client.call("dashboard", {})
    assert caught.value.status == 302 and "SECRET" not in str(caught.value)


# ---------------------------------------------------------------- helpers and cli runtime


def test_call_args_rebuilds_flattened_params() -> None:
    assert call_args({"a": 1, "b": UNSET}) == {"a": 1}
    assert call_args({}, {"body": {"x": UNSET}}) == {}
    assert call_args({}, {"body": {"x": UNSET}}, required=frozenset({"body"})) == {"body": {}}
    assert call_args({}, {"body": {"x": None}}) == {"body": {"x": None}}
    assert not UNSET and repr(UNSET) == "UNSET"


def test_cli_runtime_settings_precedence(tmp_path) -> None:
    config = tmp_path / "petstore" / "config.json"
    config.parent.mkdir()
    config.write_text(json.dumps({"base_url": "https://file", "timeout": 5, "allow_private": True}))
    runtime = CliRuntime(
        "petstore",
        "PETSTORE",
        {"XDG_CONFIG_HOME": str(tmp_path), "PETSTORE_BASE_URL": "https://env"},
    )
    args = argparse.Namespace(base_url=None, timeout=None, config=None)
    settings = runtime.settings(args)
    assert settings["base_url"] == "https://env" and settings["timeout"] == 5.0
    assert settings["allow_private"] is True
    args.base_url = "https://flag"
    assert runtime.settings(args)["base_url"] == "https://flag"
    config.write_text(json.dumps({"token": "nope"}))
    with pytest.raises(Exception, match="allowed keys"):
        runtime.settings(args)


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (ValidationError("$", "bad"), 2),
        (AuthError("no"), 3),
        (TransportError("down"), 4),
        (ApiError("op", 500, None, {"m": 1}), 1),
        (GraphQLResponseError("op", [{"message": "x"}], None), 1),
    ],
)
def test_cli_runtime_exit_codes(error: Exception, code: int) -> None:
    runtime = CliRuntime("p", "P", {})
    args = argparse.Namespace(base_url=None, timeout=None, config=None, output="json")

    def handler(client, args):
        raise error

    err = io.StringIO()
    assert (
        runtime.run(args, lambda options: None, handler, stdout=io.StringIO(), stderr=err) == code
    )
    assert err.getvalue().startswith("p: ")


def test_cli_render_formats() -> None:
    out = io.StringIO()
    render({"a": [1]}, "yaml", out)
    render("text", "raw", out)
    render({"b": 2}, "json", out)
    render(None, "json", out)
    assert out.getvalue() == 'a:\n- 1\ntext\n{\n  "b": 2\n}\n'
    assert compact({"a": None, "b": 0}) == {"b": 0}
    assert json_value('{"x": 1}') == {"x": 1}
    with pytest.raises(argparse.ArgumentTypeError):
        json_value("{")


def test_cli_null_is_kept_apart_from_not_given() -> None:
    assert json_value("null") is NULL and json_value('"null"') == "null"
    assert repr(NULL) == "NULL" and type(NULL)() is NULL
    assert json_present("[]") == []
    with pytest.raises(argparse.ArgumentTypeError, match="null is not allowed"):
        json_present("null")
    assert compact({"a": None, "b": NULL, "c": "null"}) == {"b": None, "c": "null"}


def test_none_is_null_only_for_nullable_params() -> None:
    client, transport = library_client()
    client.call("book_titles", {"genre": None})  # GraphQL arguments are nullable
    payload = json.loads(transport.requests[0].body or b"")
    assert payload["variables"] == {"genre": None}
    client, transport = petstore_client()
    client.call("list_pets", {"limit": None})  # not nullable: None leaves it out
    assert "limit" not in transport.requests[0].url


def test_null_is_refused_or_omitted_where_the_request_cannot_carry_it() -> None:
    client, transport = petstore_client()
    with pytest.raises(ValidationError, match="cannot be null"):
        client.call("get_pet", {"pet_id": None})  # a required path parameter
    assert transport.requests == []
    api = petstore_api()
    form = dataclasses.replace(
        api,
        operations=tuple(
            dataclasses.replace(
                o,
                params=(
                    dataclasses.replace(
                        o.params[0], type=Primitive(ScalarKind.ANY), required=False
                    ),
                ),
                bindings=tuple(
                    dataclasses.replace(b, request_media_type="application/x-www-form-urlencoded")
                    for b in o.bindings
                ),
            )
            if o.name == "create_pet"
            else o
            for o in api.operations
        ),
    )
    created = {"id": 1, "name": "x", "status": "available"}
    transport = FakeTransport(lambda r: json_response(201, created))
    client = RuntimeClient(form, transport=transport, auth=AUTH, middleware=())
    client.call("create_pet", {"body": None})  # a form body cannot be null: omitted
    assert transport.requests[0].body is None


@pytest.mark.parametrize("body", [Primitive(ScalarKind.ANY), Literal(None)])
def test_a_body_that_admits_null_sends_null(body) -> None:
    api = petstore_api()
    api = dataclasses.replace(
        api,
        operations=tuple(
            dataclasses.replace(
                o, params=(dataclasses.replace(o.params[0], type=body, required=False),)
            )
            if o.name == "create_pet"
            else o
            for o in api.operations
        ),
    )
    transport = FakeTransport(
        lambda r: json_response(201, {"id": 1, "name": "x", "status": "available"})
    )
    client = RuntimeClient(api, transport=transport, auth=AUTH, middleware=())
    client.call("create_pet", {"body": None})
    assert transport.requests[0].body == b"null"


def test_next_page_links_yield_their_cursor() -> None:
    from codapact.runtime.client import _cursor
    from tests.support import petstore_api

    api = petstore_api()
    op = next(o for o in api.operations if o.name == "list_pets")
    link = "/wiki/api/v2/pages?limit=2&cursor=eyJpZCI6MTJ9"
    assert _cursor(api, link, op, "cursor") == "eyJpZCI6MTJ9"
    assert _cursor(api, "https://x.example/pages?limit=2", op, "cursor") is None  # ends paging
    assert _cursor(api, "https://x.example/pages", op, "cursor") is None
    assert _cursor(api, "/p?cursor=a&cursor=b", op, "cursor") is None  # ambiguous: stop
    assert _cursor(api, "/p?cursor=a&cursor=a", op, "cursor") == "a"  # repeats agree
    assert _cursor(api, "/p?cursor=a&cursor=", op, "cursor") is None  # a blank: stop
    assert _cursor(api, "./p?cursor=%20", op, "cursor") is None
    assert _cursor(api, "HTTP://[broken/p?cursor=7", op, "cursor") is None  # malformed
    assert _cursor(api, "./p?cursor=a", op, "cursor") == "a"
    assert _cursor(api, "HTTPS://x.example/p?cursor=a", op, "cursor") == "a"
    assert _cursor(api, "abc==", op, "cursor") == "abc=="  # a bare cursor is used as is
    assert _cursor(api, "page=2?rev=7", op, "cursor") == "page=2?rev=7"  # opaque, not a link
    assert _cursor(api, "/abc+=", op, "cursor") == "/abc+="  # base64 may start with a slash
    assert _cursor(api, 7, op, "cursor") == 7


def test_link_cursors_decode_to_an_integer_param() -> None:
    import dataclasses

    from codapact.model.types import Nullable, Primitive, ScalarKind
    from codapact.runtime.client import _cursor
    from tests.support import petstore_api

    api = petstore_api()
    op = next(o for o in api.operations if o.name == "list_pets")
    params = tuple(
        dataclasses.replace(p, type=Nullable(Primitive(ScalarKind.INTEGER)))
        if p.name == "cursor"
        else p
        for p in op.params
    )
    numbered = dataclasses.replace(op, params=params)
    assert _cursor(api, "/pets?cursor=7", numbered, "cursor") == 7
    assert _cursor(api, "/pets?cursor=x7", numbered, "cursor") is None  # not a number: stop
    assert _cursor(api, "/pets?cursor=-7", numbered, "cursor") == -7
    assert _cursor(api, "/pets?cursor=0", numbered, "cursor") == 0
    assert _cursor(api, "/pets?cursor=%C2%B2", numbered, "cursor") is None
    assert _cursor(api, "./p?cursor=-" + "9" * 5000, numbered, "cursor") is None  # too long


def test_empty_cursors_end_paging_but_zero_does_not() -> None:
    from codapact.runtime.client import _ended

    assert all(_ended(c) for c in (None, False, "", [], {}))
    assert not any(_ended(c) for c in (0, 0.0, "0", "a", [1]))


def test_sends_null_follows_the_binding_that_runs() -> None:
    from codapact.model import Alias, Nullable, Ref
    from codapact.model.api import CustomBinding, is_json_media
    from codapact.model.rewrite import sends_null

    api = petstore_api()
    listing = api.operation("list_pets")
    nullable = Nullable(Primitive(ScalarKind.INTEGER))
    assert not sends_null(api, listing, "limit", nullable)  # a query value drops null
    custom = dataclasses.replace(listing, bindings=(CustomBinding("rpc"), *listing.bindings))
    assert sends_null(api, custom, "limit", nullable)  # the custom handler gets None
    assert not sends_null(api, custom, "limit", Primitive(ScalarKind.STRING))
    unbound = dataclasses.replace(listing, bindings=())
    assert sends_null(api, unbound, "limit", nullable)
    graphql_binding = library_api().operation("book_titles").bindings[0]
    both = dataclasses.replace(listing, bindings=(*listing.bindings, graphql_binding))
    assert not sends_null(api, both, "limit", nullable)  # HTTP runs before GraphQL
    alone = dataclasses.replace(listing, bindings=(graphql_binding,))
    assert sends_null(api, alone, "limit", nullable)
    assert is_json_media(None) and is_json_media("application/vnd.api+json; charset=utf-8")
    assert not is_json_media("model/gltf+json") and not is_json_media("text/plain")
    graphql = library_api()
    titles = graphql.operation("book_titles")
    graphql = dataclasses.replace(
        graphql, types=(*graphql.types, Alias("DateTime", Primitive(ScalarKind.ANY)))
    )
    # GraphQL custom scalars alias the any scalar; only an explicit Nullable takes null.
    assert not sends_null(graphql, titles, "genre", Ref("DateTime"))
    assert sends_null(graphql, titles, "genre", Nullable(Ref("DateTime")))


def test_describe_marks_json_options_that_take_null() -> None:
    from codapact.runtime.cli_tools import Leaf, describe_command

    parser = argparse.ArgumentParser()
    parser.add_argument("--payload", dest="p_payload", type=json_value)
    parser.add_argument("--filter", dest="p_filter", type=json_present)
    arguments = describe_command("x", Leaf(("cmd",), parser, ""))["arguments"]
    assert [(a["flag"], a["type"], a.get("nullable")) for a in arguments] == [
        ("--payload", "json", True),
        ("--filter", "json", None),
    ]


def test_argument_schemas_refuse_null_where_the_option_does() -> None:
    from codapact.model import Nullable
    from codapact.runtime.cli_tools import json_schema

    api = petstore_api()
    nullable = Nullable(Primitive(ScalarKind.ANY))
    assert "not" not in json_schema(api, nullable, inputs=True)
    strict = json_schema(api, nullable, inputs=True, null=False)
    assert strict["not"] == {"type": "null"}
    jsonschema.validate({"a": None}, strict)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(None, strict)


def test_null_rules_follow_the_adapter_the_client_runs() -> None:
    from codapact.model import Nullable
    from codapact.runtime.protocols.graphql import GraphQLAdapter

    api = petstore_api()
    graphql_binding = dataclasses.replace(
        library_api().operation("book_titles").bindings[0], variables=(("limit", "limit"),)
    )
    api = dataclasses.replace(
        api,
        operations=tuple(
            dataclasses.replace(
                o,
                params=tuple(
                    dataclasses.replace(p, type=Nullable(Primitive(ScalarKind.INTEGER)))
                    if p.name == "limit"
                    else p
                    for p in o.params
                ),
                bindings=(*o.bindings, graphql_binding),
            )
            if o.name == "list_pets"
            else o
            for o in api.operations
        ),
    )
    transport = FakeTransport(lambda r: json_response(200, {"data": {"books": []}}))
    client = RuntimeClient(
        api,
        transport=transport,
        auth=AUTH,
        middleware=(),
        adapters=(GraphQLAdapter,),
        response_validation="off",
    )
    client.call("list_pets", {"limit": None})  # GraphQL sends the null HTTP would drop
    assert json.loads(transport.requests[0].body or b"")["variables"]["limit"] is None


def test_client_names_protocols_of_custom_adapters() -> None:
    from codapact.runtime.client import _protocol

    class Mine:
        pass

    assert _protocol(Mine()) == "Mine"  # ty: ignore[invalid-argument-type]


def test_clear_option_yields_to_an_extension_option() -> None:
    runtime = CliRuntime("p", "P", {})
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--clear-cache", action="store_true")  # from cli.extensions
    parser = argparse.ArgumentParser(parents=[common])
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--cache", dest="p_cache")
    runtime.add_clear_option(parser, group, "--clear-cache", "p_cache", "--cache")
    group.add_argument("--note", dest="p_note")
    runtime.add_clear_option(parser, group, "--clear-note", "p_note", "--note")
    args = parser.parse_args(["--clear-cache", "--clear-note"])
    assert args.clear_cache is True and args.p_cache is None and args.p_note is NULL
    common.add_argument("--clear-name-cache", action="store_true")
    parser = argparse.ArgumentParser(parents=[common])
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--name", dest="p_name")
    runtime.add_clear_option(parser, group, "--clear-name", "p_name", "--name")
    args = parser.parse_args(["--clear-name"])  # still abbreviates the extension option
    assert args.clear_name_cache is True and args.p_name is None


def test_a_required_option_whose_clear_flag_an_extension_took_stays_required() -> None:
    from codapact.runtime.cli_tools import Leaf, describe_command

    runtime = CliRuntime("p", "P", {})
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--clear-name", action="store_true")  # from cli.extensions
    parser = argparse.ArgumentParser(
        parents=[common], usage="%(prog)s (--name {a,(b)|c} | --clear-name) [options]"
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--name", dest="p_name")
    runtime.add_clear_option(parser, group, "--clear-name", "p_name", "--name")
    assert parser.usage == "%(prog)s --name {a,(b)|c} [options]"
    entry = describe_command("p", Leaf(("cmd",), parser, ""))
    assert entry["arguments"] == [
        {"name": "name", "flag": "--name", "type": "string", "required": True, "repeated": False}
    ]


def test_clear_flags_must_be_written_in_full() -> None:
    from codapact.runtime.cli import CliParser

    runtime = CliRuntime("p", "P", {})
    root = CliParser(prog="p")
    root.add_argument("--config")
    commands = root.add_subparsers(dest="command")
    update = commands.add_parser("update")
    update.add_argument("--name", dest="p_name")
    update.add_argument("--color", nargs="?")  # an extension option with an optional value
    group = update.add_mutually_exclusive_group()
    group.add_argument("--name-suffix", dest="p_name_suffix")
    runtime.add_clear_option(update, group, "--clear-name-suffix", "p_name_suffix", "--name-suffix")
    args = root.parse_args(["--c", "x", "update", "--name-s", "y"])
    assert args.p_name_suffix == "y" and args.config == "x"  # other options still abbreviate
    args = root.parse_args(["update", "--clear-name-suffix"])
    assert args.p_name_suffix is NULL
    for words in (
        ["update", "--clear-name"],
        ["update", "--color", "--clear-n"],
        ["--", "update", "--clear-n"],
    ):
        with pytest.raises(SystemExit):
            root.parse_args(words)


def test_option_resolution_skips_clear_flags_like_the_parser() -> None:
    from codapact.runtime.cli_tools import resolve_option

    runtime = CliRuntime("p", "P", {})
    parser = argparse.ArgumentParser()
    config = parser.add_argument("--config")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--name", dest="p_name")
    runtime.add_clear_option(parser, group, "--clear-name", "p_name", "--name")
    assert resolve_option(parser, "--c") == (config, None)
