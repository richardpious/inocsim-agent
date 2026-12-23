import React, { useState, useEffect, useRef, useMemo, useCallback } from 'react';
import { Play, Pause, SkipBack, SkipForward, RotateCcw, Info, Search, X, ChevronUp } from 'lucide-react';
import { RouterDetailsCard } from './RouterDetailsCard';
import { RouterHighZoom } from './RouterHighZoom';
import { readFileContent } from '../../utils/fileUtils';
import './NetworkVisualizer.css';

const FLIT_COLORS = {
  head: '#10b981',  // emerald
  body: '#94a3b8',  // slate
  tail: '#f59e0b',  // amber
};

const HEATMAP_MODES = [
  { id: 'vc_occ', label: 'VC Occ', title: 'Live per-cycle VC buffer occupancy' },
  { id: 'link_util', label: 'Link Util', title: 'Whole-trace cumulative link utilization' },
  { id: 'stalls', label: 'Stalls', title: 'Whole-trace cumulative router stalls' },
  { id: 'none', label: 'Off', title: 'Disable heatmap overlay' },
];

const getHeatColor = (ratio, alpha = 1) => {
  const clamped = Math.max(0, Math.min(1, ratio));
  const hue = (1 - clamped) * 120; // 120 (green) -> 60 (amber) -> 0 (red)
  return `hsla(${hue}, 82%, 52%, ${alpha})`;
};

const clientToSvgPoint = (svgEl, clientX, clientY) => {
  if (!svgEl) return null;
  const ctm = svgEl.getScreenCTM();
  if (!ctm) return null;
  const point = svgEl.createSVGPoint();
  point.x = clientX;
  point.y = clientY;
  return point.matrixTransform(ctm.inverse());
};

const getLaneOffset = (c1, c2, offset = 4) => {
  const dx = c2.x - c1.x;
  const dy = c2.y - c1.y;
  const len = Math.hypot(dx, dy) || 1;
  return { x: (dy / len) * offset, y: (-dx / len) * offset };
};

const formatPct = (val) => `${(val * 100).toFixed(val > 0 && val < 0.01 ? 2 : 1)}%`;

const getFlitColor = (flit) => {
  if (flit.head) return FLIT_COLORS.head;
  if (flit.tail) return FLIT_COLORS.tail;
  return FLIT_COLORS.body;
};

// Map mesh (x, y) router coordinate
const getRouterCoords = (routerId, k, width, height, margin = 60) => {
  if (k <= 0) return { x: width / 2, y: height / 2 };
  if (k === 1) return { x: width / 2, y: height / 2, rx: 0, ry: 0 };
  const rx = routerId % k;
  const ry = Math.floor(routerId / k);

  const stepX = (width - margin * 2) / Math.max(1, k - 1);
  const stepY = (height - margin * 2) / Math.max(1, k - 1);

  return {
    x: margin + rx * stepX,
    y: margin + ry * stepY,
    rx,
    ry
  };
};

const PAGE_SIZE = 100; // Cycles per API request page

