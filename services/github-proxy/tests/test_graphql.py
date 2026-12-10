import json

import httpx
import pytest
from conftest import STATIC_TOKEN
from github_proxy.config import Settings
from github_proxy.graphql_guard import RejectedQuery, check_graphql_body

QUERY = """
query PullRequest($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) { title ...Author }
  }
}
fragment Author on PullRequest { author { login } }
"""


def body(payload) -> bytes:
    return json.dumps(payload).encode()


def test_a_single_query_passes():
    forwarded = check_graphql_body(
        body({"query": QUERY, "variables": {"owner": "o", "name": "r", "number": 1}})
    )
    assert json.loads(forwarded) == {
        "query": QUERY,
        "variables": {"owner": "o", "name": "r", "number": 1},
    }


def test_anonymous_shorthand_query_passes():
    check_graphql_body(body({"query": "{ viewer { login } }"}))


def test_matching_operation_name_passes():
    check_graphql_body(body({"query": QUERY, "operationName": "PullRequest"}))


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        (
            {
                "query": 'mutation { addStar(input: {starrableId: "x"}) { clientMutationId } }'
            },
            "mutation",
        ),
        ({"query": "subscription { x }"}, "subscription"),
        ({"query": "query A { a } query B { b }", "operationName": "A"}, "exactly one"),
        (
            {"query": "query A { a } mutation B { b }", "operationName": "A"},
            "exactly one",
        ),
        ({"query": "fragment F on Query { a }"}, "exactly one"),
        ({"query": "query { a } type Foo { a: Int }"}, "only queries"),
        ({"query": "extend type Query { a: Int } { a }"}, "only queries"),
        ({"query": "query { a "}, "doesn't parse"),
        ({"query": "not graphql at all"}, "doesn't parse"),
        ({"query": ""}, "non-empty"),
        ({"query": 1}, "non-empty"),
        ({}, "non-empty"),
        ({"query": "{ a }", "variables": []}, "variables"),
        ({"query": "{ a }", "operationName": 1}, "operationName"),
        ({"query": "query A { a }", "operationName": "B"}, "doesn't match"),
        ({"query": "{ a }", "extensions": {"persistedQuery": {}}}, "unknown fields"),
    ],
)
def test_rejected(payload, reason):
    with pytest.raises(RejectedQuery, match=reason):
        check_graphql_body(body(payload))


def test_batches_are_rejected():
    with pytest.raises(RejectedQuery, match="batched"):
        check_graphql_body(body([{"query": "{ a }"}, {"query": "{ b }"}]))


@pytest.mark.parametrize("raw", [b"", b"{", b"\xff\xfe", b'"query"', b"null"])
def test_unparseable_bodies_are_rejected(raw):
    with pytest.raises(RejectedQuery):
        check_graphql_body(raw)


def test_duplicate_keys_are_resolved_before_forwarding():
    # json.loads keeps the last "query"; the forwarded body has only that one,
    # so GitHub can't read the other.
    raw = b'{"query": "mutation { x }", "query": "{ a }"}'
    assert json.loads(check_graphql_body(raw)) == {"query": "{ a }"}


def test_deep_nesting_fails_closed():
    deep = "{ a " * 5000 + "}" * 5000
    with pytest.raises(RejectedQuery):
        check_graphql_body(body({"query": deep}))


def test_query_is_forwarded(client, github):
    github.route(
        "POST",
        "api.github.com",
        "/graphql",
        httpx.Response(200, json={"data": {"viewer": {"login": "x"}}}),
    )
    response = client.post(
        "/api/graphql",
        json={"query": "{ viewer { login } }"},
        headers={"Authorization": "Bearer caller-placeholder"},
    )
    assert response.status_code == 200
    [upstream] = github.upstream()
    assert str(upstream.url) == "https://api.github.com/graphql"
    assert upstream.headers["authorization"] == f"Bearer {STATIC_TOKEN}"
    assert upstream.headers["content-type"] == "application/json"
    assert json.loads(upstream.content) == {"query": "{ viewer { login } }"}


@pytest.mark.parametrize(
    "payload",
    [
        {"query": "mutation { addStar(input: {}) { clientMutationId } }"},
        {"query": "subscription { x }"},
        [{"query": "{ a }"}],
        {"query": "query A { a } query B { b }"},
        {"query": "{ a"},
    ],
)
def test_bad_requests_never_reach_github(client, github, payload):
    response = client.post("/api/graphql", json=payload)
    assert response.status_code == 400
    assert github.requests == []


def test_non_json_never_reaches_github(client, github):
    response = client.post("/api/graphql", content=b"query { a }")
    assert response.status_code == 400
    assert github.requests == []


@pytest.mark.parametrize("method", ["GET", "HEAD", "PUT", "DELETE"])
def test_graphql_takes_post_only(client, github, method):
    response = client.request(method, "/api/graphql?query=%7Ba%7D")
    assert response.status_code == 405
    assert github.requests == []


def test_large_bodies_are_refused(make_client, github):
    client = make_client(
        Settings(static_token=STATIC_TOKEN, max_graphql_body_bytes=100)
    )
    response = client.post("/api/graphql", json={"query": "{ a }" + " " * 200})
    assert response.status_code == 413
    assert github.requests == []


def test_large_bodies_without_a_length_are_refused(make_client, github):
    client = make_client(
        Settings(static_token=STATIC_TOKEN, max_graphql_body_bytes=100)
    )

    def chunks():
        yield b'{"query": "{ a }'
        yield b" " * 200
        yield b'"}'

    response = client.post("/api/graphql", content=chunks())
    assert response.status_code == 413
    assert github.requests == []
