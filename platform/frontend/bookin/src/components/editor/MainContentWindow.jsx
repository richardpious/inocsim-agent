import { useState, useRef, Suspense, lazy } from 'react';
import { MainContentHome } from './MainContentHome';
import { X, List, Play } from 'lucide-react';

const CodeEditor = lazy(() => import('./CodeEditor'));
const LogsViewer = lazy(() => import('../logs/LogsViewer'));
const ConfigParametersModal = lazy(() => import('../modals/ConfigParametersModal'));
const NetworkVisualizer = lazy(() => import('../network/NetworkVisualizer'));
const WaveformViewer = lazy(() => import('../waveform/WaveformViewer'));
const SimulationRunner = lazy(() => import('../simulation/SimulationRunner').then(m => ({ default: m.SimulationRunner })));

const getTabLabel = (path) => {
  if (path.startsWith('simulation-runner:')) return 'Simulation Runner';
  if (path.startsWith('logs-viewer:')) {
    const parts = path.slice('logs-viewer:'.length).split('/').filter(Boolean);
    const sessionName = parts.length > 0 ? parts[parts.length - 1] : '';
    return sessionName ? `Logs - ${sessionName}` : 'Logs';
  }
  if (path.startsWith('waveform:')) {
    const parts = path.slice('waveform:'.length).split('/').filter(Boolean);
    const runName = parts.length >= 2 ? parts[parts.length - 2] : (parts[0] || '');
    return runName ? `Waveform - ${runName}` : 'Waveform';
  }
  if (path.endsWith('.vcd') || path.endsWith('.vcd.gz')) {
    const parts = path.split('/').filter(Boolean);
    const runName = parts.length >= 2 ? parts[parts.length - 2] : (parts[0] || '');
    return runName ? `NocView - ${runName}` : 'NocView';
  }
  if (path.startsWith('docs/')) return 'Docs';
  return path.split('/').pop();
};

