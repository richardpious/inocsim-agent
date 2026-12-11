/**
 * Shared waveform formatting, lookup, URL building, and Canvas 2D rendering helpers.
 */

export const WAVE_ROW_HEIGHT = 28;
export const WAVE_RULER_HEIGHT = 32;

/**
 * Format a VCD value string ("0", "1", "x", "z", "b1010", "r3.14", "sIDLE")
 * according to the signal's native VCD storage type (integer, real, string, 1-bit, or bit-vector).
 */
export function formatSignalValue(valStr, sig = {}) {
  if (valStr === null || valStr === undefined) return '—';
  if (valStr === 'x' || valStr === 'z') return valStr.toUpperCase();
  if (valStr.startsWith('r')) return valStr.slice(1);
  if (valStr.startsWith('s')) return valStr.slice(1);

  const bits = valStr.startsWith('b') ? valStr.slice(1) : valStr;
  if (!bits) return '—';
  if (/[xzXZ?]/.test(bits)) {
    if (/^x+$/i.test(bits)) return 'X';
    if (/^z+$/i.test(bits)) return 'Z';
    return `b${bits}`;
  }

  const width = sig.width ?? 1;
  const sigType = (sig.type || '').toLowerCase();

  if (sigType === 'integer' || sigType === 'int' || sigType === 'shortint' || sigType === 'longint') {
    try {
      const bigVal = BigInt('0b' + bits);
      const bitWidth = BigInt(Math.max(1, width, bits.length));
      const signBit = 1n << (bitWidth - 1n);
      const signed = (bigVal & signBit) !== 0n ? bigVal - (1n << bitWidth) : bigVal;
      return signed.toString(10);
    } catch {
      return valStr;
    }
  }

  if (width <= 1 && !valStr.startsWith('b')) {
    return bits;
  }

  return `b${bits}`;
}

/**
 * Binary-search the active value of a signal at timestamp `t`.
 */
export function getSignalValueAtTime(sigData, t) {
  if (!sigData || t === null || t === undefined) return null;
  const { initial, transitions } = sigData;
  if (!transitions || transitions.length === 0) return initial ?? null;

  let lo = 0;
  let hi = transitions.length - 1;
  let matchIdx = -1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (transitions[mid][0] <= t) {
      matchIdx = mid;
      lo = mid + 1;
    } else {
      hi = mid - 1;
    }
  }
  return matchIdx >= 0 ? transitions[matchIdx][1] : (initial ?? null);
}

/**
 * Build `/api/vcd/waveform/data` URL for a list of VCD short IDs and time bounds.
 */
export function buildWaveDataUrl(filePath, sids, start, end, maxBuckets) {
  const params = new URLSearchParams({
    path: filePath,
    start: String(start),
    end: String(end),
    max_buckets: String(maxBuckets),
  });
  for (const sid of sids) {
    params.append('signals', sid);
  }
  return `/api/vcd/waveform/data?${params.toString()}`;
}

/**
 * Compute nice tick spacing for a given visible time span and pixel width.
 */
export function computeTickStep(span, pixelWidth, minTickSpacingPx = 95) {
  if (span <= 0 || pixelWidth <= 0) return 1;
  const targetTicks = Math.max(2, Math.floor(pixelWidth / minTickSpacingPx));
  const rawStep = span / targetTicks;
  const mag = Math.pow(10, Math.floor(Math.log10(rawStep)));
  const norm = rawStep / mag;
  let nice = 1;
  if (norm > 5) nice = 10;
  else if (norm > 2) nice = 5;
  else if (norm > 1) nice = 2;
  return Math.max(1, Math.round(nice * mag));
}

/**
 * Render the horizontal time ruler onto a Canvas 2D element.
 */
