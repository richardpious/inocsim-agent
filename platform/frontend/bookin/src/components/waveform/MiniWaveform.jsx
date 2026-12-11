import { useState, useEffect, useRef, useMemo, useCallback } from 'react';
import { ZoomIn, ZoomOut, Crosshair, Search, Plus, X, Filter, ChevronDown } from 'lucide-react';
import {
  formatSignalValue,
  getSignalValueAtTime,
  buildWaveDataUrl,
  drawWaveformRuler,
  drawWaveformLanes,
} from './waveformUtils';
import './MiniWaveform.css';

const MINI_ROW_HEIGHT = 24;
const MINI_RULER_HEIGHT = 26;
const DEFAULT_HALF_WINDOW = 15;
const MAX_PRESET_SIGNALS = 64;

// Cache /api/vcd/waveform/meta responses per filePath across router clicks & tab switches
const waveMetaCache = new Map();

function getRouterShortName(sig, routerId) {
  const full = sig.fullName || sig.name || '';
  const prefix = `router_${routerId}.`;
  const idx = full.indexOf(prefix);
  if (idx >= 0) return full.slice(idx + prefix.length);
  return sig.name || full;
}

function formatCompactSignalLabel(shortName) {
  return shortName
    .replace(/^pipe\.([^.]+)\.in_(\d+)\.vc_(\d+)\./, '$1 P$2.V$3.')
    .replace(/^in_(\d+)\.vc_(\d+)\./, 'P$1.V$2.')
    .replace(/^ds\.out_(\d+)\.vc_(\d+)\./, 'ds P$1.V$2.')
    .replace(/^xbar\.exp_(in|out)_(\d+)\./, 'xbar.$1$2.')
    .replace(/\.occupancy$/, '.occ')
    .replace(/\.available$/, '.avail')
    .replace(/\.flit_id$/, '.flit')
    .replace(/\.packet_id$/, '.pkt')
    .replace(/\.front_flit$/, '.front');
}

function matchesRouter(sig, routerId) {
  const prefix = `router_${routerId}.`;
  const full = sig.fullName || '';
  const name = sig.name || '';
  return (
    full.startsWith(prefix) ||
    full.includes(`.${prefix}`) ||
    name.startsWith(prefix)
  );
}

function getPortFromName(shortName) {
  const m = shortName.match(/(?:^|\.)(?:in|link|out)_(\d+)(?:\.|$)/);
  return m ? Number(m[1]) : null;
}

function buildPresetSignals(routerSignals, presetId, portFilter) {
  const byPort = portFilter === 'all'
    ? routerSignals
    : routerSignals.filter((s) => getPortFromName(s._short) === Number(portFilter));

  let matched = [];
  if (presetId === 'ports') {
    matched = byPort.filter((s) =>
      /^(in|link)_\d+\.(valid|flit_id|packet_id|vc|head|tail)$/.test(s._short)
    );
  } else if (presetId === 'pipeline') {
    matched = byPort.filter((s) =>
      /^pipe\.[^.]+\.in_\d+\.vc_\d+\.(valid|result|flit_id|output)$/.test(s._short) ||
      /^xbar\./.test(s._short)
    );
  } else if (presetId === 'vc') {
    matched = byPort.filter((s) =>
      /^in_\d+\.vc_\d+\.(occupancy|state|front_flit|out_port|out_vc)$/.test(s._short)
    );
  } else if (presetId === 'credits') {
    matched = byPort.filter((s) =>
      /^ds\.out_\d+\.vc_\d+\.(occupancy|available)$/.test(s._short)
    );
  }

  return matched.slice(0, MAX_PRESET_SIGNALS);
}

/**
 * Compact waveform viewer embedded inside RouterDetailsCard for a single router
 * and a window of cycles centered around `currentCycle`.
 */
