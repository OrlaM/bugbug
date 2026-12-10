"""Let through GraphQL requests that are a single read-only query, nothing else.

Fails closed: anything that doesn't parse, or that this can't be sure is one
query, is refused. The forwarded body is rebuilt from what was parsed, so
GitHub sees exactly what was checked (no duplicate keys or extra fields that
its parser might read differently).
"""

import json
from typing import Any

from graphql import (
    FragmentDefinitionNode,
    GraphQLError,
    OperationDefinitionNode,
    OperationType,
    parse,
)


class RejectedQuery(Exception):
    """A request that isn't a single query. The message is safe to return."""


ALLOWED_KEYS = {"query", "variables", "operationName"}


def check_graphql_body(body: bytes) -> bytes:
    """Return the body to forward, or raise :class:`RejectedQuery`."""
    try:
        request: Any = json.loads(body)
    except UnicodeDecodeError, ValueError:
        raise RejectedQuery("the body isn't JSON") from None

    if isinstance(request, list):
        raise RejectedQuery("batched requests aren't allowed")
    if not isinstance(request, dict):
        raise RejectedQuery("the body must be a JSON object")
    unknown = set(request) - ALLOWED_KEYS
    if unknown:
        raise RejectedQuery(f"unknown fields: {sorted(unknown)}")

    query = request.get("query")
    if not isinstance(query, str) or not query.strip():
        raise RejectedQuery("query must be a non-empty string")
    variables = request.get("variables")
    if variables is not None and not isinstance(variables, dict):
        raise RejectedQuery("variables must be an object")
    operation_name = request.get("operationName")
    if operation_name is not None and not isinstance(operation_name, str):
        raise RejectedQuery("operationName must be a string")

    try:
        document = parse(query)
    except GraphQLError:
        raise RejectedQuery("the query doesn't parse") from None
    except RecursionError:
        raise RejectedQuery("the query is nested too deeply") from None

    operations = []
    for definition in document.definitions:
        if isinstance(definition, OperationDefinitionNode):
            operations.append(definition)
        elif not isinstance(definition, FragmentDefinitionNode):
            # Schema definitions or extensions: never part of a request.
            raise RejectedQuery("only queries and fragments are allowed")

    if len(operations) != 1:
        raise RejectedQuery("exactly one operation is allowed")
    operation = operations[0]
    if operation.operation != OperationType.QUERY:
        raise RejectedQuery(f"{operation.operation.value} operations aren't allowed")
    name = operation.name.value if operation.name else None
    if operation_name is not None and operation_name != name:
        raise RejectedQuery("operationName doesn't match the query")

    forwarded: dict[str, Any] = {"query": query}
    if variables is not None:
        forwarded["variables"] = variables
    if operation_name is not None:
        forwarded["operationName"] = operation_name
    return json.dumps(forwarded).encode()
