"""Bounded graph, independent of network probes. Only current permitted rows fed to display."""
from collections import defaultdict, deque

MAX_ITEMS = 500
MAX_EDGES = 2000
PAGE_SIZE = 25


def successors(edges):
    result = defaultdict(set)
    for source, target in edges:
        result[source].add(target)
    return result


def distances(root, edges):
    """Shortest directed distance, also safe in the presence of preexisting corrupt cycles."""
    graph = successors(edges)
    visited = {root: 0}
    pending = deque([root])
    while pending:
        current = pending.popleft()
        for nxt in sorted(graph[current]):
            if nxt not in visited:
                visited[nxt] = visited[current] + 1
                pending.append(nxt)
    del visited[root]
    return visited


def would_cycle(source, target, edges):
    return source == target or source in distances(target, edges)
