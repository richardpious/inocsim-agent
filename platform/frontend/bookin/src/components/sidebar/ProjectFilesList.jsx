import React, { useEffect, useState } from 'react'
import { Folder, FileText, ChevronRight, ChevronDown } from 'lucide-react'
import { fetchFiles } from '../../utils/fileUtils'
import { ProjectSearch } from '../search/ProjectSearch'
import { BranchSwitcher } from './BranchSwitcher'
import './ProjectFilesList.css'

const FileNode = React.memo(({ name, path, isDir, onFileClick, activeFile, depth = 0 }) => {
  const [isOpen, setIsOpen] = useState(false)
  const [children, setChildren] = useState([])
  const isActive = path === activeFile

  const handleClick = async (e) => {
    e.stopPropagation();
    if (isDir) {
      if (!isOpen) {
        try {
          const fetchedFiles = await fetchFiles(path)
          setChildren(fetchedFiles)
        } catch (err) {
          console.error(err)
        }
      }
      setIsOpen(!isOpen)
    } else {
      onFileClick(path)
    }
  }

  const itemHeight = 28;
  const stickyTop = 88 + (depth * itemHeight);

  return (
    <div style={{ marginBottom: '2px' }}>
      <div
        className={`file-item ${isActive ? 'active' : ''}`}
        onClick={handleClick}
        onMouseOver={(e) => {
          if (!isActive) e.currentTarget.style.backgroundColor = '#2a2a2a';
        }}
        onMouseOut={(e) => {
          if (!isActive) e.currentTarget.style.backgroundColor = 'var(--bg-sidebar)';
        }}
        style={{
          display: 'flex',
          alignItems: 'center',
          gap: '4px',
          padding: '4px 8px',
          height: `${itemHeight}px`,
          boxSizing: 'border-box',
          borderRadius: '4px',
          cursor: 'pointer',
          backgroundColor: isActive ? '#323232' : 'var(--bg-sidebar)',
          color: isActive ? '#ffffff' : 'inherit',
          transition: 'background-color 0.2s',
          position: isDir ? 'sticky' : 'static',
          top: isDir ? `${stickyTop}px` : 'auto',
          zIndex: isDir ? 14 - depth : 'auto',
        }}
          >
        {isDir && (isOpen ? <ChevronDown size={16} /> : <ChevronRight size={16} />)}
        {!isDir && <div style={{width: 16}} />}
        {isDir ? <Folder size={16} /> : <FileText size={16} />}
        <span>{name}</span>
      </div>
      {isOpen && isDir && (
        <div style={{ marginLeft: '16px' }}>
          {children.map((child) => (
            <FileNode key={child.path} {...child} onFileClick={onFileClick} activeFile={activeFile} depth={depth + 1} />
        ))}
      </div>
      )}
    </div>
  )
})

export const ProjectFilesList = React.memo(({
  onFileClick,
  activeFile,
  currentSession,
  username,
  token,
  gitStatus,
  gitRevision = 0,
  isAgentBusy,
  onGitStatusUpdate,
  onBeforeCheckout,
  onBranchSwitched,
  onSearch,
  onError,
  onToast,
}) => {
  const [files, setFiles] = useState([])

  useEffect(() => {
    const fetchAllowedFolders = async () => {
      try {
        if (username) {
          setFiles([{
            name: 'booksim',
            path: `logs/${username}/booksim`,
            isDir: true,
            modifiedAt: null
          }]);
        } else {
          setFiles([{
            name: 'booksim',
            path: 'booksim',
            isDir: true,
            modifiedAt: null
          }]);
        }
      } catch (err) {
        console.error(err);
      }
    };
    fetchAllowedFolders();
  }, [username])
  return (
    <>
      <div className="project-section" style={{
        marginTop: '0',
        position: 'sticky',
        top: '48px',
        backgroundColor: 'var(--bg-sidebar)',
        zIndex: 15,
        padding: '0.5rem 8px',
        height: '40px',
        boxSizing: 'border-box',
        display: 'flex',
        alignItems: 'center',
        gap: '8px',
        boxShadow: '0 2px 0 0 var(--bg-sidebar)'
      }}>
        <h3 style={{ margin: 0 }}>Booksim Files</h3>
        <BranchSwitcher
          token={token}
          username={username}
          currentSession={currentSession}
          gitStatus={gitStatus}
          isAgentBusy={isAgentBusy}
          onGitStatusUpdate={onGitStatusUpdate}
          onBeforeCheckout={onBeforeCheckout}
          onBranchSwitched={onBranchSwitched}
          onToast={onToast}
        />
      </div>
      <div style={{ padding: '0 8px 8px 8px', borderBottom: '1px solid var(--border-light)' }}>
        <ProjectSearch token={token} onSearch={onSearch} onError={onError} />
      </div>
      <div className="files-list">
      {files.map((file) => (
        <FileNode key={`${file.path}:${gitRevision}`} {...file} onFileClick={onFileClick} activeFile={activeFile} />
      ))}
      </div>
    </>
  )
})

