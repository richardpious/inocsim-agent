import React, { useMemo } from 'react';
import { motion, AnimatePresence } from 'framer-motion';
import { MessageSquare, PanelRightClose, PanelRightOpen } from 'lucide-react';
import { ChatMessage } from './ChatMessage';
import { ChatInput } from './ChatInput';
import ToolAccordion from './ToolAccordion';
import './ChatSidebar.css';
export const ChatSidebar = React.memo(({ width, messages, isLoading, isConnecting, onSend, onAbort, messagesEndRef, sessionId, chatInputRef, collapsed, onToggleCollapse }) => {
  const hasSession = sessionId !== null && sessionId !== undefined;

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
        <div className="messages">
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
            <div ref={messagesEndRef} />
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
              onSend={onSend}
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
