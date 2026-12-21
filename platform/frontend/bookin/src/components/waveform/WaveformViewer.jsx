import { useState, useEffect, useRef, useMemo, useCallback } from 'react';
import {
  ZoomIn,
  ZoomOut,
  Maximize2,
  ChevronRight,
  ChevronDown,
  Plus,
  X,
  Search,
  SkipBack,
  SkipForward,
  Trash2,
  PanelLeftClose,
  PanelLeftOpen,
  Info,
  Folder,
  Activity,
  GripVertical,
} from 'lucide-react';
import {
  WAVE_ROW_HEIGHT,
  WAVE_RULER_HEIGHT,
  formatSignalValue,
  getSignalValueAtTime,
  buildWaveDataUrl,
  drawWaveformRuler,
  drawWaveformLanes,
} from './waveformUtils';
import './WaveformViewer.css';

const ROW_HEIGHT = WAVE_ROW_HEIGHT;
const RULER_HEIGHT = WAVE_RULER_HEIGHT;
const HSCROLL_HEIGHT = 14;

/**
 * Build a hierarchical scope tree from VCD signals.
 * Combines explicit `$scope` entries with dot-delimited BookSim names.
 */
function buildSignalTree(signals) {
  const root = { name: 'root', children: new Map(), signals: [] };

  for (const sig of signals) {
    const scopeParts = Array.isArray(sig.scope) ? sig.scope : [];
    const nameParts = sig.name.split('.');
    const leafName = nameParts[nameParts.length - 1];
    const extraScopes = nameParts.slice(0, -1);
    const fullScope = [...scopeParts, ...extraScopes];

    let node = root;
    for (const part of fullScope) {
      if (!node.children.has(part)) {
        node.children.set(part, {
          name: part,
          path: node.path ? `${node.path}.${part}` : part,
          children: new Map(),
          signals: [],
        });
      }
      node = node.children.get(part);
    }
    node.signals.push({ ...sig, leafName });
  }

  return root;
}

/**
 * Merge an adjacent non-downsampled waveform chunk into the currently loaded signal map.
 */
function mergeSignalWindow(prevMap, nextMap, prevStart, prevEnd, nextStart, nextEnd, maxKeepSpan) {
  let mergedStart = prevStart;
  let mergedEnd = prevEnd;
  let mode;

  if (nextStart <= prevEnd + 1 && nextEnd > prevEnd) {
    mode = 'forward';
    mergedEnd = nextEnd;
    if (mergedEnd - mergedStart > maxKeepSpan) {
      mergedStart = mergedEnd - maxKeepSpan;
    }
  } else if (nextEnd >= prevStart - 1 && nextStart < prevStart) {
    mode = 'backward';
    mergedStart = nextStart;
    if (mergedEnd - mergedStart > maxKeepSpan) {
      mergedEnd = mergedStart + maxKeepSpan;
    }
  } else {
    return null;
  }

  const merged = {};
  for (const sid of Object.keys(nextMap)) {
    const oldSig = prevMap[sid];
    const newSig = nextMap[sid];
    if (!oldSig) {
      merged[sid] = newSig;
      continue;
    }
    if (mode === 'forward') {
      const kept = oldSig.transitions.filter((tr) => tr[0] < nextStart);
      let transitions = kept.concat(newSig.transitions);
      let initial = oldSig.initial ?? null;
      if (mergedStart > prevStart) {
        initial = getSignalValueAtTime({ initial, transitions }, mergedStart);
        transitions = transitions.filter((tr) => tr[0] >= mergedStart);
      }
      merged[sid] = { initial, transitions, downsampled: false };
    } else {
      const keptOld = oldSig.transitions.filter((tr) => tr[0] > nextEnd);
      let transitions = newSig.transitions.concat(keptOld);
      if (mergedEnd < prevEnd) {
        transitions = transitions.filter((tr) => tr[0] <= mergedEnd);
      }
      merged[sid] = { initial: newSig.initial ?? null, transitions, downsampled: false };
    }
  }
  return { signals: merged, start: mergedStart, end: mergedEnd };
}

