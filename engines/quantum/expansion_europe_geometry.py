"""Dated redundancy graphs and geometry shared by the Ruby and Aquila adapters."""
import math
from itertools import combinations
from statistics import correlation


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def _edges(rows, count):
    edges = set()
    for pair in rows:
        if (not isinstance(pair, (tuple, list)) or len(pair) != 2 or
                any(type(v) is not int or not 0 <= v < count for v in pair) or pair[0] == pair[1]):
            raise ValueError("Arista de redundancia inválida")
        edges.add(tuple(sorted(pair)))
    return edges


def graph_from_history(history, cutoff, threshold=.8):
    """Common known-at times only. Inputs are [market_time, known_at, return] by agent."""
    if not _finite(cutoff) or not _finite(threshold) or not 0 < threshold <= 1:
        raise ValueError("Corte o correlación no válida")
    labels = sorted(history)
    if not 2 <= len(labels) <= 40:
        raise ValueError("Se requieren de 2 a 40 series")
    series = []
    for label in labels:
        data = {}
        for observed, known, value in history[label]:
            if not all(_finite(x) for x in (observed, known, value)) or known < observed:
                raise ValueError("Fecha o rentabilidad no verificable")
            if known > cutoff:
                continue
            if observed in data:
                raise ValueError("Observación temporal duplicada")
            data[observed] = float(value)
        series.append(data)
    common = sorted(set.intersection(*(set(s) for s in series)))[-128:]
    if len(common) < 12:
        raise ValueError("Faltan doce observaciones conocidas y sincronizadas")
    samples = [[s[t] for t in common] for s in series]
    if any(len(set(row)) == 1 for row in samples):
        raise ValueError("Una serie constante no tiene correlación estimable")
    pairs = [[i, j] for i, j in combinations(range(len(labels)), 2)
             if correlation(samples[i], samples[j]) >= threshold]
    return dict(labels=labels, edges=pairs, cutoff=cutoff, periods=len(common),
                correlation_threshold=threshold)


def validate_independent(selected, edges):
    members = set(selected)
    return len(members) == len(selected) and all(i not in members or j not in members for i, j in edges)


def independent_reference(count, edges):
    neighbors = [0] * count
    for i, j in edges:
        neighbors[i] |= 1 << j
        neighbors[j] |= 1 << i
    best = []
    nodes = 0
    truncated = False
    def search(remaining, chosen):
        nonlocal best, nodes, truncated
        if len(chosen) > len(best):
            best = chosen.copy()
        if len(chosen) + remaining.bit_count() <= len(best):
            return
        if nodes >= 150000:
            truncated = True
            return
        nodes += 1
        i = max((j for j in range(count) if remaining & (1 << j)),
                key=lambda j: (remaining & neighbors[j]).bit_count())
        rest = remaining & ~(1 << i)
        search(rest & ~neighbors[i], chosen + [i])
        search(rest, chosen)
    search((1 << count) - 1, [])
    return dict(size=len(best), selected=sorted(best), exact=not truncated, explored=nodes)


def induced_graph(positions, radius):
    return {(i, j) for i, j in combinations(range(len(positions)), 2)
            if math.dist(positions[i], positions[j]) <= radius}