export const NetworkVisualizer = ({ filePath, leftCollapsed, onToggleLeftSidebar, initialState, onStateChange, navRequest }) => {
  const [meta, setMeta] = useState(null);
  const [anynetLayout, setAnynetLayout] = useState(initialState?.anynetLayout ?? null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);

  const [currentCycle, setCurrentCycle] = useState(initialState?.currentCycle ?? 0);
  const [isPlaying, setIsPlaying] = useState(false);
  const [speed, setSpeed] = useState(1); // 1x, 2x, 5x, 10x cycles per tick
  const [cycleInput, setCycleInput] = useState(initialState?.cycleInput ?? '0');

  // Cycle cache: Map<pageNumber, Object>
  const cycleCacheRef = useRef(new Map());
  const [cycleData, setCycleData] = useState({});
  const [fetchingRange, setFetchingRange] = useState(false);

  // Hover & selection states
  const [hoveredFlit, setHoveredFlit] = useState(null);
  const [hoveredRouter, setHoveredRouter] = useState(null);
  const [hoveredLink, setHoveredLink] = useState(null);
  const [tooltipPos, setTooltipPos] = useState({ x: 0, y: 0 });
  const [heatmapMode, setHeatmapMode] = useState(initialState?.heatmapMode ?? 'vc_occ');
  const [heatmapMenuOpen, setHeatmapMenuOpen] = useState(false);
  const heatmapMenuRef = useRef(null);
  const [selectedRouter, setSelectedRouter] = useState(initialState?.selectedRouter ?? null);
  const [selectedFlit, setSelectedFlit] = useState(initialState?.selectedFlit ?? null);
  const [isInputFocused, setIsInputFocused] = useState(false);
  const [actualRoute, setActualRoute] = useState(null);

  // Flit / Packet search state
  const [searchMode, setSearchMode] = useState('flit'); // 'flit' | 'pkt'
  const [searchQuery, setSearchQuery] = useState('');
  const [searchLoading, setSearchLoading] = useState(false);
  const [searchError, setSearchError] = useState(null);

  // Sidebar resizing state
  const [sidebarWidth, setSidebarWidth] = useState(initialState?.sidebarWidth ?? 450);
  const [isResizingSidebar, setIsResizingSidebar] = useState(false);

  useEffect(() => {
    const handleGlobalMouseMove = (e) => {
      if (isResizingSidebar) {
        setSidebarWidth(prev => Math.max(300, Math.min(1000, prev - e.movementX)));
      }
    };
    const handleGlobalMouseUp = () => {
      setIsResizingSidebar(false);
    };

    if (isResizingSidebar) {
      window.addEventListener('mousemove', handleGlobalMouseMove);
      window.addEventListener('mouseup', handleGlobalMouseUp);
    }
    return () => {
      window.removeEventListener('mousemove', handleGlobalMouseMove);
      window.removeEventListener('mouseup', handleGlobalMouseUp);
    };
  }, [isResizingSidebar]);
  // Zoom & Pan state
  const [transform, setTransform] = useState(initialState?.transform ?? { x: 0, y: 0, scale: 1 });
  const [transformTransition, setTransformTransition] = useState('transform 0.1s ease-out');
  const [isDragging, setIsDragging] = useState(false);
  const [dragStart, setDragStart] = useState({ x: 0, y: 0 });

  // Fetch actual route from backend when selectedFlit changes (unless already provided by search)
  useEffect(() => {
    if (selectedFlit && selectedFlit.flit !== undefined && !Array.isArray(selectedFlit.route)) {
      let isMounted = true;
      fetch(`/api/vcd/flit-route?path=${encodeURIComponent(filePath)}&flit=${selectedFlit.flit}`)
        .then(res => res.json())
        .then(data => {
          if (isMounted && !data.error && data.route) {
            setActualRoute(data.route);
          }
        })
        .catch(err => console.error("Failed to fetch route", err));
      return () => { isMounted = false; };
    }
    if (!selectedFlit) {
      return () => { };
    }
  }, [selectedFlit, filePath]);

  const canvasRef = useRef(null);
  const svgRef = useRef(null);
  const flitTrackerRef = useRef(new Map());
  const lastCycleRef = useRef(null);
  const playTimerRef = useRef(null);
  const hasDraggedRef = useRef(false);
  const mouseDownPosRef = useRef({ x: 0, y: 0 });

  const updateTooltipPos = useCallback((e) => {
    if (canvasRef.current) {
      const rect = canvasRef.current.getBoundingClientRect();
      setTooltipPos({
        x: e.clientX - rect.left,
        y: e.clientY - rect.top
      });
    }
  }, []);

  useEffect(() => {
    if (!heatmapMenuOpen) return;
    const handleOutside = (e) => {
      if (heatmapMenuRef.current && !heatmapMenuRef.current.contains(e.target)) {
        setHeatmapMenuOpen(false);
      }
    };
    const handleKey = (e) => {
      if (e.key === 'Escape') setHeatmapMenuOpen(false);
    };
    window.addEventListener('mousedown', handleOutside);
    window.addEventListener('keydown', handleKey);
    return () => {
      window.removeEventListener('mousedown', handleOutside);
      window.removeEventListener('keydown', handleKey);
    };
  }, [heatmapMenuOpen]);

  // Zoom & Pan Handlers
  const handleWheel = useCallback((e) => {
    setTransformTransition('none');
    const scaleAdjust = e.deltaY > 0 ? 0.9 : 1.1;
    const svgP = clientToSvgPoint(svgRef.current, e.clientX, e.clientY);

    setTransform((prev) => {
      const newScale = Math.max(0.5, Math.min(20, prev.scale * scaleAdjust));
      if (svgP) {
        const ratio = newScale / prev.scale;
        return {
          x: svgP.x - (svgP.x - prev.x) * ratio,
          y: svgP.y - (svgP.y - prev.y) * ratio,
          scale: newScale,
        };
      }
      return { ...prev, scale: newScale };
    });
  }, []);

  const handleMouseDown = useCallback((e) => {
    setTransformTransition('none');
    if (e.button !== 0 || e.target.closest('.router-node') || e.target.closest('.flit-dot')) return;
    setIsDragging(true);
    hasDraggedRef.current = false;
    mouseDownPosRef.current = { x: e.clientX, y: e.clientY };

    const svgP = clientToSvgPoint(svgRef.current, e.clientX, e.clientY);
    if (svgP) {
      setDragStart({ x: svgP.x - transform.x, y: svgP.y - transform.y });
    } else {
      setDragStart({ x: e.clientX - transform.x, y: e.clientY - transform.y });
    }
  }, [transform]);

  const handleMouseMove = useCallback((e) => {
    if (isDragging) {
      const dx = e.clientX - mouseDownPosRef.current.x;
      const dy = e.clientY - mouseDownPosRef.current.y;
      if (Math.hypot(dx, dy) > 3) {
        hasDraggedRef.current = true;
      }

      const svgP = clientToSvgPoint(svgRef.current, e.clientX, e.clientY);
      if (svgP) {
        setTransform(prev => ({
          ...prev,
          x: svgP.x - dragStart.x,
          y: svgP.y - dragStart.y
        }));
      } else {
        setTransform(prev => ({
          ...prev,
          x: e.clientX - dragStart.x,
          y: e.clientY - dragStart.y
        }));
      }
    }
  }, [isDragging, dragStart]);

  const handleMouseUp = useCallback(() => {
    setIsDragging(false);
  }, []);

  const handleMouseLeave = useCallback(() => {
    setIsDragging(false);
  }, []);

  const currentDisplay = useMemo(() => {
    if (!meta?.timeline?.ticks) return String(currentCycle);
    const match = meta.timeline.ticks.find(t => t.tick === currentCycle);
    return match ? String(match.baseCycle ?? match.display) : String(currentCycle);
  }, [currentCycle, meta]);

  // Sync cycleInput when currentCycle changes and user is not focused on input
  useEffect(() => {
    if (!isInputFocused) {
      setCycleInput(currentDisplay);
    }
  }, [currentDisplay, isInputFocused]);

  // 1. Fetch VCD Metadata on file change
  useEffect(() => {
    let isMounted = true;
    setLoading(true);
    setError(null);
    setIsPlaying(false);
    setSearchQuery('');
    setSearchError(null);
    cycleCacheRef.current.clear();
    setCycleData({});

    fetch(`/api/vcd/meta?path=${encodeURIComponent(filePath)}`)
      .then(res => res.json())
      .then(async data => {
        if (!isMounted) return;
        if (data.error) {
          setError(data.error);
        } else {
          setMeta(data);

          if (data.topology?.type === 'anynet' && data.topology?.networkFile) {
            const dirPath = filePath.substring(0, filePath.lastIndexOf('/'));
            const layoutPath = `${dirPath}/${data.topology.networkFile}.layout.json`;
            try {
              const res = await readFileContent(layoutPath);
              const parsed = JSON.parse(res.content);
              if (isMounted && parsed && parsed.nodes) {
                let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
                parsed.nodes.forEach(n => {
                  if (n.x < minX) minX = n.x;
                  if (n.x > maxX) maxX = n.x;
                  if (n.y < minY) minY = n.y;
                  if (n.y > maxY) maxY = n.y;
                });

                const pad = 60;
                const targetW = 600 - 2 * pad;
                const targetH = 600 - 2 * pad;
                const srcW = Math.max(1, maxX - minX);
                const srcH = Math.max(1, maxY - minY);
                const scale = Math.min(targetW / srcW, targetH / srcH);
                const offsetX = pad + (targetW - srcW * scale) / 2;
                const offsetY = pad + (targetH - srcH * scale) / 2;

                const layoutData = { nodes: {}, edges: [] };
                parsed.nodes.forEach(n => {
                  const nx = offsetX + (n.x - minX) * scale;
                  const ny = offsetY + (n.y - minY) * scale;

                  if (n.type === 'router') {
                    const rid = parseInt(n.id.replace('router-', ''), 10);
                    if (!isNaN(rid)) {
                      layoutData.nodes[rid] = { x: nx, y: ny };
                    }
                  } else if (n.type === 'node') {
                    const nid = parseInt(n.id.replace('node-', ''), 10);
                    if (!isNaN(nid)) {
                      layoutData.nodes[`node-${nid}`] = { x: nx, y: ny };
                    }
                  }
                });
                if (parsed.edges) {
                  parsed.edges.forEach(e => {
                    const srcRid = e.source.startsWith('router-') ? parseInt(e.source.replace('router-', ''), 10) : null;
                    const tgtRid = e.target.startsWith('router-') ? parseInt(e.target.replace('router-', ''), 10) : null;
                    if (srcRid !== null && tgtRid !== null && !isNaN(srcRid) && !isNaN(tgtRid)) {
                      layoutData.edges.push({ from: srcRid, to: tgtRid });
                    }
                  });
                }
                setAnynetLayout(layoutData);
              }
            } catch (e) {
              console.warn("Failed to load anynet layout", e);
              if (isMounted) setAnynetLayout(null);
            }
          } else {
            if (isMounted) setAnynetLayout(null);
          }

          if (initialState?.currentCycle !== undefined && initialState.currentCycle !== null) {
            setCurrentCycle(initialState.currentCycle);
            setCycleInput(initialState.cycleInput ?? String(initialState.currentCycle));
          } else {
            const start = data.timeline.startCycle;
            setCurrentCycle(start);
            const startTick = data.timeline.ticks?.find(t => t.tick === start);
            const startDisplay = startTick ? String(startTick.baseCycle ?? startTick.display) : String(start);
            setCycleInput(startDisplay);
          }
        }
      })
      .catch(err => {
        if (isMounted) setError(err.message || 'Failed to load VCD metadata');
      })
      .finally(() => {
        if (isMounted) setLoading(false);
      });

    return () => {
      isMounted = false;
      if (playTimerRef.current) clearInterval(playTimerRef.current);
      // Clear backend memory cache when component unmounts (file closed)
      fetch(`/api/vcd/cache?path=${encodeURIComponent(filePath)}`, { method: 'DELETE' }).catch(() => { });
    };
  }, [filePath]);

  // Push state up on unmount
  const stateRef = useRef({ currentCycle, cycleInput, selectedRouter, selectedFlit, sidebarWidth, transform, anynetLayout, heatmapMode });
  useEffect(() => {
    stateRef.current = { currentCycle, cycleInput, selectedRouter, selectedFlit, sidebarWidth, transform, anynetLayout, heatmapMode };
  }, [currentCycle, cycleInput, selectedRouter, selectedFlit, sidebarWidth, transform, anynetLayout, heatmapMode]);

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

  const [dataVersion, setDataVersion] = useState(0);

  // 2. Fetch cycle range with prioritized active page and background prefetching
  const fetchCycles = useCallback(async (targetCycle) => {
    if (!meta) return;

    const page = Math.floor(targetCycle / PAGE_SIZE);

    // Prioritize fetching the active page so the visualization updates immediately
    if (!cycleCacheRef.current.has(page)) {
      setFetchingRange(true);
      try {
        const start = page * PAGE_SIZE;
        const end = start + PAGE_SIZE - 1;
        const res = await fetch(`/api/vcd/cycles?path=${encodeURIComponent(filePath)}&start=${start}&end=${end}`);
        const data = await res.json();
        if (data.cycles) {
          cycleCacheRef.current.set(page, data.cycles);
          setDataVersion(v => v + 1);
        }
      } catch (err) {
        console.error('Failed to fetch cycle range:', err);
      } finally {
        setFetchingRange(false);
      }
    }

    // Prefetch next page in background without blocking active view
    const nextPage = page + 1;
    const maxPage = Math.floor((meta.timeline?.endCycle ?? 0) / PAGE_SIZE);
    if (nextPage <= maxPage && !cycleCacheRef.current.has(nextPage)) {
      const start = nextPage * PAGE_SIZE;
      const end = start + PAGE_SIZE - 1;
      fetch(`/api/vcd/cycles?path=${encodeURIComponent(filePath)}&start=${start}&end=${end}`)
        .then(res => res.json())
        .then(data => {
          if (data.cycles) {
            cycleCacheRef.current.set(nextPage, data.cycles);
          }
        })
        .catch(() => { });
    }
  }, [filePath, meta]);

  // Sync data when currentCycle changes
  useEffect(() => {
    if (meta) {
      fetchCycles(currentCycle);
    }
  }, [currentCycle, meta, fetchCycles]);

  const playbackIntervalMs = Math.max(100, 1000 / speed); // 1x = 1s, 2x = 0.5s, 5x = 0.2s, 10x = 0.1s

  // Playback timer
  useEffect(() => {
    if (isPlaying) {
      playTimerRef.current = setInterval(() => {
        setCurrentCycle(prev => {
          if (!meta) return prev;
          const next = prev + 1;
          if (next > meta.timeline.endCycle) {
            setIsPlaying(false);
            return prev;
          }
          return next;
        });
      }, playbackIntervalMs);
    } else {
      if (playTimerRef.current) clearInterval(playTimerRef.current);
    }

    return () => {
      if (playTimerRef.current) clearInterval(playTimerRef.current);
    };
  }, [isPlaying, playbackIntervalMs, meta]);

  const resolveCycleInput = (inputVal) => {
    if (!meta) return null;
    const str = String(inputVal).trim();
    if (meta.timeline?.ticks) {
      const exactMatch = meta.timeline.ticks.find(t => String(t.baseCycle) === str || t.display === str);
      if (exactMatch) return exactMatch.tick;
    }
    const val = parseInt(str, 10);
    return isNaN(val) ? null : val;
  };

  // Handle direct cycle input submit & blur
  const handleCycleSubmit = (e) => {
    if (e.key === 'Enter') {
      const targetTick = resolveCycleInput(cycleInput);
      if (targetTick !== null && meta) {
        const clamped = Math.max(meta.timeline.startCycle, Math.min(meta.timeline.endCycle, targetTick));
        setCurrentCycle(clamped);
        const disp = meta.timeline.ticks?.find(t => t.tick === clamped)?.display || String(clamped);
        setCycleInput(disp);
      } else {
        setCycleInput(currentDisplay);
      }
      e.target.blur();
    }
  };

  const handleCycleBlur = () => {
    setIsInputFocused(false);
    const targetTick = resolveCycleInput(cycleInput);
    if (targetTick !== null && meta) {
      const clamped = Math.max(meta.timeline.startCycle, Math.min(meta.timeline.endCycle, targetTick));
      setCurrentCycle(clamped);
      const disp = meta.timeline.ticks?.find(t => t.tick === clamped)?.display || String(clamped);
      setCycleInput(disp);
    } else {
      setCycleInput(currentDisplay);
    }
  };

  // Get active events for current cycle directly from cache without state mutation
  const currentEvents = useMemo(() => {
    const page = Math.floor(currentCycle / PAGE_SIZE);
    const pageData = cycleCacheRef.current.get(page);
    return pageData?.[currentCycle] || pageData?.[String(currentCycle)] || { links: [], router_in: [], vc_occ: [], gen: [] };
  }, [currentCycle, dataVersion]);

  // Calculate layout dimension bounds
  const k = meta?.topology?.k || 4;
  const routerCount = meta?.topology?.routers || k * k;
  const maxRouterOcc = (meta?.topology?.ports || 5) * (meta?.topology?.vcs || 4) * 8;

  const ROUTER_STEP = 180;
  const MARGIN = 60;
  const routerSize = 56;

  const canvasWidth = useMemo(() => {
    if (meta?.topology?.type === 'anynet' && anynetLayout?.nodes) {
      const xs = Object.values(anynetLayout.nodes).map(n => n.x);
      return Math.max(600, xs.length ? Math.max(...xs) + MARGIN : 600);
    }
    return Math.max(600, MARGIN * 2 + Math.max(0, k - 1) * ROUTER_STEP);
  }, [meta?.topology?.type, anynetLayout, k]);

  const canvasHeight = useMemo(() => {
    if (meta?.topology?.type === 'anynet' && anynetLayout?.nodes) {
      const ys = Object.values(anynetLayout.nodes).map(n => n.y);
      return Math.max(600, ys.length ? Math.max(...ys) + MARGIN : 600);
    }
    return Math.max(600, MARGIN * 2 + Math.max(0, k - 1) * ROUTER_STEP);
  }, [meta?.topology?.type, anynetLayout, k]);

  const getRouterPosition = useCallback((routerId) => {
    if (meta?.topology?.type === 'anynet' && anynetLayout?.nodes && anynetLayout.nodes[routerId]) {
      return { x: anynetLayout.nodes[routerId].x, y: anynetLayout.nodes[routerId].y };
    }
    return getRouterCoords(routerId, k, canvasWidth, canvasHeight, MARGIN);
  }, [meta?.topology?.type, anynetLayout, k, canvasWidth, canvasHeight]);

  const formatTickDisplay = useCallback((tick) => {
    const match = meta?.timeline?.ticks?.find(t => t.tick === tick);
    return match ? String(match.display ?? match.baseCycle ?? tick) : String(tick);
  }, [meta]);

  const seekAndFocusHop = useCallback((tick, routerId) => {
    if (tick == null) return;
    setCurrentCycle(tick);
    setCycleInput(formatTickDisplay(tick));
    if (routerId !== undefined && routerId !== null) {
      const pos = getRouterPosition(routerId);
      setTransformTransition('transform 0.35s cubic-bezier(0.4, 0, 0.2, 1)');
      setTransform(prev => ({
        ...prev,
        x: (canvasWidth / 2) - pos.x * prev.scale,
        y: (canvasHeight / 2) - pos.y * prev.scale,
      }));
    }
  }, [formatTickDisplay, getRouterPosition, canvasWidth, canvasHeight]);

  const handleClearSearch = useCallback(() => {
    setSearchQuery('');
    setSearchError(null);
    setSelectedFlit(null);
  }, []);

  const handledNavNonceRef = useRef(null);

  const handleFlitSearch = useCallback(async (e) => {
    e?.preventDefault();
    const raw = searchQuery.trim();
    if (!raw) return;

    const id = parseInt(raw, 10);
    if (isNaN(id) || id < 0 || String(id) !== raw) {
      setSearchError('Enter a valid non-negative integer ID');
      return;
    }

    setSearchLoading(true);
    setSearchError(null);
    try {
      const param = searchMode === 'pkt' ? `pkt=${id}` : `flit=${id}`;
      const res = await fetch(`/api/vcd/flit-trace?path=${encodeURIComponent(filePath)}&${param}&max_cycles=1`);
      const data = await res.json();
      if (data.error) {
        setSearchError(data.error);
        return;
      }

      // When searching by packet, target only the head flit (first flit in pkt_to_flits)
      const headFlitId = data.flit ?? data.flits?.[0];
      const timedRoute = data.timedRoute || [];
      const routerTimeline = (data.routerTimeline && data.routerTimeline.length > 0)
        ? data.routerTimeline
        : timedRoute.map(h => ({ router: h.router, enterCycle: null, exitCycle: h.cycle }));
      const inject = data.inject || null;

      if (headFlitId == null || (routerTimeline.length === 0 && !inject)) {
        setSearchError(`${searchMode === 'pkt' ? 'Packet' : 'Flit'} #${id} not found in trace`);
        return;
      }

      setIsPlaying(false);
      const resolvedPkt = searchMode === 'pkt' ? id : (data.pkt ?? null);
      const route = routerTimeline.map(h => h.router);
      const firstHop = routerTimeline[0];
      const initialCycle = inject?.cycle ?? firstHop?.enterCycle ?? firstHop?.exitCycle;
      const initialRouter = firstHop?.router ?? inject?.node;

      setSelectedFlit({ flit: headFlitId, pkt: resolvedPkt, route });
      seekAndFocusHop(initialCycle, initialRouter);
    } catch (err) {
      setSearchError(err.message || 'Search failed');
    } finally {
      setSearchLoading(false);
    }
  }, [searchQuery, searchMode, filePath, seekAndFocusHop]);

  useEffect(() => {
    if (!navRequest?.nonce || !meta || loading) return;
    if (handledNavNonceRef.current === navRequest.nonce) return;
    handledNavNonceRef.current = navRequest.nonce;

    setIsPlaying(false);
    const hasCycle = navRequest.cycle !== null && navRequest.cycle !== undefined;
    const hasRouter =
      navRequest.router !== null &&
      navRequest.router !== undefined &&
      navRequest.router >= 0 &&
      navRequest.router < routerCount;

    const focusRouterZoom = (routerId) => {
      const pos = getRouterPosition(routerId);
      const targetScale = Math.max(4.0, (canvasWidth / 600) * 4.0);
      setTransformTransition('transform 0.4s cubic-bezier(0.4, 0, 0.2, 1)');
      setTransform({
        x: (canvasWidth / 2) - pos.x * targetScale,
        y: (canvasHeight / 2) - pos.y * targetScale,
        scale: targetScale,
      });
    };

    if (hasCycle) {
      let targetTick = Number(navRequest.cycle);
      if (meta.timeline?.ticks) {
        const str = String(navRequest.cycle).trim();
        const match = meta.timeline.ticks.find(t => String(t.baseCycle) === str || t.display === str);
        if (match) targetTick = match.tick;
      }
      if (!Number.isNaN(targetTick)) {
        const clamped = Math.max(meta.timeline.startCycle, Math.min(meta.timeline.endCycle, targetTick));
        if (hasRouter && navRequest.zoom) {
          setCurrentCycle(clamped);
          setCycleInput(formatTickDisplay(clamped));
          focusRouterZoom(navRequest.router);
        } else {
          seekAndFocusHop(clamped, hasRouter ? navRequest.router : null);
        }
      }
    } else if (hasRouter) {
      if (navRequest.zoom) {
        focusRouterZoom(navRequest.router);
      } else {
        const pos = getRouterPosition(navRequest.router);
        setTransformTransition('transform 0.35s cubic-bezier(0.4, 0, 0.2, 1)');
        setTransform(prev => ({
          ...prev,
          x: (canvasWidth / 2) - pos.x * prev.scale,
          y: (canvasHeight / 2) - pos.y * prev.scale,
        }));
      }
    }

    if (hasRouter) {
      setSelectedRouter(navRequest.router);
    }

    if (navRequest.flit !== null && navRequest.flit !== undefined) {
      const flitId = Number(navRequest.flit);
      if (!Number.isNaN(flitId) && flitId >= 0) {
        fetch(`/api/vcd/flit-trace?path=${encodeURIComponent(filePath)}&flit=${flitId}&max_cycles=1`)
          .then(res => res.json())
          .then(data => {
            if (data.error) return;
            const headFlitId = data.flit ?? data.flits?.[0];
            const timedRoute = data.timedRoute || [];
            const routerTimeline = (data.routerTimeline && data.routerTimeline.length > 0)
              ? data.routerTimeline
              : timedRoute.map(h => ({ router: h.router, enterCycle: null, exitCycle: h.cycle }));
            if (headFlitId == null || (routerTimeline.length === 0 && !data.inject)) return;
            const route = routerTimeline.map(h => h.router);
            setSelectedFlit({ flit: headFlitId, pkt: data.pkt ?? null, route });
            if (!hasCycle) {
              const firstHop = routerTimeline[0];
              const initialCycle = data.inject?.cycle ?? firstHop?.enterCycle ?? firstHop?.exitCycle;
              const initialRouter = hasRouter ? navRequest.router : (firstHop?.router ?? data.inject?.node);
              if (initialCycle != null) {
                if (navRequest.zoom && initialRouter != null) {
                  setCurrentCycle(initialCycle);
                  setCycleInput(formatTickDisplay(initialCycle));
                  setSelectedRouter(initialRouter);
                  focusRouterZoom(initialRouter);
                } else {
                  seekAndFocusHop(initialCycle, initialRouter);
                }
              }
            }
          })
          .catch(() => { });
      }
    }
  }, [navRequest, meta, loading, routerCount, filePath, seekAndFocusHop, formatTickDisplay, getRouterPosition, canvasWidth, canvasHeight]);

  // Build list of routers with layout positions
  const routers = useMemo(() => {
    const list = [];
    for (let r = 0; r < routerCount; r++) {
      const coords = getRouterPosition(r);
      list.push({ id: r, ...coords });
    }
    return list;
  }, [routerCount, getRouterPosition]);

  // Build static background links (deduplicating undirected pairs for anynet)
  const links = useMemo(() => {
    const list = [];
    if (k <= 0 && meta?.topology?.type !== 'anynet') return list;

    if (meta?.topology?.type === 'anynet') {
      if (anynetLayout?.edges) {
        const seen = new Set();
        anynetLayout.edges.forEach((e, idx) => {
          const pairKey = `${Math.min(e.from, e.to)}-${Math.max(e.from, e.to)}`;
          if (seen.has(pairKey)) return;
          seen.add(pairKey);
          const c1 = getRouterPosition(e.from);
          const c2 = getRouterPosition(e.to);
          list.push({ id: `link-any-${idx}`, from: e.from, to: e.to, x1: c1.x, y1: c1.y, x2: c2.x, y2: c2.y, type: 'any' });
        });
      }
      return list;
    }

    for (let r = 0; r < routerCount; r++) {
      const x = r % k;
      const y = Math.floor(r / k);

      // East link (port 0)
      if (x < k - 1) {
        const r2 = r + 1;
        const c1 = getRouterPosition(r);
        const c2 = getRouterPosition(r2);
        list.push({ id: `link-h-${r}`, from: r, to: r2, x1: c1.x, y1: c1.y, x2: c2.x, y2: c2.y, type: 'h' });
      }

      // South link (port 1)
      if (y < k - 1) {
        const r2 = r + k;
        const c1 = getRouterPosition(r);
        const c2 = getRouterPosition(r2);
        list.push({ id: `link-v-${r}`, from: r, to: r2, x1: c1.x, y1: c1.y, x2: c2.x, y2: c2.y, type: 'v' });
      }
    }
    return list;
  }, [routerCount, k, meta?.topology?.type, anynetLayout, getRouterPosition]);

  const hasPipelineStalls = Boolean(meta?.traceSchema?.optionalGroups?.pipeline || (meta?.stallHotspots?.length ?? 0) > 0);
  const activeHeatmapMode = heatmapMode === 'stalls' && !hasPipelineStalls ? 'vc_occ' : heatmapMode;

  // Whole-trace cumulative link utilization lookup
  const linkUtilData = useMemo(() => {
    const map = new Map();
    let maxUtil = 0;
    for (const item of meta?.linkUtilization || []) {
      map.set(`${item.from}->${item.to}`, item);
      if (item.utilization > maxUtil) maxUtil = item.utilization;
    }
    return { map, maxUtil };
  }, [meta?.linkUtilization]);

  // Whole-trace cumulative router stall lookup
  const stallData = useMemo(() => {
    const map = new Map();
    let maxTotal = 0;
    for (const item of meta?.stallHotspots || []) {
      map.set(item.router, item);
      if ((item.total || 0) > maxTotal) maxTotal = item.total || 0;
    }
    return { map, maxTotal };
  }, [meta?.stallHotspots]);

  // Active directional links in current cycle (shown as dashed flow lines whether playing or paused)
  const activeLinkDirs = useMemo(() => {
    const dirs = new Set();
    if (!currentEvents.links) return dirs;
    for (const evt of currentEvents.links) {
      if (evt.type === 'router' && evt.from >= 0 && evt.to >= 0 && evt.from !== evt.to) {
        dirs.add(`${evt.from}->${evt.to}`);
      }
    }
    return dirs;
  }, [currentEvents.links]);

  // Calculate current flits position on SVG canvas
  const flitsOnCanvas = useMemo(() => {
    if (!currentEvents.links) return [];

    const currentLinksMap = new Map();

    currentEvents.links.forEach((linkEvt) => {
      let x = 0;
      let y = 0;
      let sx = 0;
      let sy = 0;
      let ex = 0;
      let ey = 0;
      let angle = 0;

      if (linkEvt.type === 'inject') {
        // From PE node (top-left) to router
        const routerCoords = getRouterPosition(linkEvt.node);
        const nodeX = routerCoords.x - 36;
        const nodeY = routerCoords.y - 36;
        const dx = 36;
        const dy = 36;
        const progress = linkEvt.head ? 0.6 : 0.4;
        x = nodeX + dx * progress;
        y = nodeY + dy * progress;
        sx = nodeX + dx * 0.22;
        sy = nodeY + dy * 0.22;
        ex = nodeX + dx * 0.72;
        ey = nodeY + dy * 0.72;
        angle = Math.atan2(dy, dx) * (180 / Math.PI);
      } else if (linkEvt.type === 'router' && linkEvt.from >= 0 && linkEvt.to >= 0) {
        const c1 = getRouterPosition(linkEvt.from);
        let c2 = getRouterPosition(linkEvt.to);

        // Ejection link (from == to)
        if (linkEvt.from === linkEvt.to) {
          c2 = { ...c1, x: c1.x - 36, y: c1.y - 36 }; // eject to top-left PE node
        }

        const progress = linkEvt.head ? 0.6 : 0.4;
        const dx = c2.x - c1.x;
        const dy = c2.y - c1.y;
        const { x: offsetX, y: offsetY } = getLaneOffset(c1, c2, 4);

        x = c1.x + dx * progress + offsetX;
        y = c1.y + dy * progress + offsetY;
        sx = c1.x + offsetX;
        sy = c1.y + offsetY;
        ex = c2.x + offsetX;
        ey = c2.y + offsetY;
        angle = Math.atan2(dy, dx) * (180 / Math.PI);
      } else {
        return;
      }

      const flitKey = `flit-${linkEvt.pkt}-${linkEvt.flit}`;
      currentLinksMap.set(flitKey, {
        key: flitKey,
        ...linkEvt,
        angle,
        cx: x,
        cy: y,
        sx,
        sy,
        ex,
        ey,
        opacity: 1,
        destNode: linkEvt.type === 'router' ? linkEvt.to : linkEvt.node,
        bufferedCycles: 0
      });
    });

    // If timeline is playing/scrubbing sequentially, retain old flits so they glide into routers
    const isSequential = lastCycleRef.current !== null && Math.abs(currentCycle - lastCycleRef.current) === 1;

    if (isSequential) {
      for (const [key, oldFlit] of flitTrackerRef.current.entries()) {
        if (!currentLinksMap.has(key)) {
          // If the flit reached its final destination router, it has ejected from the network. Do not buffer its ghost!
          if (oldFlit.destNode === oldFlit.dest) {
            continue;
          }

          const bufferedCycles = (oldFlit.bufferedCycles || 0) + 1;
          // Keep it in the router buffer for up to 30 cycles before garbage collecting
          if (oldFlit.destNode !== null && bufferedCycles < 30) {
            const destCoords = getRouterPosition(oldFlit.destNode);
            currentLinksMap.set(key, {
              ...oldFlit,
              cx: destCoords.x,
              cy: destCoords.y,
              opacity: 0.3, // Dim it to show it's buffered
              bufferedCycles
            });
          }
        }
      }
    }

    flitTrackerRef.current = currentLinksMap;
    lastCycleRef.current = currentCycle;

    return Array.from(currentLinksMap.values());
  }, [currentEvents.links, k, currentCycle]);

  // Fallback marker when selectedFlit is buffered inside a router (not on a link) on a jumped cycle
  const selectedRouterMarker = useMemo(() => {
    if (!selectedFlit || selectedFlit.flit == null) return null;
    const onLinkAlready = flitsOnCanvas.some(
      f => f.flit === selectedFlit.flit && (selectedFlit.pkt == null || f.pkt == null || selectedFlit.pkt === f.pkt)
    );
    if (onLinkAlready) return null;

    const fid = selectedFlit.flit;
    const match =
      currentEvents.router_in?.find(e => e.flit === fid) ||
      currentEvents.pipeline?.find(e => e.flit === fid) ||
      currentEvents.vc_state?.find(e => e.flit === fid) ||
      currentEvents.xbar?.find(e => e.flit === fid);

    if (!match || match.router == null) return null;
    const pos = getRouterPosition(match.router);
    return { router: match.router, cx: pos.x, cy: pos.y };
  }, [selectedFlit, flitsOnCanvas, currentEvents, getRouterPosition]);

  // Calculate full route path for selected flit using actual backend-tracked route
  const highlightedPath = useMemo(() => {
    const routerPath = Array.isArray(selectedFlit?.route) ? selectedFlit.route : actualRoute;
    if (!selectedFlit || !routerPath || routerPath.length === 0) {
      return null;
    }

    if (k <= 0) return null;

    // Build link segments between consecutive routers along path
    const pathSegments = [];

    for (let i = 0; i < routerPath.length - 1; i++) {
      const r1 = routerPath[i];
      const r2 = routerPath[i + 1];
      if (r1 === r2) continue; // Skip self loops

      const c1 = getRouterPosition(r1);
      const c2 = getRouterPosition(r2);
      const lane = getLaneOffset(c1, c2, 4);
      pathSegments.push({
        from: r1,
        to: r2,
        x1: c1.x + lane.x,
        y1: c1.y + lane.y,
        x2: c2.x + lane.x,
        y2: c2.y + lane.y,
      });
    }

    return {
      srcRouter: routerPath[0],
      destRouter: routerPath[routerPath.length - 1],
      routerPath,
      pathSegments,
      hopCount: pathSegments.length
    };
  }, [selectedFlit, actualRoute, k, getRouterPosition]);

  // Activity curve data points for smooth seekbar
  const activityCurveData = useMemo(() => {
    if (!meta?.activityMap || meta.activityMap.length === 0) return { points: [], maxVal: 1 };

    const activity = meta.activityMap;
    const pointCount = 200; // number of sample points for the curve
    const chunkSize = Math.max(1, Math.ceil(activity.length / pointCount));
    const maxVal = Math.max(...activity, 1);

    const points = [];
    for (let i = 0; i < activity.length; i += chunkSize) {
      const chunk = activity.slice(i, i + chunkSize);
      const avg = chunk.reduce((a, b) => a + b, 0) / chunk.length;
      const normalizedVal = avg / maxVal;
      const cycle = meta.timeline.startCycle + i + Math.floor(chunk.length / 2);
      points.push({ cycle, val: normalizedVal, rawVal: avg });
    }
    return { points, maxVal };
  }, [meta]);

  // Seekbar hover/drag state
  const seekbarRef = useRef(null);
  const [seekbarWidth, setSeekbarWidth] = useState(800);
  const [seekHoverX, setSeekHoverX] = useState(null);
  const [seekHoverCycle, setSeekHoverCycle] = useState(null);
  const [isSeeking, setIsSeeking] = useState(false);

  // Track seekbar container width with ResizeObserver
  useEffect(() => {
    if (!seekbarRef.current) return;
    const observer = new ResizeObserver((entries) => {
      for (const entry of entries) {
        setSeekbarWidth(entry.contentRect.width);
      }
    });
    observer.observe(seekbarRef.current);
    return () => observer.disconnect();
  }, [loading]);

  const getCycleFromSeekbarX = useCallback((clientX) => {
    if (!seekbarRef.current || !meta) return null;
    const rect = seekbarRef.current.getBoundingClientRect();
    const pct = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
    return Math.round(meta.timeline.startCycle + pct * (meta.timeline.endCycle - meta.timeline.startCycle));
  }, [meta]);

  const handleSeekbarMouseMove = useCallback((e) => {
    if (!seekbarRef.current) return;
    const rect = seekbarRef.current.getBoundingClientRect();
    const x = e.clientX - rect.left;
    setSeekHoverX(x);
    setSeekHoverCycle(getCycleFromSeekbarX(e.clientX));
    if (isSeeking) {
      const cycle = getCycleFromSeekbarX(e.clientX);
      if (cycle !== null) setCurrentCycle(cycle);
    }
  }, [getCycleFromSeekbarX, isSeeking]);

  const handleSeekbarMouseDown = useCallback((e) => {
    e.preventDefault();
    setIsSeeking(true);
    const cycle = getCycleFromSeekbarX(e.clientX);
    if (cycle !== null) setCurrentCycle(cycle);
  }, [getCycleFromSeekbarX]);

  const handleSeekbarMouseUp = useCallback(() => {
    setIsSeeking(false);
  }, []);

  const handleSeekbarMouseLeave = useCallback(() => {
    if (!isSeeking) {
      setSeekHoverX(null);
      setSeekHoverCycle(null);
    }
  }, [isSeeking]);

  // Global mouseup/mousemove for drag-seeking outside the seekbar
  useEffect(() => {
    if (!isSeeking) return;
    const onMouseMove = (e) => {
      const cycle = getCycleFromSeekbarX(e.clientX);
      if (cycle !== null) setCurrentCycle(cycle);
      if (seekbarRef.current) {
        const rect = seekbarRef.current.getBoundingClientRect();
        setSeekHoverX(e.clientX - rect.left);
        setSeekHoverCycle(cycle);
      }
    };
    const onMouseUp = () => {
      setIsSeeking(false);
      setSeekHoverX(null);
      setSeekHoverCycle(null);
    };
    window.addEventListener('mousemove', onMouseMove);
    window.addEventListener('mouseup', onMouseUp);
    return () => {
      window.removeEventListener('mousemove', onMouseMove);
      window.removeEventListener('mouseup', onMouseUp);
    };
  }, [isSeeking, getCycleFromSeekbarX]);

  if (loading) {
    return (
      <div className="net-viz-loading">
        <div className="net-viz-spinner" />
        <div>Parsing VCD trace file metadata...</div>
      </div>
    );
  }

  if (error) {
    return (
      <div className="net-viz-error">
        <Info size={32} />
        <div>Error loading VCD trace: {error}</div>
      </div>
    );
  }

  return (
    <div className="net-viz" style={{ display: 'flex', flexDirection: 'row', width: '100%', height: '100%', overflow: 'hidden' }}>
      <div className="net-viz-left" style={{ flex: 1, display: 'flex', flexDirection: 'column', minWidth: 0, overflow: 'hidden' }}>
        {/* Topology Canvas */}
        <div className="net-viz-canvas" ref={canvasRef}>
          {/* Info overlay badge */}
          {fetchingRange && (
            <div className="net-viz-fetching-indicator">
              <div className="net-viz-fetching-spinner" />
              <span>Fetching Data...</span>
            </div>
          )}

          <div className="net-viz-info-badge">
            <span>
              Topology: <strong className="badge-accent">{meta?.topology?.type === 'anynet' ? 'Anynet' : `${k}×${k} Mesh`}</strong> ({routerCount} Routers)
            </span>
            <span>
              Traffic Pattern: <strong className="badge-accent">{meta?.traffic || 'uniform'}</strong>
            </span>
            <span>
              Active Flits: <strong className="badge-accent">{currentEvents.links?.length || 0}</strong>
            </span>
            <span>
              VC Occupancies: <strong className="badge-accent">{currentEvents.vc_occ?.length || 0}</strong>
            </span>
          </div>

          <svg
            ref={svgRef}
            viewBox={`0 0 ${canvasWidth} ${canvasHeight}`}
            preserveAspectRatio="xMidYMid meet"
            onClick={(e) => {
              // Only deselect if clicking the background without dragging
              if (!hasDraggedRef.current && e.target.tagName === 'svg') setSelectedFlit(null);
            }}
            onWheel={handleWheel}
            onMouseDown={handleMouseDown}
            onMouseMove={handleMouseMove}
            onMouseUp={handleMouseUp}
            onMouseLeave={handleMouseLeave}
            style={{ cursor: isDragging ? 'grabbing' : 'grab', touchAction: 'none', userSelect: 'none' }}
          >
            <defs>
              <filter id="glow" x="-20%" y="-20%" width="140%" height="140%">
                <feGaussianBlur stdDeviation="3" result="blur" />
                <feComposite in="SourceGraphic" in2="blur" operator="over" />
              </filter>
            </defs>

            <g style={{ transform: `translate(${transform.x}px, ${transform.y}px) scale(${transform.scale})`, transformOrigin: '0 0', transition: isDragging ? 'none' : transformTransition }}>
              {/* Links (always rendered as two-way directional lanes) */}
              {links.map(link => {
                const { x: laneX, y: laneY } = getLaneOffset(
                  { x: link.x1, y: link.y1 },
                  { x: link.x2, y: link.y2 },
                  4
                );
                const isLinkHeatmap = activeHeatmapMode === 'link_util';

                const fwd = isLinkHeatmap ? linkUtilData.map.get(`${link.from}->${link.to}`) : null;
                const rev = isLinkHeatmap ? linkUtilData.map.get(`${link.to}->${link.from}`) : null;
                const fwdRatio = isLinkHeatmap && linkUtilData.maxUtil > 0 && fwd ? fwd.utilization / linkUtilData.maxUtil : 0;
                const revRatio = isLinkHeatmap && linkUtilData.maxUtil > 0 && rev ? rev.utilization / linkUtilData.maxUtil : 0;
                const fwdColor = isLinkHeatmap
                  ? (fwd && fwd.count > 0 ? getHeatColor(fwdRatio, 0.92) : 'rgba(148, 163, 184, 0.28)')
                  : 'rgba(255, 255, 255, 0.20)';
                const revColor = isLinkHeatmap
                  ? (rev && rev.count > 0 ? getHeatColor(revRatio, 0.92) : 'rgba(148, 163, 184, 0.28)')
                  : 'rgba(255, 255, 255, 0.20)';
                const isLinkHovered = isLinkHeatmap && hoveredLink?.id === link.id;
                const fwdActive = !isLinkHeatmap && activeLinkDirs.has(`${link.from}->${link.to}`);
                const revActive = !isLinkHeatmap && activeLinkDirs.has(`${link.to}->${link.from}`);

                return (
                  <g key={link.id} className="mesh-link-heatmap-group">
                    <line
                      x1={link.x1 + laneX}
                      y1={link.y1 + laneY}
                      x2={link.x2 + laneX}
                      y2={link.y2 + laneY}
                      stroke={fwdColor}
                      strokeWidth={isLinkHovered ? 4 : isLinkHeatmap && fwd?.count > 0 ? 3 : 2.5}
                      strokeLinecap="round"
                    />
                    <line
                      x1={link.x1 - laneX}
                      y1={link.y1 - laneY}
                      x2={link.x2 - laneX}
                      y2={link.y2 - laneY}
                      stroke={revColor}
                      strokeWidth={isLinkHovered ? 4 : isLinkHeatmap && rev?.count > 0 ? 3 : 2.5}
                      strokeLinecap="round"
                    />
                    {fwdActive && (
                      <line
                        x1={link.x1 + laneX}
                        y1={link.y1 + laneY}
                        x2={link.x2 + laneX}
                        y2={link.y2 + laneY}
                        className="link-active-flow"
                      />
                    )}
                    {revActive && (
                      <line
                        x1={link.x2 - laneX}
                        y1={link.y2 - laneY}
                        x2={link.x1 - laneX}
                        y2={link.y1 - laneY}
                        className="link-active-flow"
                      />
                    )}
                    {isLinkHeatmap && (
                      <line
                        x1={link.x1}
                        y1={link.y1}
                        x2={link.x2}
                        y2={link.y2}
                        stroke="transparent"
                        strokeWidth={14}
                        style={{ cursor: 'pointer' }}
                        onMouseEnter={(e) => {
                          setHoveredLink({
                            id: link.id,
                            from: link.from,
                            to: link.to,
                            fwd: fwd || { count: 0, utilization: 0 },
                            rev: rev || { count: 0, utilization: 0 },
                          });
                          updateTooltipPos(e);
                        }}
                        onMouseMove={updateTooltipPos}
                        onMouseLeave={() => setHoveredLink(null)}
                      />
                    )}
                  </g>
                );
              })}

              {/* Highlighted Flit Path Overlay */}
              {highlightedPath && (
                <g className="highlighted-path-group">
                  {highlightedPath.pathSegments.map((seg, idx) => (
                    <line
                      key={`path-line-${idx}`}
                      x1={seg.x1}
                      y1={seg.y1}
                      x2={seg.x2}
                      y2={seg.y2}
                      className="path-line-flow"
                    />
                  ))}
                </g>
              )}

              {/* Flit Dots moving on canvas (rendered beneath routers so they clip cleanly at router edges) */}
              {flitsOnCanvas.map(flit => {
                const isInsideRouter = (flit.bufferedCycles && flit.bufferedCycles > 0) ||
                  (flit.type === 'router' && flit.from === flit.to) ||
                  routers.some(r => Math.abs(flit.cx - r.x) <= 32 && Math.abs(flit.cy - r.y) <= 32);

                // Hide flit dots inside routers so they don't clutter router labels or VC occupancy displays
                if (isInsideRouter) {
                  return null;
                }

                const isFlitSelected = selectedFlit?.flit === flit.flit && (selectedFlit?.pkt == null || flit.pkt == null || selectedFlit?.pkt === flit.pkt);
                const flitColor = getFlitColor(flit);

                return (
                  <g
                    key={isPlaying ? `${flit.key}-${currentCycle}` : flit.key}
                    className={isPlaying ? 'flit-glide' : undefined}
                    style={{
                      opacity: flit.opacity,
                      '--flit-sx': `${flit.sx}px`,
                      '--flit-sy': `${flit.sy}px`,
                      '--flit-ex': `${flit.ex}px`,
                      '--flit-ey': `${flit.ey}px`,
                      '--flit-dur': `${playbackIntervalMs}ms`,
                      transform: isPlaying ? undefined : `translate(${flit.cx}px, ${flit.cy}px)`,
                    }}
                  >
                    {isFlitSelected && (
                      <circle
                        cx={0}
                        cy={0}
                        r={18}
                        className="flit-selected-ring"
                        style={{ transform: `scale(${1 / transform.scale})` }}
                      />
                    )}

                    <g style={{
                      transform: `rotate(${flit.angle || 0}deg) scale(${1 / transform.scale})`
                    }}
                      onMouseEnter={(e) => {
                        setHoveredFlit(flit);
                        updateTooltipPos(e);
                      }}
                      onMouseMove={updateTooltipPos}
                      onMouseLeave={() => setHoveredFlit(null)}
                      onClick={(e) => {
                        e.stopPropagation();
                        setSelectedFlit(isFlitSelected ? null : flit);
                      }}
                    >
                      <circle
                        cx={0}
                        cy={0}
                        r={6}
                        fill={flitColor}
                        className={`flit-dot ${flit.head ? 'flit-dot-head' : ''} ${flit.tail ? 'flit-dot-tail' : ''} ${isFlitSelected ? 'flit-dot-selected' : ''}`}
                      />
                      {/* Minimal Directional Indicator */}
                      {(flit.angle !== undefined || flit.type === 'inject') && (
                        <path
                          d="M 3 -3 L 7 0 L 3 3 Z"
                          fill="#fff"
                          opacity={0.8}
                          style={{ pointerEvents: 'none' }}
                          transform={flit.head ? "translate(3,0)" : "translate(1,0)"}
                        />
                      )}
                    </g>
                  </g>
                );
              })}

              {/* Routers */}
              {routers.map(r => {
                const isHovered = hoveredRouter === r.id;
                const isSelected = selectedRouter === r.id;
                const isPathSrc = highlightedPath?.srcRouter === r.id;
                const isPathDest = highlightedPath?.destRouter === r.id;
                const isInPath = highlightedPath?.routerPath.includes(r.id);

                // Compute VC occupancy sum & stall info for this router
                const occEvents = currentEvents.vc_occ?.filter(v => v.router === r.id) || [];
                const totalOcc = occEvents.reduce((acc, curr) => acc + curr.occ, 0);
                const busyVCs = occEvents.length;
                const totalVCs = (meta?.topology?.ports || 5) * (meta?.topology?.vcs || 4);
                const fillRatio = Math.min(1, busyVCs / totalVCs);

                const routerStall = stallData.map.get(r.id);
                const totalStalls = routerStall?.total || 0;
                const stallRatio = stallData.maxTotal > 0 ? Math.min(1, totalStalls / stallData.maxTotal) : 0;

                let rectFill = isSelected ? '#262626' : isHovered ? '#171717' : '#0a0a0a';
                let rectStroke = isSelected ? '#d4d4d4' : totalOcc > 0 ? '#737373' : 'rgba(255, 255, 255, 0.15)';

                if (activeHeatmapMode === 'stalls' && !isSelected) {
                  if (totalStalls > 0) {
                    rectFill = getHeatColor(stallRatio, isHovered ? 0.34 : 0.24);
                    rectStroke = getHeatColor(stallRatio, 0.9);
                  } else {
                    rectStroke = 'rgba(255, 255, 255, 0.12)';
                  }
                }

                if (isPathSrc) {
                  rectFill = 'rgba(6, 182, 212, 0.25)';
                  rectStroke = '#83c0cbff';
                } else if (isPathDest) {
                  rectFill = 'rgba(168, 85, 247, 0.25)';
                  rectStroke = '#b5a4c7ff';
                } else if (isInPath) {
                  rectFill = 'rgba(56, 189, 248, 0.2)';
                  rectStroke = '#778fbdff';
                }

                const barColor = getHeatColor(fillRatio);

                return (
                  <g
                    key={`router-${r.id}`}
                    className="router-node"
                    transform={`translate(${r.x}, ${r.y})`}
                    onMouseEnter={(e) => {
                      setHoveredRouter(r.id);
                      updateTooltipPos(e);
                    }}
                    onMouseMove={updateTooltipPos}
                    onMouseLeave={() => setHoveredRouter(null)}
                    onClick={() => {
                      const isSelecting = r.id !== selectedRouter;
                      const wasCardClosed = selectedRouter === null;
                      setSelectedRouter(isSelecting ? r.id : null);
                      if (isSelecting && wasCardClosed && leftCollapsed === false && onToggleLeftSidebar) {
                        onToggleLeftSidebar();
                      }
                      if (isSelecting) {
                        const targetScale = Math.max(4.0, (canvasWidth / 600) * 4.0);
                        setTransformTransition('transform 0.4s cubic-bezier(0.4, 0, 0.2, 1)');
                        setTransform({
                          x: (canvasWidth / 2) - r.x * targetScale,
                          y: (canvasHeight / 2) - r.y * targetScale,
                          scale: targetScale
                        });
                      }
                    }}
                  >
                    {transform.scale >= 3.5 ? (
                      <RouterHighZoom routerId={r.id} events={currentEvents} meta={meta} selectedFlit={selectedFlit} />
                    ) : (
                      <>
                        {/* Node/PE Block (Top-Left) */}
                        <g transform="translate(-36, -36)">
                          <rect x={-8} y={-8} width={16} height={16} fill="#1e293b" stroke="#475569" strokeWidth={0.8} rx={2} />
                          <text y={1} fontSize="5px" fill="#94a3b8" textAnchor="middle" dominantBaseline="middle">PE</text>
                          {/* Connection line from PE to Router */}
                          <line x1={8} y1={8} x2={28} y2={28} stroke="#475569" strokeWidth={0.8} strokeOpacity={0.6} strokeDasharray="1,1" />
                        </g>

                        {/* Opaque backing rect so flits sliding underneath never show through translucent fills */}
                        <rect
                          x={-routerSize / 2}
                          y={-routerSize / 2}
                          width={routerSize}
                          height={routerSize}
                          rx={8}
                          ry={8}
                          fill="#0a0a0a"
                          style={{ pointerEvents: 'none' }}
                        />

                        {/* Outer shadow/highlight rect */}
                        <rect
                          x={-routerSize / 2}
                          y={-routerSize / 2}
                          width={routerSize}
                          height={routerSize}
                          className="router-rect"
                          fill={rectFill}
                          stroke={rectStroke}
                        />

                        {/* Router Label */}
                        <text
                          className="router-label"
                          y={(activeHeatmapMode === 'vc_occ' && totalOcc > 0) || (activeHeatmapMode === 'stalls' && totalStalls > 0) ? -6 : 0}
                        >
                          R{r.id}
                        </text>

                        {isPathSrc && (
                          <text className="router-badge-src" y={24}>
                            SRC
                          </text>
                        )}
                        {isPathDest && !isPathSrc && (
                          <text className="router-badge-dest" y={24}>
                            DEST
                          </text>
                        )}

                        {/* Micro VC Occupancy Indicator Bar inside router (Low Zoom, VC Occ mode) */}
                        {activeHeatmapMode === 'vc_occ' && transform.scale < 1.8 && busyVCs > 0 && (
                          <g transform={`translate(${-routerSize / 2 + 8}, 8)`}>
                            <rect className="vc-bar-bg" width={routerSize - 16} height={5} />
                            <rect
                              className="vc-bar-fill"
                              width={Math.max(2, Math.min(routerSize - 16, fillRatio * (routerSize - 16)))}
                              height={5}
                              fill={barColor}
                            />
                          </g>
                        )}

                        {/* Cumulative Stall Count inside router (Low Zoom, Stalls mode) */}
                        {activeHeatmapMode === 'stalls' && transform.scale < 1.8 && totalStalls > 0 && (
                          <text
                            x={0}
                            y={10}
                            textAnchor="middle"
                            dominantBaseline="central"
                            style={{ fontSize: '7.5px', fontWeight: 600, fill: '#f8fafc', pointerEvents: 'none' }}
                          >
                            {totalStalls} stalls
                          </text>
                        )}

                        {/* Detailed Port Occupancies (Medium Zoom) */}
                        {transform.scale >= 1.8 && transform.scale < 3.0 && (() => {
                          const portOccs = {};
                          occEvents.forEach(v => { portOccs[v.port] = (portOccs[v.port] || 0) + v.occ; });
                          const portCap = (meta?.topology?.vcs || 4) * 8;
                          return (
                            <g style={{ fontSize: '6px', fill: '#cbd5e1', pointerEvents: 'none', dominantBaseline: 'central' }}>
                              {/* North (Port 3) */}
                              <text x={0} y={-22} textAnchor="middle">{portOccs[3] || 0}/{portCap}</text>
                              {/* South (Port 2) */}
                              <text x={0} y={22} textAnchor="middle">{portOccs[2] || 0}/{portCap}</text>
                              {/* East (Port 0) */}
                              <text x={24} y={0} textAnchor="end">{portOccs[0] || 0}/{portCap}</text>
                              {/* West (Port 1) */}
                              <text x={-24} y={0} textAnchor="start">{portOccs[1] || 0}/{portCap}</text>
                              {/* Local (Port 4) */}
                              <text x={0} y={12} textAnchor="middle">{portOccs[4] || 0}/{portCap}</text>
                            </g>
                          );
                        })()}

                        {/* Per-VC Occupancies (High Zoom) */}
                        {transform.scale >= 3.0 && (() => {
                          const portVCOccs = {};
                          occEvents.forEach(v => {
                            if (!portVCOccs[v.port]) portVCOccs[v.port] = {};
                            portVCOccs[v.port][v.vc] = v.occ;
                          });
                          const vcs = meta?.topology?.vcs || 4;
                          const getVCStr = (p) => Array.from({ length: vcs }, (_, i) => (portVCOccs[p] && portVCOccs[p][i]) || 0).join('|');

                          return (
                            <g style={{ fontSize: '4.5px', fill: '#94a3b8', pointerEvents: 'none', dominantBaseline: 'central' }}>
                              <text x={0} y={-22} textAnchor="middle">{getVCStr(3)}</text>
                              <text x={0} y={22} textAnchor="middle">{getVCStr(2)}</text>
                              <text x={26} y={0} textAnchor="end">{getVCStr(0)}</text>
                              <text x={-26} y={0} textAnchor="start">{getVCStr(1)}</text>
                              <text x={0} y={14} textAnchor="middle">{getVCStr(4)}</text>
                            </g>
                          );
                        })()}
                      </>
                    )}
                  </g>
                );
              })}

              {/* Highlighted marker when selected flit is inside a router (not on a link) */}
              {selectedRouterMarker && transform.scale < 3.5 && (
                <g
                  style={{
                    transform: `translate(${selectedRouterMarker.cx}px, ${selectedRouterMarker.cy}px) scale(${1 / transform.scale})`,
                    pointerEvents: 'none',
                  }}
                >
                  <circle cx={0} cy={0} r={18} className="flit-selected-ring" />
                  <circle cx={0} cy={0} r={6} fill={FLIT_COLORS.head} className="flit-dot flit-dot-selected" />
                </g>
              )}
            </g>
          </svg>

          {/* Hover Tooltip */}
          {hoveredFlit && (
            <div
              className="net-viz-tooltip"
              style={{ left: tooltipPos.x, top: tooltipPos.y }}
            >
              <div className="tooltip-label">Flit Info</div>
              <div className="tooltip-value">Flit ID: #{hoveredFlit.flit}</div>
              <div className="tooltip-value">Packet ID: #{hoveredFlit.pkt}</div>
              <div className="tooltip-value">Source: Node {hoveredFlit.src}</div>
              <div className="tooltip-value">Dest: Node {hoveredFlit.dest}</div>
              <div className="tooltip-value">VC: {hoveredFlit.vc}</div>
              <div className="tooltip-value">Type: {hoveredFlit.head ? 'HEAD' : hoveredFlit.tail ? 'TAIL' : 'BODY'}</div>
            </div>
          )}

          {hoveredRouter !== null && !hoveredFlit && (
            (() => {
              const routerOccs = currentEvents.vc_occ?.filter(v => v.router === hoveredRouter) || [];
              const totalOcc = routerOccs.reduce((acc, curr) => acc + curr.occ, 0);
              const stallInfo = stallData.map.get(hoveredRouter);

              return (
                <div
                  className="net-viz-tooltip"
                  style={{ left: tooltipPos.x, top: tooltipPos.y }}
                >
                  <div className="tooltip-label">Router R{hoveredRouter}</div>
                  {activeHeatmapMode === 'stalls' ? (
                    stallInfo ? (
                      <>
                        <div className="tooltip-value">Total Stalls: {stallInfo.total}</div>
                        <div className="tooltip-value" style={{ fontSize: '11px', color: '#cbd5e1' }}>
                          Busy {stallInfo.busy} · Conflict {stallInfo.conflict} · Full {stallInfo.full}
                        </div>
                        {(stallInfo.reserved > 0 || stallInfo.misspec > 0) && (
                          <div className="tooltip-value" style={{ fontSize: '11px', color: '#cbd5e1' }}>
                            Reserved {stallInfo.reserved} · Misspec {stallInfo.misspec}
                          </div>
                        )}
                      </>
                    ) : (
                      <div className="tooltip-value" style={{ fontSize: '11px', color: '#94a3b8' }}>
                        0 stalls across trace
                      </div>
                    )
                  ) : (
                    <>
                      <div className="tooltip-value">
                        Total: {totalOcc} / {maxRouterOcc} flits
                      </div>
                      {totalOcc === 0 && (
                        <div className="tooltip-value" style={{ fontSize: '11px', color: '#94a3b8' }}>
                          All buffers empty
                        </div>
                      )}
                    </>
                  )}
                </div>
              );
            })()
          )}

          {hoveredLink && !hoveredFlit && hoveredRouter === null && (
            <div
              className="net-viz-tooltip"
              style={{ left: tooltipPos.x, top: tooltipPos.y }}
            >
              <div className="tooltip-label">Link Utilization (Whole Trace)</div>
              <div className="tooltip-value">
                R{hoveredLink.from} → R{hoveredLink.to}: {formatPct(hoveredLink.fwd.utilization)} ({hoveredLink.fwd.count} cyc)
              </div>
              <div className="tooltip-value">
                R{hoveredLink.to} → R{hoveredLink.from}: {formatPct(hoveredLink.rev.utilization)} ({hoveredLink.rev.count} cyc)
              </div>
            </div>
          )}

          {/* Floating Legend */}
          <div className="net-viz-legend">
            <div className="legend-item">
              <span className="legend-dot legend-dot-head" style={{ background: FLIT_COLORS.head }} /> Head Flit
            </div>
            <div className="legend-item">
              <span className="legend-dot" style={{ background: FLIT_COLORS.body }} /> Body Flit
            </div>
            <div className="legend-item">
              <span className="legend-dot" style={{ background: FLIT_COLORS.tail }} /> Tail Flit
            </div>
          </div>
        </div>

        {/* Timeline & Controls Panel */}
        <div className="net-viz-timeline">
          {/* Smooth Seekbar with Activity Curve */}
          <div
            className={`seekbar-container ${isSeeking ? 'seeking' : ''} ${seekHoverX !== null ? 'hovered' : ''}`}
            ref={seekbarRef}
            onMouseMove={handleSeekbarMouseMove}
            onMouseDown={handleSeekbarMouseDown}
            onMouseUp={handleSeekbarMouseUp}
            onMouseLeave={handleSeekbarMouseLeave}
          >
            {(() => {
              const svgW = seekbarWidth;
              const svgH = 52;
              const curveH = 40; // area for the curve
              const curveY0 = 6; // top padding
              const pts = activityCurveData.points;
              const progressPct = meta ? (currentCycle - meta.timeline.startCycle) / Math.max(1, meta.timeline.endCycle - meta.timeline.startCycle) : 0;
              const progressX = progressPct * svgW;

              // Build smooth spline path using monotone cubic interpolation
              let curvePath = '';
              let areaPath = '';
              if (pts.length > 1) {
                const xCoords = pts.map((_, i) => (i / (pts.length - 1)) * svgW);
                const yCoords = pts.map(p => curveY0 + curveH - p.val * (curveH - 4));

                // Monotone cubic Hermite spline (Fritsch-Carlson)
                const n = xCoords.length;
                const dx = [], dy = [], m = [];
                for (let i = 0; i < n - 1; i++) {
                  dx.push(xCoords[i + 1] - xCoords[i]);
                  dy.push(yCoords[i + 1] - yCoords[i]);
                  m.push(dy[i] / dx[i]);
                }
                const tangents = [m[0]];
                for (let i = 1; i < n - 1; i++) {
                  if (m[i - 1] * m[i] <= 0) {
                    tangents.push(0);
                  } else {
                    tangents.push((m[i - 1] + m[i]) / 2);
                  }
                }
                tangents.push(m[n - 2]);

                // Build cubic bezier segments
                let pathD = `M ${xCoords[0]},${yCoords[0]}`;
                for (let i = 0; i < n - 1; i++) {
                  const seg = dx[i] / 3;
                  const cp1x = xCoords[i] + seg;
                  const cp1y = yCoords[i] + tangents[i] * seg;
                  const cp2x = xCoords[i + 1] - seg;
                  const cp2y = yCoords[i + 1] - tangents[i + 1] * seg;
                  pathD += ` C ${cp1x},${cp1y} ${cp2x},${cp2y} ${xCoords[i + 1]},${yCoords[i + 1]}`;
                }

                curvePath = pathD;
                areaPath = `${pathD} L ${xCoords[n - 1]},${curveY0 + curveH} L ${xCoords[0]},${curveY0 + curveH} Z`;
              } else if (pts.length === 1) {
                curvePath = `M 0,${curveY0 + curveH - pts[0].val * (curveH - 4)} L ${svgW},${curveY0 + curveH - pts[0].val * (curveH - 4)}`;
                areaPath = `${curvePath} L ${svgW},${curveY0 + curveH} L 0,${curveY0 + curveH} Z`;
              }

              return (
                <svg
                  className="seekbar-svg"
                  viewBox={`0 0 ${svgW} ${svgH}`}
                  preserveAspectRatio="none"
                  width="100%"
                  height={svgH}
                >
                  <defs>
                    {/* Gradient for the filled area */}
                    <linearGradient id="seekbar-area-grad" x1="0" y1="0" x2="0" y2="1">
                      <stop offset="0%" stopColor="#a3a3a3" stopOpacity="0.35" />
                      <stop offset="100%" stopColor="#a3a3a3" stopOpacity="0.04" />
                    </linearGradient>
                    {/* Gradient for the played portion */}
                    <linearGradient id="seekbar-played-grad" x1="0" y1="0" x2="0" y2="1">
                      <stop offset="0%" stopColor="#818cf8" stopOpacity="0.5" />
                      <stop offset="100%" stopColor="#818cf8" stopOpacity="0.08" />
                    </linearGradient>
                    {/* Clip for played portion */}
                    <clipPath id="seekbar-played-clip">
                      <rect x="0" y="0" width={progressX} height={svgH} />
                    </clipPath>
                  </defs>

                  {/* Full area fill (unplayed / background) */}
                  {areaPath && <path d={areaPath} fill="url(#seekbar-area-grad)" />}

                  {/* Played area fill */}
                  {areaPath && (
                    <path
                      d={areaPath}
                      fill="url(#seekbar-played-grad)"
                      clipPath="url(#seekbar-played-clip)"
                    />
                  )}

                  {/* Curve line (unplayed portion, dimmer) */}
                  {curvePath && (
                    <path
                      d={curvePath}
                      fill="none"
                      stroke="rgba(163,163,163,0.35)"
                      strokeWidth="1.5"
                    />
                  )}

                  {/* Curve line (played portion, brighter) */}
                  {curvePath && (
                    <path
                      d={curvePath}
                      fill="none"
                      stroke="#818cf8"
                      strokeWidth="1.5"
                      clipPath="url(#seekbar-played-clip)"
                    />
                  )}

                  {/* Bottom baseline */}
                  <line
                    x1="0" y1={curveY0 + curveH}
                    x2={svgW} y2={curveY0 + curveH}
                    stroke="rgba(255,255,255,0.08)"
                    strokeWidth="1"
                  />

                  {/* Hover vertical line */}
                  {seekHoverX !== null && (
                    <line
                      x1={seekHoverX} y1={0}
                      x2={seekHoverX} y2={svgH}
                      stroke="rgba(255,255,255,0.5)"
                      strokeWidth="1"
                      strokeDasharray="3 2"
                      className="seekbar-hover-line"
                    />
                  )}

                  {/* Current position indicator line */}
                  <line
                    x1={progressX} y1={curveY0}
                    x2={progressX} y2={curveY0 + curveH}
                    stroke="#818cf8"
                    strokeWidth="1.5"
                    className="seekbar-position-line"
                  />

                  {/* Current position dot */}
                  <circle
                    cx={progressX}
                    cy={curveY0 + curveH}
                    r="4"
                    fill="#818cf8"
                    stroke="#1e1e2e"
                    strokeWidth="2"
                    className="seekbar-position-dot"
                  />
                </svg>
              );
            })()}

            {/* Hover cycle tooltip */}
            {seekHoverX !== null && seekHoverCycle !== null && (
              <div
                className="seekbar-hover-tooltip"
                style={{ left: `${seekHoverX}px` }}
              >
                {(() => {
                  const match = meta?.timeline?.ticks?.find(t => t.tick === seekHoverCycle);
                  return `Cycle ${match ? String(match.baseCycle ?? match.display) : seekHoverCycle}`;
                })()}
              </div>
            )}
          </div>

          {/* Action Controls Row */}
          <div className="timeline-controls">
            <button
              className="timeline-btn"
              title="Reset to Start"
              onClick={() => setCurrentCycle(meta?.timeline?.startCycle || 0)}
            >
              <RotateCcw size={14} />
            </button>

            <button
              className="timeline-btn"
              title="Step Back 1 Cycle"
              onClick={() => setCurrentCycle(prev => Math.max(meta?.timeline?.startCycle || 0, prev - 1))}
            >
              <SkipBack size={14} />
            </button>

            <button
              className={`timeline-btn ${isPlaying ? 'active' : ''}`}
              title={isPlaying ? 'Pause' : 'Play'}
              onClick={() => setIsPlaying(p => !p)}
            >
              {isPlaying ? <Pause size={16} /> : <Play size={16} />}
            </button>

            <button
              className="timeline-btn"
              title="Step Forward 1 Cycle"
              onClick={() => setCurrentCycle(prev => Math.min(meta?.timeline?.endCycle || 0, prev + 1))}
            >
              <SkipForward size={14} />
            </button>

            {/* Speed Selector */}
            <div className="speed-selector">
              {[1, 2, 5, 10].map(s => (
                <button
                  key={s}
                  className={`speed-btn ${speed === s ? 'active' : ''}`}
                  onClick={() => setSpeed(s)}
                >
                  {s}x
                </button>
              ))}
            </div>

            {/* Flit / Packet Search */}
            <form className="net-viz-search-form" onSubmit={handleFlitSearch}>
              <div className="net-viz-search-mode" role="group" aria-label="Search mode">
                <button
                  type="button"
                  className={`search-mode-btn ${searchMode === 'flit' ? 'active' : ''}`}
                  onClick={() => { setSearchMode('flit'); setSearchError(null); }}
                  title="Search by Flit ID"
                >
                  Flit
                </button>
                <button
                  type="button"
                  className={`search-mode-btn ${searchMode === 'pkt' ? 'active' : ''}`}
                  onClick={() => { setSearchMode('pkt'); setSearchError(null); }}
                  title="Search by Packet ID (highlights head flit)"
                >
                  Pkt
                </button>
              </div>
              <input
                type="text"
                inputMode="numeric"
                className="net-viz-search-input"
                placeholder={searchMode === 'pkt' ? 'Packet ID...' : 'Flit ID...'}
                value={searchQuery}
                onChange={(e) => {
                  setSearchQuery(e.target.value);
                  if (searchError) setSearchError(null);
                }}
              />
              {(searchQuery || selectedFlit || searchError) && (
                <button
                  type="button"
                  className="net-viz-search-clear"
                  onClick={handleClearSearch}
                  title="Clear search"
                >
                  <X size={13} />
                </button>
              )}
              <button
                type="submit"
                className="net-viz-search-submit"
                disabled={searchLoading || !searchQuery.trim()}
                title="Find and jump to cycle"
              >
                <Search size={13} />
                <span>Find</span>
              </button>
            </form>

            {/* Heatmap Selector (Upward Dropdown) */}
            <div className="net-viz-heatmap-dropdown" ref={heatmapMenuRef}>
              <button
                type="button"
                className={`heatmap-dropdown-trigger ${heatmapMenuOpen ? 'open' : ''}`}
                onClick={() => setHeatmapMenuOpen(o => !o)}
                aria-expanded={heatmapMenuOpen}
                aria-haspopup="listbox"
                title="Select heatmap overlay"
              >
                <span className="heatmap-trigger-label">Heatmap:</span>
                <strong>{HEATMAP_MODES.find(m => m.id === activeHeatmapMode)?.label}</strong>
                <ChevronUp size={13} className={`heatmap-trigger-chevron ${heatmapMenuOpen ? 'open' : ''}`} />
              </button>
              {heatmapMenuOpen && (
                <div className="heatmap-dropdown-menu" role="listbox" aria-label="Heatmap options">
                  {HEATMAP_MODES.map((mode) => {
                    const disabled = mode.id === 'stalls' && !hasPipelineStalls;
                    return (
                      <button
                        key={mode.id}
                        type="button"
                        role="option"
                        aria-selected={activeHeatmapMode === mode.id}
                        disabled={disabled}
                        className={`heatmap-dropdown-item ${activeHeatmapMode === mode.id ? 'active' : ''}`}
                        onClick={() => {
                          setHeatmapMode(mode.id);
                          setHeatmapMenuOpen(false);
                        }}
                        title={disabled ? 'No pipeline stall signals in this trace' : mode.title}
                      >
                        <span>{mode.label}</span>
                        {activeHeatmapMode === mode.id && <span className="heatmap-item-dot" />}
                      </button>
                    );
                  })}
                </div>
              )}
            </div>

            {/* Cycle Counter & Jump Input */}
            <div className="cycle-display" style={{ display: 'flex', flexDirection: 'column', alignItems: 'center', position: 'relative' }}>
              <div style={{ display: 'flex', alignItems: 'center' }}>
                <span>Cycle:</span>
                <input
                  type="text"
                  className="cycle-input"
                  value={cycleInput}
                  onChange={(e) => setCycleInput(e.target.value)}
                  onKeyDown={handleCycleSubmit}
                  onFocus={() => setIsInputFocused(true)}
                  onBlur={handleCycleBlur}
                />
                {(() => {
                  const ticks = meta?.timeline?.ticks;
                  const lastTick = ticks?.[ticks.length - 1];
                  const totalDisp = lastTick ? String(lastTick.baseCycle ?? lastTick.display) : (meta?.timeline?.endCycle || 0);
                  return <span className="cycle-total">/ {totalDisp}</span>;
                })()}
              </div>
              {(() => {
                if (!meta?.timeline?.ticks) return null;
                const match = meta.timeline.ticks.find(t => t.tick === currentCycle);
                if (!match || match.subIndex === undefined) return null;
                const subcycles = meta.timeline.ticks.filter(t => t.baseCycle === match.baseCycle);
                if (subcycles.length <= 1) return null;
                return (
                  <div style={{ display: 'flex', gap: '4px', position: 'absolute', bottom: '-8px', height: '6px' }}>
                    {subcycles.map((sc, i) => (
                      <div
                        key={i}
                        title={`Subcycle ${i}`}
                        style={{
                          width: '6px',
                          height: '6px',
                          borderRadius: '50%',
                          backgroundColor: sc.tick <= currentCycle ? '#3b82f6' : '#334155',
                          transition: 'background-color 0.2s'
                        }}
                      />
                    ))}
                  </div>
                );
              })()}
              {fetchingRange && <span className="cycle-events" style={{ position: 'absolute', bottom: '-16px', fontSize: '10px' }}>Loading data...</span>}
            </div>
          </div>

          {searchError && (
            <div className="net-viz-search-error">{searchError}</div>
          )}
        </div>
      </div>

      {/* Router Details Card Sidebar */}
      <div
        style={{
          width: selectedRouter !== null ? `${sidebarWidth}px` : '0px',
          flexShrink: 0,
          height: '100%',
          transition: isResizingSidebar ? 'none' : 'width 0.25s cubic-bezier(0.4, 0, 0.2, 1)',
          overflow: 'hidden',
          position: 'relative',
          borderLeft: selectedRouter !== null ? '1px solid #1e293b' : 'none'
        }}
      >
        {/* Resize Handle */}
        {selectedRouter !== null && (
          <div
            onMouseDown={(e) => { e.preventDefault(); setIsResizingSidebar(true); }}
            style={{
              position: 'absolute',
              left: 0,
              top: 0,
              bottom: 0,
              width: '4px',
              cursor: 'col-resize',
              zIndex: 50,
              backgroundColor: isResizingSidebar ? '#3b82f6' : 'transparent',
              transition: 'background-color 0.2s'
            }}
            onMouseEnter={(e) => { e.target.style.backgroundColor = '#3b82f6'; }}
            onMouseLeave={(e) => { if (!isResizingSidebar) e.target.style.backgroundColor = 'transparent'; }}
          />
        )}
        <div style={{ width: `${sidebarWidth}px`, height: '100%' }}>
          {selectedRouter !== null && (
            <RouterDetailsCard
              routerId={selectedRouter}
              events={currentEvents}
              meta={meta}
              filePath={filePath}
              currentCycle={currentCycle}
              onCycleChange={setCurrentCycle}
              selectedFlit={selectedFlit}
              onFlitSelect={setSelectedFlit}
              onClose={() => setSelectedRouter(null)}
            />
          )}
        </div>
      </div>
    </div>
  );
};

export default NetworkVisualizer;
