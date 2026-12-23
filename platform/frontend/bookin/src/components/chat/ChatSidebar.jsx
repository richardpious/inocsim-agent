import React, { useMemo, useRef, useEffect, useCallback, useState } from 'react';
import { motion, AnimatePresence } from 'framer-motion';
import { MessageSquare, PanelRightClose, PanelRightOpen, ArrowDown } from 'lucide-react';
import { ChatMessage } from './ChatMessage';
import { ChatInput } from './ChatInput';
import ToolAccordion from './ToolAccordion';
import './ChatSidebar.css';
const AUTO_SCROLL_THRESHOLD_PX = 40;
const SCROLL_TO_BOTTOM_SHOW_THRESHOLD_PX = 160;

export const ChatSidebar = React.memo(({ width, messages, isLoading, isConnecting, onSend, onAbort, sessionId, chatInputRef, collapsed, onToggleCollapse }) => {
  const hasSession = sessionId !== null && sessionId !== undefined;
  const messagesContainerRef = useRef(null);
  const shouldAutoScrollRef = useRef(true);
  const isSmoothScrollingRef = useRef(false);
  const lastScrollTopRef = useRef(0);
  const [showScrollToBottom, setShowScrollToBottom] = useState(false);

  const handleMessagesScroll = useCallback(() => {
    const container = messagesContainerRef.current;
    if (!container) return;
    const { scrollTop, scrollHeight, clientHeight } = container;
    const distanceFromBottom = scrollHeight - scrollTop - clientHeight;
    const scrolledUp = scrollTop < lastScrollTopRef.current;
    lastScrollTopRef.current = scrollTop;

    if (isSmoothScrollingRef.current) {
      if (distanceFromBottom <= AUTO_SCROLL_THRESHOLD_PX || scrolledUp) {
        isSmoothScrollingRef.current = false;
      } else {
        return;
      }
    }

    shouldAutoScrollRef.current = distanceFromBottom <= AUTO_SCROLL_THRESHOLD_PX;
    setShowScrollToBottom(distanceFromBottom > SCROLL_TO_BOTTOM_SHOW_THRESHOLD_PX);
  }, []);

  const handleScrollToBottom = useCallback(() => {
    const container = messagesContainerRef.current;
    if (!container) return;
    lastScrollTopRef.current = container.scrollTop;
    isSmoothScrollingRef.current = true;
    shouldAutoScrollRef.current = true;
    setShowScrollToBottom(false);
    container.scrollTo({ top: container.scrollHeight, behavior: 'smooth' });
  }, []);

  useEffect(() => {
    isSmoothScrollingRef.current = false;
    shouldAutoScrollRef.current = true;
  }, [sessionId]);

  useEffect(() => {
    const container = messagesContainerRef.current;
    if (!container) return;
    if (isSmoothScrollingRef.current) {
      container.scrollTo({ top: container.scrollHeight, behavior: 'smooth' });
      setShowScrollToBottom(false);
    } else if (shouldAutoScrollRef.current) {
      container.scrollTop = container.scrollHeight;
      lastScrollTopRef.current = container.scrollTop;
      setShowScrollToBottom(false);
    } else {
      const distanceFromBottom = container.scrollHeight - container.scrollTop - container.clientHeight;
      setShowScrollToBottom(distanceFromBottom > SCROLL_TO_BOTTOM_SHOW_THRESHOLD_PX);
    }
  }, [messages, sessionId, isLoading, collapsed]);

  const handleSend = useCallback((text, metadata) => {
    shouldAutoScrollRef.current = true;
    setShowScrollToBottom(false);
    onSend(text, metadata);
  }, [onSend]);

  // Memoize message grouping so contiguous thinking steps and tool calls form one collapsible block
  const groupedMessages = useMemo(() => {
    return messages.reduce((acc, msg) => {
      if (msg.isStatus || msg.isStep) {
        if (acc.length > 0 && acc[acc.length - 1].isActivityGroup) {
          acc[acc.length - 1].items.push(msg);
        } else {
          acc.push({ id: `group-${msg.id}`, isActivityGroup: true, items: [msg] });
        }
      } else {
        acc.push(msg);
      }
      return acc;
    }, []);
  }, [messages]);

  if (collapsed) {
    return (
      <aside className="sidebar agent-chat-sidebar sidebar-collapsed" style={{ width: 44 }}>
        <button
          className="sidebar-collapse-btn sidebar-expand-btn-right"
          onClick={onToggleCollapse}
          title="Expand chat"
        >
          <PanelRightOpen size={16} />
        </button>
      </aside>
    );
  }

  return (
  <aside className="sidebar agent-chat-sidebar" style={{ width: 'var(--right-sidebar-width)' }}>
    <div className="sidebar-header">
      <h2>Agent Chat</h2>
      <button
        className="sidebar-collapse-btn sidebar-collapse-btn-right"
        onClick={onToggleCollapse}
        title="Collapse chat"
      >
        <PanelRightClose size={16} />
      </button>
    </div>

    {!hasSession ? (
      <div style={{
        flex: 1,
        display: 'flex',
        flexDirection: 'column',
        alignItems: 'center',
        justifyContent: 'center',
        gap: '14px',
        padding: '2rem',
        opacity: 0.75,
        textAlign: 'center'
      }}>
        <MessageSquare size={40} strokeWidth={1.2} />
        <span style={{ fontSize: '16px', fontWeight: 600 }}>No session selected</span>
        <span style={{ fontSize: '14px', color: 'var(--text-secondary)' }}>
          Create a new session from the sidebar to start chatting
        </span>
      </div>
    ) : (
      <>
        <div className="messages-container">
          <div className="messages" ref={messagesContainerRef} onScroll={handleMessagesScroll}>
            <AnimatePresence initial={false}>
              {groupedMessages.map(msg => (
                msg.isActivityGroup ? (
                  <ToolAccordion key={msg.id} items={msg.items} />
                ) : (
                  <ChatMessage key={msg.id} sender={msg.sender === 'agent' ? 'bot' : msg.sender} text={msg.text} isError={msg.isError} />
                )
              ))}
              {isLoading && (
                <motion.div
                  key="loading"
                  initial={{ opacity: 0, y: 10 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0 }}
                  className="message-wrapper bot"
                >
                  <div className="message-bubble bot loading"><div className="pulse">...</div></div>
                </motion.div>
              )}
            </AnimatePresence>
          </div>
          <AnimatePresence>
            {showScrollToBottom && (
              <motion.button
                key="scroll-to-bottom"
                type="button"
                className="scroll-to-bottom-btn"
                onClick={handleScrollToBottom}
                title="Scroll to bottom"
                aria-label="Scroll to bottom"
                initial={{ opacity: 0, y: 8, scale: 0.9 }}
                animate={{ opacity: 1, y: 0, scale: 1 }}
                exit={{ opacity: 0, y: 8, scale: 0.9 }}
                transition={{ duration: 0.15 }}
              >
                <ArrowDown size={16} />
              </motion.button>
            )}
          </AnimatePresence>
        </div>
        <AnimatePresence>
          {isConnecting && (
            <motion.div
              key="connecting-banner"
              initial={{ opacity: 0, y: 6 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: 6 }}
              transition={{ duration: 0.2 }}
              className="connecting-banner"
            >
              <span className="connecting-dots">
                <span /><span /><span />
              </span>
              Connecting…
            </motion.div>
          )}
        </AnimatePresence>
        <div className="input-area">
            <ChatInput
              ref={chatInputRef}
              onSend={handleSend}
              onAbort={onAbort}
              isLoading={isLoading}
              isConnecting={isConnecting}
            />
        </div>
      </>
    )}
  </aside>
);
});