export function drawWaveformRuler(
  canvas,
  {
    width,
    height = WAVE_RULER_HEIGHT,
    viewRange,
    cursorTime = null,
    markerTime = null,
    minTickSpacingPx = 95,
    formatTick = null,
  }
) {
  if (!canvas || !viewRange) return;
  const dpr = window.devicePixelRatio || 1;
  canvas.width = width * dpr;
  canvas.height = height * dpr;
  canvas.style.width = `${width}px`;
  canvas.style.height = `${height}px`;

  const ctx = canvas.getContext('2d');
  ctx.scale(dpr, dpr);
  ctx.clearRect(0, 0, width, height);

  const { start, end } = viewRange;
  const span = Math.max(1e-9, end - start);
  const toX = (t) => ((t - start) / span) * width;
  const step = computeTickStep(span, width, minTickSpacingPx);
  const firstTick = Math.ceil(start / step) * step;

  ctx.strokeStyle = 'rgba(255, 255, 255, 0.16)';
  ctx.fillStyle = '#94a3b8';
  ctx.font = '11px "JetBrains Mono", monospace';
  ctx.textBaseline = 'top';

  for (let t = firstTick; t <= end; t += step) {
    const rounded = Math.round(t);
    const x = Math.round(toX(t)) + 0.5;
    ctx.beginPath();
    ctx.moveTo(x, height - 10);
    ctx.lineTo(x, height);
    ctx.stroke();
    const label = formatTick ? formatTick(rounded) : String(rounded);
    ctx.fillText(label, x + 3, 6);
  }

  if (markerTime !== null && markerTime >= start && markerTime <= end) {
    const mx = Math.round(toX(markerTime)) + 0.5;
    ctx.strokeStyle = '#c084fc';
    ctx.beginPath();
    ctx.moveTo(mx, 0);
    ctx.lineTo(mx, height);
    ctx.stroke();
  }

  if (cursorTime !== null && cursorTime >= start && cursorTime <= end) {
    const cx = Math.round(toX(cursorTime)) + 0.5;
    ctx.strokeStyle = '#fbbf24';
    ctx.beginPath();
    ctx.moveTo(cx, 0);
    ctx.lineTo(cx, height);
    ctx.stroke();
  }
}

/**
 * Render 1-bit and bus signal waveform lanes onto a Canvas 2D element.
 */
