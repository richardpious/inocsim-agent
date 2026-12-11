import { useCallback } from 'react';
import { authFetch } from '../utils/authUtils';

export function useAgentSettings(token, username, sessionId) {
  const handleModelChange = useCallback(async (modelId) => {
    try {
      const response = await authFetch('/set-model', {
        method: 'POST',
        headers: { 
          'Content-Type': 'application/json',
          'Authorization': `Bearer ${token}`
        },
        body: JSON.stringify({
          sessionId,
          model: modelId
        })
      });
      const data = await response.json();
      return data;
    } catch (err) {
      console.error("Error setting model:", err);
      throw err;
    }
  }, [sessionId, token]);

  const handleThinkingLevelChange = useCallback(async (level) => {
    try {
      const response = await authFetch('/set-thinking-level', {
        method: 'POST',
        headers: { 
          'Content-Type': 'application/json',
          'Authorization': `Bearer ${token}`
        },
        body: JSON.stringify({
          key: `agent:${username}:${sessionId}`,
          agentId: username,
          thinkingLevel: level
        })
      });
      const data = await response.json();
      return data;
    } catch (err) {
      console.error("Error setting thinking level:", err);
      throw err;
    }
  }, [sessionId, username, token]);

  return {
    handleModelChange,
    handleThinkingLevelChange
  };
}
