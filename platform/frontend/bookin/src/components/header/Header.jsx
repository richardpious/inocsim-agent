import { useState, useEffect } from 'react';
import { LogOut, Play } from 'lucide-react';
import './Header.css';
import { ModelSelector } from './ModelSelector';
import { ThinkingLevelSelector } from './ThinkingLevelSelector';
import { authFetch } from '../../utils/authUtils';

export const Header = ({ onModelChange, onThinkingLevelChange, sessionId, onSearch, username, onLogout, token, onOpenSimulationRunner, onToast }) => {
  const [sessionData, setSessionData] = useState(null);

  const refreshSessionData = () => {
    if (sessionId) {
      authFetch(`/init-session?session_id=${sessionId}`, {
        headers: token ? { 'Authorization': `Bearer ${token}` } : {}
      })
        .then(res => {
          if (!res.ok) throw new Error(`Failed to init session (${res.status})`);
          return res.json();
        })
        .then(data => {
          setSessionData(data);
        })
        .catch(err => console.error('Error fetching session:', err));
    }
  };

  useEffect(() => {
    if (sessionId) {
      setSessionData(null); // Clear previous data so selectors reset
      refreshSessionData();
    }
  }, [sessionId]);

  const handleModelChange = async (model) => {
    const result = await onModelChange(model);
    if (result && result.ok) {
      refreshSessionData(); // Refresh data to get new available thinking levels
    }
    return result;
  };



  return (
    <header className="app-header">
      {/* Left — Logo */}
      <div className="header-left" style={{ display: 'flex', alignItems: 'center', gap: '12px' }}>
        <img src="/icon.svg" alt="iNoCSim Icon" style={{ width: '24px', height: '24px' }} />
        <img src="/inocsim-pixel.svg" alt="iNoCSim Logo" style={{ height: '24px', filter: 'brightness(1.45)', marginTop: '2px' }} />
      </div>

      {/* Center empty space to keep layout balanced */}
      <div style={{ flex: 1 }}></div>

      {/* Right — Model selector & User Profile */}
      <div className="header-right">
        <button
          onClick={onOpenSimulationRunner}
          style={{
            display: 'flex',
            alignItems: 'center',
            gap: '6px',
            background: 'var(--bg-main)',
            border: '1px solid var(--border)',
            color: 'var(--text)',
            padding: '6px 12px',
            borderRadius: '6px',
            cursor: 'pointer',
            fontSize: '0.85rem',
            marginRight: '24px'
          }}
        >
          <Play size={14} />
          Run Simulation
        </button>
        <ModelSelector
          sessionId={sessionId}
          initialModel={sessionData?.model}
          availableModels={sessionData?.models}
          onModelChange={handleModelChange}
          onToast={onToast}
        />
        <ThinkingLevelSelector
          sessionId={sessionId}
          initialLevel={sessionData?.thinkingLevel}
          availableLevels={sessionData?.thinkingLevels}
          onLevelChange={onThinkingLevelChange}
          onToast={onToast}
        />
        <div style={{ display: 'flex', alignItems: 'center', gap: '8px', borderLeft: '1px solid var(--border)', paddingLeft: '12px' }}>
          <span style={{ fontSize: '0.85rem', color: 'var(--text-secondary)' }}>
            {username}
          </span>
          <button
            onClick={onLogout}
            style={{
              background: 'transparent',
              border: '1px solid var(--border)',
              color: 'var(--text)',
              padding: '2px 8px',
              borderRadius: '4px',
              cursor: 'pointer',
              fontSize: '0.75rem'
            }}
          >
            Logout
          </button>
        </div>
      </div>
    </header>
  );
};

