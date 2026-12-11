[<- Previous Page](../04_router_architecture/README.md) | [Index](../index.md)

# Routing Algorithms

Routing algorithms determine the path taken by flits from source to destination. In BookSim, routing is configured using the `routing_function` parameter.

To explore the routing implementations in depth, please refer to the following guides:
- [Deterministic Routing](deterministic_routing.md): Dimension-order routing for meshes and tori, and XY/YX variants.
- [Adaptive Routing](adaptive_routing.md): Minimal adaptive, turn-model algorithms, and randomized minimal routing.
- [Specialized Topology Routing](specialized_topology_routing.md): Nearest Common Ancestor (NCA) for trees and Valiant routing for Dragonflies.
- [Routing Function Registration](routing_function_registration.md): How to write and register custom routing functions.

## Available Routing Functions

Routing functions are often topology-specific. The registration format in the source code is usually `rfname_topologyname`.

### Mesh Topologies
- `dim_order` (XY Routing): Standard deterministic dimension-order routing. ([dim_order_mesh](../../booksim/src/routefunc.cpp#L616))
- `dim_order_ni`: Dimension-order routing with destination-based VC separation. ([dim_order_ni_mesh](../../booksim/src/routefunc.cpp#L655))
- `dim_order_pni`: Dimension-order routing with next-coordinate VC separation. ([dim_order_pni_mesh](../../booksim/src/routefunc.cpp#L705))
- `xy_yx`: Randomly chooses between XY and YX routing for each packet. ([xy_yx_mesh](../../booksim/src/routefunc.cpp#L449))
- `adaptive_xy_yx`: Adaptively chooses between XY and YX based on congestion. ([adaptive_xy_yx_mesh](../../booksim/src/routefunc.cpp#L377))
- `romm`: Randomized minimal routing (Random-Ordered Minimal Multicast). ([romm_mesh](../../booksim/src/routefunc.cpp#L787))
- `romm_ni`: ROMM with destination-based VC separation. ([romm_ni_mesh](../../booksim/src/routefunc.cpp#L848))
- `min_adapt`: Minimal adaptive routing using a DOR escape VC plus all minimal directions on alternate VCs. ([min_adapt_mesh](../../booksim/src/routefunc.cpp#L905))
- `planar_adapt`: Fault-aware planar adaptive routing that avoids 180-degree turns. ([planar_adapt_mesh](../../booksim/src/routefunc.cpp#L1005))
- `valiant`: Valiant two-phase non-minimal routing via a random intermediate node. ([valiant_mesh](../../booksim/src/routefunc.cpp#L1249))
- `chaos`: Chaos routing — outputs all minimal directions on VC 0 only. ([chaos_mesh](../../booksim/src/routefunc.cpp#L1857))

### Torus Topologies
- `dim_order`: Dimension-order routing with dateline-based deadlock avoidance. ([dim_order_torus](../../booksim/src/routefunc.cpp#L1490))
- `dim_order_ni`: Dimension-order routing with destination-based VC separation. ([dim_order_ni_torus](../../booksim/src/routefunc.cpp#L1558))
- `dim_order_bal`: Balanced dimension-order routing (Cray's "partition" allocation with two datelines). ([dim_order_bal_torus](../../booksim/src/routefunc.cpp#L1623))
- `min_adapt`: Fully adaptive minimal routing with DOR escape VCs. ([min_adapt_torus](../../booksim/src/routefunc.cpp#L1691))
- `valiant`: Valiant two-phase non-minimal routing. ([valiant_torus](../../booksim/src/routefunc.cpp#L1310))
- `valiant_ni`: Valiant routing with destination-based VC separation. ([valiant_ni_torus](../../booksim/src/routefunc.cpp#L1388))
- `chaos`: Chaos routing — outputs all minimal directions on VC 0 only. ([chaos_torus](../../booksim/src/routefunc.cpp#L1818))

### Tree Topologies
- `nca`: Nearest Common Ancestor routing. ([fattree_nca](../../booksim/src/routefunc.cpp#L232), [qtree_nca](../../booksim/src/routefunc.cpp#L48), [tree4_nca](../../booksim/src/routefunc.cpp#L169))
- `anca`: Adaptive Nearest Common Ancestor routing (credit-based upward selection). ([fattree_anca](../../booksim/src/routefunc.cpp#L296), [tree4_anca](../../booksim/src/routefunc.cpp#L99))

### Butterfly / Fly Topology
- `dest_tag`: Destination-tag digit-by-digit routing for the butterfly (fly) multistage network. ([dest_tag_fly](../../booksim/src/routefunc.cpp#L1771))

### Custom / Specialized Topologies
- `min_anynet`: Dijkstra pre-computed routing table for arbitrary AnyNet graphs. ([min_anynet](../../booksim/src/networks/anynet.cpp#L184))

> **Note:** Turn-model routing functions (`west_first`, `north_last`, `negative_first`) are **not implemented** in this version of BookSim. The function `limited_adapt_mesh` exists in source but is commented out with a `FIXME: This is broken` notice and is not registered.

### Dragonfly Topologies
- `minimal`: Direct minimal path routing ([min_dragonflynew](../../booksim/src/networks/dragonfly.cpp#L382)).
- `ugal`: Universally Globally Adaptive Load-balanced routing ([ugal_dragonflynew](../../booksim/src/networks/dragonfly.cpp#L430)).

## Configuration

| Parameter | Description | Default |
|-----------|-------------|---------|
| `routing_function` | Name of the routing function. | `none` |
| `routing_delay` | Pipeline stages for routing computation. | 1 |

## Implementation Details

Routing functions are defined in [routefunc.cpp](../../booksim/src/routefunc.cpp). They take the current router and flit as input and populate an `OutputSet` with the valid output ports and virtual channels.

```cpp
void my_routing_func(const Router *r, const Flit *f, int in_channel, 
                     OutputSet *outputs, bool inject) {
    // Determine out_port and vc range
    outputs->Clear();
    outputs->AddRange(out_port, vc_begin, vc_end);
}
```
