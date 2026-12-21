import { useState, useEffect, useRef } from 'react';
import { fetchChatHistory } from '../utils/historyUtils';
import { setupWebSocket } from '../utils/wsUtils';
import { isTokenExpired, notifyAuthExpired } from '../utils/authUtils';

export const useChatManagement = (sessionId, handleOpenFilePreview, handleSilentFileUpdate, token, handleGitStatusChanged, getUiContext, handleLogsChanged, handleOpenLogs, handleTraceNavigate) => {
  const [messages, setMessages] = useState([]);
  const [isLoading, setIsLoading] = useState(false);
  const [isConnecting, setIsConnecting] = useState(true);
  const [socket, setSocket] = useState(null);
  const messagesEndRef = useRef(null);
  const handleOpenFilePreviewRef = useRef(handleOpenFilePreview);
  const handleSilentFileUpdateRef = useRef(handleSilentFileUpdate);
  const handleGitStatusChangedRef = useRef(handleGitStatusChanged);
  const getUiContextRef = useRef(getUiContext);
  const handleLogsChangedRef = useRef(handleLogsChanged);
  const handleOpenLogsRef = useRef(handleOpenLogs);
  const handleTraceNavigateRef = useRef(handleTraceNavigate);

  useEffect(() => {
    handleOpenFilePreviewRef.current = handleOpenFilePreview;
    handleSilentFileUpdateRef.current = handleSilentFileUpdate;
    handleGitStatusChangedRef.current = handleGitStatusChanged;
    getUiContextRef.current = getUiContext;
    handleLogsChangedRef.current = handleLogsChanged;
    handleOpenLogsRef.current = handleOpenLogs;
    handleTraceNavigateRef.current = handleTraceNavigate;
  }, [handleOpenFilePreview, handleSilentFileUpdate, handleGitStatusChanged, getUiContext, handleLogsChanged, handleOpenLogs, handleTraceNavigate]);

  useEffect(() => {
    if (!sessionId || !token) {
      setMessages([]);
      return;
    }
    const loadHistory = async () => {
      const history = await fetchChatHistory(sessionId, token);
      setMessages(history.length > 0 ? history : [{ id: 1, sender: 'bot', text: 'Hello! How can I help you with Booksim today?' }]);
    };
    loadHistory();
  }, [sessionId, token]);

  useEffect(() => {
    if (messagesEndRef.current) {
      messagesEndRef.current.scrollIntoView({ behavior: 'smooth', block: 'end' });
    }
  }, [messages, sessionId]);

  useEffect(() => {
    if (!sessionId || !token) {
      setIsConnecting(false);
      return;
    }
    let currentWs = null;
    let cancelled = false;
    let retryTimeout = null;
    let connectBannerTimeout = null;
    let healthInterval = null;
    let hasConnectedOnce = false;
    let retryCount = 0;
    const BASE_DELAY_MS = 1000;
    const MAX_DELAY_MS = 3000; // Cap backoff at 3 seconds for fast recovery
    const HEALTH_INTERVAL_MS = 25_000; // 25s keep-warm timer to prevent proxy route hibernation

    const triggerFastReconnect = () => {
      if (cancelled) return;
      if (isTokenExpired(token)) {
        notifyAuthExpired();
        return;
      }
      if (!currentWs || currentWs.readyState === WebSocket.CLOSED || currentWs.readyState === WebSocket.CLOSING) {
        clearTimeout(retryTimeout);
        retryCount = 0;
        connect();
      }
    };

    // Fast-track reconnect if user clicks or presses a key while disconnected
    const handleUserInteraction = () => {
      triggerFastReconnect();
    };

    // Fast-track reconnect when returning to the tab
    const handleVisibilityChange = () => {
      if (document.visibilityState === 'visible') {
        triggerFastReconnect();
      }
    };

    window.addEventListener('pointerdown', handleUserInteraction);
    window.addEventListener('keydown', handleUserInteraction);
    window.addEventListener('online', triggerFastReconnect);
    document.addEventListener('visibilitychange', handleVisibilityChange);

    const connect = () => {
      if (cancelled) return;
      if (isTokenExpired(token)) {
        notifyAuthExpired();
        return;
      }

      setIsConnecting(true);

      // Non-blocking HTTP Proxy Wake-up: Fire HTTP request in background without awaiting
      // so WebSocket handshake starts immediately without 25-second delay.
      fetch('/health').catch(() => {});

      if (cancelled) return;

      const ws = setupWebSocket(
        sessionId,
        token,
        setMessages,
        setIsLoading,
        (data) => handleOpenFilePreviewRef.current(data),
        (data) => handleSilentFileUpdateRef.current(data),
        (status) => handleGitStatusChangedRef.current?.(status),
        (path) => handleLogsChangedRef.current?.(path),
        (payload) => handleOpenLogsRef.current?.(payload),
        (payload) => handleTraceNavigateRef.current?.(payload)
      );
      currentWs = ws;
      setSocket(ws);

      ws.onopen = () => {
        if (cancelled) { ws.close(); return; }
        const isReconnect = hasConnectedOnce;
        hasConnectedOnce = true;
        retryCount = 0; // reset backoff on successful connection

        if (isReconnect) {
          fetchChatHistory(sessionId, token).then((history) => {
            if (!cancelled && history.length > 0) {
              setMessages(history);
            }
          });
        }

        // Keep-Warm HTTP & WS Stream Timer: Send lightweight HTTP + WS ping every 25s
        // to prevent CodeSandbox container hibernation and proxy idle WS timeouts.
        clearInterval(healthInterval);
        healthInterval = setInterval(() => {
          if (!cancelled) {
            fetch('/health').catch(() => {});
            if (ws.readyState === WebSocket.OPEN) {
              try { ws.send(JSON.stringify({ type: 'ping' })); } catch { /* ignore */ }
            }
          }
        }, HEALTH_INTERVAL_MS);

        // Small delay so the banner is visible even on fast local connections.
        clearTimeout(connectBannerTimeout);
        connectBannerTimeout = setTimeout(() => {
          if (!cancelled) setIsConnecting(false);
        }, 600);
      };

      ws.onerror = (err) => {
        console.error('[WS] Error:', err);
        try { ws.close(); } catch { /* already closing */ }
      };

      ws.onclose = (event) => {
        clearInterval(healthInterval);
        clearTimeout(connectBannerTimeout);
        if (cancelled) return;          // intentional close on unmount/session-switch
        if (ws !== currentWs) return;    // stale socket — a newer connect() already ran
        setIsLoading(false);             // clear any stuck loading spinner
        if (event.code === 1008) {
          notifyAuthExpired();
          return;
        }
        setIsConnecting(true);
        const delay = Math.min(BASE_DELAY_MS * 2 ** retryCount, MAX_DELAY_MS);
        retryCount++;
        retryTimeout = setTimeout(connect, delay);
      };
    };

    connect();

    return () => {
      cancelled = true;
      clearTimeout(retryTimeout);
      clearTimeout(connectBannerTimeout);
      clearInterval(healthInterval);
      window.removeEventListener('pointerdown', handleUserInteraction);
      window.removeEventListener('keydown', handleUserInteraction);
      window.removeEventListener('online', triggerFastReconnect);
      document.removeEventListener('visibilitychange', handleVisibilityChange);
      if (currentWs) currentWs.close();
    };
  }, [sessionId, token]);

  const handleSend = async (text, metadata = {}) => {
    if (text.trim() && socket && socket.readyState === WebSocket.OPEN && !isConnecting && !isLoading) {
      if (!metadata.silent) {
        setMessages((prev) => [...prev, { id: Date.now(), sender: 'user', text: text }]);
      }
      setIsLoading(true);

      const uiContext = getUiContextRef.current?.() || null;

      // Determine if we should send a JSON object for silent commands or UI context
      if (metadata.silent) {
        socket.send(JSON.stringify({
          type: 'internal-command',
          text: text,
          ...(uiContext && { ui_context: uiContext })
        }));
      } else if (uiContext) {
        socket.send(JSON.stringify({
          type: 'chat',
          text: text,
          ui_context: uiContext
        }));
      } else {
        socket.send(text);
      }
    }
  };

  const handleAbort = () => {
    if (socket && socket.readyState === WebSocket.OPEN) {
      socket.send(JSON.stringify({ type: 'abort' }));
      setIsLoading(false);
    }
  };

  return { messages, isLoading, isConnecting, handleSend, handleAbort, setMessages, messagesEndRef };
};
