import { useCallback, useEffect, useRef, useState } from "react";
import axios from "axios";

export function useIdentity<T>(
  storageKey: string, getToken: () => string | null, setToken: (token: string | null) => void,
  loadUser: () => Promise<T>, clearCache: () => void,
) {
  const [user, setUser] = useState<T | null>(null);
  const [loading, setLoading] = useState(true);
  const [unavailable, setUnavailable] = useState(false);
  const generation = useRef(0);

  const check = useCallback(async () => {
    const run = ++generation.current;
    const token = getToken();
    setLoading(!!token); setUnavailable(false); setUser(null);
    if (!token) return;
    try {
      const me = await loadUser();
      if (run === generation.current && getToken() === token) setUser(me);
    } catch (error) {
      if (run !== generation.current) return;
      if (axios.isAxiosError(error) && error.response?.status === 401) {
        if (getToken() === token) setToken(null);
      } else if (getToken() === token) {
        setUnavailable(true);
      }
    } finally {
      if (run === generation.current) setLoading(false);
    }
  }, [getToken, loadUser, setToken]);

  useEffect(() => {
    void check();
    const changed = (event: StorageEvent) => {
      if (event.key === storageKey || event.key === null) { clearCache(); void check(); }
    };
    window.addEventListener("storage", changed);
    return () => { ++generation.current; window.removeEventListener("storage", changed); };
  }, [storageKey, clearCache, check]);

  const finishLogin = async (token: string) => {
    clearCache(); setToken(token); await check();
  };
  const logout = () => {
    ++generation.current; clearCache(); setToken(null); setUser(null); setLoading(false); setUnavailable(false);
  };
  return { user, loading, unavailable, retry: check, finishLogin, logout };
}
