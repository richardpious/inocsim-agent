import { useState, useEffect, useCallback } from 'react';
import { authFetch } from '../utils/authUtils';

async function fetchSessions(token) {
  try {
    const response = await authFetch('/sessions', {
      headers: {
        'Authorization': `Bearer ${token}`
      }
    });
    if (!response.ok) throw new Error('Failed to fetch sessions');
    const data = await response.json();
    return data.sessions || [];
  } catch (error) {
    console.error('Error fetching sessions:', error);
    return [];
  }
}

export function useSessionManagement(token) {
  const [sessions, setSessions] = useState([]);
  const [sessionsLoaded, setSessionsLoaded] = useState(false);
  const [sessionId, setSessionId] = useState(() => {
    return localStorage.getItem('activeSessionId') || null;
  });

  // Sync sessionId to localStorage
  useEffect(() => {
    if (sessionId) {
      localStorage.setItem('activeSessionId', sessionId);
    } else {
      localStorage.removeItem('activeSessionId');
    }
  }, [sessionId]);

  // Load initial sessions
  useEffect(() => {
    if (!token) {
      setSessions([]);
      setSessionsLoaded(false);
      setSessionId(null);
      localStorage.removeItem('activeSessionId');
      return;
    }
    const loadSessions = async () => {
      const data = await fetchSessions(token);
      setSessions(data);
      setSessionsLoaded(true);
      
      if (data && data.length > 0) {
        if (!data.some(s => s.id === sessionId)) {
          setSessionId(data[0].id);
        }
      } else {
        setSessionId(null);
      }
    };
    loadSessions();
  }, [token]);

  const createSession = useCallback(async (title) => {
    if (!token) return null;
    try {
      const response = await authFetch('/sessions', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'Authorization': `Bearer ${token}`
        },
        body: JSON.stringify({ title })
      });
      if (!response.ok) throw new Error('Failed to create session');
      const newSession = await response.json();
      setSessions(prev => [newSession, ...prev]);
      setSessionId(newSession.id);
      return newSession;
    } catch (err) {
      console.error(err);
      return null;
    }
  }, [token]);

  const deleteSession = useCallback(async (session, shouldReopen = false, onResetSuccess = null) => {
    try {
      const endpoint = shouldReopen ? `/reset_session/${session}` : `/delete_session/${session}`;
      const response = await authFetch(endpoint, {
        method: 'POST',
        headers: { 'Authorization': `Bearer ${token}` }
      });
      let responseData = {};
      try {
        responseData = await response.json();
      } catch {
        // ignore JSON parse error
      }

      if (!response.ok || responseData.error) {
        throw new Error(responseData.error || responseData.message || 'Failed to delete session');
      }

      const newSessions = await fetchSessions(token);
      setSessions(newSessions);

      if (sessionId === session) {
        if (shouldReopen) {
          if (onResetSuccess) {
            onResetSuccess();
          }
        } else {
          const nextSession = newSessions.length > 0 ? newSessions[0].id : null;
          setSessionId(nextSession);
        }
      }
    } catch (err) {
      console.error(err);
      alert(`Error deleting session: ${err.message}`);
    }
  }, [sessionId, token]);

  return {
    sessions,
    sessionsLoaded,
    setSessions,
    sessionId,
    setSessionId,
    deleteSession,
    createSession
  };
}