const ScopeTreeNode = ({ node, depth, expandedScopes, onToggleScope, addedIdSet, onAddSignal }) => {
  const isExpanded = expandedScopes.has(node.path);
  const childEntries = Array.from(node.children.values()).sort((a, b) => a.name.localeCompare(b.name));

  return (
    <div>
      <div
        className="wave-tree-node"
        style={{ paddingLeft: `${8 + depth * 12}px` }}
        onClick={() => onToggleScope(node.path)}
      >
        {isExpanded ? <ChevronDown size={13} color="#94a3b8" /> : <ChevronRight size={13} color="#94a3b8" />}
        <Folder size={13} color="#60a5fa" />
        <span className="wave-tree-label">{node.name}</span>
      </div>
      {isExpanded && (
        <div>
          {childEntries.map((child) => (
            <ScopeTreeNode
              key={child.path}
              node={child}
              depth={depth + 1}
              expandedScopes={expandedScopes}
              onToggleScope={onToggleScope}
              addedIdSet={addedIdSet}
              onAddSignal={onAddSignal}
            />
          ))}
          {node.signals.map((sig) => {
            const isAdded = addedIdSet.has(sig.id);
            return (
              <div
                key={sig.id}
                className={`wave-tree-node ${isAdded ? 'added' : ''}`}
                style={{ paddingLeft: `${22 + depth * 12}px` }}
                onDoubleClick={() => onAddSignal(sig)}
                title={`${sig.fullName} (${sig.type}, ${sig.width}-bit)`}
              >
                <Activity size={12} color={isAdded ? '#38bdf8' : '#64748b'} />
                <span className="wave-tree-label">{sig.leafName}</span>
                <span className="wave-tree-width">
                  {sig.width > 1 ? `[${sig.width - 1}:0]` : '1b'}
                </span>
                <button
                  className="wave-tree-add-btn"
                  onClick={(e) => {
                    e.stopPropagation();
                    onAddSignal(sig);
                  }}
                  title="Add signal to waveform"
                >
                  <Plus size={13} />
                </button>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
};

export const WaveformViewer = ({ filePath, initialState, onStateChange, navRequest }) => {
  const [meta, setMeta] = useState(null);
  const [loadedPath, setLoadedPath] = useState(null);
  const [errorState, setErrorState] = useState({ path: null, message: null });

  const error = errorState.path === filePath ? errorState.message : null;
  const loading = Boolean(filePath) && loadedPath !== filePath && !error;

  const [addedSignals, setAddedSignals] = useState(initialState?.addedSignals ?? []);
  const [selectedSignalId, setSelectedSignalId] = useState(initialState?.selectedSignalId ?? null);
  const [dragIdx, setDragIdx] = useState(null);
  const [dropIdx, setDropIdx] = useState(null);

  const [viewRange, setViewRange] = useState(initialState?.viewRange ?? null);
  const [cursorTime, setCursorTime] = useState(initialState?.cursorTime ?? null);
  const [markerTime, setMarkerTime] = useState(initialState?.markerTime ?? null);

  const [treeCollapsed, setTreeCollapsed] = useState(false);
  const [treeWidth, setTreeWidth] = useState(250);
  const [signalsWidth, setSignalsWidth] = useState(280);
  const [searchQuery, setSearchQuery] = useState('');
  const [expandedScopes, setExpandedScopes] = useState(() => new Set());

  const [waveData, setWaveData] = useState({});
  const [fetching, setFetching] = useState(false);

  const rulerCanvasRef = useRef(null);
  const waveCanvasRef = useRef(null);
  const canvasWrapRef = useRef(null);
  const signalsScrollRef = useRef(null);
  const canvasScrollRef = useRef(null);
  const hScrollTrackRef = useRef(null);
  const hScrollDragRef = useRef({ active: false });
  const [canvasSize, setCanvasSize] = useState({ width: 800, height: 400 });

  const panRef = useRef({ active: false, startX: 0, startRange: null, moved: false });
  const resizeRef = useRef(null);
  const fetchAbortRef = useRef(null);
  const prefetchAbortRef = useRef(null);
  const prefetchKeyRef = useRef(null);
  const requestSeqRef = useRef(0);
  const loadedWindowRef = useRef(null);
  const viewRangeRef = useRef(viewRange);
  useEffect(() => {
    viewRangeRef.current = viewRange;
  }, [viewRange]);

  // Save state up to MainContentWindow on unmount (avoids render loop with inline callbacks)
  const stateRef = useRef({ addedSignals, selectedSignalId, viewRange, cursorTime, markerTime });
  useEffect(() => {
    stateRef.current = { addedSignals, selectedSignalId, viewRange, cursorTime, markerTime };
  }, [addedSignals, selectedSignalId, viewRange, cursorTime, markerTime]);

  const onStateChangeRef = useRef(onStateChange);
  useEffect(() => {
    onStateChangeRef.current = onStateChange;
  }, [onStateChange]);

  useEffect(() => {
    return () => {
      if (onStateChangeRef.current) {
        onStateChangeRef.current(stateRef.current);
      }
    };
  }, []);

  // Load VCD waveform metadata without extracting .gz
  useEffect(() => {
    if (!filePath) return;
    let mounted = true;
    loadedWindowRef.current = null;
    prefetchKeyRef.current = null;
    if (prefetchAbortRef.current) prefetchAbortRef.current.abort();

    fetch(`/api/vcd/waveform/meta?path=${encodeURIComponent(filePath)}`)
      .then((res) => res.json())
      .then((data) => {
        if (!mounted) return;
        if (data.error) {
          setErrorState({ path: filePath, message: data.error });
          return;
        }
        setErrorState({ path: null, message: null });
        setMeta(data);
        setLoadedPath(filePath);

        const startT = data.timeline?.startTime ?? 0;
        const endT = data.timeline?.endTime ?? 100;
        const totalTicks = Math.max(1, data.timeline?.totalTicks ?? 1);
        const span = Math.max(1, endT - startT);
        const cycleUnit = totalTicks > 1 ? span / (totalTicks - 1) : 1;
        const initialSpan = Math.min(span, Math.max(10, Math.round(cycleUnit * 20)));

        setViewRange((prev) => prev || { start: startT, end: startT + initialSpan });
        setCursorTime((prev) => (prev !== null ? prev : startT));

        // Expand top-level scopes by default (capped to avoid huge initial trees)
        const topScopes = new Set();
        for (const sig of data.signals || []) {
          if (sig.scope?.length > 0) {
            topScopes.add(sig.scope[0]);
            if (topScopes.size >= 5) break;
          }
        }
        setExpandedScopes(topScopes);

        // Auto-seed a few representative signals on fresh open
        setAddedSignals((prev) => {
          if (prev.length > 0) return prev;
          const allSigs = data.signals || [];
          const picked = [];
          const seenSids = new Set();
          const preferred = allSigs.filter((s) =>
            s.name === 'cycle' ||
            s.name === 'clk' ||
            s.name.endsWith('.valid') ||
            s.width === 1
          );
          for (const s of [...preferred, ...allSigs]) {
            if (!seenSids.has(s.sid)) {
              seenSids.add(s.sid);
              picked.push(s);
              if (picked.length >= 8) break;
            }
          }
          return picked;
        });
      })
      .catch((err) => {
        if (mounted) {
          setErrorState({ path: filePath, message: err.message });
        }
      });

    return () => {
      mounted = false;
    };
  }, [filePath]);

  // Measure waveform viewport width/height
  useEffect(() => {
    const el = canvasWrapRef.current;
    if (!el) return;
    const ro = new ResizeObserver((entries) => {
      for (const entry of entries) {
        const { width, height } = entry.contentRect;
        setCanvasSize({ width: Math.max(100, Math.floor(width)), height: Math.max(100, Math.floor(height)) });
      }
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, [loading]);

  // Fetch waveform data with wider aligned windows, incremental signal loading, and background prefetch
  useEffect(() => {
    if (!meta || !viewRange || addedSignals.length === 0) return;

    const uniqueSids = Array.from(new Set(addedSignals.map((s) => s.sid))).sort();
    const minT = meta.timeline?.startTime ?? 0;
    const maxT = meta.timeline?.endTime ?? 0;
    const totalTicks = Math.max(1, meta.timeline?.totalTicks ?? 1);
    const fullSpan = Math.max(1, maxT - minT);
    const cycleUnit = totalTicks > 1 ? fullSpan / (totalTicks - 1) : 1;
    const span = Math.max(1, viewRange.end - viewRange.start);
    const maxBuckets = Math.max(400, Math.min(2500, Math.floor(canvasSize.width * 1.5)));

    const chunkSpan =
      span <= cycleUnit * 200
        ? Math.min(fullSpan, Math.max(Math.round(cycleUnit * 500), Math.round(span * 4)))
        : Math.min(fullSpan, Math.max(1, Math.round(span * 2)));
    const maxKeepSpan = Math.max(chunkSpan * 4, Math.round(cycleUnit * 2500));

    const loaded = loadedWindowRef.current;
    const windowCovered =
      loaded &&
      loaded.filePath === filePath &&
      viewRange.start >= loaded.start &&
      viewRange.end <= loaded.end &&
      (!loaded.anyDownsampled || span >= (loaded.end - loaded.start) * 0.45);

    if (windowCovered) {
      const missingSids = uniqueSids.filter((sid) => !loaded.sidsSet.has(sid));
      if (missingSids.length > 0) {
        if (prefetchAbortRef.current) prefetchAbortRef.current.abort();
        prefetchKeyRef.current = null;
        if (fetchAbortRef.current) fetchAbortRef.current.abort();
        const ctrl = new AbortController();
        fetchAbortRef.current = ctrl;
        const seq = ++requestSeqRef.current;
        setFetching(true);

        fetch(buildWaveDataUrl(filePath, missingSids, loaded.start, loaded.end, maxBuckets), {
          signal: ctrl.signal,
        })
          .then((res) => res.json())
          .then((data) => {
            if (seq !== requestSeqRef.current || data.cancelled) return;
            if (!data.error && data.signals && loadedWindowRef.current === loaded) {
              const newDownsampled = Object.values(data.signals).some((s) => s.downsampled);
              for (const sid of missingSids) loaded.sidsSet.add(sid);
              loaded.anyDownsampled = loaded.anyDownsampled || newDownsampled;
              setWaveData((prev) => ({ ...prev, ...data.signals }));
            }
            setFetching(false);
          })
          .catch((err) => {
            if (err.name !== 'AbortError' && seq === requestSeqRef.current) {
              setFetching(false);
            }
          });
        return;
      }

      // Proactive background prefetch when approaching either edge of the loaded window
      if (!loaded.anyDownsampled) {
        const edgeThreshold = Math.max(cycleUnit * 60, chunkSpan * 0.3);
        let pfStart = null;
        let pfEnd = null;
        if (loaded.end < maxT && loaded.end - viewRange.end < edgeThreshold) {
          pfStart = loaded.end;
          pfEnd = Math.min(maxT, loaded.end + chunkSpan);
        } else if (loaded.start > minT && viewRange.start - loaded.start < edgeThreshold) {
          pfStart = Math.max(minT, loaded.start - chunkSpan);
          pfEnd = loaded.start;
        }

        if (pfStart !== null && pfEnd > pfStart) {
          const pfKey = `${filePath}|${pfStart}|${pfEnd}|${uniqueSids.join('\0')}`;
          if (prefetchKeyRef.current !== pfKey) {
            if (prefetchAbortRef.current) prefetchAbortRef.current.abort();
            const pfCtrl = new AbortController();
            prefetchAbortRef.current = pfCtrl;
            prefetchKeyRef.current = pfKey;
            const seq = requestSeqRef.current;

            fetch(buildWaveDataUrl(filePath, uniqueSids, pfStart, pfEnd, maxBuckets), {
              signal: pfCtrl.signal,
            })
              .then((res) => res.json())
              .then((data) => {
                if (seq !== requestSeqRef.current || data.cancelled) {
                  if (prefetchKeyRef.current === pfKey) prefetchKeyRef.current = null;
                  return;
                }
                const newDownsampled = Object.values(data.signals || {}).some((s) => s.downsampled);
                if (!data.error && data.signals && !newDownsampled && loadedWindowRef.current === loaded) {
                  setWaveData((prev) => {
                    const merged = mergeSignalWindow(
                      prev,
                      data.signals,
                      loaded.start,
                      loaded.end,
                      pfStart,
                      pfEnd,
                      maxKeepSpan
                    );
                    if (!merged) return prev;
                    loaded.start = merged.start;
                    loaded.end = merged.end;
                    return merged.signals;
                  });
                }
                if (prefetchKeyRef.current === pfKey) prefetchKeyRef.current = null;
              })
              .catch(() => {
                if (prefetchKeyRef.current === pfKey) prefetchKeyRef.current = null;
              });
          }
        }
      }
      return;
    }

    const halfPad = Math.max(Math.round((chunkSpan - span) / 2), Math.round(span * 0.5));
    const reqStart = Math.max(minT, Math.floor(viewRange.start - halfPad));
    const reqEnd = Math.min(maxT, Math.ceil(viewRange.end + halfPad));

    const timer = setTimeout(() => {
      if (prefetchAbortRef.current) prefetchAbortRef.current.abort();
      prefetchKeyRef.current = null;
      if (fetchAbortRef.current) fetchAbortRef.current.abort();
      const ctrl = new AbortController();
      fetchAbortRef.current = ctrl;
      const seq = ++requestSeqRef.current;
      setFetching(true);

      fetch(buildWaveDataUrl(filePath, uniqueSids, reqStart, reqEnd, maxBuckets), {
        signal: ctrl.signal,
      })
        .then((res) => res.json())
        .then((data) => {
          if (seq !== requestSeqRef.current || data.cancelled) return;
          if (!data.error && data.signals) {
            const anyDownsampled = Object.values(data.signals).some((s) => s.downsampled);
            loadedWindowRef.current = {
              filePath,
              sidsSet: new Set(uniqueSids),
              start: reqStart,
              end: reqEnd,
              anyDownsampled,
            };
            setWaveData(data.signals);
          }
          setFetching(false);
        })
        .catch((err) => {
          if (err.name !== 'AbortError' && seq === requestSeqRef.current) {
            setFetching(false);
          }
        });
    }, 25);

    return () => clearTimeout(timer);
  }, [filePath, meta, addedSignals, viewRange, canvasSize.width]);

  const signalTree = useMemo(() => buildSignalTree(meta?.signals || []), [meta]);

  const filteredSignals = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    if (!q || !meta?.signals) return [];
    return meta.signals.filter((s) => s.fullName.toLowerCase().includes(q)).slice(0, 200);
  }, [meta, searchQuery]);

  const addedIdSet = useMemo(() => new Set(addedSignals.map((s) => s.id)), [addedSignals]);

  const handleAddSignal = useCallback((sig) => {
    setAddedSignals((prev) => (prev.some((s) => s.id === sig.id) ? prev : [...prev, sig]));
    setSelectedSignalId(sig.id);
  }, []);

  const handleRemoveSignal = useCallback((id) => {
    setAddedSignals((prev) => prev.filter((s) => s.id !== id));
    setSelectedSignalId((prev) => (prev === id ? null : prev));
  }, []);

  const handleToggleScope = useCallback((path) => {
    setExpandedScopes((prev) => {
      const next = new Set(prev);
      if (next.has(path)) next.delete(path);
      else next.add(path);
      return next;
    });
  }, []);

  const clampRange = useCallback(
    (start, end) => {
      if (!meta) return { start, end };
      const minT = meta.timeline?.startTime ?? 0;
      const maxT = meta.timeline?.endTime ?? 100;
      const fullSpan = Math.max(1, maxT - minT);
      let span = Math.max(1, end - start);
      if (span > fullSpan) span = fullSpan;
      let s = Math.max(minT, start);
      let e = s + span;
      if (e > maxT) {
        e = maxT;
        s = Math.max(minT, e - span);
      }
      return { start: s, end: e };
    },
    [meta]
  );

  const zoomAtFactor = useCallback(
    (factor, anchorRatio = 0.5) => {
      setViewRange((prev) => {
        if (!prev) return prev;
        const oldSpan = Math.max(1, prev.end - prev.start);
        const anchorTime = prev.start + oldSpan * anchorRatio;
        const newSpan = Math.max(2, oldSpan * factor);
        return clampRange(anchorTime - newSpan * anchorRatio, anchorTime + newSpan * (1 - anchorRatio));
      });
    },
    [clampRange]
  );

  const handleFitAll = useCallback(() => {
    if (!meta) return;
    const minT = meta.timeline?.startTime ?? 0;
    const maxT = meta.timeline?.endTime ?? 100;
    setViewRange({ start: minT, end: Math.max(minT + 1, maxT) });
  }, [meta]);

  const handledNavNonceRef = useRef(null);

  const handleStepEdge = useCallback(
    (direction) => {
      const targetSig =
        addedSignals.find((s) => s.id === selectedSignalId) || addedSignals[0];
      if (!targetSig || cursorTime === null) return;

      fetch(
        `/api/vcd/waveform/edge?path=${encodeURIComponent(filePath)}&sid=${encodeURIComponent(
          targetSig.sid
        )}&time=${Math.round(cursorTime)}&direction=${direction}`
      )
        .then((res) => res.json())
        .then((res) => {
          if (res.time !== null && res.time !== undefined) {
            setCursorTime(res.time);
            setViewRange((prev) => {
              if (!prev) return prev;
              if (res.time >= prev.start && res.time <= prev.end) return prev;
              const half = Math.max(1, (prev.end - prev.start) / 2);
              return clampRange(res.time - half, res.time + half);
            });
          }
        })
        .catch(() => { });
    },
    [addedSignals, selectedSignalId, cursorTime, filePath, clampRange]
  );

  useEffect(() => {
    if (!navRequest?.nonce || !meta || loadedPath !== filePath) return;
    if (handledNavNonceRef.current === navRequest.nonce) return;

    const hasCycle = navRequest.cycle !== null && navRequest.cycle !== undefined;
    const removeList = Array.isArray(navRequest.remove_signals) ? navRequest.remove_signals : [];
    const addList = Array.isArray(navRequest.add_signals) ? navRequest.add_signals : [];
    if (!hasCycle && removeList.length === 0 && addList.length === 0) return;

    handledNavNonceRef.current = navRequest.nonce;

    if (removeList.length > 0 || addList.length > 0) {
      const clearAll = removeList.includes('*');
      const removeSet = new Set(removeList);
      const addByName = new Map();
      if (addList.length > 0) {
        const allSigs = meta.signals || [];
        for (const sig of allSigs) {
          addByName.set(sig.name, sig);
        }
      }
      setAddedSignals((prev) => {
        let next = clearAll ? [] : prev.filter((s) => !removeSet.has(s.name));
        if (addList.length > 0) {
          const existingIds = new Set(next.map((s) => s.id));
          for (const sigName of addList) {
            const sig = addByName.get(sigName);
            if (sig && !existingIds.has(sig.id)) {
              existingIds.add(sig.id);
              next = [...next, sig];
            }
          }
        }
        return next;
      });
    }

    if (hasCycle) {
      const minT = meta.timeline?.startTime ?? 0;
      const maxT = meta.timeline?.endTime ?? 100;
      const rawTarget = Number(navRequest.cycle);
      if (!Number.isNaN(rawTarget)) {
        const targetTime = Math.max(minT, Math.min(maxT, rawTarget));
        setCursorTime(targetTime);
        setViewRange((prev) => {
          if (!prev) {
            return clampRange(targetTime - 10, targetTime + 10);
          }
          if (targetTime >= prev.start && targetTime <= prev.end) return prev;
          const half = Math.max(1, (prev.end - prev.start) / 2);
          return clampRange(targetTime - half, targetTime + half);
        });
      }
    }
  }, [navRequest, meta, loadedPath, filePath, clampRange]);

  // Column resizers
  useEffect(() => {
    const onMove = (e) => {
      if (!resizeRef.current) return;
      const { target, startX, startW } = resizeRef.current;
      const delta = e.clientX - startX;
      if (target === 'tree') setTreeWidth(Math.max(180, Math.min(460, startW + delta)));
      if (target === 'signals') setSignalsWidth(Math.max(200, Math.min(520, startW + delta)));
    };
    const onUp = () => {
      resizeRef.current = null;
    };
    window.addEventListener('mousemove', onMove);
    window.addEventListener('mouseup', onUp);
    return () => {
      window.removeEventListener('mousemove', onMove);
      window.removeEventListener('mouseup', onUp);
    };
  }, []);

  // Draw Time Ruler
  useEffect(() => {
    drawWaveformRuler(rulerCanvasRef.current, {
      width: canvasSize.width,
      height: RULER_HEIGHT,
      viewRange,
      cursorTime,
      markerTime,
    });
  }, [viewRange, canvasSize.width, cursorTime, markerTime]);

  // Draw Waveform Signal Lanes
  useEffect(() => {
    const totalRowsHeight = Math.max(
      canvasSize.height - RULER_HEIGHT - HSCROLL_HEIGHT,
      addedSignals.length * ROW_HEIGHT
    );
    drawWaveformLanes(waveCanvasRef.current, {
      width: canvasSize.width,
      totalHeight: totalRowsHeight,
      rowHeight: ROW_HEIGHT,
      signals: addedSignals,
      waveData,
      viewRange,
      cursorTime,
      markerTime,
      selectedSignalId,
      totalTicks: meta?.timeline?.totalTicks ?? 0,
      startTime: meta?.timeline?.startTime ?? 0,
      endTime: meta?.timeline?.endTime ?? 0,
    });
  }, [addedSignals, waveData, viewRange, canvasSize, selectedSignalId, cursorTime, markerTime, meta]);

  // Pointer interactions on waveform canvas
  const timeFromClientX = useCallback((clientX) => {
    const vr = viewRangeRef.current;
    if (!waveCanvasRef.current || !vr) return null;
    const rect = waveCanvasRef.current.getBoundingClientRect();
    const ratio = Math.max(0, Math.min(1, (clientX - rect.left) / Math.max(1, rect.width)));
    return vr.start + ratio * (vr.end - vr.start);
  }, []);

  const handleCanvasWheel = useCallback(
    (e) => {
      const vr = viewRangeRef.current;
      if (!vr) return;
      e.preventDefault();
      if (e.ctrlKey || e.metaKey) {
        const rect = waveCanvasRef.current?.getBoundingClientRect();
        const ratio = rect ? Math.max(0, Math.min(1, (e.clientX - rect.left) / Math.max(1, rect.width))) : 0.5;
        zoomAtFactor(e.deltaY > 0 ? 1.25 : 0.8, ratio);
        return;
      }
      const delta = Math.abs(e.deltaX) > Math.abs(e.deltaY) ? e.deltaX : e.deltaY;
      if (delta === 0) return;
      const span = vr.end - vr.start;
      const shift = (delta / Math.max(1, canvasSize.width)) * span;
      setViewRange((prev) => (prev ? clampRange(prev.start + shift, prev.end + shift) : prev));
    },
    [canvasSize.width, clampRange, zoomAtFactor]
  );

  useEffect(() => {
    const el = waveCanvasRef.current;
    if (!el) return;
    el.addEventListener('wheel', handleCanvasWheel, { passive: false });
    return () => el.removeEventListener('wheel', handleCanvasWheel);
  }, [handleCanvasWheel, loading]);

  const handleCanvasMouseDown = useCallback((e) => {
    const vr = viewRangeRef.current;
    if (e.button !== 0 || !vr) return;
    panRef.current = {
      active: true,
      startX: e.clientX,
      startRange: vr,
      moved: false,
    };
  }, []);

  useEffect(() => {
    const onMove = (e) => {
      const hs = hScrollDragRef.current;
      if (hs.active) {
        const dx = e.clientX - hs.startX;
        const nextStart = hs.startViewStart + (dx / hs.availablePx) * hs.scrollableSpan;
        setViewRange(clampRange(nextStart, nextStart + hs.visibleSpan));
        return;
      }
      const pan = panRef.current;
      if (!pan.active || !pan.startRange) return;
      const dx = e.clientX - pan.startX;
      if (Math.abs(dx) > 3) pan.moved = true;
      if (!pan.moved) return;
      const span = pan.startRange.end - pan.startRange.start;
      const dt = -(dx / Math.max(1, canvasSize.width)) * span;
      setViewRange(clampRange(pan.startRange.start + dt, pan.startRange.end + dt));
    };
    const onUp = (e) => {
      if (hScrollDragRef.current.active) {
        hScrollDragRef.current.active = false;
      }
      const pan = panRef.current;
      if (!pan.active) return;
      if (!pan.moved) {
        const t = timeFromClientX(e.clientX);
        if (t !== null) {
          const snapped = Math.round(t);
          if (e.shiftKey) setMarkerTime(snapped);
          else setCursorTime(snapped);
        }
      }
      pan.active = false;
    };
    window.addEventListener('mousemove', onMove);
    window.addEventListener('mouseup', onUp);
    return () => {
      window.removeEventListener('mousemove', onMove);
      window.removeEventListener('mouseup', onUp);
    };
  }, [canvasSize.width, clampRange, timeFromClientX]);

  // Keep signal list & waveform canvas vertically scrolled together
  const syncScroll = (source) => {
    if (source === 'signals' && signalsScrollRef.current && canvasScrollRef.current) {
      canvasScrollRef.current.scrollTop = signalsScrollRef.current.scrollTop;
    } else if (source === 'canvas' && signalsScrollRef.current && canvasScrollRef.current) {
      signalsScrollRef.current.scrollTop = canvasScrollRef.current.scrollTop;
    }
  };

  if (loading) {
    return (
      <div className="wave-loading">
        <div className="wave-spinner" />
        <div>Parsing VCD hierarchy without extracting .gz...</div>
      </div>
    );
  }

  if (error) {
    return (
      <div className="wave-error">
        <Info size={28} />
        <div>Failed to load waveform: {error}</div>
      </div>
    );
  }

  const deltaTime = cursorTime !== null && markerTime !== null ? cursorTime - markerTime : null;

  const minT = meta?.timeline?.startTime ?? 0;
  const maxT = meta?.timeline?.endTime ?? 100;
  const fullSpan = Math.max(1, maxT - minT);
  const visibleSpan = viewRange ? Math.min(fullSpan, Math.max(1, viewRange.end - viewRange.start)) : fullSpan;
  const thumbPct = Math.min(100, Math.max(3, (visibleSpan / fullSpan) * 100));
  const scrollableSpan = Math.max(0, fullSpan - visibleSpan);
  const scrollRatio = viewRange && scrollableSpan > 0
    ? Math.max(0, Math.min(1, (viewRange.start - minT) / scrollableSpan))
    : 0;
  const thumbLeftPct = scrollRatio * (100 - thumbPct);

  return (
    <div className="wave-viewer">
      {/* Toolbar */}
      <div className="wave-toolbar">
        <div className="wave-toolbar-group">
          <button
            className={`wave-btn ${!treeCollapsed ? 'active' : ''}`}
            onClick={() => setTreeCollapsed((c) => !c)}
            title={treeCollapsed ? 'Show Signal Browser' : 'Hide Signal Browser'}
          >
            {treeCollapsed ? <PanelLeftOpen size={14} /> : <PanelLeftClose size={14} />}
            Signals
          </button>
        </div>

        <div className="wave-toolbar-sep" />

        <div className="wave-toolbar-group">
          <button className="wave-btn" onClick={() => zoomAtFactor(0.65)} title="Zoom In">
            <ZoomIn size={14} />
          </button>
          <button className="wave-btn" onClick={() => zoomAtFactor(1.5)} title="Zoom Out">
            <ZoomOut size={14} />
          </button>
          <button className="wave-btn" onClick={handleFitAll} title="Zoom Fit Full Trace">
            <Maximize2 size={14} />
            Fit
          </button>
        </div>

        <div className="wave-toolbar-sep" />

        <div className="wave-toolbar-group">
          <button
            className="wave-btn"
            onClick={() => handleStepEdge('prev')}
            disabled={addedSignals.length === 0}
            title="Jump to Previous Edge of Selected Signal"
          >
            <SkipBack size={14} />
            Prev Edge
          </button>
          <button
            className="wave-btn"
            onClick={() => handleStepEdge('next')}
            disabled={addedSignals.length === 0}
            title="Jump to Next Edge of Selected Signal"
          >
            Next Edge
            <SkipForward size={14} />
          </button>
          {markerTime !== null && (
            <button className="wave-btn" onClick={() => setMarkerTime(null)} title="Clear Reference Marker (Shift+Click sets marker)">
              Clear Marker
            </button>
          )}
        </div>

        <div className="wave-meta-badges">
          <span>
            Signals: <strong>{meta?.signals?.length || 0}</strong>
          </span>
          {cursorTime !== null && (
            <span className="wave-cursor-badge">
              Cursor: <strong>{cursorTime}</strong>
            </span>
          )}
          {deltaTime !== null && (
            <span className="wave-delta-badge">
              Δt: <strong>{deltaTime >= 0 ? `+${deltaTime}` : deltaTime}</strong>
            </span>
          )}
        </div>
      </div>

      {/* Main Split Area */}
      <div className="wave-body">
        {!treeCollapsed && (
          <>
            <div className="wave-tree-pane" style={{ width: `${treeWidth}px` }}>
              <div className="wave-pane-header">
                <span>Signal Hierarchy</span>
                <span>{meta?.signals?.length || 0}</span>
              </div>
              <div className="wave-search-box">
                <Search size={13} color="#64748b" />
                <input
                  type="text"
                  className="wave-search-input"
                  placeholder="Filter signals..."
                  value={searchQuery}
                  onChange={(e) => setSearchQuery(e.target.value)}
                />
                {searchQuery && (
                  <button className="wave-remove-btn" onClick={() => setSearchQuery('')}>
                    <X size={12} />
                  </button>
                )}
              </div>
              <div className="wave-tree-scroll">
                {searchQuery.trim() ? (
                  filteredSignals.length === 0 ? (
                    <div style={{ padding: '12px', fontSize: '13px', color: 'var(--text-secondary)' }}>
                      No matching signals
                    </div>
                  ) : (
                    filteredSignals.map((sig) => {
                      const isAdded = addedIdSet.has(sig.id);
                      return (
                        <div
                          key={sig.id}
                          className={`wave-tree-node ${isAdded ? 'added' : ''}`}
                          onDoubleClick={() => handleAddSignal(sig)}
                          title={sig.fullName}
                        >
                          <Activity size={12} color={isAdded ? '#38bdf8' : '#64748b'} />
                          <span className="wave-tree-label">{sig.fullName}</span>
                          <span className="wave-tree-width">{sig.width > 1 ? `[${sig.width - 1}:0]` : '1b'}</span>
                          <button
                            className="wave-tree-add-btn"
                            onClick={() => handleAddSignal(sig)}
                            title="Add signal"
                          >
                            <Plus size={13} />
                          </button>
                        </div>
                      );
                    })
                  )
                ) : (
                  <>
                    {Array.from(signalTree.children.values())
                      .sort((a, b) => a.name.localeCompare(b.name))
                      .map((child) => (
                        <ScopeTreeNode
                          key={child.path}
                          node={child}
                          depth={0}
                          expandedScopes={expandedScopes}
                          onToggleScope={handleToggleScope}
                          addedIdSet={addedIdSet}
                          onAddSignal={handleAddSignal}
                        />
                      ))}
                    {signalTree.signals.map((sig) => {
                      const isAdded = addedIdSet.has(sig.id);
                      return (
                        <div
                          key={sig.id}
                          className={`wave-tree-node ${isAdded ? 'added' : ''}`}
                          onDoubleClick={() => handleAddSignal(sig)}
                        >
                          <Activity size={12} color={isAdded ? '#38bdf8' : '#64748b'} />
                          <span className="wave-tree-label">{sig.leafName}</span>
                          <span className="wave-tree-width">{sig.width > 1 ? `[${sig.width - 1}:0]` : '1b'}</span>
                          <button className="wave-tree-add-btn" onClick={() => handleAddSignal(sig)}>
                            <Plus size={13} />
                          </button>
                        </div>
                      );
                    })}
                  </>
                )}
              </div>
            </div>
            <div
              className="wave-resizer"
              onMouseDown={(e) => {
                e.preventDefault();
                resizeRef.current = { target: 'tree', startX: e.clientX, startW: treeWidth };
              }}
            />
          </>
        )}

        {/* Active Signals List */}
        <div className="wave-signals-pane" style={{ width: `${signalsWidth}px` }}>
          <div className="wave-pane-header">
            <span>Wave Signals ({addedSignals.length})</span>
            {addedSignals.length > 0 && (
              <button
                className="wave-remove-btn"
                title="Clear All Signals"
                onClick={() => {
                  setAddedSignals([]);
                  setSelectedSignalId(null);
                }}
              >
                <Trash2 size={13} />
              </button>
            )}
          </div>
          <div
            className="wave-signals-list"
            ref={signalsScrollRef}
            onScroll={() => syncScroll('signals')}
          >
            {addedSignals.map((sig, idx) => {
              const rawVal = getSignalValueAtTime(waveData[sig.sid], cursorTime);
              const formatted = formatSignalValue(rawVal, sig);
              const valClass =
                formatted === 'X' ? 'is-x' : formatted === 'Z' ? 'is-z' : '';
              const isDragging = dragIdx === idx;
              const dropClass =
                dropIdx === idx && dragIdx !== null && dragIdx !== idx
                  ? dragIdx < idx
                    ? 'drop-after'
                    : 'drop-before'
                  : '';

              return (
                <div
                  key={sig.id}
                  draggable
                  className={`wave-signal-row ${selectedSignalId === sig.id ? 'selected' : ''} ${isDragging ? 'dragging' : ''} ${dropClass}`}
                  onClick={() => setSelectedSignalId(sig.id)}
                  onDragStart={(e) => {
                    setDragIdx(idx);
                    e.dataTransfer.effectAllowed = 'move';
                    e.dataTransfer.setData('text/plain', String(idx));
                  }}
                  onDragOver={(e) => {
                    e.preventDefault();
                    e.dataTransfer.dropEffect = 'move';
                    if (dropIdx !== idx) setDropIdx(idx);
                  }}
                  onDrop={(e) => {
                    e.preventDefault();
                    if (dragIdx !== null && dragIdx !== idx) {
                      setAddedSignals((prev) => {
                        const next = [...prev];
                        const [moved] = next.splice(dragIdx, 1);
                        next.splice(idx, 0, moved);
                        return next;
                      });
                    }
                    setDragIdx(null);
                    setDropIdx(null);
                  }}
                  onDragEnd={() => {
                    setDragIdx(null);
                    setDropIdx(null);
                  }}
                  title={`${sig.fullName} (${sig.type}) = ${formatted} — Drag to reorder`}
                >
                  <GripVertical size={12} className="wave-drag-handle" />
                  <span className="wave-signal-name">{sig.name}</span>
                  <span className={`wave-signal-val ${valClass}`}>{formatted}</span>
                  <button
                    className="wave-remove-btn"
                    onClick={(e) => {
                      e.stopPropagation();
                      handleRemoveSignal(sig.id);
                    }}
                    title="Remove signal"
                  >
                    <X size={12} />
                  </button>
                </div>
              );
            })}
          </div>
        </div>

        <div
          className="wave-resizer"
          onMouseDown={(e) => {
            e.preventDefault();
            resizeRef.current = { target: 'signals', startX: e.clientX, startW: signalsWidth };
          }}
        />

        {/* Waveform Canvas Viewport */}
        <div className="wave-canvas-pane" ref={canvasWrapRef}>
          {fetching && <div className="wave-fetching-pill">Loading window...</div>}
          <div className="wave-ruler-wrap">
            <canvas
              ref={rulerCanvasRef}
              onClick={(e) => {
                const t = timeFromClientX(e.clientX);
                if (t !== null) {
                  if (e.shiftKey) setMarkerTime(Math.round(t));
                  else setCursorTime(Math.round(t));
                }
              }}
            />
          </div>
          <div
            className="wave-canvas-scroll"
            ref={canvasScrollRef}
            onScroll={() => syncScroll('canvas')}
          >
            <canvas
              ref={waveCanvasRef}
              className="wave-canvas-el"
              onMouseDown={handleCanvasMouseDown}
            />
            {addedSignals.length === 0 && (
              <div className="wave-empty-hint">
                <div>Double-click or click + on signals in the Signal Hierarchy to plot waveforms.</div>
                <div style={{ fontSize: '12px', opacity: 0.7 }}>
                  Scroll or drag to move timeline · Ctrl+Scroll to zoom · Click to place cursor · Shift+Click to set Δt marker
                </div>
              </div>
            )}
          </div>
          <div
            className="wave-hscroll-bar"
            ref={hScrollTrackRef}
            onMouseDown={(e) => {
              if (!viewRange || !hScrollTrackRef.current) return;
              const rect = hScrollTrackRef.current.getBoundingClientRect();
              const clickRatio = Math.max(0, Math.min(1, (e.clientX - rect.left) / Math.max(1, rect.width)));
              const targetCenter = minT + clickRatio * fullSpan;
              setViewRange(clampRange(targetCenter - visibleSpan / 2, targetCenter + visibleSpan / 2));
            }}
            title="Drag thumb or click track to scrub timeline"
          >
            <div
              className="wave-hscroll-thumb"
              style={{ width: `${thumbPct}%`, left: `${thumbLeftPct}%` }}
              onMouseDown={(e) => {
                e.stopPropagation();
                e.preventDefault();
                if (!viewRange || !hScrollTrackRef.current || scrollableSpan <= 0) return;
                const trackPx = hScrollTrackRef.current.getBoundingClientRect().width;
                const thumbPx = (thumbPct / 100) * trackPx;
                hScrollDragRef.current = {
                  active: true,
                  startX: e.clientX,
                  startViewStart: viewRange.start,
                  visibleSpan,
                  scrollableSpan,
                  availablePx: Math.max(1, trackPx - thumbPx),
                };
              }}
            />
          </div>
        </div>
      </div>
    </div>
  );
};

export default WaveformViewer;
