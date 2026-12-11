import React, { useState, useEffect, useRef } from 'react';
import { GitBranch, ChevronDown, Check, Pencil, Trash2, Loader2, X } from 'lucide-react';
import { authFetch } from '../../utils/authUtils';

export const BranchSwitcher = ({
  token,
  username,
  currentSession,
  gitStatus,
  isAgentBusy,
  onGitStatusUpdate,
  onBeforeCheckout,
  onBranchSwitched,
  onToast,
}) => {
  const [isOpen, setIsOpen] = useState(false);
  const [isSwitching, setIsSwitching] = useState(false);
  const [editingBranch, setEditingBranch] = useState(null);
  const [renameValue, setRenameValue] = useState('');
  const dropdownRef = useRef(null);

  const fetchStatus = async () => {
    if (!token || !username) return;
    try {
      const res = await authFetch('/git/status', {
        headers: { Authorization: `Bearer ${token}` },
      });
      if (res.ok) {
        const data = await res.json();
        if (onGitStatusUpdate) onGitStatusUpdate(data);
      }
    } catch (err) {
      console.error('Failed to fetch git status:', err);
    }
  };

  useEffect(() => {
    fetchStatus();
    const handleGitEvent = () => fetchStatus();
    window.addEventListener('booksim-git-updated', handleGitEvent);
    return () => window.removeEventListener('booksim-git-updated', handleGitEvent);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [token, username]);

  useEffect(() => {
    const handleClickOutside = (e) => {
      if (dropdownRef.current && !dropdownRef.current.contains(e.target)) {
        setIsOpen(false);
        setEditingBranch(null);
      }
    };
    document.addEventListener('mousedown', handleClickOutside);
    return () => document.removeEventListener('mousedown', handleClickOutside);
  }, []);

  const currentBranch = gitStatus?.current_branch || 'main';
  const branches = gitStatus?.branches || [];

  const handleCheckout = async (targetBranch) => {
    if (isSwitching || isAgentBusy || targetBranch === currentBranch) {
      setIsOpen(false);
      return;
    }

    setIsSwitching(true);
    setIsOpen(false);
    try {
      if (onBeforeCheckout) {
        await onBeforeCheckout();
      }
      const res = await authFetch('/git/checkout', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Authorization: `Bearer ${token}`,
        },
        body: JSON.stringify({
          branch: targetBranch,
          session_title: currentSession || null,
        }),
      });
      const data = await res.json();
      if (!res.ok) {
        throw new Error(data.detail || 'Failed to switch branch');
      }

      if (data.status && onGitStatusUpdate) {
        onGitStatusUpdate(data.status);
      }
      if (onBranchSwitched) {
        await onBranchSwitched(data);
      }

      if (data.build_success === false) {
        if (onToast) {
          onToast(`Switched to '${data.branch}', but BookSim build failed`, 'error');
        }
      } else if (onToast) {
        onToast(`Switched to '${data.branch}'`, 'success');
      }
    } catch (err) {
      console.error('Branch checkout failed:', err);
      if (onToast) onToast(err.message || 'Failed to switch branch', 'error');
    } finally {
      setIsSwitching(false);
    }
  };

  const handleRenameSubmit = async (e, oldName) => {
    e.preventDefault();
    e.stopPropagation();
    const trimmed = renameValue.trim();
    if (!trimmed || trimmed === oldName) {
      setEditingBranch(null);
      return;
    }
    try {
      const res = await authFetch('/git/branch/rename', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Authorization: `Bearer ${token}`,
        },
        body: JSON.stringify({ old_name: oldName, new_name: trimmed }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Rename failed');
      if (data.status && onGitStatusUpdate) onGitStatusUpdate(data.status);
      setEditingBranch(null);
      if (onToast) onToast(`Renamed branch to '${data.new_name}'`, 'success');
    } catch (err) {
      if (onToast) onToast(err.message, 'error');
    }
  };

  const handleDelete = async (e, branchName) => {
    e.stopPropagation();
    if (isSwitching || isAgentBusy || branchName === 'main') return;
    setIsSwitching(true);
    try {
      const res = await authFetch(`/git/branch/${encodeURIComponent(branchName)}`, {
        method: 'DELETE',
        headers: { Authorization: `Bearer ${token}` },
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Delete failed');
      if (data.status && onGitStatusUpdate) onGitStatusUpdate(data.status);
      if (branchName === currentBranch && onBranchSwitched) {
        await onBranchSwitched(data);
      }
      if (onToast) onToast(`Deleted branch '${branchName}'`, 'success');
    } catch (err) {
      if (onToast) onToast(err.message, 'error');
    } finally {
      setIsSwitching(false);
    }
  };

  if (!token || !username) return null;

  return (
    <div className="branch-switcher" ref={dropdownRef}>
      <button
        type="button"
        className="branch-switcher-btn"
        disabled={isSwitching || isAgentBusy}
        onClick={() => {
          if (!isOpen) fetchStatus();
          setIsOpen((prev) => !prev);
        }}
        title={
          isAgentBusy
            ? 'Wait for the agent to finish before switching branches'
            : isSwitching
              ? 'Switching branch & rebuilding BookSim...'
              : `BookSim branch: ${currentBranch}`
        }
      >
        {isSwitching ? (
          <Loader2 size={12} className="branch-spinner" />
        ) : (
          <GitBranch size={12} />
        )}
        <span className="branch-switcher-label">
          {isSwitching ? 'Building…' : currentBranch}
        </span>
        <ChevronDown size={12} />
      </button>

      {isOpen && (
        <div className="branch-dropdown">
          <div className="branch-dropdown-header">BookSim Branches</div>
          {branches.length === 0 ? (
            <div className="branch-dropdown-empty">No branches found</div>
          ) : (
            branches.map((b) => {
              const isCurrent = b.name === currentBranch;
              const isEditing = editingBranch === b.name;
              return (
                <div
                  key={b.name}
                  className={`branch-dropdown-item ${isCurrent ? 'active' : ''}`}
                  onClick={() => !isEditing && handleCheckout(b.name)}
                >
                  {isEditing ? (
                    <form
                      className="branch-rename-form"
                      onSubmit={(e) => handleRenameSubmit(e, b.name)}
                      onClick={(e) => e.stopPropagation()}
                    >
                      <input
                        type="text"
                        className="branch-rename-input"
                        value={renameValue}
                        onChange={(e) => setRenameValue(e.target.value)}
                        autoFocus
                      />
                      <button type="submit" className="branch-icon-btn" title="Save">
                        <Check size={12} />
                      </button>
                      <button
                        type="button"
                        className="branch-icon-btn"
                        title="Cancel"
                        onClick={() => setEditingBranch(null)}
                      >
                        <X size={12} />
                      </button>
                    </form>
                  ) : (
                    <>
                      <div className="branch-item-main">
                        <span className="branch-item-check">
                          {isCurrent ? <Check size={12} /> : null}
                        </span>
                        <span className="branch-item-name" title={b.name}>
                          {b.name}
                        </span>
                        {b.is_baseline && (
                          <span className="branch-baseline-tag">stock</span>
                        )}
                      </div>
                      {!b.is_baseline && (
                        <div className="branch-item-actions">
                          <button
                            type="button"
                            className="branch-icon-btn"
                            title="Rename branch"
                            onClick={(e) => {
                              e.stopPropagation();
                              setEditingBranch(b.name);
                              setRenameValue(b.name);
                            }}
                          >
                            <Pencil size={11} />
                          </button>
                          <button
                            type="button"
                            className="branch-icon-btn danger"
                            title="Delete branch"
                            onClick={(e) => handleDelete(e, b.name)}
                          >
                            <Trash2 size={11} />
                          </button>
                        </div>
                      )}
                    </>
                  )}
                </div>
              );
            })
          )}
        </div>
      )}
    </div>
  );
};