export function drawWaveformLanes(
  canvas,
  {
    width,
    totalHeight,
    rowHeight = WAVE_ROW_HEIGHT,
    signals,
    waveData,
    viewRange,
    cursorTime = null,
    markerTime = null,
    selectedSignalId = null,
    totalTicks = 0,
    startTime = 0,
    endTime = 0,
    minTickSpacingPx = 95,
  }
) {
  if (!canvas || !viewRange) return;
  const dpr = window.devicePixelRatio || 1;
  canvas.width = width * dpr;
  canvas.height = totalHeight * dpr;
  canvas.style.width = `${width}px`;
  canvas.style.height = `${totalHeight}px`;

  const ctx = canvas.getContext('2d');
  ctx.scale(dpr, dpr);
  ctx.clearRect(0, 0, width, totalHeight);

  const { start, end } = viewRange;
  const span = Math.max(1e-9, end - start);
  const toX = (t) => ((t - start) / span) * width;

  // Vertical guide lines at alternate cycle edges (falling back to ruler ticks when zoomed out)
  const step = computeTickStep(span, width, minTickSpacingPx);
  const totalSpan = endTime - startTime;
  const cycleUnit = totalTicks > 1 && totalSpan > 0 ? Math.max(1, Math.round(totalSpan / (totalTicks - 1))) : 1;
  const altCycleStep = 2 * cycleUnit;
  const pxPerAltCycle = (altCycleStep / span) * width;
  const guideStep = pxPerAltCycle >= 4 ? altCycleStep : step;
  const firstGuide = Math.ceil(start / guideStep) * guideStep;

  ctx.strokeStyle = 'rgba(148, 163, 184, 0.32)';
  ctx.lineWidth = 1;
  for (let t = firstGuide; t <= end; t += guideStep) {
    const x = Math.round(toX(t)) + 0.5;
    ctx.beginPath();
    ctx.moveTo(x, 0);
    ctx.lineTo(x, totalHeight);
    ctx.stroke();
  }

  signals.forEach((sig, idx) => {
    const yTop = idx * rowHeight;
    const yBottom = yTop + rowHeight;
    const yHigh = yTop + 5;
    const yLow = yBottom - 5;
    const yMid = (yHigh + yLow) / 2;

    if (selectedSignalId !== null && sig.id === selectedSignalId) {
      ctx.fillStyle = 'rgba(56, 189, 248, 0.07)';
      ctx.fillRect(0, yTop, width, rowHeight);
    }

    ctx.strokeStyle = 'rgba(255, 255, 255, 0.045)';
    ctx.beginPath();
    ctx.moveTo(0, yBottom - 0.5);
    ctx.lineTo(width, yBottom - 0.5);
    ctx.stroke();

    const sigData = waveData[sig.sid];
    if (!sigData) return;

    const { initial, transitions = [] } = sigData;
    const isBus = sig.width > 1 || sig.type === 'real' || sig.type === 'string' || sig.type === 'integer';

    const segments = [];
    let prevTime = start;
    let prevVal = initial ?? null;
    let prevMulti = false;

    for (let i = 0; i < transitions.length; i++) {
      const entry = transitions[i];
      const t = entry[0];
      const val = entry[1];
      const multi = entry[2] === 1;
      if (t <= start) {
        prevVal = val;
        prevMulti = multi;
        continue;
      }
      if (t > end) break;
      segments.push([Math.max(0, toX(prevTime)), Math.min(width, toX(t)), prevVal, prevMulti]);
      prevTime = t;
      prevVal = val;
      prevMulti = multi;
    }
    if (prevTime < end) {
      segments.push([Math.max(0, toX(prevTime)), width, prevVal, prevMulti]);
    }

    if (!isBus) {
      ctx.lineWidth = 1.5;
      let lastLevelY = null;

      for (let i = 0; i < segments.length; i++) {
        const [x0, x1, val, multi] = segments[i];
        if (x1 < 0 || x0 > width || x1 <= x0) continue;

        if (multi) {
          ctx.fillStyle = 'rgba(52, 211, 153, 0.35)';
          ctx.fillRect(x0, yHigh, Math.max(1.5, x1 - x0), yLow - yHigh);
          lastLevelY = null;
          continue;
        }

        let levelY = yMid;
        let strokeColor = '#34d399';
        if (val === '1') {
          levelY = yHigh;
          strokeColor = '#34d399';
        } else if (val === '0') {
          levelY = yLow;
          strokeColor = '#34d399';
        } else if (val === 'z') {
          levelY = yMid;
          strokeColor = '#fbbf24';
        } else if (val === 'x' || val === null) {
          levelY = yMid;
          strokeColor = '#ef4444';
        }

        if (val === '1') {
          ctx.fillStyle = 'rgba(52, 211, 153, 0.08)';
          ctx.fillRect(x0, yHigh, x1 - x0, yLow - yHigh);
        }

        ctx.strokeStyle = strokeColor;
        ctx.beginPath();
        if (lastLevelY !== null && lastLevelY !== levelY) {
          ctx.moveTo(x0, lastLevelY);
          ctx.lineTo(x0, levelY);
        } else {
          ctx.moveTo(x0, levelY);
        }
        ctx.lineTo(x1, levelY);
        ctx.stroke();
        lastLevelY = levelY;
      }
    } else {
      ctx.lineWidth = 1.25;
      ctx.font = '11px "JetBrains Mono", monospace';
      ctx.textBaseline = 'middle';
      ctx.textAlign = 'center';

      for (let i = 0; i < segments.length; i++) {
        const [x0, x1, val, multi] = segments[i];
        const segW = x1 - x0;
        if (segW <= 0) continue;

        const isUnknown = val === null || (typeof val === 'string' && /[xzXZ?]/.test(val.replace(/^[brs]/, '')));
        const isZ = typeof val === 'string' && /^b?z+$/i.test(val);
        const stroke = isZ ? '#fbbf24' : isUnknown ? '#ef4444' : '#38bdf8';
        const fill = isZ
          ? 'rgba(251, 191, 36, 0.10)'
          : isUnknown
            ? 'rgba(239, 68, 68, 0.12)'
            : 'rgba(56, 189, 248, 0.09)';

        if (multi || segW < 4) {
          ctx.fillStyle = 'rgba(56, 189, 248, 0.35)';
          ctx.fillRect(x0, yHigh, Math.max(1.5, segW), yLow - yHigh);
          continue;
        }

        const bevel = Math.min(4, segW / 3);
        ctx.beginPath();
        ctx.moveTo(x0, yMid);
        ctx.lineTo(x0 + bevel, yHigh);
        ctx.lineTo(x1 - bevel, yHigh);
        ctx.lineTo(x1, yMid);
        ctx.lineTo(x1 - bevel, yLow);
        ctx.lineTo(x0 + bevel, yLow);
        ctx.closePath();
        ctx.fillStyle = fill;
        ctx.fill();
        ctx.strokeStyle = stroke;
        ctx.stroke();

        if (segW >= 28) {
          const label = formatSignalValue(val, sig);
          ctx.save();
          ctx.beginPath();
          ctx.rect(x0 + bevel + 2, yTop, segW - bevel * 2 - 4, rowHeight);
          ctx.clip();
          ctx.fillStyle = isZ ? '#fde68a' : isUnknown ? '#fca5a5' : '#e0f2fe';
          ctx.fillText(label, (x0 + x1) / 2, yMid + 0.5);
          ctx.restore();
        }
      }
    }
  });

  if (markerTime !== null && markerTime >= start && markerTime <= end) {
    const mx = Math.round(toX(markerTime)) + 0.5;
    ctx.save();
    ctx.strokeStyle = 'rgba(192, 132, 252, 0.85)';
    ctx.setLineDash([4, 3]);
    ctx.beginPath();
    ctx.moveTo(mx, 0);
    ctx.lineTo(mx, totalHeight);
    ctx.stroke();
    ctx.restore();
  }

  if (cursorTime !== null && cursorTime >= start && cursorTime <= end) {
    const cx = Math.round(toX(cursorTime)) + 0.5;
    ctx.strokeStyle = '#fbbf24';
    ctx.lineWidth = 1.25;
    ctx.beginPath();
    ctx.moveTo(cx, 0);
    ctx.lineTo(cx, totalHeight);
    ctx.stroke();
  }
}

