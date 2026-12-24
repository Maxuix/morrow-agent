"""Stable ordering for Workflow graphs, including unpublished candidates."""

from collections.abc import Iterable
from heapq import heapify, heappop, heappush

from morrow.core.workflows.definitions import WorkflowEdge


class TopologyCycle(ValueError):
    def __init__(self, remaining: tuple[str, ...]):
        super().__init__("Workflow edges do not form a DAG")
        self.remaining = remaining


def stable_topological_order(
    node_ids: Iterable[str], edges: Iterable[WorkflowEdge]
) -> tuple[str, ...]:
    """Choose the smallest ID among the nodes whose dependencies are met."""
    incoming = dict.fromkeys(node_ids, 0)
    consumers: dict[str, list[str]] = {node_id: [] for node_id in incoming}
    for edge in edges:
        incoming[edge.to_node_id] += 1
        consumers[edge.from_node_id].append(edge.to_node_id)
    ready = [node_id for node_id, count in incoming.items() if count == 0]
    heapify(ready)
    ordered = []
    while ready:
        node_id = heappop(ready)
        ordered.append(node_id)
        for target in consumers[node_id]:
            incoming[target] -= 1
            if incoming[target] == 0:
                heappush(ready, target)
    if len(ordered) != len(incoming):
        raise TopologyCycle(tuple(sorted(node for node, count in incoming.items() if count)))
    return tuple(ordered)
