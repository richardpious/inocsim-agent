export const AUTH_EXPIRED_EVENT = 'auth-expired';
export const SESSION_EXPIRED_MESSAGE = 'Session expired. Please sign in again.';

const AUTH_STORAGE_KEYS = [
  'authToken',
  'username',
  'openFiles',
  'activeFile',
  'activeSessionId',
];

/**
 * Decode a JWT's `exp` claim into milliseconds since epoch, or null if invalid.
 */
export function getTokenExpiryMs(token) {
  if (!token || typeof token !== 'string') return null;
  const parts = token.split('.');
  if (parts.length !== 3) return null;
  try {
    const base64Url = parts[1];
    const base64 = base64Url.replace(/-/g, '+').replace(/_/g, '/');
    const padded = base64.padEnd(base64.length + ((4 - (base64.length % 4)) % 4), '=');
    const payload = JSON.parse(atob(padded));
    return typeof payload.exp === 'number' ? payload.exp * 1000 : null;
  } catch {
    return null;
  }
}

/**
 * Return true if the JWT is missing, malformed, or past its expiration time.
 */
export function isTokenExpired(token) {
  const expMs = getTokenExpiryMs(token);
  return !expMs || Date.now() >= expMs;
}

export function clearAuthStorage() {
  for (const key of AUTH_STORAGE_KEYS) {
    localStorage.removeItem(key);
  }
}

export function notifyAuthExpired(reason = SESSION_EXPIRED_MESSAGE) {
  window.dispatchEvent(new CustomEvent(AUTH_EXPIRED_EVENT, { detail: { reason } }));
}

/**
 * Wrapper around fetch that triggers an automatic logout on 401 Unauthorized.
 */
export async function authFetch(url, options = {}) {
  const response = await fetch(url, options);
  if (response.status === 401) {
    notifyAuthExpired();
  }
  return response;
}

