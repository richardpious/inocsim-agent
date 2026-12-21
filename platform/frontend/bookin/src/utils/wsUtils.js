import { getFriendlyErrorMessage } from './errorUtils';
import { notifyAuthExpired } from './authUtils';

function normalizeToolCallId(rawId) {
  if (!rawId) return null;
  const val = String(rawId);
  if (val.startsWith('tool_call:')) {
    const parts = val.split(':', 3);
    return parts[1] || val;
  }
  return val.replace(/^(tool|command|patch):/, '');
}

export const setupWebSocket = (client_id, token, setMessages, setIsLoading, onFilePreview, onFileSilentUpdate, onGitStatusChanged, onLogsChanged, onOpenLogs, onTraceNavigate) => {
  const wsProtocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  const url = `${wsProtocol}//${window.location.host}/ws/${client_id}${token ? `?token=${token}` : ''}`;
  const ws = new WebSocket(url);

  ws.onmessage = (event) => {
    let data;
    try {
      data = JSON.parse(event.data);
    } catch {
      console.error("Non-JSON message received:", event.data);
      return;
    }
    if (data.type === 'gateway_log') {
      if (import.meta.env.DEV) {
        console.group("OpenClaw Gateway Event");
        console.table(data.payload);
      }

      if (data.payload?.type === 'event' && data.payload?.event === 'agent') {
        const agentEventData = data.payload.payload;
        const stream = agentEventData?.stream;
        if (stream === 'item' || stream === 'tool') {
          const evtData = agentEventData.data || {};
          const { title, name, phase, kind, meta, args, result, output, partialResult, details, content, status, isError, progressText } = evtData;
          const rawToolId = evtData.toolCallId || evtData.itemId || evtData.id;
          const toolCallId = normalizeToolCallId(rawToolId);

          if ((kind === 'tool' || kind === 'command' || stream === 'tool') && toolCallId) {
            const extractedResult =
              result !== undefined && result !== null ? result :
                output !== undefined && output !== null ? output :
                  progressText !== undefined && progressText !== null ? progressText :
                    partialResult !== undefined && partialResult !== null ? partialResult :
                      details !== undefined && details !== null ? details :
                        content !== undefined && content !== null ? content :
                          evtData.text !== undefined && evtData.text !== null ? evtData.text :
                            null;

            setMessages(prev => {
              const existingIndex = prev.findIndex(m => {
                if (!m.toolCallId) return false;
                const mClean = normalizeToolCallId(m.toolCallId);
                return mClean === toolCallId ||
                  (evtData.itemId && m.toolCallId === evtData.itemId) ||
                  (evtData.toolCallId && m.toolCallId === evtData.toolCallId);
              });

              const existing = existingIndex >= 0 ? prev[existingIndex] : null;
              const hasMeta = meta && typeof meta === 'object' && Object.keys(meta).length > 0;
              const hasArgs = args && typeof args === 'object' && Object.keys(args).length > 0;
              const finalParams = hasMeta ? meta : (hasArgs ? args : existing?.toolParams || {});
              const finalResult = extractedResult !== null ? extractedResult : existing?.toolResult;

              if (existingIndex >= 0) {
                const newMessages = [...prev];
                newMessages[existingIndex] = {
                  ...existing,
                  toolName: title || name || existing.toolName,
                  toolParams: finalParams,
                  ...(phase && { phase }),
                  ...(finalResult !== undefined && finalResult !== null && { toolResult: finalResult }),
                  ...(status && { status }),
                  ...(isError !== undefined && { isError: Boolean(isError) }),
                  isComplete: phase === 'result' || phase === 'end' || Boolean(finalResult || status === 'completed' || status === 'failed')
                };
                return newMessages;
              }

              // Promote any open pre-tool assistant text or finalize open thinking step before appending tool
              let nextPrev = prev;
              const lastMsg = prev[prev.length - 1];
              if (lastMsg && !lastMsg.isComplete && !lastMsg.isStatus) {
                if (lastMsg.sender === 'bot' && !lastMsg.isStep) {
                  const trimmed = (lastMsg.text || '').trim();
                  nextPrev = trimmed
                    ? [...prev.slice(0, -1), { ...lastMsg, sender: 'thinking', isStep: true, isComplete: true, text: trimmed }]
                    : prev.slice(0, -1);
                } else if (lastMsg.isStep) {
                  nextPrev = [...prev.slice(0, -1), { ...lastMsg, isComplete: true }];
                }
              }

              return [...nextPrev, {
                id: Date.now() + Math.random(),
                toolCallId: toolCallId,
                sender: 'agent',
                isStatus: true,
                isComplete: phase === 'result' || phase === 'end' || Boolean(extractedResult || status === 'completed' || status === 'failed'),
                toolName: title || name || 'Tool',
                toolParams: finalParams,
                toolResult: finalResult,
                status: status || (isError ? 'failed' : 'running'),
                isError: Boolean(isError),
                text: `Using tool: ${title || name || 'Tool'}`
              }];
            });
          }
        }
      }

      if (import.meta.env.DEV) {
        console.groupEnd();
      }
      return;
    }

    if (data.type === 'pong') {
      return;
    }
    if (data.type === 'run_state') {
      setIsLoading(Boolean(data.running));
      return;
    }
    if (data.type === 'command' && data.action === 'reset') {
      setMessages([]); // Assuming you want to clear the chat UI
      setIsLoading(false);
      return;
    }
    if (data.type === 'trace-navigate') {
      if (onTraceNavigate) onTraceNavigate(data);
      return;
    }
    if (data.type === 'open-logs') {
      if (onOpenLogs) onOpenLogs(data);
      return;
    }
    if (data.type === 'logs-changed') {
      if (onLogsChanged) onLogsChanged(data.path);
      return;
    }
    if (data.type === 'simulation-completed' || data.type === 'file-changed') {
      const fullPath = data.path;
      onFileSilentUpdate(fullPath);
      if (data.type === 'simulation-completed' && onLogsChanged) {
        onLogsChanged(fullPath);
      }
    } else if (data.type === 'git-status-changed') {
      if (onGitStatusChanged) onGitStatusChanged(data.status);
    } else if (data.type === 'file-preview') {
      onFilePreview(data.data); // data.data is now the file path string
    } else if (data.type === 'thinking') {
      setMessages((prev) => {
        const lastMessage = prev[prev.length - 1];
        // Keep an open trailing bot message at the tail if throttled thinking arrives after the first text chunk
        const hasTrailingOpenBot =
          lastMessage &&
          lastMessage.sender === 'bot' &&
          !lastMessage.isComplete &&
          !lastMessage.isStatus &&
          !lastMessage.isStep;

        const baseMessages = hasTrailingOpenBot ? prev.slice(0, -1) : prev;
        const targetLast = baseMessages[baseMessages.length - 1];
        const canUpdateTarget =
          targetLast &&
          targetLast.isStep &&
          (!targetLast.isComplete || hasTrailingOpenBot) &&
          (!data.itemId || !targetLast.itemId || targetLast.itemId === data.itemId);

        const nextText = data.text || ((canUpdateTarget ? targetLast.text : '') + (data.delta || ''));
        if (!nextText) return prev;

        let nextBase;
        if (canUpdateTarget) {
          nextBase = [
            ...baseMessages.slice(0, -1),
            { ...targetLast, text: nextText, isComplete: Boolean(hasTrailingOpenBot) }
          ];
        } else {
          const closedBase =
            targetLast && targetLast.isStep && !targetLast.isComplete
              ? [...baseMessages.slice(0, -1), { ...targetLast, isComplete: true }]
              : baseMessages;
          nextBase = [
            ...closedBase,
            {
              id: Date.now() + Math.random(),
              sender: 'thinking',
              isStep: true,
              isComplete: Boolean(hasTrailingOpenBot),
              itemId: data.itemId || null,
              text: nextText
            }
          ];
        }

        return hasTrailingOpenBot ? [...nextBase, lastMessage] : nextBase;
      });
    } else if (data.type === 'chunk') {
      setMessages((prev) => {
        const lastMessage = prev[prev.length - 1];
        if (lastMessage && lastMessage.sender === 'bot' && !lastMessage.isComplete && !lastMessage.isStatus && !lastMessage.isStep) {
          const nextText = data.replace ? (data.message || '') : ((lastMessage.text || '') + (data.message || ''));
          return [...prev.slice(0, -1), { ...lastMessage, text: nextText }];
        }
        if (!data.message) return prev;
        const nextPrev = lastMessage && lastMessage.isStep && !lastMessage.isComplete
          ? [...prev.slice(0, -1), { ...lastMessage, isComplete: true }]
          : prev;
        return [...nextPrev, { id: Date.now() + Math.random(), sender: 'bot', text: data.message, isComplete: false }];
      });
    } else if (data.type === 'aborted') {
      // Agent run was aborted by the user
      setMessages((prev) => {
        const updated = prev.map(m => (!m.isComplete && (m.sender === 'bot' || m.isStep)) ? { ...m, isComplete: true } : m);
        return [...updated, {
          id: Date.now(),
          sender: 'bot',
          text: '⏹ Agent stopped.',
          isComplete: true,
          isStatus: false,
          isAborted: true
        }];
      });
      setIsLoading(false);
    } else if (data.type === 'done') {
      setMessages((prev) => {
        const prevLast = prev[prev.length - 1];
        const canFinalizePrevBot =
          prevLast &&
          prevLast.sender === 'bot' &&
          !prevLast.isComplete &&
          !prevLast.isStatus &&
          !prevLast.isStep;
        const finalized = prev.map(m => (!m.isComplete && (m.sender === 'bot' || m.isStep || m.isStatus)) ? { ...m, isComplete: true } : m);
        if (data.finalText) {
          if (canFinalizePrevBot) {
            return [...finalized.slice(0, -1), { ...finalized[finalized.length - 1], text: data.finalText, isComplete: true }];
          }
          return [...finalized, { id: Date.now() + Math.random(), sender: 'bot', text: data.finalText, isComplete: true }];
        }
        return finalized;
      });
      setIsLoading(false);
    } else if (data.type === 'error') {
      console.error("Agent Error:", data.message);
      const raw = data.message || 'Unknown error';
      if (raw === 'Unauthorized') {
        setIsLoading(false);
        notifyAuthExpired();
        return;
      }
      const display = getFriendlyErrorMessage(raw);
      setMessages((prev) => {
        const lastMsg = prev[prev.length - 1];
        if (lastMsg && lastMsg.isError && lastMsg.text === display) return prev;
        return [...prev, { id: Date.now(), sender: 'bot', text: display, isComplete: true, isError: true }];
      });
      setIsLoading(false);
    } else if (data.type === 'simulation-error') {
      console.error("Simulation Error:", data.message, data.details);
      window.dispatchEvent(new CustomEvent('app-toast', { 
        detail: { 
          message: `Simulation Failed in ${data.path}\n\n${data.details || data.message}`, 
          type: 'error' 
        } 
      }));
      if (onLogsChanged) onLogsChanged(data.path);
      setIsLoading(false);
    } else if (data.type === 'user-message') {
      setMessages((prev) => [...prev, { id: Date.now(), sender: 'user', text: data.message }]);
    }
  };

  // onopen and onclose are intentionally left unset here.
  // The calling hook (useChatManagement) assigns them to implement
  // reconnect logic with proper cancellation and exponential backoff.

  return ws;
};

