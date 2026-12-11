[<- Routing Index](README.md)

# Routing Function Registration

BookSim uses a global registration map to map the string parameter provided in the configuration file (`routing_function`) to the actual C++ function pointer that implements the algorithm.

---

## 1. The Global Map

All standard routing functions are registered in a single global standard map defined in `routefunc.cpp`:

```cpp
map<string, tRoutingFunction> gRoutingFunctionMap;
```

Where `tRoutingFunction` is a typedef for the standard routing function signature:

```cpp
typedef void (*tRoutingFunction)( const Router *, const Flit *, int in_channel, OutputSet *, bool inject );
```

## 2. Where Registration Happens

**All standard routing-function registration is centralized in one function:**

- **`routefunc.cpp::InitializeRoutingMap()`** (called from `main.cpp:166`)

This function populates `gRoutingFunctionMap` with every standard routing function, using keys in the format:

```
<routing_algorithm>_<topology_name>
```

For example:
- `dim_order` + `mesh` → key `dim_order_mesh`
- `nca` + `fattree` → key `nca_fattree`
- `dest_tag` + `fly` → key `dest_tag_fly`

When BookSim starts, `InitializeRoutingMap(config)` is called once, and then at router setup time, `TrafficManager` builds the lookup key by concatenating:

```cpp
string rf = config.GetStr("routing_function") + "_" + config.GetStr("topology");
```

and searches `gRoutingFunctionMap` for that key. If the key is not found, BookSim exits with:

```
Error: Invalid routing function: <key>
```

## 3. Topology-Specific Registration

Each topology class has a `RegisterRoutingFunctions()` method, but **most are empty** — they do not register standard routing functions. The standard functions are all registered in `InitializeRoutingMap()`.

| Topology | `RegisterRoutingFunctions()` | Registers |
|---|---|---|
| `fattree` | Empty (`fattree.cpp:62`) | (nothing — uses `nca_fattree`/`anca_fattree` from routefunc.cpp) |
| `qtree` | Empty (`qtree.cpp:52`) | (nothing — uses `nca_qtree` from routefunc.cpp) |
| `kncube` (mesh/torus) | Empty (`kncube.cpp:40`) | (nothing — uses mesh/torus funcs from routefunc.cpp) |
| `tree4` | Empty (`tree4.cpp:58`) | (nothing — uses `nca_tree4`/`anca_tree4` from routefunc.cpp) |
| `fly` | Empty (`fly.hpp:22`) | (nothing — uses `dest_tag_fly` from routefunc.cpp) |
| `cmesh` | Populated (`cmesh.cpp:37`) | `dor_cmesh`, `dor_no_express_cmesh`, `xy_yx_cmesh`, `xy_yx_no_express_cmesh` |
| `anynet` | Populated (`anynet.cpp:183`) | `min_anynet` |
| `dragonfly` | Populated (`dragonfly.cpp:375`) | `min_dragonflynew`, `ugal_dragonflynew` |
| `flatfly` | Populated (`flatfly_onchip.cpp:291`) | `ran_min_flatfly`, `adaptive_xyyx_flatfly`, `xyyx_flatfly`, `valiant_flatfly`, `ugal_flatfly`, `ugal_pni_flatfly`, `ugal_xyyx_flatfly` |

## 4. How to Add a Custom Routing Function

If you write a custom routing function, you must register it so the configuration parser can find it.

1. **Write the Function**: Implement your logic in `routefunc.cpp` following the `tRoutingFunction` signature.
   ```cpp
   void my_custom_routing(const Router *r, const Flit *f, int in_channel, OutputSet *outputs, bool inject) {
       int out_port = ... // Your logic here
       outputs->Clear();
       outputs->AddRange(out_port, vcBegin, vcEnd);
   }
   ```
2. **Register the Function**: Add the mapping in `routefunc.cpp::InitializeRoutingMap()`:
   ```cpp
   gRoutingFunctionMap["my_custom_mesh"] = &my_custom_routing;
   ```
   (Or in the topology-specific `RegisterRoutingFunctions()` if the function is topology-specific, e.g., inside `cmesh.cpp` or `flatfly_onchip.cpp`.)
3. **Use it in Config**:
   ```text
   topology = mesh
   routing_function = my_custom_mesh
   ```
   This produces the lookup key `my_custom_mesh`.
