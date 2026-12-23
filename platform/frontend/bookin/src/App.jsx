import { useState, useEffect, useCallback, useRef, Suspense, lazy } from 'react'
import { Header } from './components/header/Header'
import { Resizer } from './components/shared/Resizer'
import { ChatSidebar } from './components/chat/ChatSidebar'
import { LeftSidebar } from './components/sidebar/LeftSidebar'
import { MainContentWindow } from './components/editor/MainContentWindow'
import { AuthScreen } from './components/auth/AuthScreen'
import { AUTH_EXPIRED_EVENT, SESSION_EXPIRED_MESSAGE, authFetch, clearAuthStorage, getTokenExpiryMs, isTokenExpired } from './utils/authUtils'
const SearchResultsPanel = lazy(() => import('./components/search/SearchResultsPanel'))
import { useResizer } from './hooks/useResizer'
import { useFileManagement } from './hooks/useFileManagement'
import { useChatManagement } from './hooks/useChatManagement'
import { useSessionManagement } from './hooks/useSessionManagement'
import { useAgentSettings } from './hooks/useAgentSettings'
import './App.css'

function readInitialAuthState() {
  const storedToken = localStorage.getItem('authToken');
  if (!storedToken) {
    return { token: null, username: null, authError: '' };
  }
  if (isTokenExpired(storedToken)) {
    clearAuthStorage();
    return { token: null, username: null, authError: SESSION_EXPIRED_MESSAGE };
  }
  return {
    token: storedToken,
    username: localStorage.getItem('username'),
    authError: '',
  };
}