export const MainContentWindow = ({ openFiles, activeFile, activeLine, fileContents, dirtyFiles, isLoading, onTabClick, onCloseTab, onReorderTabs, onUpdateFile, onEditContent, onFileClick, onSendMessage, onAddMessage, onToast, leftCollapsed, onToggleLeftSidebar, forceCollapseBoth, forceExpandBoth, sessions, sessionId, editorGetterRef, editorLineGetterRef, logsUpdate, logsExpandRequest, traceNavRequest }) => {
  const [isModalOpen, setIsModalOpen] = useState(false);
  const [vizStates, setVizStates] = useState({});
  const [waveStates, setWaveStates] = useState({});
  const [draggedTab, setDraggedTab] = useState(null);
  const [dropIndicator, setDropIndicator] = useState(null);
  const getEditorValueRef = useRef(null);

  const clearDragState = () => {
    setDraggedTab(null);
    setDropIndicator(null);
  };

  const handleTabDragStart = (e, path) => {
    setDraggedTab(path);
    e.dataTransfer.effectAllowed = 'move';
    e.dataTransfer.setData('text/plain', path);
  };

  const handleTabDragOver = (e, path, index) => {
    if (!draggedTab) return;
    e.preventDefault();
    e.stopPropagation();
    e.dataTransfer.dropEffect = 'move';
    if (draggedTab === path) {
      setDropIndicator(null);
      return;
    }
    const rect = e.currentTarget.getBoundingClientRect();
    const position = e.clientX - rect.left < rect.width / 2 ? 'left' : 'right';
    const targetIndex = position === 'left' ? index : index + 1;
    const fromIdx = openFiles.indexOf(draggedTab);
    const insertIdx = fromIdx < targetIndex ? targetIndex - 1 : targetIndex;
    if (fromIdx === -1 || insertIdx === fromIdx) {
      setDropIndicator(null);
      return;
    }
    setDropIndicator(prev =>
      prev?.path === path && prev?.position === position ? prev : { path, position, targetIndex }
    );
  };

  const handleTabBarDragOver = (e) => {
    if (!draggedTab) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = 'move';
    const lastPath = openFiles[openFiles.length - 1];
    if (lastPath && lastPath !== draggedTab) {
      setDropIndicator(prev =>
        prev?.path === lastPath && prev?.position === 'right' && prev?.targetIndex === openFiles.length
          ? prev
          : { path: lastPath, position: 'right', targetIndex: openFiles.length }
      );
    } else {
      setDropIndicator(null);
    }
  };

  const handleTabDrop = (e) => {
    if (!draggedTab) return;
    e.preventDefault();
    if (dropIndicator && onReorderTabs) {
      onReorderTabs(draggedTab, dropIndicator.targetIndex);
    }
    clearDragState();
  };

  if (openFiles.length === 0) {
    return (
      <main className="main-content" style={{ height: '100%', width: '100%' }}>
        <MainContentHome />
      </main>
    );
  }

  return (
    <main className="main-content" style={{ height: '100%', width: '100%', display: 'flex', flexDirection: 'column' }}>
      <div
        onDragOver={handleTabBarDragOver}
        onDragLeave={(e) => {
          if (!e.currentTarget.contains(e.relatedTarget)) {
            setDropIndicator(null);
          }
        }}
        onDrop={handleTabDrop}
        style={{ display: 'flex', background: 'var(--bg-sidebar)', borderBottom: '1px solid var(--border-light)', overflowX: 'auto', flexShrink: 0 }}
      >
        {openFiles.map((path, index) => {
          const isDirty = !!dirtyFiles?.[path];
          const isDragging = draggedTab === path;
          const indicatorShadow = dropIndicator?.path === path
            ? (dropIndicator.position === 'left'
              ? 'inset 2px 0 0 rgba(255, 255, 255, 0.75)'
              : 'inset -2px 0 0 rgba(255, 255, 255, 0.75)')
            : 'none';
          return (
            <div
              key={path}
              draggable
              onDragStart={(e) => handleTabDragStart(e, path)}
              onDragOver={(e) => handleTabDragOver(e, path, index)}
              onDrop={handleTabDrop}
              onDragEnd={clearDragState}
              onClick={() => onTabClick(path)}
              onAuxClick={(e) => {
                if (e.button === 1) {
                  onCloseTab(e, path);
                }
              }}
              style={{
                padding: '8px 12px',
                cursor: 'pointer',
                background: activeFile === path ? 'var(--bg-main)' : 'transparent',
                borderRight: '1px solid var(--border-light)',
                display: 'flex',
                alignItems: 'center',
                gap: '8px',
                fontSize: '13px',
                color: activeFile === path ? 'white' : 'var(--text-secondary)',
                flexShrink: 0,
                whiteSpace: 'nowrap',
                userSelect: 'none',
                opacity: isDragging ? 0.45 : 1,
                boxShadow: indicatorShadow
              }}
            >
              {isDirty && <span style={{ color: '#ffcc00', fontSize: '10px' }}>●</span>}
              {getTabLabel(path)}
              <X size={14} onClick={(e) => onCloseTab(e, path)} style={{ cursor: 'pointer', opacity: 0.6 }} />
            </div>
          )
        })}
      </div>
      <div style={{ flex: 1, position: 'relative', overflowY: 'hidden' }}>
        <Suspense fallback={<div style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', height: '100%', color: 'var(--text-secondary)' }}>Loading...</div>}>
        {activeFile && activeFile.startsWith('waveform:') && (
          <div style={{ height: '100%' }}>
            <WaveformViewer
              filePath={activeFile.slice('waveform:'.length)}
              initialState={waveStates[activeFile]}
              onStateChange={(state) => setWaveStates(prev => ({ ...prev, [activeFile]: state }))}
              navRequest={traceNavRequest?.tab === activeFile ? traceNavRequest : null}
            />
          </div>
        )}

        {activeFile && !activeFile.startsWith('waveform:') && (activeFile.endsWith('.vcd') || activeFile.endsWith('.vcd.gz')) && (
          <div style={{ height: '100%' }}>
            <NetworkVisualizer 
              filePath={activeFile} 
              leftCollapsed={leftCollapsed} 
              onToggleLeftSidebar={onToggleLeftSidebar} 
              initialState={vizStates[activeFile]}
              onStateChange={(state) => setVizStates(prev => ({...prev, [activeFile]: state}))}
              navRequest={traceNavRequest?.tab === activeFile ? traceNavRequest : null}
            />
          </div>
        )}

        {activeFile && !activeFile.startsWith('waveform:') && !activeFile.endsWith('.vcd') && !activeFile.endsWith('.vcd.gz') ? (
          activeFile.startsWith('simulation-runner:') ? (
            <SimulationRunner sessions={sessions} sessionId={sessionId} onToast={onToast} forceCollapseBoth={forceCollapseBoth} forceExpandBoth={forceExpandBoth} />
          ) : activeFile.startsWith('logs-viewer:') ? (
            <LogsViewer session={activeFile.split(':')[1]} onFileClick={onFileClick} logsUpdate={logsUpdate} expandRequest={logsExpandRequest} />
          ) : (
            <CodeEditor
              filePath={activeFile}
              activeLine={activeLine}
              content={fileContents[activeFile]}
              onFileClick={onFileClick}
              onToast={onToast}
              onEditContent={onEditContent}
              onUpdateFile={onUpdateFile}
              onEditorReady={(getter) => {
                getEditorValueRef.current = getter;
                if (editorGetterRef) editorGetterRef.current = getter;
              }}
              editorLineGetterRef={editorLineGetterRef}
            />
          )
        ) : null}
        </Suspense>
        {activeFile && !activeFile.toLowerCase().endsWith('.md') && activeFile.endsWith('.cfg') && (
          <div style={{
            position: 'absolute',
            bottom: '24px',
            right: '24px',
            zIndex: 50,
            display: 'flex',
            gap: '8px'
          }}>
            <button
              onClick={() => {
                if (isLoading) return;
                onSendMessage(`proceed with the simulation and give me the results(this includes the statistics, such as latency, injection rate, stalls, etc.). you have my approval.`, { silent: true });
                onAddMessage('Starting simulation...');
              }}
              disabled={isLoading}
              style={{
                padding: '8px 16px',
                background: isLoading ? '#3a3a3a' : '#4b4b4bff',
                color: 'white',
                border: 'none',
                borderRadius: '4px',
                cursor: isLoading ? 'not-allowed' : 'pointer',
                display: 'flex',
                alignItems: 'center',
                gap: '8px',
                opacity: isLoading ? 0.5 : 1,
                boxShadow: '0 4px 6px -1px rgba(0, 0, 0, 0.1), 0 2px 4px -1px rgba(0, 0, 0, 0.06)'
              }}
            >
              <Play size={16} />
              {isLoading ? 'Agent Busy...' : 'Run Simulation'}
            </button>
            <button
              onClick={() => setIsModalOpen(true)}
              style={{
                padding: '8px 16px',
                background: '#4b4b4bff',
                color: 'white',
                border: 'none',
                borderRadius: '4px',
                cursor: 'pointer',
                display: 'flex',
                alignItems: 'center',
                gap: '8px',
                boxShadow: '0 4px 6px -1px rgba(0, 0, 0, 0.1), 0 2px 4px -1px rgba(0, 0, 0, 0.06)'
              }}
            >
              <List size={16} />
              View All Parameters
            </button>
          </div>
        )}
      </div>
      <Suspense fallback={null}>
      <ConfigParametersModal
        isOpen={isModalOpen}
        onClose={() => setIsModalOpen(false)}
        onAddParameter={(param) => {
          const currentContent = getEditorValueRef.current ? getEditorValueRef.current() : (fileContents[activeFile] || '');
          const newLine = `${param.name} = ${param.defaultValue || '""'};`;
          // Match an existing line for this parameter (handles optional spaces around '=')
          const regex = new RegExp(`^${param.name}\\s*=.*$`, 'm');
          let newContent;
          if (regex.test(currentContent)) {
            // Replace the existing line in-place
            newContent = currentContent.replace(regex, newLine);
          } else {
            // Parameter not present — append it
            newContent = currentContent + (currentContent && !currentContent.endsWith('\n') ? '\n' : '') + newLine + '\n';
          }
          onUpdateFile(activeFile, newContent);
        }}
      />
      </Suspense>
    </main>
  );
};