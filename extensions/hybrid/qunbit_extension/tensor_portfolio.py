"""Classical exact binary tensor contraction in the min-sum semiring."""
import numpy as np


def minimize_qubo(matrix, offset=0.0, max_width=15, max_bytes=8_388_608):
    """Eliminate variables by minimum degree, then reconstruct a minimizing assignment."""
    q = np.asarray(matrix, dtype=np.float64)
    if q.ndim != 2 or not 1 <= q.shape[0] <= 128 or q.shape[1] != q.shape[0]:
        raise ValueError("matrix must be square with 1..128 variables")
    if not np.isfinite(q).all() or not np.isfinite(offset):
        raise ValueError("matrix and offset must be finite")
    if not 0 <= max_width <= 20 or not 1024 <= max_bytes <= 64 * 1024 * 1024:
        raise ValueError("invalid width or numerical storage budget")
    n = len(q)
    unary = np.array([0., 1.])
    pair = np.outer(unary, unary)
    edges = [(i,j) for i in range(n) for j in range(i+1,n) if q[i,j] != -q[j,i]]
    base = q.nbytes + unary.nbytes + pair.nbytes
    peak = base + 16 * n + 32 * len(edges)
    if peak > max_bytes:
        raise ValueError("initial factors exceed numerical storage budget")
    with np.errstate(over="raise", invalid="raise"):
        factors = [((i,), unary*q[i,i]) for i in range(n)]
        factors.extend(((i,j), pair*(q[i,j]+q[j,i])) for i,j in edges)
        neighbors = {i:set() for i in range(n)}
        for i,j in edges:
            neighbors[i].add(j)
            neighbors[j].add(i)
        pointers = []
        cost = float(offset)
        widest = 0
        while neighbors:
            vertex = min(neighbors, key=lambda v: (len(neighbors[v]),v))
            border = tuple(sorted(neighbors.pop(vertex)))
            width = len(border)
            if width > max_width:
                raise ValueError("elimination exceeds the configured width")
            # Account for joint factor, reduced factor and Boolean decision array.
            live = base + sum(f.nbytes for _,f in factors) + sum(p.nbytes for _,_,p in pointers)
            requested = live + (16+8+1)*(1 << width)
            if requested > max_bytes:
                raise ValueError("elimination exceeds numerical storage budget")
            peak = max(peak, requested)
            widest = max(widest,width)
            axes = tuple(sorted((vertex, *border)))
            combined = np.zeros((2,)*len(axes))
            keep = []
            for scope, factor in factors:
                if vertex in scope:
                    combined += factor.reshape(tuple(2 if v in scope else 1 for v in axes))
                else:
                    keep.append((scope,factor))
            slices = np.moveaxis(combined, axes.index(vertex),0)
            decision = np.asarray(slices[1] < slices[0])
            reduced = np.minimum(slices[0],slices[1])
            pointers.append((vertex,border,decision))
            if border:
                keep.append((border,reduced))
            else:
                cost += float(reduced)
            factors = keep
            for v in border:
                neighbors[v].discard(vertex)
                neighbors[v].update(w for w in border if w != v)
            del factor, slices, combined, reduced
        bits = [0]*n
        for vertex,border,decision in reversed(pointers):
            bits[vertex] = int(decision[tuple(bits[v] for v in border)])
        direct = float(np.asarray(bits) @ q @ bits + offset)
    if not np.isfinite(cost) or not np.isclose(direct,cost,rtol=1e-10,atol=1e-10):
        raise ArithmeticError("objective reconstruction disagrees at floating-point precision")
    return {"bits":bits,"objective":direct,"elimination_width":widest,"numeric_peak_bytes":peak,
            "elimination_order":[v for v,_,_ in pointers],"optimality":"exact binary objective in float64",
            "backend":"classical_min_sum_tensor_contraction","physical_qpu":False,"execution_authorized":False}