export const MiniWaveform = ({
  filePath,
  routerId,
  currentCycle,
  timelineTicks,
  numPorts = 5,
  onCycleChange,
}) => {
  const [fetchedMeta, setFetchedMeta] = useState({ path: null, data: null, error: null });
  const cachedMeta = filePath ? waveMetaCache.get(filePath) ?? null : null;
  const waveMeta = cachedMeta ?? (fetchedMeta.path === filePath ? fetchedMeta.data : null);
  const metaError = !cachedMeta && fetchedMeta.path === filePath ? fetchedMeta.error : null;
  const metaLoading = Boolean(filePath) && !waveMeta && !metaError;

  const [preset, setPreset] = useState('ports');
  const [portFilter, setPortFilter] = useState('all');
  const [portMenuOpen, setPortMenuOpen] = useState(false);
  const [activeOnly, setActiveOnly] = useState(false);
  const [signalQuery, setSignalQuery] = useState('');
  const [customSignals, setCustomSignals] = useState([]);

  const [halfSpan, setHalfSpan] = useState(DEFAULT_HALF_WINDOW);
  const [viewOffset, setViewOffset] = useState(0);
  const [waveData, setWaveData] = useState({});
  const [fetching, setFetching] = useState(false);
  const [namesWidth, setNamesWidth] = useState(195);
  const [selectedSignalId, setSelectedSignalId] = useState(null);
  const [hoveredSignalId, setHoveredSignalId] = useState(null);

  const rulerCanvasRef = useRef(null);
  const waveCanvasRef = useRef(null);
  const canvasWrapRef = useRef(null);
  const namesScrollRef = useRef(null);
  const canvasScrollRef = useRef(null);
  const [canvasWidth, setCanvasWidth] = useState(260);
  const [canvasHeight, setCanvasHeight] = useState(240);

  const panRef = useRef({ active: false, startX: 0, startOffset: 0, moved: false });
  const resizeRef = useRef(null);
  const portMenuRef = useRef(null);
  const fetchAbortRef = useRef(null);
  const requestSeqRef = useRef(0);
  const loadedWindowRef = useRef(null);

  // Load waveform metadata once per filePath
  useEffect(() => {
    if (!filePath || waveMetaCache.has(filePath)) return;
    let mounted = true;

    fetch(`/api/vcd/waveform/meta?path=${encodeURIComponent(filePath)}`)
      .then((res) => res.json())
      .then((data) => {
        if (!mounted) return;
        if (data.error) {
          setFetchedMeta({ path: filePath, data: null, error: data.error });
          return;
        }
        if (waveMetaCache.size >= 3) {
          const oldestKey = waveMetaCache.keys().next().value;
          waveMetaCache.delete(oldestKey);
        }
        waveMetaCache.set(filePath, data);
        setFetchedMeta({ path: filePath, data, error: null });
      })
      .catch((err) => {
        if (mounted) {
          setFetchedMeta({ path: filePath, data: null, error: err.message });
        }
      });

    return () => {
      mounted = false;
    };
  }, [filePath]);

  // Fast lookup map for subcycle tick formatting
  const tickDisplayMap = useMemo(() => {
    const map = new Map();
    if (Array.isArray(timelineTicks)) {
      for (const t of timelineTicks) {
        map.set(t.tick, String(t.display));
      }
    }
    return map;
  }, [timelineTicks]);

  const formatTick = useCallback(
    (t) => tickDisplayMap.get(t) ?? String(t),
    [tickDisplayMap]
  );

  // All signals belonging to this router
  const routerSignals = useMemo(() => {
    if (!waveMeta?.signals) return [];
    return waveMeta.signals
      .filter((s) => matchesRouter(s, routerId))
      .map((s) => {
        const shortName = getRouterShortName(s, routerId);
        return {
          ...s,
          _short: shortName,
          _compact: formatCompactSignalLabel(shortName),
        };
      });
  }, [waveMeta, routerId]);

  const customSidSet = useMemo(() => new Set(customSignals.map((s) => s.sid)), [customSignals]);

  // Candidate signals before "activeOnly" filtering
  const candidateSignals = useMemo(() => {
    if (preset === 'custom') {
      return customSignals;
    }
    const presetSigs = buildPresetSignals(routerSignals, preset, portFilter);
    const merged = [...presetSigs];
    const seen = new Set(merged.map((s) => s.sid));
    for (const cs of customSignals) {
      if (!seen.has(cs.sid)) {
        seen.add(cs.sid);
        merged.push(cs);
      }
    }
    const q = signalQuery.trim().toLowerCase();
    if (!q) return merged;
    return merged.filter((s) => (s._short || s.name).toLowerCase().includes(q));
  }, [routerSignals, preset, portFilter, customSignals, signalQuery]);

  // Search suggestions from all router signals (for adding extra signals)
  const searchMatches = useMemo(() => {
    const q = signalQuery.trim().toLowerCase();
    if (!q) return [];
    const candidateSids = new Set(candidateSignals.map((s) => s.sid));
    return routerSignals
      .filter((s) => s._short.toLowerCase().includes(q) && !candidateSids.has(s.sid))
      .slice(0, 12);
  }, [routerSignals, signalQuery, candidateSignals]);

  // Compute clamped visible cycle window around currentCycle + viewOffset
  const minT = waveMeta?.timeline?.startTime ?? 0;
  const maxT = waveMeta?.timeline?.endTime ?? 100;
  const totalTicks = Math.max(1, waveMeta?.timeline?.totalTicks ?? 1);
  const fullSpan = Math.max(1, maxT - minT);
  const cycleUnit = totalTicks > 1 ? Math.max(1, fullSpan / (totalTicks - 1)) : 1;

  const viewRange = useMemo(() => {
    const span = Math.min(fullSpan, Math.max(4, Math.round(halfSpan * 2 * cycleUnit)));
    const center = (currentCycle ?? minT) + viewOffset;
    let start = Math.round(center - span / 2);
    let end = start + span;
    if (start < minT) {
      start = minT;
      end = Math.min(maxT, start + span);
    }
    if (end > maxT) {
      end = maxT;
      start = Math.max(minT, end - span);
    }
    return { start, end: Math.max(start + 1, end) };
  }, [currentCycle, viewOffset, halfSpan, minT, maxT, fullSpan, cycleUnit]);

  const viewRangeRef = useRef(viewRange);
  useEffect(() => {
    viewRangeRef.current = viewRange;
  }, [viewRange]);

  // Measure viewport dimensions
  useEffect(() => {
    const el = canvasWrapRef.current;
    if (!el) return;
    const ro = new ResizeObserver((entries) => {
      for (const entry of entries) {
        const { width, height } = entry.contentRect;
        setCanvasWidth(Math.max(120, Math.floor(width)));
        setCanvasHeight(Math.max(120, Math.floor(height)));
      }
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, [metaLoading]);

  // Fetch padded waveform window for candidate signals
  useEffect(() => {
    if (!waveMeta || candidateSignals.length === 0) return;

    const uniqueSids = Array.from(new Set(candidateSignals.map((s) => s.sid))).sort();
    const span = Math.max(1, viewRange.end - viewRange.start);
    const pad = Math.max(Math.round(cycleUnit * 60), Math.round(span * 2));
    const maxBuckets = Math.max(300, Math.min(1200, Math.floor(canvasWidth * 2)));

    const loaded = loadedWindowRef.current;
    const covered =
      loaded &&
      loaded.filePath === filePath &&
      viewRange.start >= loaded.start &&
      viewRange.end <= loaded.end;

    if (covered) {
      const missingSids = uniqueSids.filter((sid) => !loaded.sidsSet.has(sid));
      if (missingSids.length === 0) return;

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
            for (const sid of missingSids) loaded.sidsSet.add(sid);
            setWaveData((prev) => ({ ...prev, ...data.signals }));
          }
          setFetching(false);
        })
        .catch((err) => {
          if (err.name !== 'AbortError' && seq === requestSeqRef.current) setFetching(false);
        });
      return;
    }

    const reqStart = Math.max(minT, viewRange.start - pad);
    const reqEnd = Math.min(maxT, viewRange.end + pad);

    const timer = setTimeout(() => {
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
            loadedWindowRef.current = {
              filePath,
              sidsSet: new Set(uniqueSids),
              start: reqStart,
              end: reqEnd,
            };
            setWaveData(data.signals);
          }
          setFetching(false);
        })
        .catch((err) => {
          if (err.name !== 'AbortError' && seq === requestSeqRef.current) setFetching(false);
        });
    }, 30);

    return () => clearTimeout(timer);
  }, [filePath, waveMeta, candidateSignals, viewRange, canvasWidth, minT, maxT, cycleUnit]);

  // Abort pending request on unmount
  useEffect(() => {
    return () => {
      if (fetchAbortRef.current) fetchAbortRef.current.abort();
    };
  }, []);

  // Close port dropdown on outside click
  useEffect(() => {
    if (!portMenuOpen) return;
    const onMouseDown = (e) => {
      if (portMenuRef.current && !portMenuRef.current.contains(e.target)) {
        setPortMenuOpen(false);
      }
    };
    window.addEventListener('mousedown', onMouseDown);
    return () => window.removeEventListener('mousedown', onMouseDown);
  }, [portMenuOpen]);

  // Optionally filter to signals that change inside the visible window
  const visibleSignals = useMemo(() => {
    if (!activeOnly) return candidateSignals;
    const { start, end } = viewRange;
    return candidateSignals.filter((sig) => {
      const sd = waveData[sig.sid];
      if (!sd?.transitions?.length) return false;
      return sd.transitions.some((tr) => tr[0] > start && tr[0] <= end);
    });
  }, [activeOnly, candidateSignals, waveData, viewRange]);

  // Draw mini ruler (subtract 1px for the ruler wrapper bottom border)
  useEffect(() => {
    drawWaveformRuler(rulerCanvasRef.current, {
      width: canvasWidth,
      height: MINI_RULER_HEIGHT - 1,
      viewRange,
      cursorTime: currentCycle,
      minTickSpacingPx: 55,
      formatTick,
    });
  }, [canvasWidth, viewRange, currentCycle, formatTick]);

  // Draw mini waveform lanes
  useEffect(() => {
    const totalHeight = Math.max(
      canvasHeight - MINI_RULER_HEIGHT,
      visibleSignals.length * MINI_ROW_HEIGHT
    );
    drawWaveformLanes(waveCanvasRef.current, {
      width: canvasWidth,
      totalHeight,
      rowHeight: MINI_ROW_HEIGHT,
      signals: visibleSignals,
      waveData,
      viewRange,
      cursorTime: currentCycle,
      selectedSignalId: hoveredSignalId ?? selectedSignalId,
      totalTicks,
      startTime: minT,
      endTime: maxT,
      minTickSpacingPx: 55,
    });
  }, [canvasWidth, canvasHeight, visibleSignals, waveData, viewRange, currentCycle, hoveredSignalId, selectedSignalId, totalTicks, minT, maxT]);

  const timeFromClientX = useCallback((clientX) => {
    const vr = viewRangeRef.current;
    const el = waveCanvasRef.current || rulerCanvasRef.current;
    if (!el || !vr) return null;
    const rect = el.getBoundingClientRect();
    const ratio = Math.max(0, Math.min(1, (clientX - rect.left) / Math.max(1, rect.width)));
    return vr.start + ratio * (vr.end - vr.start);
  }, []);

  const handleWheel = useCallback(
    (e) => {
      e.preventDefault();
      if (e.ctrlKey || e.metaKey) {
        setHalfSpan((prev) => {
          const factor = e.deltaY > 0 ? 1.25 : 0.8;
          return Math.max(3, Math.min(200, Math.round(prev * factor)));
        });
        return;
      }
      const delta = Math.abs(e.deltaX) > Math.abs(e.deltaY) ? e.deltaX : e.deltaY;
      if (delta === 0) return;
      const vr = viewRangeRef.current;
      const span = vr.end - vr.start;
      const shift = Math.round((delta / Math.max(1, canvasWidth)) * span);
      setViewOffset((prev) => prev + shift);
    },
    [canvasWidth]
  );

  useEffect(() => {
    const el = waveCanvasRef.current;
    if (!el) return;
    el.addEventListener('wheel', handleWheel, { passive: false });
    return () => el.removeEventListener('wheel', handleWheel);
  }, [handleWheel, metaLoading]);

  const handleCanvasMouseDown = useCallback((e) => {
    if (e.button !== 0) return;
    panRef.current = {
      active: true,
      startX: e.clientX,
      startOffset: viewOffset,
      moved: false,
    };
  }, [viewOffset]);

  useEffect(() => {
    const onMove = (e) => {
      if (resizeRef.current) {
        const { startX, startW } = resizeRef.current;
        setNamesWidth(Math.max(130, Math.min(420, startW + (e.clientX - startX))));
        return;
      }
      const pan = panRef.current;
      if (!pan.active) return;
      const dx = e.clientX - pan.startX;
      if (Math.abs(dx) > 3) pan.moved = true;
      if (!pan.moved) return;
      const vr = viewRangeRef.current;
      const span = vr.end - vr.start;
      const dt = Math.round(-(dx / Math.max(1, canvasWidth)) * span);
      setViewOffset(pan.startOffset + dt);
    };
    const onUp = (e) => {
      if (resizeRef.current) {
        resizeRef.current = null;
      }
      const pan = panRef.current;
      if (!pan.active) return;
      if (!pan.moved && onCycleChange) {
        const t = timeFromClientX(e.clientX);
        if (t !== null) {
          onCycleChange(Math.max(minT, Math.min(maxT, Math.round(t))));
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
  }, [canvasWidth, minT, maxT, onCycleChange, timeFromClientX]);

  const syncScroll = (source) => {
    if (source === 'names' && namesScrollRef.current && canvasScrollRef.current) {
      canvasScrollRef.current.scrollTop = namesScrollRef.current.scrollTop;
    } else if (source === 'canvas' && namesScrollRef.current && canvasScrollRef.current) {
      namesScrollRef.current.scrollTop = canvasScrollRef.current.scrollTop;
    }
  };

  const handleAddCustomSignal = (sig) => {
    setCustomSignals((prev) => (prev.some((s) => s.sid === sig.sid) ? prev : [...prev, sig]));
    setSignalQuery('');
  };

  const handleRemoveCustomSignal = (sid) => {
    setCustomSignals((prev) => prev.filter((s) => s.sid !== sid));
  };

  if (!filePath) {
    return <div className="mini-wave-empty">No VCD trace loaded.</div>;
  }

  if (metaLoading) {
    return <div className="mini-wave-empty">Loading waveform metadata...</div>;
  }

  if (metaError) {
    return <div className="mini-wave-empty mini-wave-error">Waveform error: {metaError}</div>;
  }

  const presets = [
    { id: 'ports', label: 'Ports' },
    { id: 'pipeline', label: 'Pipeline' },
    { id: 'vc', label: 'VCs' },
    { id: 'credits', label: 'Credits' },
    { id: 'custom', label: `Pinned (${customSignals.length})` },
  ];

  return (
    <div className="mini-wave-root">
      {/* Preset & Zoom Toolbar */}
      <div className="mini-wave-toolbar">
        <div className="mini-wave-presets">
          {presets.map((p) => (
            <button
              key={p.id}
              type="button"
              className={`mini-wave-pill ${preset === p.id ? 'active' : ''}`}
              onClick={() => setPreset(p.id)}
            >
              {p.label}
            </button>
          ))}
        </div>

        <div className="mini-wave-controls">
          {preset !== 'custom' && (
            <div className="mini-wave-port-dropdown" ref={portMenuRef}>
              <button
                type="button"
                className={`mini-wave-port-trigger ${portMenuOpen ? 'open' : ''}`}
                onClick={() => setPortMenuOpen((o) => !o)}
                aria-expanded={portMenuOpen}
                aria-haspopup="listbox"
                title="Filter by router port"
              >
                <span>{portFilter === 'all' ? 'All Ports' : `Port ${portFilter}`}</span>
                <ChevronDown size={12} className={`mini-wave-port-chevron ${portMenuOpen ? 'open' : ''}`} />
              </button>
              {portMenuOpen && (
                <div className="mini-wave-port-menu" role="listbox" aria-label="Router port filter">
                  {[
                    { value: 'all', label: 'All Ports' },
                    ...Array.from({ length: numPorts }, (_, i) => ({
                      value: String(i),
                      label: `Port ${i}`,
                    })),
                  ].map((opt) => (
                    <button
                      key={opt.value}
                      type="button"
                      role="option"
                      aria-selected={portFilter === opt.value}
                      className={`mini-wave-port-item ${portFilter === opt.value ? 'active' : ''}`}
                      onClick={() => {
                        setPortFilter(opt.value);
                        setPortMenuOpen(false);
                      }}
                    >
                      <span>{opt.label}</span>
                      {portFilter === opt.value && <span className="mini-wave-port-dot" />}
                    </button>
                  ))}
                </div>
              )}
            </div>
          )}
          <button
            type="button"
            className={`mini-wave-icon-btn ${activeOnly ? 'active' : ''}`}
            onClick={() => setActiveOnly((v) => !v)}
            title="Show only signals that toggle in this window"
          >
            <Filter size={12} />
            <span>Active</span>
          </button>
          <button
            type="button"
            className="mini-wave-icon-btn"
            onClick={() => setHalfSpan((h) => Math.max(3, Math.round(h * 0.65)))}
            title="Zoom In"
          >
            <ZoomIn size={12} />
          </button>
          <button
            type="button"
            className="mini-wave-icon-btn"
            onClick={() => setHalfSpan((h) => Math.min(200, Math.round(h * 1.5)))}
            title="Zoom Out"
          >
            <ZoomOut size={12} />
          </button>
          <button
            type="button"
            className={`mini-wave-icon-btn ${viewOffset === 0 ? '' : 'active'}`}
            onClick={() => setViewOffset(0)}
            title="Center window on current cycle"
          >
            <Crosshair size={12} />
          </button>
        </div>
      </div>

      {/* Signal filter / pin bar */}
      <div className="mini-wave-search-wrap">
        <div className="mini-wave-search-box">
          <Search size={12} color="#64748b" />
          <input
            type="text"
            className="mini-wave-search-input"
            placeholder={`Filter or pin router_${routerId} signals...`}
            value={signalQuery}
            onChange={(e) => setSignalQuery(e.target.value)}
          />
          {signalQuery && (
            <button type="button" className="mini-wave-clear-btn" onClick={() => setSignalQuery('')}>
              <X size={12} />
            </button>
          )}
        </div>
        <div className="mini-wave-window-badge">
          {formatTick(viewRange.start)}–{formatTick(viewRange.end)}
          {fetching && <span className="mini-wave-dot" title="Loading..." />}
        </div>
      </div>

      {searchMatches.length > 0 && (
        <div className="mini-wave-suggestions">
          {searchMatches.map((sig) => (
            <button
              key={sig.sid}
              type="button"
              className="mini-wave-suggestion-item"
              onClick={() => handleAddCustomSignal(sig)}
              title={`Pin ${sig.fullName}`}
            >
              <Plus size={11} />
              <span>{sig._short}</span>
            </button>
          ))}
        </div>
      )}

      {/* Split Signal List + Waveform Canvas */}
      <div className="mini-wave-body">
        <div className="mini-wave-names-pane" style={{ width: `${namesWidth}px` }}>
          <div className="mini-wave-names-header">Signal ({visibleSignals.length})</div>
          <div
            className="mini-wave-names-scroll"
            ref={namesScrollRef}
            onScroll={() => syncScroll('names')}
          >
            {visibleSignals.map((sig) => {
              const rawVal = getSignalValueAtTime(waveData[sig.sid], currentCycle);
              const valStr = formatSignalValue(rawVal, sig);
              const isPinned = customSidSet.has(sig.sid);
              const isActiveRow = (hoveredSignalId ?? selectedSignalId) === sig.id;
              return (
                <div
                  key={sig.id}
                  className={`mini-wave-name-row ${isActiveRow ? 'active' : ''}`}
                  title={`${sig.fullName} = ${valStr}`}
                  onClick={() => setSelectedSignalId((prev) => (prev === sig.id ? null : sig.id))}
                  onMouseEnter={() => setHoveredSignalId(sig.id)}
                  onMouseLeave={() => setHoveredSignalId(null)}
                >
                  <span className="mini-wave-sig-label">{sig._compact || sig._short || sig.name}</span>
                  <span className="mini-wave-sig-val">{valStr}</span>
                  {isPinned && (
                    <button
                      type="button"
                      className="mini-wave-unpin-btn"
                      onClick={(e) => {
                        e.stopPropagation();
                        handleRemoveCustomSignal(sig.sid);
                      }}
                      title="Unpin signal"
                    >
                      <X size={10} />
                    </button>
                  )}
                </div>
              );
            })}
          </div>
        </div>

        <div
          className="mini-wave-resizer"
          onMouseDown={(e) => {
            e.preventDefault();
            resizeRef.current = { startX: e.clientX, startW: namesWidth };
          }}
          title="Drag to resize signal column"
        />

        <div className="mini-wave-canvas-pane" ref={canvasWrapRef}>
          <div className="mini-wave-ruler-wrap">
            <canvas
              ref={rulerCanvasRef}
              onClick={(e) => {
                if (!onCycleChange) return;
                const t = timeFromClientX(e.clientX);
                if (t !== null) {
                  onCycleChange(Math.max(minT, Math.min(maxT, Math.round(t))));
                }
              }}
            />
          </div>
          <div
            className="mini-wave-canvas-scroll"
            ref={canvasScrollRef}
            onScroll={() => syncScroll('canvas')}
          >
            <canvas
              ref={waveCanvasRef}
              className="mini-wave-canvas"
              onMouseDown={handleCanvasMouseDown}
              onMouseMove={(e) => {
                const rect = e.currentTarget.getBoundingClientRect();
                const rowIdx = Math.floor((e.clientY - rect.top) / MINI_ROW_HEIGHT);
                const sig = visibleSignals[rowIdx];
                setHoveredSignalId(sig ? sig.id : null);
              }}
              onMouseLeave={() => setHoveredSignalId(null)}
            />
            {visibleSignals.length === 0 && (
              <div className="mini-wave-no-signals">
                {activeOnly
                  ? 'No signals in this preset toggled in this cycle window.'
                  : preset === 'custom'
                    ? 'Search above to pin router signals.'
                    : 'No matching signals found for this router.'}
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  );
};
