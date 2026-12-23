import { useState, useRef, useEffect, useCallback } from 'react';
import { readFileContent, updateFileContent } from '../utils/fileUtils';

const fastHash = (str) => {
  if (!str) return 0;
  let hash = 5381;
  for (let i = 0; i < str.length; i++) {
    hash = ((hash << 5) + hash) + str.charCodeAt(i);
  }
  return hash;
};

export const useFileManagement = () => {
  const [openFiles, setOpenFiles] = useState(() => {
    try {
      const saved = localStorage.getItem('openFiles');
      return saved ? JSON.parse(saved) : [];
    } catch { return []; }
  });
  const [activeFile, setActiveFile] = useState(() => {
    return localStorage.getItem('activeFile') || null;
  });
  const [fileContents, setFileContents] = useState({});
  const [dirtyFiles, setDirtyFiles] = useState({}); // Track dirty state without storing full strings twice
  const savedHashesRef = useRef({});
  const [hasUnreadLogs, setHasUnreadLogs] = useState(false);

  const activeFileRef = useRef(activeFile);
  const openFilesRef = useRef(openFiles);
  useEffect(() => {
    activeFileRef.current = activeFile;
    openFilesRef.current = openFiles;
  }, [activeFile, openFiles]);

  // Persist openFiles and activeFile to localStorage
  useEffect(() => {
    if (openFiles.length > 0) {
      localStorage.setItem('openFiles', JSON.stringify(openFiles));
    } else {
      localStorage.removeItem('openFiles');
    }
  }, [openFiles]);

  useEffect(() => {
    if (activeFile) {
      localStorage.setItem('activeFile', activeFile);
    } else {
      localStorage.removeItem('activeFile');
    }
  }, [activeFile]);

  // On mount, re-fetch contents for any restored open files
  useEffect(() => {
    const restoreFileContents = async () => {
      const filesToRestore = openFiles.filter(
        path => !path.startsWith('logs-viewer:') && !path.startsWith('simulation-runner:') && !path.startsWith('waveform:') && !(path.endsWith('.vcd') || path.endsWith('.vcd.gz'))
      );
      if (filesToRestore.length === 0) return;

      const results = await Promise.allSettled(
        filesToRestore.map(path => readFileContent(path))
      );

      const newContents = {};
      const newDirty = {};
      results.forEach((result) => {
        if (result.status === 'fulfilled') {
          const { content, resolvedPath } = result.value;
          newContents[resolvedPath] = content;
          savedHashesRef.current[resolvedPath] = fastHash(content);
          newDirty[resolvedPath] = false;
        }
      });

      setFileContents(prev => ({ ...prev, ...newContents }));
      setDirtyFiles(prev => ({ ...prev, ...newDirty }));
    };

    restoreFileContents();
    // Only run on mount
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const clearUnreadLogs = useCallback(() => {
    setHasUnreadLogs(false);
  }, []);

  const clearFilesState = useCallback(() => {
    setOpenFiles([]);
    setActiveFile(null);
    setFileContents({});
    setDirtyFiles({});
    savedHashesRef.current = {};
    setHasUnreadLogs(false);
    localStorage.removeItem('openFiles');
    localStorage.removeItem('activeFile');
  }, []);

  const handleFileClick = async (path, replace = false) => {
    let newOpenFiles = [...openFiles];

    // If replace is true, remove the currently active file from the list
    if (replace && activeFile) {
      newOpenFiles = newOpenFiles.filter(f => f !== activeFile);
    }

    // Check if the file is already open
    if (!newOpenFiles.includes(path)) {
      newOpenFiles.push(path);
      setOpenFiles(newOpenFiles);
    }

    // Intercept logs-viewer virtual tabs, simulation-runner tabs, waveform tabs and .vcd visualization tabs (do not load full VCD text into state)
    if (path.startsWith('logs-viewer:') || path.startsWith('simulation-runner:') || path.startsWith('waveform:') || path.endsWith('.vcd') || path.endsWith('.vcd.gz')) {
      if (path.startsWith('logs-viewer:')) {
        setHasUnreadLogs(false);
      }
      setActiveFile(path);
      return path;
    }

    // Always fetch content, because the backend might have redirected us
    // to a different file (e.g. README.md) than the path we requested.
    try {
      const result = await readFileContent(path);
      const { content, resolvedPath } = result;

      // Update contents with the actual resolved path
      setFileContents(prev => ({ ...prev, [resolvedPath]: content }));
      savedHashesRef.current[resolvedPath] = fastHash(content);
      setDirtyFiles(prev => ({ ...prev, [resolvedPath]: false }));

      // If the path was redirected, update openFiles
      // Replace the placeholder 'path' with the 'resolvedPath' if needed
      const finalFiles = newOpenFiles.map(p => p === path ? resolvedPath : p);
      setOpenFiles(finalFiles);
      setActiveFile(resolvedPath);
      return resolvedPath; // Return the actual path
    } catch (err) {
      console.error(err);
      setFileContents(prev => ({ ...prev, [path]: 'Error loading file content.' }));
      setActiveFile(path);
      return path;
    }
  };

  const handleOpenFilePreview = useCallback(async (filePath) => {
    if (!filePath) return;
    if (filePath.startsWith('waveform:') || filePath.endsWith('.vcd') || filePath.endsWith('.vcd.gz')) {
      setOpenFiles(prev => prev.includes(filePath) ? prev : [...prev, filePath]);
      setActiveFile(filePath);
      return;
    }
    try {
      const result = await readFileContent(filePath);
      const { content, resolvedPath } = result;

      setFileContents(prev => ({ ...prev, [resolvedPath]: content }));
      savedHashesRef.current[resolvedPath] = fastHash(content);
      setDirtyFiles(prev => ({ ...prev, [resolvedPath]: false }));

      setOpenFiles(prev => {
          if (!prev.includes(resolvedPath)) {
              return [...prev, resolvedPath];
          }
          return prev;
      });

      setActiveFile(resolvedPath);
    } catch (err) {
      console.error(err);
      // For preview, we try to set the content even if it's an error
      // so the user knows something tried to open
      setFileContents(prev => ({ ...prev, [filePath]: `Error loading file: ${filePath}` }));
      setOpenFiles(prev => {
          if (!prev.includes(filePath)) {
              return [...prev, filePath];
          }
          return prev;
      });
      setActiveFile(filePath);
    }
  }, []);

  const handleSilentFileUpdate = useCallback(async (filePath) => {
    if (!filePath || filePath.endsWith('.vcd') || filePath.endsWith('.vcd.gz')) return;
    
    // Check if the file is in logs/ or is a .log file (excluding per-user BookSim source files)
    const isBooksimSource = /(?:^|\/)logs\/[^/]+\/booksim(?:\/|$)/.test(filePath);
    if (!isBooksimSource && (filePath.includes('/logs/') || filePath.includes('logs/') || filePath.endsWith('.log'))) {
      if (!activeFileRef.current?.startsWith('logs-viewer:')) {
        setHasUnreadLogs(true);
      }
    }

    // Only fetch content if the file is currently open in openFiles
    const isOpen = openFilesRef.current.some(openPath => openPath === filePath || filePath.endsWith(openPath));
    if (!isOpen) return;

    try {
      const result = await readFileContent(filePath);
      const { content, resolvedPath } = result;
      setFileContents(prev => ({ ...prev, [resolvedPath]: content }));
      savedHashesRef.current[resolvedPath] = fastHash(content);
      setDirtyFiles(prev => ({ ...prev, [resolvedPath]: false }));
    } catch (err) {
      console.error("Silent update failed for file:", filePath, err);
    }
  }, []);

  const handleCloseFile = (e, path) => {
    e.stopPropagation();
    const newOpenFiles = openFiles.filter(f => f !== path);
    setOpenFiles(newOpenFiles);

    // Clear content & hashes from memory
    delete savedHashesRef.current[path];
    setFileContents(prev => {
      const next = { ...prev };
      delete next[path];
      return next;
    });
    setDirtyFiles(prev => {
      const next = { ...prev };
      delete next[path];
      return next;
    });

    if (activeFile === path) {
      setActiveFile(newOpenFiles.length > 0 ? newOpenFiles[newOpenFiles.length - 1] : null);
    }
  };

  const handleUpdateFileContent = async (path, newContent) => {
    try {
      await updateFileContent(path, newContent);
      setFileContents(prev => ({ ...prev, [path]: newContent })); // Explicitly sync live state
      savedHashesRef.current[path] = fastHash(newContent);
      setDirtyFiles(prev => ({ ...prev, [path]: false }));
    } catch (err) {
      console.error(err);
      alert(`Error updating file: ${err.message}`);
    }
  };

  const handleEditContent = (path, newContent) => {
    // Only compute dirty boolean vs saved hash, DO NOT duplicate live text string to React state
    const savedHash = savedHashesRef.current[path];
    const isDirty = savedHash !== undefined ? fastHash(newContent) !== savedHash : false;
    setDirtyFiles(prev => prev[path] === isDirty ? prev : { ...prev, [path]: isDirty });
  };

  const reloadBooksimOpenFiles = useCallback(async (username) => {
    if (!username) return;
    const prefix = `logs/${username}/booksim/`;
    const targets = openFilesRef.current.filter((p) => p.startsWith(prefix));
    if (targets.length === 0) return;

    const results = await Promise.allSettled(targets.map((p) => readFileContent(p)));
    const missingPaths = new Set();
    const updatedContents = {};
    const updatedDirty = {};

    results.forEach((res, idx) => {
      const targetPath = targets[idx];
      if (res.status === 'fulfilled') {
        const { content, resolvedPath } = res.value;
        updatedContents[resolvedPath] = content;
        savedHashesRef.current[resolvedPath] = fastHash(content);
        updatedDirty[resolvedPath] = false;
      } else {
        missingPaths.add(targetPath);
        delete savedHashesRef.current[targetPath];
      }
    });

    if (missingPaths.size > 0) {
      setOpenFiles((prev) => {
        const next = prev.filter((p) => !missingPaths.has(p));
        if (activeFileRef.current && missingPaths.has(activeFileRef.current)) {
          setActiveFile(next.length > 0 ? next[next.length - 1] : null);
        }
        return next;
      });
    }

    setFileContents((prev) => {
      const next = { ...prev, ...updatedContents };
      missingPaths.forEach((p) => delete next[p]);
      return next;
    });
    setDirtyFiles((prev) => {
      const next = { ...prev, ...updatedDirty };
      missingPaths.forEach((p) => delete next[p]);
      return next;
    });
  }, []);

  const openLogsTab = useCallback((tabPath) => {
    if (!tabPath) return;
    setOpenFiles(prev => prev.includes(tabPath) ? prev : [...prev, tabPath]);
    setHasUnreadLogs(false);
    setActiveFile(tabPath);
  }, []);

  const handleReorderFiles = useCallback((fromPath, targetIndex) => {
    if (!fromPath) return;
    setOpenFiles((prev) => {
      const fromIdx = prev.indexOf(fromPath);
      if (fromIdx === -1) return prev;
      const clampedTarget = Math.max(0, Math.min(targetIndex, prev.length));
      const insertIdx = fromIdx < clampedTarget ? clampedTarget - 1 : clampedTarget;
      if (insertIdx === fromIdx) return prev;
      const next = [...prev];
      const [moved] = next.splice(fromIdx, 1);
      next.splice(insertIdx, 0, moved);
      return next;
    });
  }, []);

  return {
    openFiles,
    activeFile,
    fileContents,
    dirtyFiles,
    hasUnreadLogs,
    clearUnreadLogs,
    handleFileClick,
    handleOpenFilePreview,
    openLogsTab,
    handleSilentFileUpdate,
    handleCloseFile,
    handleReorderFiles,
    handleUpdateFileContent,
    handleEditContent,
    reloadBooksimOpenFiles,
    setActiveFile,
    clearFilesState
  };
};