def _embedding(count, target, spacing, radius):
    """Try a finite set of simple trap geometries without changing the input graph."""
    if count==1:
        return [[0.,0.]]
    adjacency=[set() for _ in range(count)]
    for i,j in target:
        adjacency[i].add(j)
        adjacency[j].add(i)
    remaining=set(range(count));components=[]
    while remaining:
        seed=min(remaining); stack=[seed]; component=set()
        while stack:
            node=stack.pop()
            if node not in component:
                component.add(node);stack.extend(sorted(adjacency[node]-component))
        remaining-=component
        components.append(sorted(component))
    if len(components)>1:
        embedded=[]
        for comp in components:
            index={old:i for i,old in enumerate(comp)}
            local={(index[a],index[b]) for a,b in target if a in index and b in index}
            pts=_embedding(len(comp),local,spacing,radius)
            low=[min(p[d] for p in pts) for d in range(2)]
            embedded.append([(x-low[0],y-low[1]) for x,y in pts])
        w=max(max(x for x,y in pts) for pts in embedded)
        h=max(max(y for x,y in pts) for pts in embedded)
        pitch_x=math.ceil(w+max(radius,spacing)+1.)
        pitch_y=math.ceil(h+max(radius,spacing)+1.)
        cols=math.ceil(math.sqrt(len(components)))
        points=[[0.,0.] for _ in range(count)]
        for pos,(comp,pts) in enumerate(zip(components,embedded,strict=True)):
            for node,(x,y) in zip(comp,pts,strict=True):
                points[node]=[x+pos%cols*pitch_x,y+pos//cols*pitch_y]
        mid=[.5*(min(p[i] for p in points)+max(p[i] for p in points)) for i in (0,1)]
        points=[[x-mid[0],y-mid[1]] for x,y in points]
        if induced_graph(points,radius)==target:
            return points
        raise ValueError("La separación entre componentes altera el grafo")
    patterns = []
    for cols in range(1, min(count, 6) + 1):
        patterns.append([[(i % cols) * spacing, (i // cols) * spacing] for i in range(count)])
    if count > 2:
        r = spacing / (2 * math.sin(math.pi / count))
        patterns.append([[r*math.cos(2*math.pi*i/count), r*math.sin(2*math.pi*i/count)] for i in range(count)])
    for points in patterns:
        actual = induced_graph(points, radius)
        if target == actual:
            return points
        if len(target) != len(actual):
            continue
        def neighbors(edges):
            return [{b if a == i else a for a, b in edges if i in (a, b)} for i in range(count)]
        src, dst = neighbors(target), neighbors(actual)
        if sorted(map(len, src)) != sorted(map(len, dst)):
            continue
        order = sorted(range(count), key=lambda i: -len(src[i]))
        assigned, used = {}, set()
        calls = 0
        def fit(level):
            nonlocal calls
            calls += 1
            if calls > 20000:
                return False
            if level == count:
                return True
            i = order[level]
            for j in range(count):
                if j in used or len(src[i]) != len(dst[j]):
                    continue
                if any((a in src[i]) != (b in dst[j]) for a, b in assigned.items()):
                    continue
                assigned[i] = j
                used.add(j)
                if fit(level+1):
                    return True
                used.remove(j)
                del assigned[i]
            return False
        if fit(0):
            return [points[assigned[i]] for i in range(count)]
    raise ValueError("Falta un registro de trampas que reproduzca el grafo original")


def graph_case(case=None):
    raw = (case or {}).get("graph", case)
    if raw is None:
        raw = dict(labels=[f"s{i}" for i in range(6)],
                   edges=[[0,1],[1,2],[0,3],[1,4],[2,5],[3,4],[4,5]])
    if not isinstance(raw, dict):
        raise ValueError("Se requiere un grafo explícito")
    if "history" in raw:
        raw = dict(raw, **graph_from_history(raw["history"], raw["cutoff"], raw.get("threshold",.8)))
    labels = raw["labels"]
    if (not isinstance(labels, list) or not 2 <= len(labels) <= 40 or
            any(not isinstance(v,str) or not v or len(v)>48 for v in labels) or len(set(labels)) != len(labels)):
        raise ValueError("Las etiquetas del registro deben ser únicas")
    count = len(labels)
    edges = _edges(raw["edges"], count)
    radius = raw.get("interaction_radius_um", 8.5)
    minimum = raw.get("min_distance_um", 5.)
    if not _finite(radius) or not _finite(minimum) or min(radius, minimum) <= 0:
        raise ValueError("Geometría no finita o no positiva")
    points = raw.get("positions_um")
    if points is None:
        points = _embedding(count, edges, max(7., minimum), radius)
    if (len(points) != count or any(len(p) != 2 or not all(_finite(v) for v in p) for p in points)):
        raise ValueError("Se requiere una posición finita por átomo")
    distances = [math.dist(points[i], points[j]) for i, j in combinations(range(count),2)]
    if min(distances) < minimum-1e-8:
        raise ValueError("Separación entre trampas inferior al mínimo")
    if induced_graph(points, radius) != edges:
        raise ValueError("El bloqueo induce aristas distintas del grafo original")
    return dict(labels=list(labels), edges=[list(v) for v in sorted(edges)],
                positions_um=[list(p) for p in points], interaction_radius_um=radius,
                min_distance_um=minimum, closest_pair_um=min(distances),
                exact=independent_reference(count,edges),
                known_at=raw.get("cutoff"), observations=raw.get("periods"))


def score_counts(counts, register_ids, edges, *, expected_shots=None):
    """Strings are left-to-right in the explicit register order. Counts conserve all events."""
    if len(set(register_ids))!=len(register_ids) or not 1<=len(register_ids)<=40 or not counts:
        raise ValueError("Registro o histograma vacío")
    allow = _edges(edges, len(register_ids))
    accepted = 0
    total = 0
    sizes = {}
    for key, amount in counts.items():
        if (not isinstance(key,str) or len(key)!=len(register_ids) or set(key)-{"0","1"} or
                type(amount) is not int or amount<=0):
            raise ValueError("Recuento mal formado")
        total += amount
        selected=[i for i,v in enumerate(key) if v=="1"]
        if validate_independent(selected,allow):
            accepted += amount
            sizes[len(selected)] = sizes.get(len(selected),0)+amount
    if expected_shots is not None and total!=expected_shots:
        raise ValueError("El recuento no conserva los disparos devueltos")
    return dict(total=total, feasible=accepted, infeasible=total-accepted,
                feasible_cardinality_counts=sizes)
