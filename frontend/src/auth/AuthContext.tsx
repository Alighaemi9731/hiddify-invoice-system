import { useIdentity } from "./useIdentity";
import { queryClient } from "../api/queryClient";
import { createContext, useContext, ReactNode } from "react";
import { getToken, setToken, getMe } from "../api/client";

type AuthState = {
  authed: boolean;
  username: string | null;
  loading: boolean;
  unavailable: boolean;
  retry: () => void;
  /** Called by the Login page after it obtains a token (captcha/2FA handled there). */
  finishLogin: (token: string) => Promise<void>;
  logout: () => void;
};

const Ctx = createContext<AuthState>(null as any);
export const useAuth = () => useContext(Ctx);

const clearCache = () => queryClient.clear();

export function AuthProvider({ children }: { children: ReactNode }) {
  const { user, ...session } = useIdentity("invoice_token", getToken, setToken, getMe, clearCache);
  return <Ctx.Provider value={{ ...session, authed: !!user, username: user?.username ?? null }}>{children}</Ctx.Provider>;
}