function App() {
  const [{ token, username, authError }, setAuthState] = useState(readInitialAuthState);

  const handleLogin = (newToken, newUsername) => {
    localStorage.setItem('authToken', newToken);
    localStorage.setItem('username', newUsername);
    setAuthState({ token: newToken, username: newUsername, authError: '' });
  };

  const { sessions, sessionsLoaded, setSessions, sessionId, setSessionId, deleteSession, createSession } = useSessionManagement(token);

  useEffect(() => {
    if (sessionId && sessions?.length > 0) {
      const currentSession = sessions.find(s => s.id === sessionId);
      if (currentSession) {
        document.title = `INoCSim - ${currentSession.title || currentSession.id}`;
      } else {
        document.title = 'INoCSim';
      }
    } else {
      document.title = 'INoCSim';
    }
  }, [sessionId, sessions]);

  const [searchResults, setSearchResults] = useState(null)
  const [searchQuery, setSearchQuery] = useState('')
  const [activeLine, setActiveLine] = useState(null)
  const [toasts, setToasts] = useState([]);
  const [gitStatus, setGitStatus] = useState(null);
  const [gitRevision, setGitRevision] = useState(0);
  const [logsUpdate, setLogsUpdate] = useState({ revision: 0, path: '' });
  const [logsExpandRequest, setLogsExpandRequest] = useState(null);
  const [traceNavRequest, setTraceNavRequest] = useState(null);
  const editorGetterRef = useRef(null);
  const editorLineGetterRef = useRef(null);

  const showToast = useCallback((message, type = 'success') => {
    const id = Date.now() + Math.random();
    setToasts((prev) => [...prev, { id, message, type }]);
    setTimeout(() => {
      setToasts((prev) => prev.filter(t => t.id !== id));
    }, 4000);
  }, []);

  const { leftWidth, rightWidth, isResizingLeft, isResizingRight, startResizing, leftCollapsed, rightCollapsed, toggleLeftCollapsed, collapseLeft, toggleRightCollapsed, forceCollapseBoth, forceExpandBoth } = useResizer();
  const { openFiles, activeFile, fileContents, dirtyFiles, hasUnreadLogs, clearUnreadLogs, handleFileClick, handleOpenFilePreview, openLogsTab, handleSilentFileUpdate, handleCloseFile, handleReorderFiles, handleUpdateFileContent, handleEditContent, reloadBooksimOpenFiles, setActiveFile, clearFilesState } = useFileManagement();

  const prevOpenFilesRef = useRef(openFiles);
  useEffect(() => {
    const prevOpenFiles = prevOpenFilesRef.current;
    prevOpenFilesRef.current = openFiles;
    const hasNewVizOrWaveform = openFiles.some(
      (path) => !prevOpenFiles.includes(path) && (path.startsWith('waveform:') || path.endsWith('.vcd') || path.endsWith('.vcd.gz'))
    );
    if (hasNewVizOrWaveform) {
      collapseLeft();
    }
  }, [openFiles, collapseLeft]);

  const handleLogout = useCallback((reason) => {
    clearAuthStorage();
    clearFilesState();
    setSearchResults(null);
    setSearchQuery('');
    setActiveLine(null);
    setAuthState({
      token: null,
      username: null,
      authError: typeof reason === 'string' ? reason : '',
    });
  }, [clearFilesState]);

  useEffect(() => {
    const onAuthExpired = (e) => {
      handleLogout(e.detail?.reason || SESSION_EXPIRED_MESSAGE);
    };
    window.addEventListener(AUTH_EXPIRED_EVENT, onAuthExpired);
    return () => window.removeEventListener(AUTH_EXPIRED_EVENT, onAuthExpired);
  }, [handleLogout]);

  useEffect(() => {
    if (!token) return;

    const MAX_TIMEOUT_MS = 2147483647;
    let expiryTimer = null;

    const checkExpiry = () => {
      if (isTokenExpired(token)) {
        handleLogout(SESSION_EXPIRED_MESSAGE);
        return true;
      }
      return false;
    };

    const scheduleExpiryTimer = () => {
      clearTimeout(expiryTimer);
      if (checkExpiry()) return;
      const expMs = getTokenExpiryMs(token);
      if (!expMs) return;
      const remaining = expMs - Date.now();
      if (remaining > MAX_TIMEOUT_MS) {
        expiryTimer = setTimeout(scheduleExpiryTimer, MAX_TIMEOUT_MS);
      } else {
        expiryTimer = setTimeout(checkExpiry, Math.max(0, remaining));
      }
    };

    const handleWakeCheck = () => {
      if (document.visibilityState === 'visible') {
        checkExpiry();
      }
    };

    scheduleExpiryTimer();
    document.addEventListener('visibilitychange', handleWakeCheck);
    window.addEventListener('focus', checkExpiry);

    return () => {
      clearTimeout(expiryTimer);
      document.removeEventListener('visibilitychange', handleWakeCheck);
      window.removeEventListener('focus', checkExpiry);
    };
  }, [token, handleLogout]);

  // Ref to the chat input textarea, used for global auto-focus
  const chatInputRef = useRef(null);

  // Auto-focus chat input on keypress when no text input is active (ChatGPT-style)
  useEffect(() => {
    const handleGlobalKeydown = (e) => {
      // Ignore modifier-only keys & shortcuts
      if (e.ctrlKey || e.metaKey || e.altKey) return;
      // Ignore non-printable keys (arrows, Escape, F-keys, Tab, etc.)
      if (e.key.length !== 1) return;

      // If focus is already inside an interactive text element, bail out
      const active = document.activeElement;
      const tag = active?.tagName;
      if (
        tag === 'INPUT' ||
        tag === 'TEXTAREA' ||
        active?.isContentEditable ||
        active?.closest('.monaco-editor')
      ) {
        return;
      }

      // Focus the chat textarea and let the keystroke flow through
      chatInputRef.current?.focus();
    };

    document.addEventListener('keydown', handleGlobalKeydown);
    return () => document.removeEventListener('keydown', handleGlobalKeydown);
  }, []);

  useEffect(() => {
    const handleAppToast = (e) => {
      showToast(e.detail.message, e.detail.type);
    };
    window.addEventListener('app-toast', handleAppToast);
    return () => window.removeEventListener('app-toast', handleAppToast);
  }, [showToast]);
  const handleGitStatusChanged = useCallback((status) => {
    if (!status) return;
    setGitStatus((prev) => {
      if (prev && prev.current_branch !== status.current_branch) {
        setGitRevision((r) => r + 1);
      }
      return status;
    });
  }, []);

  const handleBeforeBranchCheckout = useCallback(async () => {
    if (!username) return;
    const prefix = `logs/${username}/booksim/`;
    const dirtyBooksimTabs = Object.entries(dirtyFiles)
      .filter(([path, isDirty]) => isDirty && path.startsWith(prefix))
      .map(([path]) => path);

    for (const path of dirtyBooksimTabs) {
      if (path === activeFile && editorGetterRef.current) {
        await handleUpdateFileContent(path, editorGetterRef.current());
      } else {
        throw new Error('Please save all modified BookSim tabs before switching branches');
      }
    }
  }, [username, dirtyFiles, activeFile, handleUpdateFileContent]);

  const handleBranchSwitched = useCallback(async () => {
    setGitRevision((r) => r + 1);
    if (username) {
      await reloadBooksimOpenFiles(username);
    }
  }, [username, reloadBooksimOpenFiles]);

  const getUiContext = useCallback(() => ({
    active_file: activeFile || null,
    open_files: openFiles.slice(0, 15),
    dirty_files: Object.entries(dirtyFiles)
      .filter(([, isDirty]) => isDirty)
      .map(([path]) => path)
      .slice(0, 15),
    git_branch: gitStatus?.current_branch || null,
    active_line: editorLineGetterRef.current?.() || activeLine || null,
  }), [activeFile, openFiles, dirtyFiles, gitStatus, activeLine]);

  const handleLogsChanged = useCallback((rawPath) => {
    setLogsUpdate((prev) => ({
      revision: prev.revision + 1,
      path: typeof rawPath === 'string' ? rawPath : '',
    }));
  }, []);

  const handleOpenLogs = useCallback((payload) => {
    const tab = payload?.tab;
    if (tab) {
      openLogsTab(tab);
    }
    const folderName = payload?.run_folder;
    if (folderName) {
      setLogsExpandRequest({ folderName, nonce: Date.now() + Math.random() });
    }
  }, [openLogsTab]);

  const handleTraceNavigate = useCallback((payload) => {
    if (!payload?.tab) return;
    handleOpenFilePreview(payload.tab);
    setTraceNavRequest({ ...payload, nonce: Date.now() + Math.random() });
  }, [handleOpenFilePreview]);

  const { messages, isLoading, isConnecting, handleSend, handleAbort, setMessages } = useChatManagement(
    sessionId,
    handleOpenFilePreview,
    handleSilentFileUpdate,
    token,
    handleGitStatusChanged,
    getUiContext,
    handleLogsChanged,
    handleOpenLogs,
    handleTraceNavigate
  );

  const { handleModelChange, handleThinkingLevelChange } = useAgentSettings(token, username, sessionId);

  const handleDeleteSession = useCallback(async (session, shouldReopen = false) => {
    await deleteSession(session, shouldReopen, () => {
      setMessages([{ id: 1, sender: 'bot', text: 'Session reset successfully. How can I help you?' }]);
    });
  }, [deleteSession, setMessages]);

  const handleSearch = useCallback((results, query) => {
    setSearchResults(results);
    setSearchQuery(query);
  }, []);

  const handleOpenFileFromSearch = useCallback(async (filePath, lineNumber) => {
    // Wait for the file to be opened and the actual path to be resolved
    await handleFileClick(filePath);
    setActiveLine(lineNumber);
  }, [handleFileClick]);

  if (!token) {
    return <AuthScreen onLogin={handleLogin} initialError={authError} />;
  }

  return (
    <div className="app-container">
      <Header
        onModelChange={handleModelChange}
        onThinkingLevelChange={handleThinkingLevelChange}
        sessionId={sessionId}
        onSearch={handleSearch}
        username={username}
        onLogout={handleLogout}
        token={token}
        onOpenSimulationRunner={() => handleFileClick('simulation-runner:')}
        onToast={showToast}
      />
      {searchResults !== null && (
        <Suspense fallback={null}>
        <SearchResultsPanel
          results={searchResults}
          query={searchQuery}
          onOpenFile={handleOpenFileFromSearch}
          onClose={() => setSearchResults(null)}
        />
        </Suspense>
      )}
      <div className="main-layout">
        <LeftSidebar
            width={leftWidth}
            onFileClick={handleFileClick}
            activeFile={activeFile}
            sessions={sessions}
            sessionsLoaded={sessionsLoaded}
            setSessions={setSessions}
            currentSession={sessionId}
            onSelectSession={setSessionId}
            onResetSession={handleDeleteSession}
            username={username}
            token={token}
            gitStatus={gitStatus}
            gitRevision={gitRevision}
            isAgentBusy={isLoading}
            onGitStatusUpdate={setGitStatus}
            onBeforeCheckout={handleBeforeBranchCheckout}
            onBranchSwitched={handleBranchSwitched}
            hasUnreadLogs={hasUnreadLogs}
            onClearUnreadLogs={clearUnreadLogs}
            createSession={createSession}
            collapsed={leftCollapsed}
            onToggleCollapse={toggleLeftCollapsed}
            onSearch={handleSearch}
            onError={(msg) => showToast(msg, 'error')}
            onToast={showToast}
        />
        {!leftCollapsed && <Resizer onMouseDown={() => startResizing(isResizingLeft)} />}
        
        <div className="main-content-window-wrapper">
        <MainContentWindow
          openFiles={openFiles}
          activeFile={activeFile}
          activeLine={activeLine}
          fileContents={fileContents}
          dirtyFiles={dirtyFiles}
          isLoading={isLoading}
          onTabClick={(path) => { setActiveFile(path); setActiveLine(null); }}
          onCloseTab={handleCloseFile}
          onReorderTabs={handleReorderFiles}
          onUpdateFile={handleUpdateFileContent}
          onEditContent={handleEditContent}
          onFileClick={handleFileClick}
          onSendMessage={handleSend}
          onToast={showToast}
          leftCollapsed={leftCollapsed}
          onToggleLeftSidebar={toggleLeftCollapsed}
          forceCollapseBoth={forceCollapseBoth}
          forceExpandBoth={forceExpandBoth}
          sessions={sessions}
          sessionId={sessionId}
          editorGetterRef={editorGetterRef}
          editorLineGetterRef={editorLineGetterRef}
          logsUpdate={logsUpdate}
          logsExpandRequest={logsExpandRequest}
          traceNavRequest={traceNavRequest}
          onAddMessage={(msg) => {
            // Update sender to 'agent' to match CSS and DB conventions
            setMessages((prev) => [...prev, { id: Date.now(), sender: 'agent', text: msg, isStatus: true, isComplete: true }]);
            // Persist as 'agent'
            authFetch('/log-message', {
              method: 'POST',
              headers: { 
                'Content-Type': 'application/json',
                'Authorization': `Bearer ${token}`
              },
              body: JSON.stringify({ sessionId, sender: 'agent', text: msg })
            }).catch(console.error);
          }}
        />
    </div>

        {!rightCollapsed && <Resizer onMouseDown={() => startResizing(isResizingRight)} />}

        <ChatSidebar
          width={rightWidth}
          messages={messages}
          isLoading={isLoading}
          isConnecting={isConnecting}
          onSend={handleSend}
          onAbort={handleAbort}
          sessionId={sessionId}
          chatInputRef={chatInputRef}
          collapsed={rightCollapsed}
          onToggleCollapse={toggleRightCollapsed}
        />
        {toasts.length > 0 && (
          <div className="toast-container">
            {toasts.map(t => (
              <div key={t.id} className={`toast ${t.type === 'error' ? 'toast-error' : ''}`}>
                {t.message}
              </div>
            ))}
          </div>
        )}
    </div>
    </div>
  )
}

export default App

