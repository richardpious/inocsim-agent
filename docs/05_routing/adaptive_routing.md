[<- Routing Index](README.md)

# Adaptive Routing

Adaptive routing algorithms dynamically select paths based on the current network state, such as buffer occupancy or link congestion, allowing the network to balance load and avoid hotspots.

---

## 1. Minimal Adaptive Routing (`min_adapt_mesh`)

Minimal adaptive routing evaluates all possible output ports that move the packet closer to its destination (minimal paths) and makes them available for adaptive selection, while reserving a deterministic escape path.

- **Escape channel**: DOR (dimension-order) routing is assigned to VC 0 with low priority, guaranteeing deadlock-free progress.
- **Adaptive channels**: All minimal-direction output ports (left/right in each differing dimension) are offered on VCs `vcBegin+1` through `vcEnd` with priority 1.
- **Selection**: The switch/VC arbiters choose among the offered adaptive ports; there is no per-port credit polling in this function. Credit-based adaptive selection is used instead by `adaptive_xy_yx_mesh` and `fattree_anca`.

## 2. Adaptive XY/YX (`adaptive_xy_yx_mesh`)

This function dynamically chooses between the `XY` path and the `YX` path based on measured congestion at each router.

- **Evaluation**: The router compares the used credits on the XY output port and the YX output port.
- **Selection**: The path with fewer used credits (more available buffer space) is chosen. On a tie, a random bit breaks it.
```cpp
int credit_xy = r->GetUsedCredit(out_port_xy);
int credit_yx = r->GetUsedCredit(out_port_yx);
if(credit_xy > credit_yx) {
  x_then_y = false; // Choose YX path
} else if(credit_xy < credit_yx) {
  x_then_y = true;  // Choose XY path
} else {
  x_then_y = (RandomInt(1) > 0); // Tie breaker
}
```

## 3. Randomized Minimal Routing (ROMM)

ROMM provides a middle ground between deterministic routing and full adaptivity.

- **Mechanics**: Instead of evaluating congestion at every hop, ROMM randomly selects one or more intermediate minimal nodes between the source and destination at injection. The packet uses deterministic routing (like DOR) to travel to the first intermediate node, then to the second, and finally to the destination.
- **Benefit**: Achieves load balancing similar to adaptive routing without the hardware overhead of continuous credit polling at every hop.

## 4. Planar Adaptive Routing (`planar_adapt_mesh`)

A fault-aware adaptive routing algorithm for meshes that partitions the VCs into three adaptive planes and avoids 180-degree turns.

- Routes productively in the current adaptive dimension if the output is not faulty.
- If both the productive direction and the next dimension are faulty, performs a "misroute" (180-degree turn avoidance) to route around faults.
- Falls back to ejection when at the destination.
